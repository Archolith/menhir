"""Evidence linkage stays inside one silo and respects erasure, on both engines
(audit S1-08, drafts 001, 016, 017, 019, 020, 022). Needs live Neo4j and the embedded FalkorDB;
run with --run-online. Offline Cypher-text tests do not prove a query parses.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def repo(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[object]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        r = FalkorLiteRepository(tmp_path / "linkage.rdb")
        try:
            yield r
        finally:
            r.close()


def _instant(repo):
    """A timestamp both engines accept as a parameter (FalkorDB has no `datetime()` function)."""
    from datetime import UTC, datetime

    from menhir.infrastructure.falkor import encode_instant

    now = datetime.now(UTC)
    return encode_instant(now) if isinstance(repo, FalkorLiteRepository) else now


def _seed(repo, *, namespace: str | None, text: str = "I own 25 postcards") -> tuple[str, str]:
    episode = f"ep-{uuid4().hex}"
    turn = f"turn-{uuid4().hex}"
    repo.execute(
        "CREATE (:Episodic {uuid:$e, name:'m', content:'c', namespace:$ns, group_id:$ns, "
        "source:'agent', created_at:$at})",
        {"e": episode, "ns": namespace, "at": _instant(repo)},
    )
    repo.execute(
        "CREATE (:TurnEvidence {turn_id:$t, role:'user', declarant:'user', text:$x, "
        "session_id:'s', namespace:$ns, recorded_at:$at, occurred_at:$at})",
        {"t": turn, "x": text, "ns": namespace, "at": _instant(repo)},
    )
    return episode, turn


def _edges(repo, episode: str) -> int:
    rows = repo.execute(
        "MATCH (:Episodic {uuid:$e})-[r:ADMITTED_ON]->(:TurnEvidence) RETURN count(r) AS n",
        {"e": episode},
    )
    return int(rows[0]["n"])


def _mark(repo, subject: str) -> None:
    repo.execute("MERGE (:ErasureMarker {subject_uuid:$s})", {"s": subject})


def test_cross_silo_link_refused_even_without_a_namespace(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    episode, _ = _seed(repo, namespace="alpha")
    _, turn_b = _seed(repo, namespace="beta")
    assert not adapter.link_episode_admission(
        episode_uuid=episode, turn_evidence_uuid=turn_b, namespace=None)
    assert _edges(repo, episode) == 0


def test_blank_and_default_are_one_silo_and_projection_is_canonical(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    episode, _ = _seed(repo, namespace="default")
    _, turn = _seed(repo, namespace="")
    assert adapter.link_episode_admission(
        episode_uuid=episode, turn_evidence_uuid=turn, namespace="")
    puid = adapter.create_evidence_projection(
        turn_evidence_uuid=turn, projection_uuid=str(uuid4()), name="p",
        session_id="s", user_id="u", namespace="")
    assert puid
    rows = repo.execute(
        "MATCH (p {uuid:$u}) RETURN p.namespace AS ns", {"u": puid})
    assert rows[0]["ns"] == "default"


def test_marked_turn_is_not_returned_or_linkable(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    episode, turn = _seed(repo, namespace="alpha")
    _mark(repo, turn)
    assert not adapter.link_episode_admission(
        episode_uuid=episode, turn_evidence_uuid=turn, namespace="alpha")
    assert _edges(repo, episode) == 0
    assert adapter.fetch_turn_evidence(turn) is None


def test_marked_episode_is_not_linkable(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    episode, turn = _seed(repo, namespace="alpha")
    _mark(repo, episode)
    assert not adapter.link_episode_admission(
        episode_uuid=episode, turn_evidence_uuid=turn, namespace="alpha")
    assert _edges(repo, episode) == 0


def test_in_flight_fence_refuses_link_and_reads(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    episode, turn = _seed(repo, namespace="alpha")
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key:'alpha'}) SET f.erasing_ops = ['op-1']")
    assert not adapter.link_episode_admission(
        episode_uuid=episode, turn_evidence_uuid=turn, namespace="alpha")
    assert adapter.fetch_turn_evidence(turn) is None


def test_null_namespace_turn_round_trips_on_falkor_sentinel(repo) -> None:
    """A legal namespace spelled like the sanitised sentinel must not read null-namespace turns."""
    _, turn = _seed(repo, namespace=None)
    adapter = MemoryGraphAdapter(neo4j=repo)
    assert adapter.fetch_turn_evidence(turn) is not None


def _seed_dialogue(repo, namespace: str) -> tuple[str, str, str]:
    """Two earlier turns (user, assistant) and an anchor turn, in one session."""
    from datetime import UTC, datetime, timedelta

    from menhir.infrastructure.falkor import encode_instant

    base = datetime.now(UTC)
    ids = [f"t-{uuid4().hex}" for _ in range(3)]
    for i, (turn, role) in enumerate(zip(ids, ["user", "assistant", "user"], strict=True)):
        at = base + timedelta(seconds=i)
        repo.execute(
            "CREATE (:TurnEvidence {turn_id:$t, role:$r, declarant:$r, text:$x, session_id:'s', "
            "namespace:$ns, turn_key:$t, recorded_at:$at, occurred_at:$at})",
            {"t": turn, "r": role, "x": f"text {i}", "ns": namespace,
             "at": encode_instant(at) if isinstance(repo, FalkorLiteRepository) else at},
        )
    return ids[0], ids[1], ids[2]


def test_preceding_context_blank_namespace_and_marker(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    first, second, anchor = _seed_dialogue(repo, "default")
    got = adapter.load_preceding_turn_evidence_context(anchor, namespace="  ", limit=4)
    assert [r["turn_id"] for r in got] == [first, second]
    _mark(repo, first)
    got = adapter.load_preceding_turn_evidence_context(anchor, namespace="default", limit=4)
    assert [r["turn_id"] for r in got] == [second]
    _mark(repo, anchor)
    assert adapter.load_preceding_turn_evidence_context(anchor, namespace="default") == []


def test_preceding_context_refused_while_fence_held(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    _, _, anchor = _seed_dialogue(repo, "alpha")
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key:'alpha'}) SET f.erasing_ops = ['op-1']")
    assert adapter.load_preceding_turn_evidence_context(anchor, namespace="alpha") == []


def test_load_user_evidence_skips_marked_turns_and_held_fence(repo) -> None:
    adapter = MemoryGraphAdapter(neo4j=repo)
    first, _, anchor = _seed_dialogue(repo, "beta")
    rows = adapter._turn_evidence.load_user_evidence("beta")
    assert {r["uuid"] for r in rows} == {first, anchor}
    _mark(repo, first)
    rows = adapter._turn_evidence.load_user_evidence("beta")
    assert {r["uuid"] for r in rows} == {anchor}
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key:'beta'}) SET f.erasing_ops = ['op-1']")
    assert adapter._turn_evidence.load_user_evidence("beta") == []
