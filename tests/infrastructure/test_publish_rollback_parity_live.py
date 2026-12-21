"""#1347: a failed or vetoed publish leaves the graph exactly as it was, on Neo4j and FalkorDBLite.

The publish goes through Graphiti's own bulk write with real entities and edges: it merges a new
summary, name vector and label into an existing entity, adds an entity and a fact, and expires an
older fact and changes its vector. The production after-write statements then record a kept
conflict over an existing conflict record, mirror entity kinds and stamp the older fact. Neo4j
undoes all of it by rolling its transaction back; FalkorDBLite has to undo it with the publish
undo journal. The Falkor-only cases cover what a transaction gives Neo4j for free: a statement
that never reported back, other writers during the publish, an undo that fails, and a crash.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure import falkor as falkor_module
from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.graphiti_edge_invalidation import KeptEdge, record_kept_conflicts_in_tx

pytestmark = pytest.mark.online

_WORKER = "rollback-parity"
_PRIOR_SEQ = 7
_T0 = datetime(2026, 12, 1, tzinfo=UTC)
_T1 = datetime(2026, 12, 20, tzinfo=UTC)
_OLD_VEC = [1.0, 0.0, 0.0]
_NEW_VEC = [0.0, 1.0, 0.0]
_ODD_ATTRIBUTES = {"date-of-birth": "1815-12-10", "naïve": "yes"}


class InjectedFailure(RuntimeError):
    """A publish failed for a reason that is not a fence veto."""


class Crash(BaseException):
    """The process died: nothing after this runs in-process."""


def _neo4j_driver() -> Any:
    from graphiti_core.driver.neo4j_driver import Neo4jDriver

    return Neo4jDriver(
        uri=os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        user=os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
        password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        database=os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j"),
    )


@pytest.fixture(params=["neo4j", "falkor"])
async def backend(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[tuple[Any, Any]]:
    if request.param == "neo4j":
        store = request.getfixturevalue("test_neo4j_repo")
        driver = _neo4j_driver()
        try:
            yield store, driver
        finally:
            await driver.close()
        return
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "rollback-parity.rdb")
    driver = store.graphiti_driver()
    try:
        yield store, driver
    finally:
        await driver.close()
        store.close()


@pytest.fixture
async def falkor(tmp_path: Path) -> AsyncIterator[tuple[FalkorLiteRepository, Any]]:
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "rollback-falkor.rdb")
    driver = store.graphiti_driver()
    try:
        yield store, driver
    finally:
        await driver.close()
        store.close()


def _native(store: Any) -> bool:
    return isinstance(store, FalkorLiteRepository)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)  # Neo4j temporal values


#: A node of the test's namespace: the Neo4j database is shared by parallel test workers.
_IN_NS = (
    "(coalesce({v}.group_id, {v}.namespace, {v}.namespace_key, '') = $ns "
    "OR coalesce({v}.uuid, '') STARTS WITH $ns)"
)


def _dump(store: Any, ns: str) -> dict[str, Any]:
    """Every node and relationship of the namespace with its labels or type and all its properties."""
    nodes = store.execute(
        f"MATCH (n) WHERE {_IN_NS.format(v='n')} RETURN labels(n) AS labels, properties(n) AS props",
        {"ns": ns},
    )
    rels = store.execute(
        f"MATCH (a)-[r]->(b) WHERE {_IN_NS.format(v='a')} OR {_IN_NS.format(v='b')} "
        "RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS props",
        {"ns": ns},
    )
    return {
        "nodes": sorted(
            (repr(sorted(row["labels"])), repr(sorted(_plain(row["props"]).items()))) for row in nodes
        ),
        "rels": sorted(
            (row["type"], str(row["a"]), str(row["b"]), repr(sorted(_plain(row["props"]).items())))
            for row in rels
        ),
    }


def _journals(store: Any) -> list[Path]:
    if not _native(store):
        return []
    from menhir.infrastructure.falkor_publish_undo import journal_dir

    directory = journal_dir(store.path)
    return sorted(directory.iterdir()) if directory.exists() else []


class _Graph:
    def __init__(self, ns: str) -> None:
        self.ns = ns
        self.q, self.twin, self.ep0 = (f"{ns}-{part}" for part in ("queue", "twin", "ep0"))
        self.ada, self.paris, self.rome = (f"{ns}-{part}" for part in ("ada", "paris", "rome"))
        self.old_fact, self.new_fact = f"{ns}-fact-paris", f"{ns}-fact-rome"


async def _seed(store: Any, driver: Any, g: _Graph, *, odd_keys: bool = False, twin: bool = False) -> None:
    from graphiti_core.edges import EntityEdge, EpisodicEdge
    from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    started = encode_instant(_T1) if _native(store) else _T1
    store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $ns, erasure_epoch: 0, "
        "erasing_ops: [], publish_seq: $seq}) "
        "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, "
        "processing_state: 'ENRICHING', processing_owner: $worker, "
        "processing_started_at: $started, processing_attempts: 1, "
        "reserved_twin_uuids: [$twin], publish_protocol: 2}) "
        # An existing conflict record under an older uuid derivation: the kept-conflict MERGE finds
        # it by its natural key and bumps it.
        "CREATE (:EdgeInvalidationConflict {uuid: 'older-derivation', kept_edge_uuid: $old, "
        "cause_edge_uuid: $new, group_id: $ns, namespace: $ns, status: 'unresolved', "
        "seen_count: 1, cause_episode_uuids: [$ep0]})",
        {"ns": g.ns, "seq": _PRIOR_SEQ, "q": g.q, "twin": g.twin, "worker": _WORKER,
         "started": started, "old": g.old_fact, "new": g.new_fact, "ep0": g.ep0},
    )
    ep0 = EpisodicNode(
        uuid=g.ep0, name="ep0", group_id=g.ns, source=EpisodeType.message,
        source_description="test", content="Ada lives in Paris.", valid_at=_T0, created_at=_T0,
    )
    ada = EntityNode(uuid=g.ada, name="Ada", group_id=g.ns, summary="Ada lives in Paris.",
                     name_embedding=_OLD_VEC, created_at=_T0, labels=["Entity"],
                     attributes=dict(_ODD_ATTRIBUTES) if odd_keys else {})
    paris = EntityNode(uuid=g.paris, name="Paris", group_id=g.ns, summary="A city.",
                       name_embedding=[0.0, 0.0, 1.0], created_at=_T0, labels=["Entity"])
    fact = EntityEdge(
        uuid=g.old_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.paris,
        created_at=_T0, name="LIVES_IN", fact="Ada lives in Paris", episodes=[g.ep0],
        valid_at=_T0, fact_embedding=_OLD_VEC,
    )
    mention = EpisodicEdge(group_id=g.ns, source_node_uuid=g.ep0, target_node_uuid=g.ada, created_at=_T0)
    await add_nodes_and_edges_bulk(driver, [ep0], [mention], [ada, paris], [fact], embedder=None)
    store.execute("MATCH ()-[r:RELATES_TO {uuid: $u}]->() SET r.weight = 1.0", {"u": g.old_fact})
    if twin:
        # The reserved twin is already there (an earlier attempt that kept it), with context.
        store.execute(
            "MATCH (p:Episodic {uuid: $ep0}) "
            "CREATE (g:Episodic {uuid: $twin, group_id: $ns, name: 'ep1', content: 'draft', "
            "source: 'message', source_description: 'test', entity_edges: []}) "
            "CREATE (g)-[:READ_CONTEXT {kind: 'previous_episode', inferred: true, position: 4}]->(p)",
            {"ep0": g.ep0, "twin": g.twin, "ns": g.ns},
        )


def _fence(g: _Graph, store: Any, extra: Any, *, capture: bool) -> pf.MenhirPublishFence:
    claim = pf.ClaimFence(g.q, _WORKER, encode_instant(_T1) if _native(store) else _T1, g.ns, g.twin)
    candidate_capture = None
    if capture:
        candidate_capture = CandidateCapture()
        candidate_capture.record_node_candidates("fixture", [])
    return pf.MenhirPublishFence(
        claim, pf.GateFence(epoch=0), candidate_capture=candidate_capture, after_write_extras=(extra,),
    )


async def _publish(store: Any, driver: Any, g: _Graph, extra: Any, *, capture: bool = True) -> None:
    """Ada moved to Rome: merge her summary, vector and label, add Rome and the new fact, expire Paris."""
    from graphiti_core.edges import EntityEdge, EpisodicEdge
    from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    twin = EpisodicNode(
        uuid=g.twin, name="ep1", group_id=g.ns, source=EpisodeType.message,
        source_description="test", content="Ada moved to Rome.", valid_at=_T1, created_at=_T1,
    )
    ada = EntityNode(uuid=g.ada, name="Ada", group_id=g.ns, summary="Ada lives in Rome now.",
                     name_embedding=_NEW_VEC, created_at=_T0, labels=["Entity", "Person"])
    rome = EntityNode(uuid=g.rome, name="Rome", group_id=g.ns, summary="A city.",
                      name_embedding=[0.5, 0.5, 0.0], created_at=_T1, labels=["Entity"])
    new_fact = EntityEdge(
        uuid=g.new_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.rome,
        created_at=_T1, name="LIVES_IN", fact="Ada lives in Rome", episodes=[g.twin, g.ep0],
        valid_at=_T1, fact_embedding=_NEW_VEC,
    )
    expired = EntityEdge(
        uuid=g.old_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.paris,
        created_at=_T0, name="LIVES_IN", fact="Ada lives in Paris", episodes=[g.ep0],
        valid_at=_T0, invalid_at=_T1, expired_at=_T1, fact_embedding=[0.0, 0.0, 1.0],
    )
    mentions = [
        EpisodicEdge(group_id=g.ns, source_node_uuid=g.twin, target_node_uuid=uuid, created_at=_T1)
        for uuid in (g.ada, g.rome)
    ]
    await add_nodes_and_edges_bulk(
        driver, [twin], mentions, [ada, rome], [new_fact, expired], embedder=None,
        publish_fence=_fence(g, store, extra, capture=capture), fence_episode_uuid=g.twin,
        previous_episode_uuids=[g.ep0],
    )


def _production_writes(g: _Graph, store: Any) -> Any:
    """The after-write statements production runs: kept conflicts, entity kinds, a fact stamp."""

    async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        kept = KeptEdge(
            reason="contradiction", kept_edge_uuid=g.old_fact, kept_group_id=g.ns,
            kept_fact="Ada lives in Paris", cause_edge_uuid=g.new_fact,
            cause_fact="Ada lives in Rome", cause_source="test",
        )
        # A second sighting with a new natural key: a conflict record the publish creates.
        fresh = KeptEdge(
            reason="contradiction", kept_edge_uuid=g.new_fact, kept_group_id=g.ns,
            kept_fact="Ada lives in Rome", cause_edge_uuid=g.old_fact,
            cause_fact="Ada lives in Paris", cause_source="test",
        )
        run = partial(pf._tx_run, tx)
        await record_kept_conflicts_in_tx(
            run, [kept, fresh], cause_episode_uuid=episode_uuid, native=_native(store)
        )
        await run(
            "UNWIND $uuids AS u MATCH (n:Entity {uuid: u}) SET n.entity_kind = $kind",
            {"uuids": [g.ada, g.rome], "kind": "person"},
        )
        await run(
            "MATCH ()-[r:RELATES_TO {uuid: $uuid}]->() SET r.time_expression = 'since 2026'",
            {"uuid": g.old_fact},
        )

    return extra


def _then(first: Any, error: BaseException) -> Any:
    async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        await first(tx, episode_uuid=episode_uuid, entity_edge_uuids=entity_edge_uuids)
        raise error

    return extra


async def _passes(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
    return None


async def _assert_native_vectors(store: Any, driver: Any, g: _Graph) -> None:
    """Restored vectors must still be vectors, or Falkor's cosine search drops them."""
    if not _native(store):
        return
    from graphiti_core.search.search_filters import SearchFilters
    from graphiti_core.search.search_utils import edge_similarity_search, node_similarity_search

    nodes = await node_similarity_search(driver, _OLD_VEC, SearchFilters(), group_ids=[g.ns], min_score=0.99)
    assert [node.uuid for node in nodes] == [g.ada]
    edges = await edge_similarity_search(
        driver, _OLD_VEC, None, None, SearchFilters(), group_ids=[g.ns], min_score=0.99
    )
    assert [edge.uuid for edge in edges] == [g.old_fact]


def _committed(store: Any, g: _Graph, *, capture: bool) -> None:
    [row] = store.execute(
        "MATCH (q:Episodic {uuid: $q}) MATCH (a:Entity {uuid: $ada}) "
        "MATCH ()-[old:RELATES_TO {uuid: $old}]->() MATCH ()-[new:RELATES_TO {uuid: $new}]->() "
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "RETURN q.resolved_episode_uuid AS linked, a.summary AS summary, "
        "old.expired_at IS NOT NULL AS expired, new.fact AS fact, f.publish_seq AS seq",
        {"q": g.q, "ada": g.ada, "old": g.old_fact, "new": g.new_fact, "ns": g.ns},
    )
    assert row == {
        "linked": g.twin, "summary": "Ada lives in Rome now.", "expired": True,
        "fact": "Ada lives in Rome", "seq": _PRIOR_SEQ + (1 if capture else 0),
    }
    assert _journals(store) == []


_BROKEN = "THIS IS NOT CYPHER"



def _break(point: str, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make one statement of the publish fail on the server."""
    import graphiti_core.utils.bulk_utils as bulk

    if point == "graphiti_save":
        if _native(store):
            monkeypatch.setattr(bulk, "get_entity_edge_save_bulk_query", lambda *_a, **_k: _BROKEN)
        else:
            async def broken(run: Any, *_a: Any, **_k: Any) -> None:
                await run(_BROKEN)

            monkeypatch.setattr(bulk, "save_entity_edge_rows_neo4j", broken)
    elif point == "commit":
        monkeypatch.setattr(pf, "_PUBLISH_COMMIT_CYPHER_NATIVE", _BROKEN)
        monkeypatch.setattr(pf, "LINK_CYPHER", _BROKEN)


def _syntax_error(store: Any) -> type[BaseException]:
    """What the server answers to the broken statement: the failure the test injected, not another."""
    if _native(store):
        from redis.exceptions import ResponseError

        return ResponseError
    from neo4j.exceptions import CypherSyntaxError

    return CypherSyntaxError


_FAILURES = {
    "extra_fails": lambda g, store: (_then(_production_writes(g, store), InjectedFailure("extra failed")), InjectedFailure),
    "veto": lambda g, store: (_then(_production_writes(g, store), pf.PublishFenced("erasing_ops")), pf.PublishFenced),
    "graphiti_save": lambda g, store: (_production_writes(g, store), _syntax_error(store)),
    "commit": lambda g, store: (_production_writes(g, store), _syntax_error(store)),
}


@pytest.mark.timeout(120)
@pytest.mark.parametrize("capture", [True, False], ids=["capture", "no-capture"])
@pytest.mark.parametrize("point", sorted(_FAILURES))
async def test_failed_publish_leaves_graph_unchanged(
    backend: tuple[Any, Any], point: str, capture: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, driver = backend
    g = _Graph("rollback-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    extra, error = _FAILURES[point](g, store)

    with monkeypatch.context() as patch:
        _break(point, store, patch)
        with pytest.raises(error):
            await _publish(store, driver, g, extra, capture=capture)

    assert _dump(store, g.ns) == before
    await _assert_native_vectors(store, driver, g)
    assert _journals(store) == []

    # The same claim then publishes normally, with the next sequence when it has a capture.
    await _publish(store, driver, g, _passes, capture=capture)
    _committed(store, g, capture=capture)


@pytest.mark.timeout(120)
async def test_properties_with_unusual_names_are_restored(backend: tuple[Any, Any]) -> None:
    """Graphiti's full replace drops attributes; names that are not identifiers come back too."""
    store, driver = backend
    g = _Graph("oddkeys-" + uuid4().hex[:10])
    await _seed(store, driver, g, odd_keys=True)
    before = _dump(store, g.ns)
    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, _then(_production_writes(g, store), InjectedFailure("x")))
    assert _dump(store, g.ns) == before


@pytest.mark.timeout(120)
async def test_falkor_statement_that_never_reported_back_is_undone(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel after the edge save ran but before its result was read: the undo reads it again."""
    from menhir.infrastructure import falkor_publish_undo as undo

    store, driver = falkor
    g = _Graph("unread-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    real_after = undo.PublishUndoJournal.after

    async def lost(self: Any, stmt: int) -> None:
        if g.new_fact in self.state.pending.get(stmt, {}).get("ids", []):
            return  # the statement ran, but its result never came back
        await real_after(self, stmt)

    monkeypatch.setattr(undo.PublishUndoJournal, "after", lost)
    with pytest.raises(asyncio.CancelledError):
        await _publish(store, driver, g, _then(_production_writes(g, store), asyncio.CancelledError()))
    assert _dump(store, g.ns) == before
    await _assert_native_vectors(store, driver, g)


@pytest.mark.timeout(120)
async def test_falkor_undo_keeps_other_writers_changes(falkor: tuple[FalkorLiteRepository, Any]) -> None:
    """Writers that do not take the namespace lock: a weight bump stays, and a fact an entity merge
    moved to another endpoint is restored where it now is instead of being deleted."""
    store, driver = falkor
    g = _Graph("others-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    survivor = f"{g.ns}-survivor"

    async def concurrent(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        # Another connection, no namespace lock: the way recall and merge write.
        store.execute(
            "MATCH ()-[r:RELATES_TO {uuid: $u}]->() SET r.weight = 1.1", {"u": g.old_fact}
        )
        store.execute(
            "CREATE (:Entity {uuid: $s, name: 'Ada Lovelace', group_id: $ns})", {"s": survivor, "ns": g.ns}
        )
        store.execute(
            "MATCH (a)-[r:RELATES_TO {uuid: $u}]->(p) MATCH (s:Entity {uuid: $s}) "
            "CREATE (s)-[m:RELATES_TO]->(p) SET m = properties(r) SET m.source_node_uuid = $s DELETE r",
            {"u": g.old_fact, "s": survivor},
        )
        raise InjectedFailure("publish failed after the other writers ran")

    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, concurrent)

    rows = store.execute(
        "MATCH (a)-[r:RELATES_TO {uuid: $u}]->(b) RETURN a.uuid AS a, b.uuid AS b, r.weight AS weight, "
        "r.expired_at AS expired_at, r.invalid_at AS invalid_at",
        {"u": g.old_fact},
    )
    assert rows == [{"a": survivor, "b": g.paris, "weight": 1.1, "expired_at": None, "invalid_at": None}]
    [ada] = store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN n.summary AS summary, labels(n) AS labels", {"u": g.ada}
    )
    assert ada == {"summary": "Ada lives in Paris.", "labels": ["Entity"]}
    assert store.execute("MATCH (n:Entity {uuid: $u}) RETURN n.uuid AS u", {"u": g.rome}) == []
    assert store.execute("MATCH (n:Episodic {uuid: $u}) RETURN n.uuid AS u", {"u": g.twin}) == []
    assert store.execute("MATCH (n:Entity {uuid: $u}) RETURN n.uuid AS u", {"u": survivor}) == [{"u": survivor}]


@pytest.mark.timeout(120)
async def test_falkor_failed_undo_holds_the_namespace_until_it_is_finished(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No later publish commits on top of a publish that could not be undone yet."""
    from menhir.infrastructure import falkor_publish_undo as undo

    store, driver = falkor
    g = _Graph("held-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    real_undo = undo.undo_publish

    def unavailable(*_args: Any, **_kwargs: Any) -> bool:
        raise OSError("graph unavailable for the undo")

    monkeypatch.setattr(undo, "undo_publish", unavailable)
    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, _then(_production_writes(g, store), InjectedFailure("x")))
    [journal] = _journals(store)
    left = _dump(store, g.ns)
    assert left != before

    with pytest.raises(pf.PublishFenced, match="rollback_pending"):
        await _publish(store, driver, g, _passes)
    assert _dump(store, g.ns) == left and _journals(store) == [journal]
    # The check before the paid extraction refuses too, so a retry does not pay for it again.
    from menhir.infrastructure.falkor_backend import FalkorBackend

    claim = pf.ClaimFence(g.q, _WORKER, encode_instant(_T1), g.ns, g.twin)
    with pytest.raises(pf.FenceLost, match="rollback_pending"):
        FalkorBackend(store).check_publish_fence(claim, pf.GateFence(epoch=0))

    monkeypatch.setattr(undo, "undo_publish", real_undo)
    FalkorBackend(store).check_publish_fence(claim, pf.GateFence(epoch=0))  # finishes the old undo
    assert _dump(store, g.ns) == before and _journals(store) == []
    await _publish(store, driver, g, _passes)
    _committed(store, g, capture=True)


@pytest.mark.timeout(120)
async def test_falkor_publish_interrupted_by_a_crash_is_undone_at_startup(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash mid-statement: no in-process undo runs, and startup finishes it."""
    from menhir.infrastructure import falkor_publish_undo as undo
    from menhir.infrastructure.falkor_backend import FalkorBackend

    store, driver = falkor
    g = _Graph("crash-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    real_after = undo.PublishUndoJournal.after

    async def dies(self: Any, stmt: int) -> None:
        if g.new_fact in self.state.pending.get(stmt, {}).get("ids", []):
            raise Crash  # after the edge save ran, before its result was journaled
        await real_after(self, stmt)

    async def no_undo(*_args: Any, **_kwargs: Any) -> None:
        return None  # the process is gone

    with monkeypatch.context() as patch:
        patch.setattr(undo.PublishUndoJournal, "after", dies)
        patch.setattr(falkor_module, "_undo_failed_publish", no_undo)
        with pytest.raises(Crash):
            await _publish(store, driver, g, _passes)
    assert _dump(store, g.ns) != before
    [journal] = _journals(store)
    with journal.open("a", encoding="utf-8") as handle:
        handle.write('{"stmt": 99, "after": {"to')  # the crash cut the last line short

    FalkorBackend(store).prepare_runtime()

    assert _dump(store, g.ns) == before
    await _assert_native_vectors(store, driver, g)
    assert _journals(store) == []
    await _publish(store, driver, g, _passes)
    _committed(store, g, capture=True)


@pytest.mark.timeout(120)
async def test_falkor_barrier_waits_for_a_write_already_sent(falkor: tuple[FalkorLiteRepository, Any]) -> None:
    """The undo's write barrier returns only after a write sent before it has finished, so a
    cancelled statement still running on the server is seen by the undo that follows."""
    from menhir.infrastructure.falkor_publish_undo import BARRIER_CYPHER

    store, driver = falkor
    count = 300_000
    graph = driver.client.select_graph(store.database)
    slow = asyncio.ensure_future(
        graph.query("UNWIND range(1, $n) AS i CREATE (:BarrierProbe {i: i})", {"n": count})
    )
    await asyncio.sleep(0.05)  # sent, still running
    seen_before = store.execute("MATCH (p:BarrierProbe) RETURN count(p) AS n")[0]["n"]
    await asyncio.to_thread(store.execute, BARRIER_CYPHER, {"key": "probe"})
    seen_after = store.execute("MATCH (p:BarrierProbe) RETURN count(p) AS n")[0]["n"]
    await slow
    print("barrier probe: read before the barrier saw", seen_before, "of", count)
    assert seen_after == count


@pytest.mark.timeout(120)
async def test_a_twin_that_already_existed_is_put_back(backend: tuple[Any, Any]) -> None:
    """The publish overwrites an existing twin and re-sets its context: both come back as they were."""
    store, driver = backend
    g = _Graph("twin-" + uuid4().hex[:10])
    await _seed(store, driver, g, twin=True)
    before = _dump(store, g.ns)
    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, _then(_production_writes(g, store), InjectedFailure("x")))
    assert _dump(store, g.ns) == before
    assert _journals(store) == []


@pytest.mark.timeout(120)
async def test_falkor_new_entity_another_writer_linked_to_is_kept(
    falkor: tuple[FalkorLiteRepository, Any],
) -> None:
    """Deleting Rome would take another writer's relationship with it, so it stays (and is logged)."""
    store, driver = falkor
    g = _Graph("linked-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    other = f"{g.ns}-other"

    async def links_rome(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        store.execute(
            "MATCH (r:Entity {uuid: $rome}) CREATE (o:Entity {uuid: $o, group_id: $ns, name: 'Lazio'})"
            "-[:RELATES_TO {uuid: $link, group_id: $ns, fact: 'Lazio contains Rome'}]->(r)",
            {"rome": g.rome, "o": other, "ns": g.ns, "link": f"{other}-link"},
        )
        raise InjectedFailure("publish failed after another writer linked Rome")

    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, links_rome)
    rows = store.execute(
        "MATCH (o:Entity {uuid: $o})-[r:RELATES_TO]->(x:Entity {uuid: $rome}) RETURN r.uuid AS link",
        {"o": other, "rome": g.rome},
    )
    assert rows == [{"link": f"{other}-link"}]
    assert store.execute("MATCH (n:Episodic {uuid: $u}) RETURN n.uuid AS u", {"u": g.twin}) == []
    [ada] = store.execute("MATCH (n:Entity {uuid: $u}) RETURN n.summary AS summary", {"u": g.ada})
    assert ada == {"summary": "Ada lives in Paris."}
    assert _journals(store) == []


@pytest.mark.timeout(120)
async def test_falkor_cancel_during_a_slow_statement_is_undone(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel lands while a large write is still running on the server: the session waits for it,
    reads it back, and the undo removes what it created."""
    from menhir.infrastructure import falkor_publish_undo as undo

    store, driver = falkor
    g = _Graph("slow-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    uuids = [f"{g.ns}-bulk-{i}" for i in range(20_000)]
    sent = asyncio.Event()
    real_before = undo.PublishUndoJournal.before

    async def marks(self: Any, params: Any) -> int:
        stmt = await real_before(self, params)
        if params.get("bulk"):
            sent.set()  # the slow statement goes out next
        return stmt

    monkeypatch.setattr(undo.PublishUndoJournal, "before", marks)

    async def slow(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        await pf._tx_run(
            tx,
            "UNWIND $uuids AS u CREATE (:Entity {uuid: u, group_id: $ns, name: u, bulk: $bulk})",
            {"uuids": uuids, "ns": g.ns, "bulk": True},
        )

    task = asyncio.ensure_future(_publish(store, driver, g, slow))
    await asyncio.wait_for(sent.wait(), timeout=60)
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _dump(store, g.ns) == before
    assert _journals(store) == []
