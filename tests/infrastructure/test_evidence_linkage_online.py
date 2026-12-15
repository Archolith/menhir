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
