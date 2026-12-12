"""Entity merge and exact unmerge on BOTH graph engines, through the production coordinators (#1215).

`FalkorBackend.correlations()` returns the shared `CorrelationRepository`, so `merge_entity` and
the unmerge restore run their Cypher on FalkorDBLite too. Before #1215 the merge mutation collected
and deleted the absorbed node's relationships by Neo4j-only `elementId()`, so every merge failed on
Falkor. These tests run the same merge -> unmerge round trip on each engine and compare the result.

Values are limited to what both engines store natively (strings, numbers, lists); the Neo4j-only
temporal and spatial types stay covered by tests/test_unmerge_coordinator_live.py.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain import merge_delta as md
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-merge.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def journal(tmp_path: Path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "saga.db")


@pytest.fixture
def pair(store: Any) -> Iterator[dict[str, str]]:
    """Survivor and a richer absorbed node with parallel and incoming Graphiti facts and provenance."""

    tag = f"test-merge-parity-{uuidlib.uuid4()}"
    ids = {
        "s": f"{tag}-s", "a": f"{tag}-a", "p": f"{tag}-p",
        "ep_s": f"{tag}-ep-s", "ep_a": f"{tag}-ep-a",
    }
    store.execute(
        """
        CREATE (s:Entity {uuid:$s, name:'survivor', test_tag:$t, namespace:'default',
                          freshness:'ACTIVE', scope:'PERSISTENT',
                          summary:'survivor summary', content:'survivor content',
                          source:'claude-code', source_confidence:0.6})
        CREATE (a:Entity:Extra {uuid:$a, name:'absorbed', test_tag:$t, namespace:'default',
                          freshness:'ACTIVE', scope:'PERSISTENT',
                          summary:'a much longer absorbed summary that is clearly richer than the survivor text',
                          content:'a much longer absorbed content body that clearly exceeds the survivor by well over twenty percent',
                          source:'codex', source_confidence:0.8, tags:['x','y'], num:42})
        CREATE (p:Entity {uuid:$p, name:'peer', test_tag:$t, namespace:'default'})
        CREATE (eps:Episodic {uuid:$ep_s, name:'survivor episode', test_tag:$t, group_id:'default'})
        CREATE (epa:Episodic {uuid:$ep_a, name:'absorbed episode', test_tag:$t, group_id:'default'})
        CREATE (eps)-[:MENTIONS]->(s)
        CREATE (epa)-[:MENTIONS {conf:0.7}]->(a)
        CREATE (eps)-[:RETENTION_SOURCE]->(s)
        CREATE (epa)-[:RETENTION_SOURCE]->(a)
        CREATE (a)-[:RELATES_TO {uuid:$t + '-f1', fact:'absorbed uses peer', weight:0.9, kind:'first'}]->(p)
        CREATE (a)-[:RELATES_TO {uuid:$t + '-f2', fact:'absorbed also uses peer', weight:0.3, kind:'parallel'}]->(p)
        CREATE (p)-[:RELATES_TO {uuid:$t + '-f3', fact:'peer feeds absorbed', weight:0.5, kind:'incoming'}]->(a)
        """,
        params={**ids, "t": tag},
    )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _state(repo: CorrelationRepository, uuid: str) -> dict[str, Any] | None:
    state = repo.capture_node_state(uuid)
    return ms.decode_node(state) if state else None


def _rel_key(rels: list[dict[str, Any]]) -> set[tuple[Any, ...]]:
    return {
        (
            r["type"], r["direction"], r["peer_uuid"],
            tuple(sorted((k, str(v)) for k, v in r["properties"].items())),
        )
        for r in rels
    }


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


@pytest.mark.online
def test_merge_absorbs_the_node_and_moves_its_edges(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    merger = MergeCoordinator(graph_adapter=CorrelationRepository(store), journal=journal)

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)

    assert merged["merged"] == 1, merged
    assert journal.get(merged["op_id"])["state"] == "COMMITTED"
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 0
    # Fact edges moved onto the survivor: two outgoing (parallel kept) and one incoming.
    assert _count(
        store, "MATCH (:Entity {uuid:$s})-[r:RELATES_TO]->(:Entity {uuid:$p}) "
        "WHERE r.kind IN ['first', 'parallel'] RETURN count(r) AS c", s=pair["s"], p=pair["p"],
    ) == 2
    assert _count(
        store, "MATCH (:Entity {uuid:$p})-[r:RELATES_TO {kind:'incoming'}]->(:Entity {uuid:$s}) "
        "RETURN count(r) AS c", s=pair["s"], p=pair["p"],
    ) == 1
    # Episode provenance and retention sources were rebound, not destroyed.
    for rel in ("MENTIONS", "RETENTION_SOURCE"):
        assert _count(
            store, f"MATCH (:Episodic {{uuid:$ep}})-[:{rel}]->(:Entity {{uuid:$s}}) "
            "RETURN count(*) AS c", ep=pair["ep_a"], s=pair["s"],
        ) == 1, rel
    survivor = store.execute(
        "MATCH (s:Entity {uuid:$s}) RETURN s.merged_from AS merged_from, s.summary AS summary",
        params={"s": pair["s"]},
    )[0]
    assert list(survivor["merged_from"]) == [pair["a"]]
    assert survivor["summary"].startswith("a much longer absorbed summary")


@pytest.mark.online
def test_merge_then_unmerge_restores_exactly(
    store: Any, journal: GraphOperationsJournal, pair: dict[str, str]
) -> None:
    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    before_absorbed = _state(repo, pair["a"])
    before_survivor = _state(repo, pair["s"])

    merged = merger.merge(survivor_uuid=pair["s"], absorbed_uuid=pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res

    after_absorbed = _state(repo, pair["a"])
    after_survivor = _state(repo, pair["s"])
    assert after_absorbed is not None, "absorbed node was not restored"
    assert sorted(after_absorbed["labels"]) == sorted(before_absorbed["labels"])
    audit_keys = {"restored_from_merge", "restored_by_op", "restored_at"}
    before_props = {
        k: v for k, v in before_absorbed["properties"].items()
        if k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    after_props = {
        k: v for k, v in after_absorbed["properties"].items()
        if k not in audit_keys and k not in ms.SYSTEM_MANAGED_PROPERTIES
    }
    assert after_props == before_props
    assert _rel_key(after_absorbed["relationships"]) == _rel_key(before_absorbed["relationships"])
    for key in md.MERGE_OWNED_SURVIVOR_PROPERTIES:
        assert after_survivor["properties"].get(key) == before_survivor["properties"].get(key), key
    assert _rel_key(after_survivor["relationships"]) == _rel_key(before_survivor["relationships"])


@pytest.mark.online
def test_merge_abstains_without_mutation_when_facts_drift(
    store: Any, pair: dict[str, str]
) -> None:
    """The in-mutation fact guard fails closed on both engines: nothing is moved or deleted."""

    repo = CorrelationRepository(store)
    result = repo.merge_entity(
        pair["s"], pair["a"], similarity=0.97, expected_fact_uuids=["not-a-live-fact"],
    )

    assert result["merged"] == 0
    assert result["reason"] == "ELIGIBILITY_CHANGED_AT_MUTATION"
    assert _count(store, "MATCH (n:Entity {uuid:$u}) RETURN count(n) AS c", u=pair["a"]) == 1
    assert _count(
        store, "MATCH (:Entity {uuid:$s})-[r:RELATES_TO]-() RETURN count(r) AS c", s=pair["s"],
    ) == 0
