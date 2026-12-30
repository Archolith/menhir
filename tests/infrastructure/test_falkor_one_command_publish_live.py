"""#1483: the fenced publish is atomic on Neo4j and, as ONE composed command, on FalkorDBLite.

Every publish here goes through Graphiti's own bulk write with real entities and edges and the
production fence: it merges a new summary, name vector and label into an existing entity, adds an
entity and a fact, and expires an older fact and changes its vector. The after-write statements
record a kept conflict over an existing record, mirror entity kinds and stamp the older fact.

Neo4j rolls its transaction back. On FalkorDBLite the whole publish is one native query, which
FalkorDB applies completely or not at all. The Falkor-only cases cover what that needs on top: a
postcondition that rolls the command back, a cancel while the command runs, an interrupted dispatch
settled after the fact, a settle that fails, and the size limits.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure import falkor_publish as fp
from menhir.infrastructure import publish_fence as pf
from menhir.infrastructure.anchored_time_persist import (
    persist_anchored_time,
    persist_anchored_time_in_command,
    persist_anchored_time_in_tx,
)
from menhir.infrastructure.anchored_time_planning import AnchoredTimeReport, AnchoredTimeResult
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.falkor_atomic import (
    POSTCONDITION_ABORT_TEXT,
    RETRYABLE_ABORT_TEXT,
    FalkorCommandPlan,
)
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.graphiti_client_add_episode import AddEpisodeMixin
from menhir.infrastructure.graphiti_edge_invalidation import KeptEdge, record_kept_conflicts_in_tx
from menhir.services.enrichment_failures import classify_enrichment_failure, persisted_failure_text

pytestmark = pytest.mark.online

_WORKER = "one-command"
_PRIOR_SEQ = 7
_T0 = datetime(2026, 12, 1, tzinfo=UTC)
_T1 = datetime(2026, 12, 20, tzinfo=UTC)
_OLD_VEC = [1.0, 0.0, 0.0]
_NEW_VEC = [0.0, 1.0, 0.0]
_ODD_ATTRIBUTES = {"date-of-birth": "1815-12-10", "naïve": "yes"}


class InjectedFailure(RuntimeError):
    """A publish failed for a reason that is not a fence veto."""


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
    store = FalkorLiteRepository(tmp_path / "one-command.rdb")
    driver = store.graphiti_driver()
    try:
        yield store, driver
    finally:
        await driver.close()
        store.close()


@pytest.fixture
async def falkor(tmp_path: Path) -> AsyncIterator[tuple[FalkorLiteRepository, Any]]:
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "one-command-falkor.rdb")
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


def _fence(g: _Graph, store: Any, extras: tuple[Any, ...], *, capture: bool) -> pf.MenhirPublishFence:
    claim = pf.ClaimFence(g.q, _WORKER, encode_instant(_T1) if _native(store) else _T1, g.ns, g.twin)
    candidate_capture = None
    if capture:
        candidate_capture = CandidateCapture()
        candidate_capture.record_node_candidates("fixture", [])
    return pf.MenhirPublishFence(
        claim, pf.GateFence(epoch=0), candidate_capture=candidate_capture, after_write_extras=extras,
    )


async def _publish(
    store: Any, driver: Any, g: _Graph, *extras: Any, capture: bool = True,
    rome_labels: list[str] | None = None, new_fact_invalid_at: datetime | None = None,
    new_fact_expired_at: datetime | None = None, loaded_fact: Any = None, save_paris: bool = False,
    save_new: bool = True,
) -> None:
    """Ada moved to Rome: merge her summary, vector and label, add Rome and the new fact, expire Paris.

    ``loaded_fact`` is saved instead of the expired Paris fact; ``save_paris`` also saves that entity;
    ``save_new=False`` leaves the new fact out.
    """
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
                      name_embedding=[0.5, 0.5, 0.0], created_at=_T1, labels=rome_labels or ["Entity"])
    entities = [ada, rome]
    if save_paris:
        entities.append(EntityNode(uuid=g.paris, name="Paris", group_id=g.ns, summary="A city.",
                                   name_embedding=[0.0, 0.0, 1.0], created_at=_T0, labels=["Entity"]))
    new_fact = EntityEdge(
        uuid=g.new_fact, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=g.rome,
        created_at=_T1, name="LIVES_IN", fact="Ada lives in Rome", episodes=[g.twin, g.ep0],
        valid_at=_T1, fact_embedding=_NEW_VEC,
        invalid_at=new_fact_invalid_at, expired_at=new_fact_expired_at,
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
        driver, [twin], mentions, entities,
        [*([new_fact] if save_new else []), loaded_fact or expired], embedder=None,
        publish_fence=_fence(g, store, extras, capture=capture), fence_episode_uuid=g.twin,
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


async def _assert_native_vectors(store: Any, driver: Any, g: _Graph, vector: list[float], fact: str) -> None:
    """Vectors written or left by the publish are still vectors, or Falkor's cosine search drops them."""
    if not _native(store):
        return
    from graphiti_core.search.search_filters import SearchFilters
    from graphiti_core.search.search_utils import edge_similarity_search, node_similarity_search

    nodes = await node_similarity_search(driver, vector, SearchFilters(), group_ids=[g.ns], min_score=0.99)
    assert [node.uuid for node in nodes] == [g.ada]
    edges = await edge_similarity_search(
        driver, vector, SearchFilters(), group_ids=[g.ns], min_score=0.99
    )
    assert [edge.uuid for edge in edges] == [fact]


def _committed(store: Any, g: _Graph, *, capture: bool) -> None:
    [row] = store.execute(
        "MATCH (q:Episodic {uuid: $q}) MATCH (a:Entity {uuid: $ada}) "
        "MATCH ()-[old:RELATES_TO {uuid: $old}]->() MATCH ()-[new:RELATES_TO {uuid: $new}]->() "
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "MATCH (:Episodic {uuid: $twin})-[m:MENTIONS]->(:Entity) "
        "RETURN q.resolved_episode_uuid AS linked, a.summary AS summary, "
        "old.expired_at IS NOT NULL AS expired, new.fact AS fact, f.publish_seq AS seq, "
        "count(m) AS mentions",
        {"q": g.q, "ada": g.ada, "old": g.old_fact, "new": g.new_fact, "ns": g.ns, "twin": g.twin},
    )
    assert row == {
        "linked": g.twin, "summary": "Ada lives in Rome now.", "expired": True,
        "fact": "Ada lives in Rome", "seq": _PRIOR_SEQ + (1 if capture else 0), "mentions": 2,
    }


#: A write the server accepts and fails while running, after everything before it was applied.
_RUNTIME_FAILURE = "UNWIND $entity_edges AS edge MERGE (b:BrokenSave {uuid: edge.uuid}) SET b.v = 1 / 0"
_COMMIT_FAILURE = (
    "MATCH (q:Episodic {uuid: $q_uuid}) MATCH (g:Episodic {uuid: $episode_uuid}) "
    "SET q.broken = 1 / 0 RETURN count(g) AS linked"
)


def _break(point: str, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make one statement of the publish fail on the server."""
    import graphiti_core.driver.operations.graph_ops as graph_ops

    if point == "graphiti_save":
        async def broken(run: Any, *_a: Any, **_k: Any) -> Any:
            await run(_RUNTIME_FAILURE, entity_edges=[{"uuid": "x"}])
            return None

        monkeypatch.setattr(graph_ops, "save_entity_edge_row_records", broken)
    elif point == "commit":
        monkeypatch.setattr(pf, "_PUBLISH_COMMIT_CYPHER_NATIVE", _COMMIT_FAILURE)
        monkeypatch.setattr(pf, "LINK_CYPHER", _COMMIT_FAILURE)


def _server_error(store: Any) -> type[BaseException]:
    """What the server answers to the failing statement: the failure the test injected."""
    if _native(store):
        from redis.exceptions import ResponseError

        return ResponseError
    from neo4j.exceptions import Neo4jError

    return Neo4jError


_FAILURES = {
    "extra_fails": lambda g, store: (_then(_production_writes(g, store), InjectedFailure("extra failed")), InjectedFailure),
    "veto": lambda g, store: (_then(_production_writes(g, store), pf.PublishFenced("erasing_ops")), pf.PublishFenced),
    "graphiti_save": lambda g, store: (_production_writes(g, store), _server_error(store)),
    "commit": lambda g, store: (_production_writes(g, store), _server_error(store)),
}


@pytest.mark.timeout(120)
@pytest.mark.parametrize("capture", [True, False], ids=["capture", "no-capture"])
@pytest.mark.parametrize("point", sorted(_FAILURES))
async def test_failed_publish_leaves_graph_unchanged(
    backend: tuple[Any, Any], point: str, capture: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, driver = backend
    g = _Graph("onecmd-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    extra, error = _FAILURES[point](g, store)

    with monkeypatch.context() as patch:
        _break(point, store, patch)
        with pytest.raises(error):
            await _publish(store, driver, g, extra, capture=capture)

    assert _dump(store, g.ns) == before
    await _assert_native_vectors(store, driver, g, _OLD_VEC, g.old_fact)

    # The same claim then publishes normally, with the next sequence when it has a capture.
    await _publish(store, driver, g, _production_writes(g, store), capture=capture)
    _committed(store, g, capture=capture)
    await _assert_native_vectors(store, driver, g, _NEW_VEC, g.new_fact)


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("SET f.erasing_ops = ['op-1']", "erasing_ops"),
        ("SET f.erasure_epoch = 3", "epoch_moved"),
        ("SET q.processing_owner = 'someone-else'", "owner_changed"),
        ("SET q.resolved_episode_uuid = 'other-twin'", "already_linked"),
        ("SET q.reserved_twin_uuids = []", "uuid_not_reserved"),
    ],
)
async def test_guard_veto_writes_nothing(backend: tuple[Any, Any], setup: str, reason: str) -> None:
    """Each claim check refuses the whole publish before its first write, on both engines."""
    store, driver = backend
    g = _Graph("guard-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    store.execute(
        f"MATCH (q:Episodic {{uuid: $q}}) MATCH (f:EvidenceNamespaceFence {{namespace_key: $ns}}) {setup}",
        {"q": g.q, "ns": g.ns},
    )
    before = _dump(store, g.ns)
    with pytest.raises(pf.PublishFenced) as refused:
        await _publish(store, driver, g, _production_writes(g, store))
    assert refused.value.reason == reason
    assert _dump(store, g.ns) == before


@pytest.mark.timeout(120)
async def test_properties_with_unusual_names_survive_a_failed_publish(backend: tuple[Any, Any]) -> None:
    """Graphiti's full replace drops attributes; names that are not identifiers are kept too."""
    store, driver = backend
    g = _Graph("oddkeys-" + uuid4().hex[:10])
    await _seed(store, driver, g, odd_keys=True)
    before = _dump(store, g.ns)
    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, _then(_production_writes(g, store), InjectedFailure("x")))
    assert _dump(store, g.ns) == before


@pytest.mark.timeout(120)
async def test_a_twin_that_already_existed_is_left_as_it_was(backend: tuple[Any, Any]) -> None:
    """The publish overwrites an existing twin and re-sets its context: a failure leaves both."""
    store, driver = backend
    g = _Graph("twin-" + uuid4().hex[:10])
    await _seed(store, driver, g, twin=True)
    before = _dump(store, g.ns)
    with pytest.raises(InjectedFailure):
        await _publish(store, driver, g, _then(_production_writes(g, store), InjectedFailure("x")))
    assert _dump(store, g.ns) == before


@pytest.mark.timeout(120)
async def test_entity_kind_mirror_keeps_kinds_it_cannot_derive(backend: tuple[Any, Any]) -> None:
    """Parity with the per-row hook: a typed entity gets its kind, a self is a person, and an entity
    with no kind label keeps the kind it already had instead of losing it."""
    store, driver = backend
    g = _Graph("kinds-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    store.execute(
        "MATCH (p:Entity {uuid: $paris}) SET p.entity_kind = 'place' "
        "WITH p MATCH (e:Episodic {uuid: $ep0}) MERGE (e)-[:MENTIONS {uuid: $m}]->(p)",
        {"paris": g.paris, "ep0": g.ep0, "m": f"{g.ns}-m-paris"},
    )
    store.execute(
        "CREATE (:Entity {uuid: $me, name: 'Me', group_id: $ns, entity_role: 'inferred_self', "
        "entity_kind: 'organization'})",
        {"me": f"{g.ns}-me", "ns": g.ns},
    )
    from graphiti_core.edges import EpisodicEdge

    extra = AddEpisodeMixin._entity_kind_extra(SimpleNamespace())  # noqa: SLF001 - the production hook

    async def mention_more(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        # The twin also mentions the untyped Paris and the self entity.
        for target in (g.paris, f"{g.ns}-me"):
            edge = EpisodicEdge(group_id=g.ns, source_node_uuid=episode_uuid, target_node_uuid=target,
                                created_at=_T1)
            await pf._tx_run(
                tx,
                "MATCH (e:Episodic {uuid: $e}) MATCH (n:Entity {uuid: $n}) "
                "MERGE (e)-[m:MENTIONS {uuid: $u}]->(n) RETURN count(m) AS c",
                {"e": episode_uuid, "n": target, "u": edge.uuid},
            )

    await _publish(store, driver, g, mention_more, extra, rome_labels=["Entity", "Place"])
    rows = store.execute(
        "MATCH (n:Entity) WHERE n.uuid IN $uuids RETURN n.uuid AS uuid, n.entity_kind AS kind",
        {"uuids": [g.ada, g.rome, g.paris, f"{g.ns}-me"]},
    )
    assert {row["uuid"]: row["kind"] for row in rows} == {
        g.ada: "person", g.rome: "place", g.paris: "place", f"{g.ns}-me": "person",
    }


@pytest.mark.timeout(120)
async def test_entity_kind_mirror_leaves_lower_case_kind_labels_unmatched(
    backend: tuple[Any, Any],
) -> None:
    """A kind label counts only in its stored case: a lower-case 'place' derives no kind, so a
    stored kind survives and an entity with none keeps none, while 'Place' still derives."""
    store, driver = backend
    g = _Graph("kindcase-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    kept, bare, control = (f"{g.ns}-{part}" for part in ("kept", "bare", "control"))
    store.execute(
        "CREATE (a:Entity:place {uuid: $kept, name: 'Kept', group_id: $ns, "
        "entity_kind: 'organization'}) "
        "CREATE (b:Entity:place {uuid: $bare, name: 'Bare', group_id: $ns}) "
        "CREATE (c:Entity:Place {uuid: $control, name: 'Control', group_id: $ns})",
        {"kept": kept, "bare": bare, "control": control, "ns": g.ns},
    )
    extra = AddEpisodeMixin._entity_kind_extra(SimpleNamespace())

    async def mention_lower_case(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        # The twin also mentions both lower-case entities and the 'Place' control.
        for target in (kept, bare, control):
            await pf._tx_run(
                tx,
                "MATCH (e:Episodic {uuid: $e}) MATCH (n:Entity {uuid: $n}) "
                "MERGE (e)-[m:MENTIONS {uuid: $u}]->(n) RETURN count(m) AS c",
                {"e": episode_uuid, "n": target, "u": f"{episode_uuid}-{target}-m"},
            )

    await _publish(store, driver, g, mention_lower_case, extra)
    [mentioned] = store.execute(
        "MATCH (:Episodic {uuid: $twin})-[:MENTIONS]->(n:Entity) WHERE n.uuid IN $uuids "
        "RETURN count(n) AS mentioned",
        {"twin": g.twin, "uuids": [kept, bare, control]},
    )
    assert mentioned["mentioned"] == 3
    rows = store.execute(
        "MATCH (n:Entity) WHERE n.uuid IN $uuids "
        "RETURN n.uuid AS uuid, coalesce(n.entity_kind, '') AS kind",
        {"uuids": [kept, bare, control]},
    )
    assert {row["uuid"]: row["kind"] for row in rows} == {
        kept: "organization", bare: "", control: "place",
    }


def _anchored_report(edge_uuid: str) -> AnchoredTimeReport:
    result = AnchoredTimeResult(
        edge_uuid=edge_uuid, fact_index=0, expression="since December", basis="dated", kind="state",
        granularity="month", window_start=date(2026, 12, 1), window_end=date(2026, 12, 31),
        anchor_ref=None, anchor_offset=None, planned_window=None, guard=None, written=False,
        reason="kept", graphiti_valid_at=None, new_valid_at=None,
    )
    return AnchoredTimeReport(status="ok", model="test-model", results=(result,))


@pytest.mark.timeout(120)
async def test_mention_surfaces_and_ended_by_publish_on_both_engines(backend: tuple[Any, Any]) -> None:
    """The mention-surface write lands inside the publish on both engines, and the ended-by hook
    (which needs rows a composed Falkor command cannot return) does not fail the Falkor publish."""
    from menhir.infrastructure.fact_ended_by import ended_by_after_write_extra
    from menhir.infrastructure.graphiti_edge_invalidation import InvalidationGuardState
    from menhir.infrastructure.mention_surfaces import SurfaceRecorder, surfaces_after_write_extra

    store, driver = backend
    g = _Graph(f"one-cmd-surfaces-{uuid4().hex}")
    await _seed(store, driver, g)
    recorder = SurfaceRecorder()
    recorder.record(SimpleNamespace(uuid="x1", name="Ada", labels=["Entity", "Person"]), g.ada)
    recorder.record(SimpleNamespace(uuid="x2", name="Rome", labels=["Entity", "Place"]), f"{g.ns}-absent")

    await _publish(
        store, driver, g, surfaces_after_write_extra(recorder),
        ended_by_after_write_extra(InvalidationGuardState(owner="t", source="user")),
    )

    rows = store.execute(
        "MATCH (:Episodic {uuid: $twin})-[m:MENTIONS]->(n:Entity) RETURN n.uuid AS uuid, m.surfaces AS surfaces",
        {"twin": g.twin},
    )
    found = {row["uuid"]: row["surfaces"] for row in rows}
    assert found[g.ada] == recorder.surfaces_by_uuid()[g.ada]
    assert [uuid for uuid, value in found.items() if value is not None] == [g.ada]


async def test_anchored_time_contract_counts_come_back_from_the_command(backend: tuple[Any, Any]) -> None:
    """The persist step reads its written count back: from the transaction on Neo4j, from the
    composed command's result columns on FalkorDBLite."""
    store, driver = backend
    g = _Graph("anchored-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    report = _anchored_report(g.new_fact)

    async def persist(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        capture = fp.publish_capture_of(tx)
        kwargs = {"episode_uuid": episode_uuid, "group_id": g.ns, "edge_uuids": entity_edge_uuids,
                  "speech_date": date(2026, 12, 20)}
        if capture is not None:
            persist_anchored_time_in_command(capture, report, **kwargs)
        else:
            await persist_anchored_time_in_tx(partial(pf._tx_run, tx), report, **kwargs)

    await _publish(store, driver, g, persist)
    assert (report.persist, report.persisted) == ("ok", 1)
    [row] = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.time_expression AS expression", {"u": g.new_fact}
    )
    assert row == {"expression": "since December"}


def _world_end_report(edge_uuid: str, world_end: datetime) -> AnchoredTimeReport:
    """The report of an episode whose world-end expiry switch was on, ending at ``world_end``."""
    report = _anchored_report(edge_uuid)
    result = replace(report.results[0], world_end=world_end)
    return replace(report, expiry=True, results=(result,))


def _anchored_persist(g: _Graph, report: AnchoredTimeReport) -> Any:
    """The anchored-time persist step as a publish after-write extra."""

    async def persist(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        capture = fp.publish_capture_of(tx)
        kwargs = {"episode_uuid": episode_uuid, "group_id": g.ns, "edge_uuids": entity_edge_uuids,
                  "speech_date": date(2026, 12, 20)}
        if capture is not None:
            persist_anchored_time_in_command(capture, report, **kwargs)
        else:
            await persist_anchored_time_in_tx(partial(pf._tx_run, tx), report, **kwargs)

    return persist


@pytest.mark.parametrize(
    ("world_end", "invalid_at", "expired_at", "stamped"),
    [
        pytest.param(_T1, _T1, None, 1, id="same-instant"),
        pytest.param(_T1.astimezone(timezone(timedelta(hours=2))), _T1, None, 1, id="other-zone"),
        pytest.param(_T1, _T1 - timedelta(microseconds=1), None, 0, id="one-microsecond-off"),
        pytest.param(_T1, _T1, _T1, 0, id="expired-at-set"),
    ],
)
@pytest.mark.timeout(120)
async def test_anchored_time_world_end_expiry_stamp(
    backend: tuple[Any, Any], world_end: datetime, invalid_at: datetime,
    expired_at: datetime | None, stamped: int,
) -> None:
    """#1509: the persist step stamps time_expiry='world_end' only on a live edge whose invalid_at
    is still the world end recorded for it, to the microsecond and across zones."""
    store, driver = backend
    g = _Graph("world-end-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    report = _world_end_report(g.new_fact, world_end)

    await _publish(
        store, driver, g, _anchored_persist(g, report),
        new_fact_invalid_at=invalid_at, new_fact_expired_at=expired_at,
    )
    assert (report.persist, report.persisted, report.stamped) == ("ok", 1, stamped)
    [row] = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() "
        "RETURN r.time_expiry AS time_expiry, r.time_contract AS time_contract",
        {"u": g.new_fact},
    )
    assert row["time_expiry"] == ("world_end" if stamped else None)
    assert row["time_contract"] is not None


# --------------------------------------------------------------------------- Falkor-only


@pytest.mark.timeout(120)
async def test_falkor_world_end_expiry_stamp_on_the_direct_persist_path(
    falkor: tuple[FalkorLiteRepository, Any],
) -> None:
    """#1509: outside a fenced command, persist_anchored_time stamps the same world end."""
    store, driver = falkor
    g = _Graph("world-end-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    report = _world_end_report(g.new_fact, _T1)
    await _publish(store, driver, g, new_fact_invalid_at=_T1)

    await persist_anchored_time(
        driver, report, episode_uuid=g.twin, group_id=g.ns, edge_uuids=[g.new_fact],
        speech_date=date(2026, 12, 20),
    )
    assert (report.persist, report.persisted, report.stamped) == ("ok", 1, 1)
    [row] = store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.time_expiry AS time_expiry",
        {"u": g.new_fact},
    )
    assert row["time_expiry"] == "world_end"


@pytest.mark.timeout(120)
async def test_falkor_failed_postcondition_rolls_the_command_back(
    falkor: tuple[FalkorLiteRepository, Any],
) -> None:
    """A step that removes the twin leaves the commit nothing to link: the server rolls back every
    write of the command, including Graphiti's, and the publish reports link_target_missing."""
    store, driver = falkor
    g = _Graph("postcond-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)

    async def removes_twin(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        await pf._tx_run(tx, "MATCH (t:Episodic {uuid: $u}) DETACH DELETE t", {"u": episode_uuid})

    with pytest.raises(pf.PublishFenced) as refused:
        await _publish(store, driver, g, _production_writes(g, store), removes_twin)
    assert refused.value.reason == "link_target_missing"
    assert isinstance(refused.value.__cause__, Exception)
    assert POSTCONDITION_ABORT_TEXT in str(refused.value.__cause__)
    assert _dump(store, g.ns) == before
    await _assert_native_vectors(store, driver, g, _OLD_VEC, g.old_fact)


@pytest.mark.timeout(120)
async def test_falkor_each_kind_of_failed_check_raises_its_own_error(
    falkor: tuple[FalkorLiteRepository, Any],
) -> None:
    """A range check wins over a retryable one, each has its own server text, and both roll back."""
    from redis.exceptions import ResponseError

    store, _driver = falkor
    ns = "checks-" + uuid4().hex[:10]

    def plan(ordinary_needs: int) -> FalkorCommandPlan:
        made = FalkorCommandPlan()
        made.write(
            "CREATE (:AbortProbe {ns: $ns})", {"ns": ns},
            label="ordinary", at_least=ordinary_needs, failure="link_target_missing",
        )
        made.write(
            "CREATE (:AbortProbe {ns: $ns})", {"ns": ns},
            label="retryable", at_least=2, failure="links_not_written", retryable=True,
        )
        return made

    for ordinary_needs, failure in ((2, "link_target_missing"), (1, "links_not_written")):
        command = plan(ordinary_needs)
        with pytest.raises(ResponseError) as raised:
            store.execute(*command.compose())
        aborted = command.abort_for(raised.value)
        assert aborted is not None and aborted.failures == frozenset({failure})
        if failure == "links_not_written":
            assert str(raised.value) == RETRYABLE_ABORT_TEXT
        assert store.execute("MATCH (n:AbortProbe {ns: $ns}) RETURN n.ns AS ns", {"ns": ns}) == []


@pytest.mark.timeout(120)
async def test_falkor_unwritten_links_roll_the_publish_back(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A link save that cannot write every row fails its postcondition and undoes the publish."""
    store, driver = falkor
    g = _Graph("nolinks-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    real_run = fp.PublishCapture.run
    removed = False

    async def run(self: fp.PublishCapture, query: Any, **params: Any) -> Any:
        nonlocal removed
        if "episodic_edges" in params and not removed:
            removed = True  # between the entity saves and the link saves
            self.capture("MATCH (n:Entity {uuid: $u}) DETACH DELETE n", {"u": g.rome})
        return await real_run(self, query, **params)

    monkeypatch.setattr(fp.PublishCapture, "run", run)
    with pytest.raises(pf.PublishFenced) as refused:
        await _publish(store, driver, g, _production_writes(g, store))
    assert refused.value.reason == "links_not_written"
    assert _dump(store, g.ns) == before


@pytest.mark.timeout(120)
async def test_falkor_a_vanished_stored_endpoint_does_not_refuse_the_publish(
    falkor: tuple[FalkorLiteRepository, Any],
) -> None:
    """A stored fact whose endpoint was erased meanwhile is skipped; the mixed batch commits."""
    from graphiti_core.edges import EntityEdge, EpisodicEdge
    from graphiti_core.nodes import EntityNode, EpisodeType, EpisodicNode
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    store, driver = falkor
    g = _Graph("vanished-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    gone, stale = f"{g.ns}-gone", f"{g.ns}-fact-gone"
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
    vanished = EntityEdge(
        uuid=stale, group_id=g.ns, source_node_uuid=g.ada, target_node_uuid=gone,
        created_at=_T0, name="LIVES_IN", fact="Ada lives in a city that is gone",
        episodes=[g.ep0], valid_at=_T0, fact_embedding=_OLD_VEC,
    )
    mentions = [
        EpisodicEdge(group_id=g.ns, source_node_uuid=g.twin, target_node_uuid=uuid, created_at=_T1)
        for uuid in (g.ada, g.rome)
    ]
    await add_nodes_and_edges_bulk(
        driver, [twin], mentions, [ada, rome], [new_fact, expired, vanished], embedder=None,
        publish_fence=_fence(g, store, (_production_writes(g, store),), capture=True),
        fence_episode_uuid=g.twin, previous_episode_uuids=[g.ep0],
    )
    _committed(store, g, capture=True)
    assert store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.uuid AS uuid", {"u": stale}
    ) == []


def _slow_write(g: _Graph, count: int) -> Any:
    async def slow(tx: Any, *, episode_uuid: str, entity_edge_uuids: list[str]) -> None:
        await pf._tx_run(
            tx, "UNWIND range(1, $n) AS i CREATE (:BulkProbe {i: i, group_id: $ns})", {"n": count, "ns": g.ns}
        )

    return slow


def _watch_dispatch(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """An event set when the composed publish command has been handed to the client."""
    sent = asyncio.Event()
    real = fp.dispatch_publish

    async def watched(capture: fp.PublishCapture, dispatch: fp.PublishDispatch) -> Any:
        async def send(query: str, params: dict[str, object]) -> list[dict[str, object]]:
            pending = asyncio.ensure_future(dispatch.send(query, params))
            await asyncio.sleep(0)  # the request is written before the event is seen
            sent.set()
            return await pending

        return await real(capture, fp.PublishDispatch(**{**dispatch.__dict__, "send": send}))

    monkeypatch.setattr(fp, "dispatch_publish", watched)
    return sent


async def _wait_until_idle(driver: Any) -> None:
    """Return once the server has no running or waiting query, a late publish command included."""
    async with asyncio.timeout(60):
        while True:
            info = await driver.client.connection.execute_command("GRAPH.INFO")
            if not info[1] and not info[3]:
                return
            await asyncio.sleep(0.01)


@pytest.mark.timeout(180)
@pytest.mark.parametrize("delay", [0.0, 0.02])
async def test_falkor_cancel_during_the_commit_settles_to_what_the_graph_holds(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, delay: float,
) -> None:
    """A cancel lands around the time the composed command runs on the server. The settle usually
    waits for the command, but it can also overtake one the server has already received, so either
    answer is correct. What must hold is that the answer matches the graph once the command is
    over: every linked write survives, or nothing was written."""
    store, driver = falkor
    g = _Graph("cancel-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    count = 100_000
    sent = _watch_dispatch(monkeypatch)
    task = asyncio.ensure_future(_publish(store, driver, g, _production_writes(g, store), _slow_write(g, count)))
    await asyncio.wait_for(sent.wait(), timeout=60)
    await asyncio.sleep(delay)
    with caplog.at_level(logging.WARNING, logger=fp.__name__):
        if task.cancel():
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ("settled=committed" in caplog.text) != ("settled=not_committed" in caplog.text)
        else:
            await task  # it finished before the cancel
    await _wait_until_idle(driver)
    [row] = store.execute("MATCH (p:BulkProbe {group_id: $ns}) RETURN count(p) AS n", {"ns": g.ns})
    if "settled=not_committed" in caplog.text:
        assert row == {"n": 0}
        assert store.execute(
            "MATCH (q:Episodic {uuid: $q}) RETURN q.resolved_episode_uuid AS linked, "
            "q.publish_abandoned_dispatch IS NOT NULL AS token", {"q": g.q},
        ) == [{"linked": None, "token": True}]
        assert store.execute("MATCH (t:Episodic {uuid: $t}) RETURN t.uuid AS t", {"t": g.twin}) == []
        return
    _committed(store, g, capture=True)
    assert row == {"n": count}
    [conflicts] = store.execute(
        "MATCH (c:EdgeInvalidationConflict {group_id: $ns}) RETURN count(c) AS n", {"ns": g.ns}
    )
    assert conflicts == {"n": 2}
    await _assert_native_vectors(store, driver, g, _NEW_VEC, g.new_fact)


@pytest.mark.timeout(120)
async def test_falkor_settle_that_runs_first_refuses_the_late_command(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settle barrier can reach the server before the interrupted command does. It then leaves
    the dispatch's token on the queue node, and the late command refuses itself: the outcome the
    settle reported (not committed) cannot change afterwards."""
    store, driver = falkor
    g = _Graph("late-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    real = fp.dispatch_publish

    async def settled_first(capture: fp.PublishCapture, dispatch: fp.PublishDispatch) -> Any:
        assert await fp.settle_outcome(dispatch) == fp.SETTLED_NOT_COMMITTED
        return await real(capture, dispatch)

    monkeypatch.setattr(fp, "dispatch_publish", settled_first)
    with pytest.raises(pf.PublishFenced) as refused:
        await _publish(store, driver, g, _production_writes(g, store))
    assert refused.value.reason == "dispatch_abandoned"
    before = _dump(store, g.ns)
    [q] = store.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN q.resolved_episode_uuid AS linked, "
        "q.publish_abandoned_dispatch IS NOT NULL AS token", {"q": g.q},
    )
    assert q == {"linked": None, "token": True}
    assert store.execute("MATCH (t:Episodic {uuid: $t}) RETURN t.uuid AS t", {"t": g.twin}) == []

    monkeypatch.setattr(fp, "dispatch_publish", real)
    await _publish(store, driver, g, _production_writes(g, store))  # a new dispatch is not refused
    _committed(store, g, capture=True)
    assert _dump(store, g.ns) != before
    # The committed publish removed the abandoned dispatch's token from the queue node.
    assert store.execute(
        "MATCH (q:Episodic {uuid: $q}) RETURN q.publish_abandoned_dispatch AS token", {"q": g.q}
    ) == [{"token": None}]


@pytest.mark.timeout(120)
async def test_falkor_lost_reply_is_settled_as_committed(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command ran but its reply was lost: the settle reads the commit and the publish succeeds."""
    store, driver = falkor
    g = _Graph("lost-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    real = fp.dispatch_publish

    async def reply_lost(capture: fp.PublishCapture, dispatch: fp.PublishDispatch) -> Any:
        async def send(query: str, params: dict[str, object]) -> list[dict[str, object]]:
            await dispatch.send(query, params)
            raise ConnectionError("connection reset while reading the reply")

        return await real(capture, fp.PublishDispatch(**{**dispatch.__dict__, "send": send}))

    monkeypatch.setattr(fp, "dispatch_publish", reply_lost)
    await _publish(store, driver, g, _production_writes(g, store))
    _committed(store, g, capture=True)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("interrupt", ["connection", "cancel"])
async def test_falkor_failed_settle_reports_an_unknown_outcome(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, interrupt: str,
) -> None:
    """When the settle barrier itself fails, the outcome is unknown: a connection failure raises
    FalkorPublishOutcomeUnknown, which the failure classifier parks instead of retrying, and a
    cancel is re-raised with the unknown outcome logged."""
    store, driver = falkor
    g = _Graph("unknown-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    real = fp.dispatch_publish
    error: BaseException = ConnectionError("connection reset") if interrupt == "connection" else asyncio.CancelledError()

    def settle_fails(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
        raise OSError("graph unavailable for the settle barrier")

    async def interrupted(capture: fp.PublishCapture, dispatch: fp.PublishDispatch) -> Any:
        async def send(_query: str, _params: dict[str, object]) -> list[dict[str, object]]:
            raise error

        return await real(
            capture, fp.PublishDispatch(**{**dispatch.__dict__, "send": send, "settle": settle_fails})
        )

    monkeypatch.setattr(fp, "dispatch_publish", interrupted)
    expected = fp.FalkorPublishOutcomeUnknown if interrupt == "connection" else asyncio.CancelledError
    with caplog.at_level(logging.WARNING, logger=fp.__name__), pytest.raises(expected) as raised:
        await _publish(store, driver, g, _production_writes(g, store))
    assert "settled=unknown" in caplog.text
    if interrupt == "connection":
        assert classify_enrichment_failure(raised.value) == "manual_review"
        assert classify_enrichment_failure(persisted_failure_text(raised.value)) == "manual_review"


@pytest.mark.timeout(120)
@pytest.mark.parametrize("limit", ["MAX_PUBLISH_ENTITY_NODES", "MAX_PUBLISH_ENTITY_EDGES", "MAX_PUBLISH_COMMAND_BYTES"])
async def test_falkor_publish_over_a_size_limit_is_refused_before_dispatch(
    falkor: tuple[FalkorLiteRepository, Any], monkeypatch: pytest.MonkeyPatch, limit: str,
) -> None:
    """Over a size limit nothing is sent, and the refusal is parked: a retry would pay to extract
    the same episode to the same size."""
    store, driver = falkor
    g = _Graph("limit-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    before = _dump(store, g.ns)
    if limit == "MAX_PUBLISH_COMMAND_BYTES":
        monkeypatch.setattr(fp, "PUBLISH_LIMITS", fp.CommandLimits(max_bytes=4096))
    else:
        monkeypatch.setattr(fp, limit, 1)
    with pytest.raises(fp.FalkorPublishTooLarge) as refused:
        await _publish(store, driver, g, _production_writes(g, store))
    assert _dump(store, g.ns) == before
    assert classify_enrichment_failure(refused.value) == "manual_review"
    assert classify_enrichment_failure(persisted_failure_text(refused.value)) == "manual_review"


_GUARD_CASES = {
    "accepted": ("", {}),
    "queue_node_missing": ("DETACH DELETE q", {}),
    "claim_namespace_blank": ("", {"namespace_key": "  "}),
    "namespace_mismatch": ("SET q.namespace = 'elsewhere'", {}),
    "default_namespace_mismatch": ("SET q.namespace = null, q.group_id = null", {}),
    "not_enriching": ("SET q.processing_state = 'PENDING'", {}),
    "no_state": ("REMOVE q.processing_state", {}),
    "owner_changed": ("SET q.processing_owner = 'other'", {}),
    "no_owner": ("REMOVE q.processing_owner", {}),
    "claim_instant_changed": ("SET q.processing_started_at = $other", {}),
    "no_instant": ("REMOVE q.processing_started_at", {}),
    "erasure_marker": ("CREATE (:ErasureMarker {subject_uuid: q.uuid})", {}),
    "epoch_moved": ("WITH q MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.erasure_epoch = 2", {}),
    "erasing_ops": ("WITH q MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.erasing_ops = ['op']", {}),
    "no_gate_ignores_erasing_ops": (
        "WITH q MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.erasing_ops = ['op']", {"gate": None},
    ),
    "already_linked": ("SET q.resolved_episode_uuid = 'other'", {}),
    "not_reserved": ("SET q.reserved_twin_uuids = ['other']", {}),
    "not_the_claimed_twin": ("SET q.reserved_twin_uuids = [$twin, 'other']", {"episode_uuid": "other"}),
    "no_episode": ("", {"episode_uuid": None}),
}


@pytest.mark.timeout(120)
@pytest.mark.parametrize("case", sorted(_GUARD_CASES))
def test_falkor_publish_guard_matches_failed_check(tmp_path: Path, case: str) -> None:
    """The in-command guard gives the same answer as ``_failed_check`` for every claim check."""
    pytest.importorskip("redislite.falkordb_client")
    setup, overrides = _GUARD_CASES[case]
    with FalkorLiteRepository(tmp_path / "guard.rdb") as store:
        g = _Graph("guardpar-" + uuid4().hex[:10])
        store.execute(
            "CREATE (:EvidenceNamespaceFence {namespace_key: $ns, erasure_epoch: 1, erasing_ops: []}) "
            "CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, processing_state: 'ENRICHING', "
            "processing_owner: $worker, processing_started_at: $started, reserved_twin_uuids: [$twin]})",
            {"ns": g.ns, "q": g.q, "worker": _WORKER, "started": encode_instant(_T1), "twin": g.twin},
        )
        if setup:
            store.execute(
                f"MATCH (q:Episodic {{uuid: $q}}) {setup}",
                {"q": g.q, "ns": g.ns, "twin": g.twin, "other": encode_instant(_T0)},
            )
        claim = pf.ClaimFence(
            g.q, _WORKER, encode_instant(_T1), overrides.get("namespace_key", g.ns), g.twin
        )
        gate = overrides.get("gate", pf.GateFence(epoch=1))
        episode_uuid = overrides.get("episode_uuid", g.twin)
        rows = store.execute(pf._RECHECK_CYPHER_NATIVE, pf._claim_params_for(claim, native=True))
        expected = pf._failed_check(rows[0] if rows else None, claim, gate, episode_uuid=episode_uuid, publish=True)
        [row] = store.execute(pf.PUBLISH_GUARD_CYPHER_NATIVE, pf.publish_guard_params(claim, gate, episode_uuid))
        assert row["veto"] == expected
        assert (expected is None) == (case in {"accepted", "no_gate_ignores_erasing_ops"})


async def _load_old_fact(driver: Any, g: _Graph) -> Any:
    """The Paris fact as an ingest loads it: live, before another writer changes it."""
    from graphiti_core.edges import EntityEdge

    fact = await driver.entity_edge_ops.get_by_uuid(driver, g.old_fact, g.ns)
    assert fact.expired_at is None
    fact.fact_embedding = _OLD_VEC
    return fact


def _old_fact_rows(store: Any, g: _Graph) -> list[dict[str, Any]]:
    return store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() "
        "RETURN toString(r.expired_at) AS expired_at, toString(r.invalid_at) AS invalid_at",
        {"u": g.old_fact},
    )


@pytest.mark.timeout(120)
async def test_a_stale_loaded_fact_does_not_undo_an_expiry(backend: tuple[Any, Any]) -> None:
    """#258: the fact was expired after this publish loaded it; saving the live copy keeps the end."""
    store, driver = backend
    g = _Graph("stale-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    stale = await _load_old_fact(driver, g)
    ended = encode_instant(_T1) if _native(store) else _T1
    store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() SET r.expired_at = $at, r.invalid_at = $at",
        {"u": g.old_fact, "at": ended},
    )
    before = _old_fact_rows(store, g)
    assert before[0]["expired_at"] and before[0]["invalid_at"]

    await _publish(store, driver, g, loaded_fact=stale)

    _committed(store, g, capture=True)
    assert _old_fact_rows(store, g) == before


@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("save_paris", "save_new"), [(False, True), (True, True), (True, False)],
    ids=["endpoint-unsaved", "endpoints-saved", "endpoints-saved-no-new-fact"],
)
async def test_a_stale_loaded_fact_is_not_recreated(
    backend: tuple[Any, Any], save_paris: bool, save_new: bool
) -> None:
    """The fact was deleted after this publish loaded it: it is skipped and the rest is saved."""
    store, driver = backend
    g = _Graph("gone-" + uuid4().hex[:10])
    await _seed(store, driver, g)
    stale = await _load_old_fact(driver, g)
    store.execute("MATCH ()-[r:RELATES_TO {uuid: $u}]->() DELETE r", {"u": g.old_fact})

    await _publish(store, driver, g, loaded_fact=stale, save_paris=save_paris, save_new=save_new)

    assert _old_fact_rows(store, g) == []
    [row] = store.execute(
        "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH ()-[new:RELATES_TO {uuid: $new}]->() "
        "RETURN q.resolved_episode_uuid AS linked, new.fact AS fact",
        {"q": g.q, "new": g.new_fact},
    )
    assert row == {"linked": g.twin, "fact": "Ada lives in Rome" if save_new else None}
