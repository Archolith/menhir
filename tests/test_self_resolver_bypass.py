"""A proven self must reach zero candidate search and zero dedup LLM calls.

This is the property the whole prevention half rests on. Cosine candidate acquisition is the
mechanism that fragmented the identity: the `user` window saturates with exact-name matches at
cosine 1.0, so Graphiti's deterministic single-match branch is arithmetically unreachable and
every extraction falls through to the LLM, which may mint yet another fork.

Menhir's canonical-self pre-resolution and candidate protection now ride the fork's
``NodePreResolutionHook`` and ``CandidateFilterHook`` seams; these tests drive the fork's
public ``resolve_extracted_nodes`` with those hooks exactly as the wired client does.
"""

from __future__ import annotations

from datetime import datetime, timezone

from types import SimpleNamespace

import pytest

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import (
    declare_self_subject,
    self_context_for_pending_episode,
    self_uuid_for_namespace,
)
from menhir.infrastructure.graphiti_extraction_policy import (
    begin_extraction_receipt,
    clear_extraction_receipt,
    get_extraction_receipt,
)
from menhir.infrastructure.graphiti_resolution_policy import (
    MenhirCandidateFilterHook,
    MenhirNodePreResolutionHook,
    _existing_canonical_node,
    _pre_resolved_self_uuid,
)
from menhir.infrastructure.self_binding import bind_canonical_self
from menhir.infrastructure.self_binding import SelfBindMode


def _node(uuid: str, name: str):
    from graphiti_core.nodes import EntityNode

    return EntityNode(
        uuid=uuid, name=name, group_id="", labels=["Entity"],
        created_at=datetime.now(timezone.utc),
    )


class _EntityReadDriver:
    """Fake driver for the by-uuid entity read ``load_entities_by_uuid`` performs.

    The read is answered from ``stored`` keyed by uuid, with records shaped for Graphiti's
    ``get_entity_node_from_record``. ``tenant_namespaces`` is honoured only when the read passes
    it, so a read scoped to the caller's group misses a node stored in another group.
    """

    def __init__(self, *nodes, failure: Exception | None = None) -> None:
        from graphiti_core.driver.driver import GraphProvider

        self.provider = GraphProvider.NEO4J
        self.failure = failure
        self.stored = {node.uuid: node for node in nodes}
        self.queries: list[dict[str, object]] = []

    async def execute_query(self, query, routing_=None, **params):
        self.queries.append({"query": query, "routing_": routing_, **params})
        if self.failure is not None:
            raise self.failure
        wanted = set(params.get("uuids") or ())
        scoped = params.get("tenant_namespaces")
        records = [
            _entity_record(node)
            for node in self.stored.values()
            if node.uuid in wanted and (scoped is None or node.group_id in scoped)
        ]
        return records, None, None


def _entity_record(node):
    """The record keys ``graphiti_core.nodes.get_entity_node_from_record`` reads."""
    return {
        "uuid": node.uuid,
        "name": node.name,
        "name_embedding": node.name_embedding,
        "group_id": node.group_id,
        "labels": list(node.labels or []),
        "created_at": node.created_at,
        "summary": node.summary,
        "attributes": dict(node.attributes or {}),
    }


def _spy_report_read(monkeypatch) -> list[tuple[str, str, list]]:
    """Capture the reads the resolution policy reports to the candidate capture."""
    import menhir.infrastructure.graphiti_resolution_policy as resolution_policy

    calls: list[tuple[str, str, list]] = []

    def _record(kind, key, items=()):
        calls.append((kind, key, list(items)))

    monkeypatch.setattr(resolution_policy, "report_read", _record)
    return calls


def _hooks() -> dict:
    return {
        "node_pre_resolution_hook": MenhirNodePreResolutionHook(),
        "candidate_filter_hook": MenhirCandidateFilterHook(),
    }


@pytest.fixture
def receipt_with_bound_self():
    """An active receipt whose self binding already succeeded, as the resolver would find it."""
    try:
        ctx = _declared(episode_uuid="ep-1")
        receipt = begin_extraction_receipt("ep-1", "body", self_identity=ctx)
        nodes = [_node("rand-1", "I")]
        receipt.self_bind_result = bind_canonical_self(nodes, [], {}, ctx)
        yield receipt, nodes
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
def test_bound_self_is_visible_to_the_resolver(receipt_with_bound_self):
    receipt, _ = receipt_with_bound_self
    assert receipt.self_bind_result.bound is True
    assert _pre_resolved_self_uuid() == self_uuid_for_namespace("default")


def _declared(
    namespace: str = "default",
    episode_uuid: str = "ep",
    subject_node_uuid: str = "rand-1",
):
    """Promote trusted turn evidence onto the exact in-memory subject node."""
    return declare_self_subject(
        self_context_for_pending_episode(
            source="manual",
            namespace=namespace,
            source_kind="manual",
            episode_uuid=episode_uuid,
        ),
        subject_node_uuid=subject_node_uuid,
    )


@pytest.mark.unit
def test_no_bound_self_means_no_pre_resolution():
    """Ordinary episodes must be entirely unaffected: nothing pre-resolved, nothing skipped."""
    try:
        begin_extraction_receipt("ep-2", "body")
        assert _pre_resolved_self_uuid() is None
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
def test_no_receipt_at_all_means_no_pre_resolution():
    """Paths that never begin a receipt (legacy ingest, direct graphiti use) must not break."""
    clear_extraction_receipt()
    assert _pre_resolved_self_uuid() is None


async def _resolve(monkeypatch, nodes) -> tuple[list[list[str]], list[object], object]:
    """Drive the fork resolver with the Menhir hooks, spying on the two paths a proven self
    must never enter."""
    import graphiti_core.utils.maintenance.node_operations as node_operations

    searched: list[list[str]] = []
    llm_calls: list[object] = []

    async def _collect(
        clients,
        extracted_nodes,
        existing_nodes_override=None,
        identity_properties=None,
        entity_types=None,
        trace=None,
    ):
        searched.append([n.name for n in extracted_nodes])
        return [[] for _ in extracted_nodes]

    async def _resolve_with_llm(nodes_, indexes, state, *args, **kwargs):
        llm_calls.append(state.unresolved_indices)

    monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)
    monkeypatch.setattr(node_operations, "_resolve_with_llm", _resolve_with_llm)

    # A driver that reports the canonical node as absent: this is the first self episode in the
    # namespace. The resolver refuses to run without one, because an unreadable canonical node is
    # never evidence that it does not exist.
    resolved, uuid_map, _pairs = await node_operations.resolve_extracted_nodes(
        SimpleNamespace(llm_client=object(), driver=_EntityReadDriver()), nodes, **_hooks()
    )
    return searched, llm_calls, (resolved, uuid_map)


@pytest.mark.unit
async def test_proven_self_triggers_no_candidate_search_and_no_dedup_llm(monkeypatch):
    """The load-bearing assertion. Asserting only the resulting uuid would pass even while the
    fragmenting search still ran, so assert the calls themselves do not happen."""
    ctx = _declared()
    try:
        receipt = begin_extraction_receipt("ep", "body", self_identity=ctx)
        nodes = [_node("rand-1", "I"), _node("rand-2", "Rachel")]
        receipt.self_bind_result = bind_canonical_self(nodes, [], {}, ctx)
        assert receipt.self_bind_result.bound

        searched, llm_calls, (resolved, uuid_map) = await _resolve(monkeypatch, nodes)

        assert searched, "candidate collection was never invoked at all"
        assert "I" not in searched[0], "the proven self was submitted to candidate search"
        assert "Rachel" in searched[0], "the ordinary entity must still be searched"
        assert llm_calls == [], "an LLM was asked to decide the human's identity"

        canonical = self_uuid_for_namespace("default")
        assert uuid_map[canonical] == canonical
        assert any(getattr(n, "uuid", None) == canonical for n in resolved if n is not None)
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
async def test_ordinary_entities_still_reach_candidate_search(monkeypatch):
    """The bypass must be surgical: with no proven self, every node is searched as before."""
    try:
        begin_extraction_receipt("ep", "body")
        nodes = [_node("a", "user"), _node("b", "Rachel")]

        searched, _llm, _out = await _resolve(monkeypatch, nodes)

        assert sorted(searched[0]) == ["Rachel", "user"]
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
async def test_undeclared_node_cannot_reuse_canonical_self_through_ordinary_dedup(monkeypatch):
    """A retained name-shaped `user` node is not allowed to regain authority as a candidate."""
    import graphiti_core.utils.maintenance.node_operations as node_operations

    canonical = self_uuid_for_namespace("default")
    canonical_candidate = _node(canonical, "user")
    canonical_candidate.attributes = {"is_self": False, "entity_role": " SELF "}
    ordinary_candidate = _node("ordinary-user", "user")
    seen_candidate_uuids: list[str] = []

    async def _collect(
        clients,
        extracted_nodes,
        existing_nodes_override=None,
        identity_properties=None,
        entity_types=None,
        trace=None,
    ):
        return [[canonical_candidate, ordinary_candidate] for _ in extracted_nodes]

    original_build_indexes = node_operations.build_candidate_indexes

    def _capture_indexes(candidates):
        seen_candidate_uuids.extend(str(candidate.uuid) for candidate in candidates)
        return original_build_indexes(candidates)

    monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)
    monkeypatch.setattr(node_operations, "build_candidate_indexes", _capture_indexes)

    identity = self_context_for_pending_episode(
        source="manual", namespace="default", episode_uuid="ep"
    )
    try:
        begin_extraction_receipt(
            "ep", "body", self_identity=identity, self_bind_mode=SelfBindMode.ENFORCE
        )
        resolved, uuid_map, _pairs = await node_operations.resolve_extracted_nodes(
            SimpleNamespace(llm_client=object(), driver=object()),
            [_node("extracted-user", "user")],
            **_hooks(),
        )
    finally:
        clear_extraction_receipt()

    assert canonical not in seen_candidate_uuids
    assert "ordinary-user" in seen_candidate_uuids
    assert all(getattr(node, "uuid", None) != canonical for node in resolved if node is not None)
    assert canonical not in uuid_map.values()


@pytest.mark.unit
@pytest.mark.parametrize("mode", [SelfBindMode.OFF, SelfBindMode.OBSERVE])
async def test_non_enforce_modes_do_not_filter_canonical_candidates(monkeypatch, mode):
    """OFF preserves old resolution and OBSERVE measures without changing ingest."""
    import graphiti_core.utils.maintenance.node_operations as node_operations

    canonical = self_uuid_for_namespace("default")
    canonical_candidate = _node(canonical, "user")
    canonical_candidate.attributes = {"is_self": True, "entity_role": "self"}
    seen_candidate_uuids: list[str] = []

    async def _collect(
        clients,
        extracted_nodes,
        existing_nodes_override=None,
        identity_properties=None,
        entity_types=None,
        trace=None,
    ):
        return [[canonical_candidate] for _ in extracted_nodes]

    original_build_indexes = node_operations.build_candidate_indexes

    def _capture_indexes(candidates):
        seen_candidate_uuids.extend(str(candidate.uuid) for candidate in candidates)
        return original_build_indexes(candidates)

    monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)
    monkeypatch.setattr(node_operations, "build_candidate_indexes", _capture_indexes)

    identity = self_context_for_pending_episode(
        source="manual", namespace="default", episode_uuid="ep"
    )
    try:
        begin_extraction_receipt("ep", "body", self_identity=identity, self_bind_mode=mode)
        await node_operations.resolve_extracted_nodes(
            SimpleNamespace(llm_client=object(), driver=object()),
            [_node("extracted-user", "user")],
            **_hooks(),
        )
    finally:
        clear_extraction_receipt()

    assert canonical in seen_candidate_uuids


@pytest.mark.unit
async def test_enforce_refuses_undeclared_extracted_node_with_canonical_identity(monkeypatch):
    """A producer cannot bypass the declaration contract by pre-stamping the node itself."""
    import graphiti_core.utils.maintenance.node_operations as node_operations

    canonical = self_uuid_for_namespace("default")
    extracted = _node(canonical, "user")
    extracted.attributes = {"is_self": True, "entity_role": "self"}
    candidate_search_called = False

    async def _collect(
        clients,
        extracted_nodes,
        existing_nodes_override=None,
        identity_properties=None,
        entity_types=None,
        trace=None,
    ):
        nonlocal candidate_search_called
        candidate_search_called = True
        return [[] for _ in extracted_nodes]

    monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)

    identity = self_context_for_pending_episode(
        source="manual", namespace="default", episode_uuid="ep"
    )
    try:
        begin_extraction_receipt(
            "ep", "body", self_identity=identity, self_bind_mode=SelfBindMode.ENFORCE
        )
        with pytest.raises(RuntimeError, match="undeclared extracted node"):
            await node_operations.resolve_extracted_nodes(
                SimpleNamespace(llm_client=object(), driver=object()),
                [extracted],
                **_hooks(),
            )
    finally:
        clear_extraction_receipt()

    assert candidate_search_called is False


@pytest.mark.unit
async def test_existing_canonical_node_is_preserved_not_overwritten(monkeypatch):
    """Graphiti persists a resolved node with `SET n = $entity_data`, which REPLACES the property
    map. Committing the freshly extracted object would wipe the canonical node's is_self,
    entity_role, namespace, user_flagged, provenance and accumulated summary on every subsequent
    self episode -- silently destroying the identity this change exists to protect.
    """
    import graphiti_core.utils.maintenance.node_operations as node_operations

    ctx = _declared()
    canonical = self_uuid_for_namespace("default")
    try:
        receipt = begin_extraction_receipt("ep", "body", self_identity=ctx)
        nodes = [_node("rand-1", "I")]
        receipt.self_bind_result = bind_canonical_self(nodes, [], {}, ctx)

        stored = _node(canonical, "I")
        stored.summary = "accumulated summary the extraction does not have"
        stored.attributes = {"is_self": True, "entity_role": "self", "user_flagged": True}
        driver = _EntityReadDriver(stored)

        async def _collect(
            clients,
            extracted_nodes,
            existing_nodes_override=None,
            identity_properties=None,
            entity_types=None,
            trace=None,
        ):
            return [[] for _ in extracted_nodes]

        monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)

        resolved, uuid_map, _pairs = await node_operations.resolve_extracted_nodes(
            SimpleNamespace(llm_client=object(), driver=driver), nodes, **_hooks()
        )

        committed = resolved[0]
        assert committed == stored, "the hook committed the extraction over the stored node"
        assert committed.attributes["is_self"] is True
        assert committed.attributes["user_flagged"] is True
        assert committed.summary.startswith("accumulated")
        assert uuid_map[canonical] == canonical
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
async def test_first_self_episode_creates_the_canonical_node(monkeypatch):
    """With nothing stored yet, the extracted node IS the canonical node and must be created."""
    import graphiti_core.utils.maintenance.node_operations as node_operations

    ctx = _declared()
    try:
        receipt = begin_extraction_receipt("ep", "body", self_identity=ctx)
        nodes = [_node("rand-1", "I")]
        receipt.self_bind_result = bind_canonical_self(nodes, [], {}, ctx)

        async def _collect(
            clients,
            extracted_nodes,
            existing_nodes_override=None,
            identity_properties=None,
            entity_types=None,
            trace=None,
        ):
            return [[] for _ in extracted_nodes]

        monkeypatch.setattr(node_operations, "collect_candidate_nodes", _collect)

        resolved, _uuid_map, _pairs = await node_operations.resolve_extracted_nodes(
            SimpleNamespace(llm_client=object(), driver=_EntityReadDriver()), nodes, **_hooks()
        )
        assert resolved[0] is nodes[0]
        assert resolved[0].uuid == self_uuid_for_namespace("default")
    finally:
        clear_extraction_receipt()


@pytest.mark.unit
async def test_transient_read_failure_does_not_degrade_to_a_sparse_overwrite(monkeypatch):
    """REVIEW P1. Graphiti replaces the stored property map on save, so treating a driver or
    database failure as "node absent" would let a later successful write erase the canonical
    node's markers, provenance, flags and summary. An operational failure must surface -- the
    episode is retryable; a silent overwrite is not recoverable.
    """
    reads = _spy_report_read(monkeypatch)
    driver = _EntityReadDriver(failure=ConnectionError("neo4j unavailable"))
    extracted = _node("x", "user")

    with pytest.raises(ConnectionError):
        await _existing_canonical_node(SimpleNamespace(driver=driver), extracted, None)

    # No fallback path ran: the extracted node was not stamped and no read was reported.
    assert extracted.attributes == {}
    assert reads == []


@pytest.mark.unit
async def test_absent_node_still_falls_back_to_creating_it(monkeypatch):
    reads = _spy_report_read(monkeypatch)
    extracted = _node("x", "user")
    got = await _existing_canonical_node(
        SimpleNamespace(driver=_EntityReadDriver()), extracted, None
    )
    assert got is extracted
    assert reads == [("canonical_self_lookup", "x", [])]


@pytest.mark.unit
async def test_first_canonical_node_carries_its_markers():
    """REVIEW P2. The generic ingest metadata stamp supplies neither marker, so without this the
    FIRST canonical node in a namespace is created without is_self/entity_role -- invisible to
    every reader that identifies the human structurally (fork detection, census, migration)."""
    ctx = _declared("proj-a", "e")
    extracted = _node("x", "user")
    got = await _existing_canonical_node(
        SimpleNamespace(driver=_EntityReadDriver()), extracted, ctx
    )

    assert got.attributes["is_self"] is True
    assert got.attributes["entity_role"] == "self"
    assert got.attributes["namespace"] == "proj-a"


@pytest.mark.unit
async def test_existing_node_is_not_restamped(monkeypatch):
    """A stored node already carries its markers; the hook must return it untouched."""
    reads = _spy_report_read(monkeypatch)
    canonical = self_uuid_for_namespace("default")
    stored = _node(canonical, "user")
    stored.attributes = {"is_self": True, "entity_role": "self", "user_flagged": True}
    ctx = _declared("default", "e")
    stored.group_id = namespace_to_group_id(ctx.namespace)

    got = await _existing_canonical_node(
        SimpleNamespace(driver=_EntityReadDriver(stored)), _node(canonical, "user"), ctx
    )
    assert got == stored
    assert got.attributes["user_flagged"] is True
    assert reads == [("canonical_self_lookup", canonical, [got])]


@pytest.mark.unit
async def test_legacy_unmarked_node_at_the_canonical_uuid_still_resolves():
    """Graphs written before the canonical-node preservation fix can hold the self node with its
    property map replaced and no markers. It sits at the namespace's canonical uuid, which is the
    other accepted proof, so it must keep resolving."""
    ctx = _declared("proj-a", "e")
    stored = _node(ctx.self_uuid, "user")
    stored.group_id = namespace_to_group_id(ctx.namespace)
    stored.attributes = {}

    got = await _existing_canonical_node(
        SimpleNamespace(driver=_EntityReadDriver(stored)), _node(ctx.self_uuid, "user"), ctx
    )
    assert got == stored


@pytest.mark.unit
async def test_stored_node_without_identity_or_markers_is_refused():
    """S1 W42: a stored node is never returned unchecked. Without an identity there is no
    namespace to verify; without markers (or the canonical uuid) it is not the human."""
    ctx = _declared("proj-a", "e")
    stored = _node("not-the-canonical-uuid", "user")
    stored.group_id = namespace_to_group_id(ctx.namespace)
    stored.attributes = {}
    driver = _EntityReadDriver(stored)
    extracted = _node("not-the-canonical-uuid", "user")

    with pytest.raises(RuntimeError, match="requires the active self identity"):
        await _existing_canonical_node(SimpleNamespace(driver=driver), extracted, None)
    with pytest.raises(RuntimeError, match="no canonical-self marker"):
        await _existing_canonical_node(SimpleNamespace(driver=driver), extracted, ctx)


@pytest.mark.unit
async def test_existing_canonical_node_from_another_group_is_refused():
    canonical = self_uuid_for_namespace("proj-a")
    stored = _node(canonical, "user")
    stored.group_id = "proj-b"
    driver = _EntityReadDriver(stored)

    # The fake driver honours tenant_namespaces: a read scoped to the caller's group ("proj-a")
    # cannot see this row, so a wrongly group-scoped resolver read would report the node absent,
    # stamp the extracted node and never raise below.
    scoped, _, _ = await driver.execute_query(
        "MATCH (n:Entity) RETURN n",
        routing_="r",
        uuids=[canonical],
        tenant_namespaces=["proj-a"],
    )
    assert scoped == []

    with pytest.raises(
        RuntimeError, match=r"belongs to physical group 'proj-b', expected 'proj-a'"
    ):
        await _existing_canonical_node(
            SimpleNamespace(driver=driver), stored, _declared("proj-a", "e")
        )
    assert "tenant_namespaces" not in driver.queries[-1]


@pytest.mark.unit
async def test_a_missing_driver_is_not_evidence_that_the_node_is_absent():
    """REVIEW P2. An absent driver is an operational invariant failure. Substituting the sparse
    extracted node would let graphiti's replacing save erase the stored canonical node -- the same
    defect as swallowing a transient read error, reached through a different door."""
    with pytest.raises(RuntimeError):
        await _existing_canonical_node(SimpleNamespace(driver=None), _node("x", "I"), None)


@pytest.mark.online
async def test_existing_canonical_node_round_trips_through_real_bulk_persistence(test_neo4j_repo):
    """A second declared episode must survive Graphiti's actual bulk-persistence path."""
    import os

    import graphiti_core.utils.maintenance.node_operations as node_operations
    from graphiti_core.driver.neo4j_driver import Neo4jDriver
    from graphiti_core.utils.bulk_utils import add_nodes_and_edges_bulk

    canonical = self_uuid_for_namespace("default")
    driver = Neo4jDriver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
        os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        database=os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j"),
    )

    # This is the valid shape created by ensure_self_entity: canonical and marked, but with no
    # name_embedding. The resolver must preserve it, and Graphiti's authoritative bulk writer must
    # make it save-ready without an extra resolver-side database read.
    test_neo4j_repo.execute(
        """
        MERGE (n:Entity {uuid: $uuid})
        SET n.name = 'account owner',
            n.group_id = '',
            n.created_at = datetime(),
            n.summary = 'state that must survive replacement persistence',
            n.is_self = true,
            n.entity_role = 'self',
            n.namespace = 'default',
            n.user_flagged = true
        """,
        params={"uuid": canonical},
    )

    class _Embedder:
        def __init__(self):
            self.inputs: list[list[str]] = []

        async def create(self, input_data):
            self.inputs.append(list(input_data))
            return [0.25, 0.5, 0.75]

    embedder = _Embedder()

    try:
        ctx = _declared(episode_uuid="ep-live", subject_node_uuid="fresh-self")
        extracted = _node("fresh-self", "the account owner")
        extracted.name_embedding = [0.9, 0.8, 0.7]
        receipt = begin_extraction_receipt(
            "ep-live", "body", self_identity=ctx, self_bind_mode=SelfBindMode.ENFORCE
        )
        receipt.self_bind_result = bind_canonical_self([extracted], [], {}, ctx)

        resolved, uuid_map, _pairs = await node_operations.resolve_extracted_nodes(
            SimpleNamespace(llm_client=object(), driver=driver, embedder=embedder),
            [extracted],
            **_hooks(),
        )
        hydrated = resolved[0]
        assert hydrated is not None
        assert hydrated.uuid == canonical
        assert hydrated.summary == "state that must survive replacement persistence"
        assert hydrated.attributes["user_flagged"] is True
        assert uuid_map[canonical] == canonical

        await add_nodes_and_edges_bulk(driver, [], [], [hydrated], [], embedder)
        assert embedder.inputs == [["account owner"]]
    finally:
        clear_extraction_receipt()
        await driver.close()

    rows = test_neo4j_repo.execute(
        """
        MATCH (n:Entity {uuid: $uuid})
        RETURN count(n) AS node_count,
               n.summary AS summary,
               n.is_self AS is_self,
               n.entity_role AS entity_role,
               n.user_flagged AS user_flagged,
               n.name_embedding AS name_embedding
        """,
        params={"uuid": canonical},
    )
    assert len(rows) == 1
    assert rows[0]["node_count"] == 1
    assert rows[0]["summary"] == "state that must survive replacement persistence"
    assert rows[0]["is_self"] is True
    assert rows[0]["entity_role"] == "self"
    assert rows[0]["user_flagged"] is True
    assert list(rows[0]["name_embedding"]) == [0.25, 0.5, 0.75]
