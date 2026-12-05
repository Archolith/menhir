"""Online tests for the interrupted-finalize guard (#469): real Neo4j queue nodes."""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services import graphiti_replay as svc

pytestmark = [pytest.mark.online]


@pytest.fixture
def tag(test_neo4j_repo):
    t = f"ifz-{uuidlib.uuid4().hex[:8]}"
    yield t
    test_neo4j_repo.execute(
        "MATCH (n) WHERE n.uuid STARTS WITH $t OR n.group_id = $ns DETACH DELETE n",
        params={"t": t, "ns": f"{t}-ns"},
    )


def _node(repo: Any, tag: str, state: str, *, linked: bool) -> str:
    q = f"{tag}-q"
    repo.execute(
        "CREATE (n:Episodic {uuid: $q, group_id: $ns, namespace: $ns, processing_state: $state, "
        "processing_attempts: 1, name: 'leftover', content: 'old'}) "
        "FOREACH (_ IN CASE WHEN $linked THEN [1] ELSE [] END | "
        "SET n.resolved_episode_uuid = $twin)",
        params={"q": q, "ns": f"{tag}-ns", "state": state, "linked": linked, "twin": f"{tag}-twin"},
    )
    return q


def _props(repo: Any, q: str) -> list[dict[str, Any]]:
    return [dict(r["p"]) for r in repo.execute(
        "MATCH (n:Episodic {uuid: $q}) RETURN properties(n) AS p", params={"q": q})]


def _count(repo: Any, tag: str) -> int:
    rows = repo.execute(
        "MATCH (n) WHERE n.uuid STARTS WITH $t OR n.group_id = $ns RETURN count(n) AS c",
        params={"t": tag, "ns": f"{tag}-ns"},
    )
    return int(rows[0]["c"])


def _source(tag: str, q: str) -> svc.SourceEpisode:
    return svc.SourceEpisode(
        namespace=f"{tag}-ns", queue_uuid=q, twin_uuid=f"{tag}-twin",
        queue={"name": "n", "content": "fresh"}, twin_row={},
    )


def test_link_state_reports_only_a_linked_queue_node(test_neo4j_repo, tag) -> None:
    backend = MemoryGraphAdapter(neo4j=test_neo4j_repo).backend
    assert backend.replay_queue_link_state(f"{tag}-missing") is None
    q = _node(test_neo4j_repo, tag, "ENRICHING", linked=False)
    assert backend.replay_queue_link_state(q) is None
    for state in ("ENRICHING", "FAILED", "PENDING", "READY"):
        test_neo4j_repo.execute(
            "MATCH (n:Episodic {uuid: $q}) SET n.processing_state = $s, n.resolved_episode_uuid = 'x'",
            params={"q": q, "s": state},
        )
        assert backend.replay_queue_link_state(q) == state


@pytest.mark.parametrize("state", ["ENRICHING", "PENDING", "FAILED"])
def test_seed_target_leaves_a_published_queue_node_untouched(test_neo4j_repo, tag, state) -> None:
    adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    q = _node(test_neo4j_repo, tag, state, linked=True)
    before, count = _props(test_neo4j_repo, q), _count(test_neo4j_repo, tag)
    with pytest.raises(svc.ReplayInterrupted) as info:
        svc.seed_target(adapter, _source(tag, q))
    assert info.value.reason == f"finalize_interrupted: {state}"
    assert _props(test_neo4j_repo, q) == before
    assert _count(test_neo4j_repo, tag) == count


def test_seed_target_still_redoes_an_unlinked_leftover(test_neo4j_repo, tag) -> None:
    adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    q = _node(test_neo4j_repo, tag, "ENRICHING", linked=False)
    svc.seed_target(adapter, _source(tag, q))
    rows = _props(test_neo4j_repo, q)
    assert len(rows) == 1
    assert rows[0]["processing_state"] == "PENDING"
    assert rows[0]["content"] == "fresh"
    assert rows[0].get("resolved_episode_uuid") is None
