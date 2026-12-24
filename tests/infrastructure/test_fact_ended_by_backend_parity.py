"""Fact ended-by links on BOTH graph engines, through the production entry points.

``ended_by_after_write_extra`` writes ``ended_by_reason`` / ``ended_by_episode`` /
``ended_by_edge`` on an ended RELATES_TO edge inside the publish transaction; entity
merge and unmerge move fact edges between endpoints; erasure removes the three
properties from a surviving ended edge when its cause episode or cause edge goes.
These tests run the same operations on Neo4j and FalkorDBLite and compare the result.

Values are limited to what both engines store natively (strings, numbers, lists);
dates are ISO strings, except in the extra test on Neo4j, which uses the native
datetimes Graphiti stores there.

Entry points driven here: ``ended_by_after_write_extra`` over a sync tx adapter
wrapping ``store.execute`` (the shape the production publish-fence in-transaction
runner drives), ``MergeCoordinator.merge`` / ``UnmergeCoordinator.unmerge``,
``MemoryQueryRepository.delete_memory_with_scalar_cascade`` (the cascade the
erasure coordinator runs), and ``erase_namespace_for_rebuild``. The rebuild erase
is Neo4j-only (it refuses FalkorDB with ``requires_neo4j``), so only that case is
skipped on the falkor engine.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.fact_ended_by import ended_by_after_write_extra
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graphiti_edge_invalidation import (
    AllowedEnding,
    InvalidationGuardState,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.namespace_rebuild_erase import erase_namespace_for_rebuild
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.unmerge_coordinator import UnmergeCoordinator

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"
_EXPIRED = "2024-01-01T00:00:00+00:00"
_ENDED_BY_KEYS = ("ended_by_reason", "ended_by_episode", "ended_by_edge")


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "fact-ended-by.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


@pytest.fixture
def journal(tmp_path: Path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "saga.db")


@pytest.fixture
def ended_pair(store: Any) -> Iterator[dict[str, str]]:
    """Survivor and absorbed node, an ended absorbed fact, its cause fact, and an unrelated link."""

    tag = f"test-ended-by-parity-{uuidlib.uuid4()}"
    ids = {
        "s": f"{tag}-s", "a": f"{tag}-a", "p": f"{tag}-p",
        "ep_s": f"{tag}-ep-s", "ep_a": f"{tag}-ep-a",
        "ep_old": f"{tag}-ep-old", "ep_cause": f"{tag}-ep-cause",
        "ep_other": f"{tag}-ep-other",
        "ended": f"{tag}-ended", "cause": f"{tag}-cause",
        "unrelated": f"{tag}-unrelated", "live": f"{tag}-live",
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
        CREATE (epo:Episodic {uuid:$ep_old, name:'old episode', test_tag:$t, group_id:'default'})
        CREATE (epc:Episodic {uuid:$ep_cause, name:'cause episode', test_tag:$t, group_id:'default'})
        CREATE (epx:Episodic {uuid:$ep_other, name:'other episode', test_tag:$t, group_id:'default'})
        CREATE (eps)-[:MENTIONS]->(s)
        CREATE (epa)-[:MENTIONS {conf:0.7}]->(a)
        CREATE (eps)-[:RETENTION_SOURCE]->(s)
        CREATE (epa)-[:RETENTION_SOURCE]->(a)
        CREATE (a)-[:RELATES_TO {uuid:$ended, fact:'absorbed used peer', weight:0.9,
                          kind:'ended', valid_at:$t1, invalid_at:$t2, expired_at:$exp,
                          episodes:[$ep_old], group_id:'default', namespace:'default',
                          test_tag:$t, ended_by_reason:'contradiction',
                          ended_by_episode:$ep_cause, ended_by_edge:$cause}]->(p)
        CREATE (s)-[:RELATES_TO {uuid:$cause, fact:'survivor now uses peer', weight:0.8,
                          kind:'cause', valid_at:$t2, episodes:[$ep_cause],
                          group_id:'default', namespace:'default', test_tag:$t}]->(p)
        CREATE (p)-[:RELATES_TO {uuid:$unrelated, fact:'peer once fed absorbed', weight:0.5,
                          kind:'unrelated-ended', valid_at:$t1, invalid_at:$t2,
                          expired_at:$exp, episodes:[$ep_old], group_id:'default',
                          namespace:'default', test_tag:$t,
                          ended_by_reason:'newer_candidate',
                          ended_by_episode:$ep_other, ended_by_edge:$live}]->(a)
        CREATE (p)-[:RELATES_TO {uuid:$live, fact:'peer feeds absorbed now', weight:0.4,
                          kind:'live', valid_at:$t2, episodes:[$ep_other],
                          group_id:'default', namespace:'default', test_tag:$t}]->(a)
        """,
        params={**ids, "t": tag, "t1": _T1, "t2": _T2, "exp": _EXPIRED},
    )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})
    store.execute(
        "MATCH (rr:DerivedRederiveRepair) WHERE rr.repair_key CONTAINS $t DETACH DELETE rr",
        params={"t": tag},
    )


@pytest.fixture
def extra_graph(store: Any) -> Iterator[dict[str, str]]:
    """Two ended edges with no ended-by properties yet, plus the stored cause of the first."""

    tag = f"test-ended-by-extra-{uuidlib.uuid4()}"
    ids = {
        "a": f"{tag}-a", "b": f"{tag}-b", "c": f"{tag}-c", "d": f"{tag}-d",
        "ep_old": f"{tag}-ep-old", "ep_publish": f"{tag}-ep-publish",
        "target1": f"{tag}-target1", "cause1": f"{tag}-cause1",
        "target2": f"{tag}-target2",
    }
    store.execute(
        """
        CREATE (a:Entity {uuid:$a, name:'a', test_tag:$t, namespace:'default'})
        CREATE (b:Entity {uuid:$b, name:'b', test_tag:$t, namespace:'default'})
        CREATE (c:Entity {uuid:$c, name:'c', test_tag:$t, namespace:'default'})
        CREATE (d:Entity {uuid:$d, name:'d', test_tag:$t, namespace:'default'})
        CREATE (epo:Episodic {uuid:$ep_old, name:'old episode', test_tag:$t, group_id:'default'})
        CREATE (epp:Episodic {uuid:$ep_publish, name:'publish episode', test_tag:$t,
                              group_id:'default'})
        CREATE (a)-[:RELATES_TO {uuid:$target1, fact:'old one', valid_at:$t1,
                          invalid_at:$t2, expired_at:$exp, episodes:[$ep_old],
                          group_id:'default', namespace:'default', test_tag:$t}]->(b)
        CREATE (a)-[:RELATES_TO {uuid:$cause1, fact:'new one', valid_at:$t2,
                          episodes:[$ep_publish], group_id:'default',
                          namespace:'default', test_tag:$t}]->(b)
        CREATE (c)-[:RELATES_TO {uuid:$target2, fact:'old two', valid_at:$t1,
                          invalid_at:$t2, expired_at:$exp, episodes:[$ep_old],
                          group_id:'default', namespace:'default', test_tag:$t}]->(d)
        """,
        params={**ids, "t": tag, "t1": _T1, "t2": _T2, "exp": _EXPIRED},
    )
    if not _is_falkor(store):
        # Graphiti stores native datetimes on Neo4j and ISO strings on FalkorDB.
        store.execute(
            "MATCH ()-[r:RELATES_TO]->() WHERE r.test_tag = $t "
            "SET r.valid_at = datetime(r.valid_at), r.invalid_at = datetime(r.invalid_at), "
            "r.expired_at = datetime(r.expired_at)",
            params={"t": tag},
        )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


@pytest.fixture
def rebuild_graph(store: Any) -> Iterator[dict[str, str]]:
    """A rebuild queue/twin pair in its own namespace, with cause, ended and unrelated facts."""

    tag = f"test-ended-by-rebuild-{uuidlib.uuid4()}"
    ids = {
        "g": f"{tag}-ns", "q": f"{tag}-q", "twin": f"{tag}-twin",
        "x": f"{tag}-x", "y": f"{tag}-y",
        "ep_old": f"{tag}-ep-old", "ep_other": f"{tag}-ep-other",
        "cause": f"{tag}-cause", "ended": f"{tag}-ended",
        "live": f"{tag}-live", "unrelated": f"{tag}-unrelated",
    }
    store.execute(
        """
        CREATE (q:Episodic {uuid:$q, group_id:$g, processing_state:'READY',
                            resolved_episode_uuid:$twin, content:'queue text', test_tag:$t})
        CREATE (twin:Episodic {uuid:$twin, group_id:$g, menhir_memory_uuid:$q,
                               ingest_graphiti_publish_seq:7, content:'twin text',
                               test_tag:$t})
        CREATE (x:Entity {uuid:$x, name:'x', test_tag:$t, namespace:$g, group_id:$g})
        CREATE (y:Entity {uuid:$y, name:'y', test_tag:$t, namespace:$g, group_id:$g})
        CREATE (epo:Episodic {uuid:$ep_old, name:'old episode', test_tag:$t, group_id:$g})
        CREATE (epx:Episodic {uuid:$ep_other, name:'other episode', test_tag:$t, group_id:$g})
        CREATE (x)-[:RELATES_TO {uuid:$cause, fact:'new fact', valid_at:$t2,
                          episodes:[$twin], group_id:$g, namespace:$g, test_tag:$t}]->(y)
        CREATE (x)-[:RELATES_TO {uuid:$ended, fact:'old fact', valid_at:$t1,
                          invalid_at:$t2, expired_at:$exp, episodes:[$ep_old],
                          group_id:$g, namespace:$g, test_tag:$t,
                          ended_by_reason:'newer_candidate',
                          ended_by_episode:$twin, ended_by_edge:$cause}]->(y)
        CREATE (y)-[:RELATES_TO {uuid:$live, fact:'live fact', valid_at:$t2,
                          episodes:[$ep_other], group_id:$g, namespace:$g,
                          test_tag:$t}]->(x)
        CREATE (y)-[:RELATES_TO {uuid:$unrelated, fact:'old unrelated', valid_at:$t1,
                          invalid_at:$t2, expired_at:$exp, episodes:[$ep_old],
                          group_id:$g, namespace:$g, test_tag:$t,
                          ended_by_reason:'contradiction',
                          ended_by_episode:$ep_other, ended_by_edge:$live}]->(x)
        """,
        params={**ids, "t": tag, "t1": _T1, "t2": _T2, "exp": _EXPIRED},
    )
    yield ids
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $g}) DETACH DELETE f",
        params={"g": ids["g"]},
    )


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


class _StoreTx:
    """Sync tx adapter over ``store.execute``: ``execute(query, params)`` returns row dicts."""

    def __init__(self, store: Any) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return [dict(row) for row in self._store.execute(query, params=params or {})]


def _ended_by(store: Any, edge_uuid: str) -> tuple[str, str, dict[str, Any]]:
    """Endpoints and the ended-by properties actually present on one RELATES_TO edge."""

    rows = store.execute(
        "MATCH (a)-[r:RELATES_TO {uuid: $u}]->(b) "
        "RETURN a.uuid AS source_uuid, b.uuid AS target_uuid, keys(r) AS keys, "
        "r.ended_by_reason AS ended_by_reason, "
        "r.ended_by_episode AS ended_by_episode, r.ended_by_edge AS ended_by_edge",
        params={"u": edge_uuid},
    )
    assert len(rows) == 1, edge_uuid
    row = rows[0]
    present = set(row["keys"] or [])
    props = {key: row[key] for key in _ENDED_BY_KEYS if key in present}
    return str(row["source_uuid"]), str(row["target_uuid"]), props


@pytest.mark.online
async def test_extra_writes_full_and_no_edge_links_and_second_run_changes_nothing(
    store: Any, extra_graph: dict[str, str]
) -> None:
    """Fails if the extra does not write the proven cause edge, writes an unproven one, or
    changes anything on a second run."""

    state = InvalidationGuardState(
        owner="test",
        source="user",
        allowed=[
            AllowedEnding(
                reason="newer_candidate",
                target_edge_uuid=extra_graph["target1"],
                cause_edge_uuid=extra_graph["cause1"],
                cause_source_uuid=extra_graph["a"],
                cause_target_uuid=extra_graph["b"],
                target_was_expired=False,
                target_invalid_at_before=None,
            ),
            AllowedEnding(
                reason="contradiction",
                target_edge_uuid=extra_graph["target2"],
                cause_edge_uuid=f"{extra_graph['target2']}-unstored-cause",
                cause_source_uuid=extra_graph["c"],
                cause_target_uuid=extra_graph["d"],
                target_was_expired=False,
                target_invalid_at_before=None,
            ),
        ],
    )
    extra = ended_by_after_write_extra(state)
    tx = _StoreTx(store)
    expected_full = {
        "ended_by_reason": "newer_candidate",
        "ended_by_episode": extra_graph["ep_publish"],
        "ended_by_edge": extra_graph["cause1"],
    }
    expected_no_edge = {
        "ended_by_reason": "contradiction",
        "ended_by_episode": extra_graph["ep_publish"],
    }

    await extra(
        tx, episode_uuid=extra_graph["ep_publish"], entity_edge_uuids=[extra_graph["cause1"]]
    )

    assert _ended_by(store, extra_graph["target1"]) == (
        extra_graph["a"], extra_graph["b"], expected_full,
    )
    assert _ended_by(store, extra_graph["target2"]) == (
        extra_graph["c"], extra_graph["d"], expected_no_edge,
    )
    assert _ended_by(store, extra_graph["cause1"]) == (extra_graph["a"], extra_graph["b"], {})

    await extra(
        tx, episode_uuid=extra_graph["ep_publish"], entity_edge_uuids=[extra_graph["cause1"]]
    )

    assert _ended_by(store, extra_graph["target1"]) == (
        extra_graph["a"], extra_graph["b"], expected_full,
    )
    assert _ended_by(store, extra_graph["target2"]) == (
        extra_graph["c"], extra_graph["d"], expected_no_edge,
    )
    assert _ended_by(store, extra_graph["cause1"]) == (extra_graph["a"], extra_graph["b"], {})


@pytest.mark.online
def test_merge_and_unmerge_keep_ended_by_link(
    store: Any, journal: GraphOperationsJournal, ended_pair: dict[str, str]
) -> None:
    """Fails if merging the absorbed endpoint drops any ended-by property from the moved
    fact, or if unmerge does not restore all three on the way back."""

    repo = CorrelationRepository(store)
    merger = MergeCoordinator(graph_adapter=repo, journal=journal)
    unmerger = UnmergeCoordinator(graph_adapter=repo, journal=journal)
    expected = {
        "ended_by_reason": "contradiction",
        "ended_by_episode": ended_pair["ep_cause"],
        "ended_by_edge": ended_pair["cause"],
    }
    assert _ended_by(store, ended_pair["ended"]) == (ended_pair["a"], ended_pair["p"], expected)

    merged = merger.merge(survivor_uuid=ended_pair["s"], absorbed_uuid=ended_pair["a"], similarity=0.97)
    assert merged["merged"] == 1, merged
    assert journal.get(merged["op_id"])["state"] == "COMMITTED"
    assert _ended_by(store, ended_pair["ended"]) == (ended_pair["s"], ended_pair["p"], expected)

    res = unmerger.unmerge(merged["op_id"])
    assert res["restored"] == 1, res
    assert _ended_by(store, ended_pair["ended"]) == (ended_pair["a"], ended_pair["p"], expected)


@pytest.mark.online
def test_erasing_cause_episode_removes_ended_by_from_surviving_target(
    store: Any, ended_pair: dict[str, str]
) -> None:
    """Fails if erasing the cause edge's only episode deletes the cause edge but leaves any
    ended-by property on the surviving target, or touches an unrelated link."""

    expected_unrelated = {
        "ended_by_reason": "newer_candidate",
        "ended_by_episode": ended_pair["ep_other"],
        "ended_by_edge": ended_pair["live"],
    }
    assert _ended_by(store, ended_pair["unrelated"]) == (
        ended_pair["p"], ended_pair["a"], expected_unrelated,
    )

    result = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        ended_pair["ep_cause"],
        operation_id=uuidlib.uuid4().hex,
        erased_uuids=[ended_pair["ep_cause"]],
        deletable_entity_uuids=[],
    )

    assert result["derived_edges_deleted_uuids"] == [ended_pair["cause"]]
    assert result["derived_edges_flagged_uuids"] == []
    assert result["memory_touched"] == 1
    assert _count(
        store, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c", u=ended_pair["cause"],
    ) == 0
    assert _count(
        store, "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS c", u=ended_pair["ep_cause"],
    ) == 0
    assert _ended_by(store, ended_pair["ended"]) == (ended_pair["a"], ended_pair["p"], {})
    assert _ended_by(store, ended_pair["unrelated"]) == (
        ended_pair["p"], ended_pair["a"], expected_unrelated,
    )


@pytest.mark.online
def test_scoped_erasure_leaves_other_namespace_link_untouched(
    store: Any, ended_pair: dict[str, str]
) -> None:
    """Fails if a scoped erasure removes ended-by properties from a link in another
    namespace, even when that link names the erased episode and the deleted cause edge."""

    tag = ended_pair["s"].removesuffix("-s")
    other_ns = f"{tag}-other"
    foreign = {"fx": f"{tag}-fx", "fy": f"{tag}-fy", "edge": f"{tag}-foreign"}
    store.execute(
        """
        CREATE (fx:Entity {uuid:$fx, name:'fx', test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (fy:Entity {uuid:$fy, name:'fy', test_tag:$t, namespace:$ns, group_id:$ns})
        CREATE (fx)-[:RELATES_TO {uuid:$edge, fact:'foreign old fact', valid_at:$t1,
                          invalid_at:$t2, expired_at:$exp, episodes:[$ep_old],
                          group_id:$ns, namespace:$ns, test_tag:$t,
                          ended_by_reason:'contradiction',
                          ended_by_episode:$ep_cause, ended_by_edge:$cause}]->(fy)
        """,
        params={
            **foreign, "t": tag, "ns": other_ns, "t1": _T1, "t2": _T2, "exp": _EXPIRED,
            "ep_old": ended_pair["ep_old"], "ep_cause": ended_pair["ep_cause"],
            "cause": ended_pair["cause"],
        },
    )
    expected_foreign = {
        "ended_by_reason": "contradiction",
        "ended_by_episode": ended_pair["ep_cause"],
        "ended_by_edge": ended_pair["cause"],
    }
    assert _ended_by(store, foreign["edge"]) == (foreign["fx"], foreign["fy"], expected_foreign)

    result = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        ended_pair["ep_cause"],
        operation_id=uuidlib.uuid4().hex,
        erased_uuids=[ended_pair["ep_cause"]],
        deletable_entity_uuids=[],
    )

    assert result["derived_edges_deleted_uuids"] == [ended_pair["cause"]]
    assert _ended_by(store, ended_pair["ended"]) == (ended_pair["a"], ended_pair["p"], {})
    assert _ended_by(store, foreign["edge"]) == (foreign["fx"], foreign["fy"], expected_foreign)


@pytest.mark.online
def test_namespace_rebuild_erase_removes_ended_by_from_surviving_target(
    store: Any, rebuild_graph: dict[str, str]
) -> None:
    """Fails if the rebuild erase deletes the cause edge but leaves any ended-by property
    on the surviving target, or touches an unrelated link in the same namespace."""

    if _is_falkor(store):
        pytest.skip(
            "namespace rebuild erase is Neo4j-only: erase_namespace_for_rebuild raises "
            "EraseRefused('requires_neo4j') on FalkorDB, so this path cannot be driven "
            "on the falkor engine in this fixture"
        )
    expected_unrelated = {
        "ended_by_reason": "contradiction",
        "ended_by_episode": rebuild_graph["ep_other"],
        "ended_by_edge": rebuild_graph["live"],
    }
    assert _ended_by(store, rebuild_graph["unrelated"]) == (
        rebuild_graph["y"], rebuild_graph["x"], expected_unrelated,
    )

    res = erase_namespace_for_rebuild(
        store,
        rebuild_graph["g"],
        [(rebuild_graph["q"], rebuild_graph["twin"])],
        run_id="run-1",
    )

    assert res.queues_reset == 1
    assert res.twins_deleted == 1
    assert res.edges_deleted == 1
    assert res.edges_stripped == 0
    assert res.conflicts_deleted == 0
    assert res.entities_deleted == 0
    assert res.entities_kept == 0
    assert res.unknown == 0
    assert res.epoch == 1
    assert _count(
        store, "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN count(r) AS c",
        u=rebuild_graph["cause"],
    ) == 0
    assert _count(
        store, "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS c", u=rebuild_graph["twin"],
    ) == 0
    queue_rows = store.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
        "n.resolved_episode_uuid AS resolved",
        params={"u": rebuild_graph["q"]},
    )
    assert len(queue_rows) == 1
    assert queue_rows[0]["state"] == "PENDING"
    assert queue_rows[0]["resolved"] is None
    assert _ended_by(store, rebuild_graph["ended"]) == (rebuild_graph["x"], rebuild_graph["y"], {})
    assert _ended_by(store, rebuild_graph["unrelated"]) == (
        rebuild_graph["y"], rebuild_graph["x"], expected_unrelated,
    )
