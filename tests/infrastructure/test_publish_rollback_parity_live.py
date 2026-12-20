"""#1347: a failed or vetoed publish leaves the graph exactly as it was, on Neo4j and FalkorDBLite.

The publish goes through Graphiti's own bulk write with real entities and edges: it merges a new
summary and name vector into an existing entity, adds an entity, adds a fact, and expires an older
fact the episode contradicts. Neo4j undoes all of that by rolling its transaction back; FalkorDBLite
has to undo it with the publish undo journal.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure import falkor as falkor_module
from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture

pytestmark = pytest.mark.online

_WORKER = "rollback-parity"
_PRIOR_SEQ = 7
_T0 = datetime(2026, 12, 1, tzinfo=UTC)
_T1 = datetime(2026, 12, 20, tzinfo=UTC)
_OLD_VEC = [1.0, 0.0, 0.0]
_NEW_VEC = [0.0, 1.0, 0.0]


class InjectedFailure(RuntimeError):
    """A publish statement failed for a reason that is not a fence veto."""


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


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)  # Neo4j temporal values


def _dump(store: Any) -> dict[str, Any]:
    """Every node and relationship with its labels or type and all its properties."""
    nodes = store.execute("MATCH (n) RETURN labels(n) AS labels, properties(n) AS props")
    rels = store.execute(
        "MATCH (a)-[r]->(b) RETURN type(r) AS type, a.uuid AS a, b.uuid AS b, properties(r) AS props"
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


class _Graph:
    def __init__(self, ns: str) -> None:
        self.ns = ns
        self.q, self.twin, self.ep0 = (f"{ns}-{part}" for part in ("queue", "twin", "ep0"))
        self.ada, self.paris, self.rome = (f"{ns}-{part}" for part in ("ada", "paris", "rome"))
        self.old_fact, self.new_fact = f"{ns}-fact-paris", f"{ns}-fact-rome"


async def _seed(store: Any, driver: Any, g: _Graph) -> None:
    from graphiti_core.edges import EntityEdge, EpisodicEdge
    from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    native = isinstance(store, FalkorLiteRepository)
    started = encode_instant(_T1) if native else _T1
    store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace_key: $ns, erasure_epoch: 0, "
        "erasing_ops: [], publish_seq: $seq}) "
        "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, "
        "processing_state: 'ENRICHING', processing_owner: $worker, "
        "processing_started_at: $started, processing_attempts: 1, "
        "reserved_twin_uuids: [$twin], publish_protocol: 2})",
        {"ns": g.ns, "seq": _PRIOR_SEQ, "q": g.q, "twin": g.twin, "worker": _WORKER, "started": started},
    )
    ep0 = EpisodicNode(
        uuid=g.ep0, name="ep0", group_id=g.ns, source=EpisodeType.message,
        source_description="test", content="Ada lives in Paris.", valid_at=_T0, created_at=_T0,
    )
    ada = EntityNode(uuid=g.ada, name="Ada", group_id=g.ns, summary="Ada lives in Paris.",
                     name_embedding=_OLD_VEC, created_at=_T0, labels=["Entity"])
    paris = EntityNode(uuid=g.paris, name="Paris", group_id=g.ns, summary="A city.",
                       name_embedding=[0.0, 0.0, 1.0], created_at=_T0, labels=["Entity"])
    fact = EntityEdge(
        uuid=g.old_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.paris,
        created_at=_T0, name="LIVES_IN", fact="Ada lives in Paris", episodes=[g.ep0],
        valid_at=_T0, fact_embedding=_OLD_VEC,
    )
    mention = EpisodicEdge(group_id=g.ns, source_node_uuid=g.ep0, target_node_uuid=g.ada, created_at=_T0)
    await add_nodes_and_edges_bulk(driver, [ep0], [mention], [ada, paris], [fact], embedder=None)


def _fence(g: _Graph, store: Any, extra: Any) -> pf.MenhirPublishFence:
    native = isinstance(store, FalkorLiteRepository)
    claim = pf.ClaimFence(g.q, _WORKER, encode_instant(_T1) if native else _T1, g.ns, g.twin)
    capture = CandidateCapture()
    capture.record_node_candidates("fixture", [])
    return pf.MenhirPublishFence(
        claim, pf.GateFence(epoch=0), candidate_capture=capture, after_write_extras=(extra,),
    )


async def _publish(store: Any, driver: Any, g: _Graph, extra: Any) -> None:
    """Ada moved to Rome: merge her summary and vector, add Rome and the new fact, expire Paris."""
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
        created_at=_T1, name="LIVES_IN", fact="Ada lives in Rome", episodes=[g.twin],
        valid_at=_T1, fact_embedding=_NEW_VEC,
    )
    expired = EntityEdge(
        uuid=g.old_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.paris,
        created_at=_T0, name="LIVES_IN", fact="Ada lives in Paris", episodes=[g.ep0],
        valid_at=_T0, invalid_at=_T1, expired_at=_T1, fact_embedding=_OLD_VEC,
    )
    mentions = [
        EpisodicEdge(group_id=g.ns, source_node_uuid=g.twin, target_node_uuid=uuid, created_at=_T1)
        for uuid in (g.ada, g.rome)
    ]
    await add_nodes_and_edges_bulk(
        driver, [twin], mentions, [ada, rome], [new_fact, expired], embedder=None,
        publish_fence=_fence(g, store, extra), fence_episode_uuid=g.twin,
        previous_episode_uuids=[g.ep0],
    )


async def _passes(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
    return None


async def _fails(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
    raise InjectedFailure("after-write extra failed")


async def _vetoes(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
    raise pf.PublishFenced("erasing_ops")


async def _assert_native_vectors(store: Any, driver: Any, g: _Graph) -> None:
    """A restored name vector must still be a vector, or Falkor's cosine search drops it."""
    if not isinstance(store, FalkorLiteRepository):
        return
    from graphiti_core.search.search_filters import SearchFilters
    from graphiti_core.search.search_utils import node_similarity_search

    hits = await node_similarity_search(driver, _OLD_VEC, SearchFilters(), group_ids=[g.ns], min_score=0.99)
    assert [node.uuid for node in hits] == [g.ada]


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("extra", "error"), [(_fails, InjectedFailure), (_vetoes, pf.PublishFenced)], ids=["failure", "veto"]
)
async def test_failed_publish_leaves_graph_unchanged(
    backend: tuple[Any, Any], extra: Any, error: type[BaseException]
) -> None:
    store, driver = backend
    g = _Graph("rollback-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store)

    with pytest.raises(error):
        await _publish(store, driver, g, extra)

    assert _dump(store) == before
    await _assert_native_vectors(store, driver, g)
    if isinstance(store, FalkorLiteRepository):
        from menhir.infrastructure.falkor_publish_undo import journal_dir

        assert not journal_dir(store.path).exists() or not any(journal_dir(store.path).iterdir())

    # The same claim then publishes normally, using the very next sequence.
    await _publish(store, driver, g, _passes)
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
        "fact": "Ada lives in Rome", "seq": _PRIOR_SEQ + 1,
    }


@pytest.mark.timeout(120)
async def test_falkor_publish_interrupted_by_a_crash_is_undone_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that dies mid-publish never runs the in-process undo; startup does it instead."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor_publish_undo import journal_dir, recover_publish_undo_journals

    store = FalkorLiteRepository(tmp_path / "rollback-crash.rdb")
    driver = store.graphiti_driver()
    try:
        g = _Graph("crash-" + uuid4().hex[:10])
        await _seed(store, driver, g)
        before = _dump(store)

        async def crashed(*_args: Any, **_kwargs: Any) -> None:
            return None  # the process is gone: nothing undoes the publish in-process

        monkeypatch.setattr(falkor_module, "_roll_back_publish", crashed)
        with pytest.raises(InjectedFailure):
            await _publish(store, driver, g, _fails)
        assert _dump(store) != before
        [journal] = list(journal_dir(store.path).iterdir())
        with journal.open("a", encoding="utf-8") as handle:
            handle.write('{"post": {"torn')  # the crash cut the last line short

        counts = recover_publish_undo_journals(
            store.path,
            store.execute,
            lambda q_uuid, twin_uuid: falkor_module.cleanup_unlinked_twin(
                store, q_uuid=q_uuid, episode_uuid=twin_uuid
            ),
        )

        assert counts["rolled_back"] == 1
        assert _dump(store) == before
        await _assert_native_vectors(store, driver, g)
        assert not journal_dir(store.path).exists()
    finally:
        await driver.close()
        store.close()
