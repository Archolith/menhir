"""Offline contract recordings and benign recall timing cases for R3."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from menhir.domain.temporal import RecallTemporalContext
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.falkor_backend._consolidation_cypher_gates import _create_bridges_for_removed_falkor
from menhir.infrastructure.falkor_backend import _consolidation_cypher_resolve as falkor_resolve
from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import create_related_to_edge_falkor
from menhir.infrastructure.falkor_backend.reads_provenance import ReadsProvenanceMixin
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.neo4j_backend.pending_reads import PendingReadMixin
from menhir.services.correlation_service import CorrelationService
from menhir.services.recall_support_adjacency import RecallAdjacencyMixin


class _Recorder:
    def execute(self, query, *, params):
        self.query = query
        self.params = params
        return []


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
@pytest.mark.parametrize(("namespace", "owners"), [("project", ["project"]), ("", ["default", ""]), (None, None)])
def test_adjacency_read_has_scoped_relationship_and_one_orientation(dialect, namespace, owners):
    store = _Recorder()

    class _Query(MemoryQueryRepository):
        @property
        def _dialect(self):
            return dialect

    _Query(store).fetch_adjacency_pairs(["alpha", "beta"], namespace=namespace)
    assert store.params["tenant_namespaces"] == owners
    assert store.params["candidate_uuids"] == ["alpha", "beta"]
    # A legacy link with no stamp of its own counts only between same-silo endpoints.
    assert store.params["default_silo_spellings"]
    assert "OR (r.namespace IS NULL AND r.group_id IS NULL" in store.query
    assert "$default_silo_spellings" in store.query
    assert "toString(a.uuid) < toString(b.uuid)" in store.query
    assert "WITH DISTINCT a, b, r" in store.query
    for name in ("a", "b", "r"):
        assert f"{name}.namespace IS NOT NULL OR {name}.group_id IS NOT NULL" in store.query
        assert f"{name}.rederive_pending" in store.query
        assert f"subject_uuid: {name}.uuid" in store.query
    assert "a.memory_retired" in store.query and "b.memory_retired" in store.query
    assert "AND NOT coalesce(r.memory_retired, false)" in store.query
    assert "coalesce(size(_efa.erasing_ops), 0) = 0" in store.query
    assert "coalesce(size(_efb.erasing_ops), 0) = 0" in store.query
    assert "OPTIONAL MATCH (_efr:EvidenceNamespaceFence)" in store.query
    assert "_efr.namespace_key = CASE WHEN trim(toString(coalesce(r.namespace, r.group_id, '')))" in store.query
    assert "AND (r.namespace IS NOT NULL OR r.group_id IS NOT NULL)" in store.query
    assert "coalesce(size(_efr.erasing_ops), 0) = 0" in store.query
    for stamp in ("valid_at", "created_at", "invalid_at", "expired_at"):
        assert f"toString(r.{stamp}) AS {stamp}" in store.query
    assert ("NOT EXISTS" in store.query) is not dialect.native


@pytest.mark.parametrize("reader", [PendingReadMixin, ReadsProvenanceMixin])
def test_provenance_query_preserves_positive_owner_and_lifecycle_contract(reader):
    store = _Recorder()
    backend = SimpleNamespace(_store=store)
    assert reader.fetch_candidate_provenance(backend, ["alpha"], namespace="project") == []
    q = store.query
    assert store.params["tenant_namespaces"] == ["project"]
    assert store.params["default_silo_spellings"] == ["default", ""]
    assert "subject_uuid: n.uuid" in q
    for v in ("n", "epi", "q", "t", "ev"):
        assert f"{v}.rederive_pending" in q
    for v in ("epi", "q", "t", "ev"):
        assert f"AND NOT coalesce({v}.memory_retired, false)" in q
    assert "t.namespace IN $default_silo_spellings" in q
    assert "ev.artifact_id = n.artifact_id" in q
    assert "WHEN receipt_inactive OR _receipt_marker IS NOT NULL THEN null" in q
    assert "WHEN (episode_projected OR projection_turn_id IS NOT NULL)" in q
    assert "AND (turn_missing OR _turn_marker IS NOT NULL" in q
    assert "ELSE episode_source" in q
    assert "WHEN _evidence_marker IS NULL THEN evidence_kind END" in q
    assert "AS evidence_node_kinds" in q and "AS episode_sources" in q


@pytest.mark.parametrize("reader", [PendingReadMixin, ReadsProvenanceMixin])
def test_optional_provenance_marker_joins_use_projected_scalar_keys(reader):
    store = _Recorder()
    backend = SimpleNamespace(_store=store)
    reader.fetch_candidate_provenance(backend, ["alpha"], namespace="project")
    q = store.query
    # Across WITH, a missing record becomes a nullable scalar used by the marker join.
    for node_key, scalar, marker in (
        ("epi.uuid", "episode_uuid", "_epi_marker"),
        ("q.uuid", "receipt_uuid", "_receipt_marker"),
        ("t.turn_id", "turn_marker_id", "_turn_marker"),
        ("ev.uuid", "evidence_uuid", "_evidence_marker"),
    ):
        join = f"OPTIONAL MATCH ({marker}:ErasureMarker) WHERE {marker}.subject_uuid = {scalar}"
        assert q.index(f"{node_key} AS {scalar}") < q.index(join)
        assert f"subject_uuid: {node_key}" not in q
    assert "CASE WHEN _epi_marker IS NULL THEN episode_uuid END AS episode_uuid" in q
    assert "q.resolved_episode_uuid = episode_uuid" in q
    assert "t.turn_id = projection_turn_id" in q


@pytest.mark.parametrize("backend", ["neo4j", "falkor"])
@pytest.mark.parametrize(("scope", "aliases"), [
    ("project", ["project"]), ("", ["default", ""]), (None, []), (" project ", []),
])
def test_normal_correlation_writer_binds_scope_only_on_create(backend, scope, aliases):
    class _NormalWriteRecorder(_Recorder):
        def execute(self, query, *, params):
            super().execute(query, params=params)
            return [{"edge_type": "correlation"}]

    store = _NormalWriteRecorder()
    if backend == "neo4j":
        result = CorrelationRepository(store).create_related_to_edge(
            "ordinary-b", "ordinary-a", similarity=0.75, write_namespace=scope,
        )
    else:
        result = create_related_to_edge_falkor(
            store, "ordinary-b", "ordinary-a", similarity=0.75,
            source="correlation-detected", write_namespace=scope,
        )
    assert result
    assert (store.params["low_uuid"], store.params["high_uuid"]) == ("ordinary-a", "ordinary-b")
    assert store.params["edge_write_namespaces"] == aliases
    assert store.params["edge_write_namespace"] == (scope if aliases else "")
    before, on_create = store.query.split("ON CREATE SET", 1)
    if backend == "falkor":
        assert "OPTIONAL MATCH (a)-[e:RELATES_TO {type: 'correlation'}]-(b)" in before
        assert before.index("count(e) AS existing_count") < before.index("WHERE existing_count = 0")
    assert "r.namespace =" not in before
    assert "r.namespace = CASE WHEN" in on_create
    for owner in ("a", "b"):
        assert f"{owner}.namespace IN $edge_write_namespaces" in on_create
        assert f"{owner}.group_id IN $edge_write_namespaces" in on_create


@pytest.mark.parametrize("backend", ["neo4j", "falkor"])
def test_normal_bridge_writer_binds_all_three_owners(backend):
    class _NormalWriteRecorder(_Recorder):
        def execute(self, query, *, params):
            super().execute(query, params=params)
            if "RETURN count(r) AS c" in query:
                return [{"c": 0}]
            return [{"total_edges_bridged": 1, "uuid": "new-bridge"}]

    store = _NormalWriteRecorder()
    if backend == "neo4j":
        repo = ConsolidationRepository(store)
        assert repo.bridge_edges_for_nodes(["former"], namespace="project") == 1
        removed = "n"
        assert "ON CREATE SET" in store.query
    else:
        count, _created, _hub = _create_bridges_for_removed_falkor(
            store, "former", ["ordinary-a", "ordinary-b"],
            max_bridge_neighbours=10, write_namespace="project",
        )
        assert count == 1
        removed = "removed"
    assert "r.namespace = CASE WHEN" in store.query
    assert store.params["edge_write_namespaces"] == ["project"]
    for owner in (removed, "a", "b"):
        assert f"{owner}.namespace IN $edge_write_namespaces" in store.query
        assert f"{owner}.group_id IN $edge_write_namespaces" in store.query


@pytest.mark.parametrize("namespace", ["project", None])
def test_falkor_conflict_resolve_binds_owner_in_atomic_bridge_create(monkeypatch, namespace):
    members = [
        {"uuid": name, "content": name, "fence_key": "project", "scope": "PERSISTENT"}
        for name in ("incumbent", "former")
    ]

    class _ConflictRecorder(_Recorder):
        def execute(self, query, params=None):
            super().execute(query, params=params)
            if "AS can_bridge" in query:
                return [{"can_apply": True, "removed_uuids": ["former"], "edges_bridged": 1}]
            return members

    store = _ConflictRecorder()
    monkeypatch.setattr(falkor_resolve, "execute_copy_fenced", lambda repo, *args, **kwargs: args[-1](repo))
    monkeypatch.setattr(
        falkor_resolve, "_eligible_bridge_neighbors_falkor", lambda *a, **kw: ["alpha", "beta"],
    )
    result = falkor_resolve.resolve_conflict_group_falkor(
        store, "ordinary-conflict", "replace", keep_uuid="incumbent", namespace=namespace,
        summary_sha256_fn=lambda _: "", overlap_fn=lambda *_: 0.0, refused_exc_cls=RuntimeError,
    )
    assert result["bridged_edges"] == 1
    assert store.params["edge_write_namespaces"] == ([namespace] if namespace else [])
    before, create = store.query.split("CREATE (a)-[:RELATES_TO", 1)
    if namespace:
        assert "[x IN rem_list WHERE x.uuid = bridge.source] AS bridge_owners" in before
        assert "CASE WHEN size(bridge_owners) = 1 THEN head(bridge_owners) END AS bridge_owner" in before
        for participant in ("bridge_owner", "a", "b"):
            assert f"{participant}.namespace IN $edge_write_namespaces" in create
            assert f"{participant}.group_id IN $edge_write_namespaces" in create
    else:
        assert "bridge_owner" not in store.query
        assert "namespace: CASE" not in create


@pytest.mark.asyncio
async def test_correlation_discovery_threads_only_independently_supplied_write_scope():
    class _NormalWriteRecorder(_Recorder):
        def execute(self, query, *, params=None):
            if params is None:  # the erase fence read: no fences
                return []
            if "ids" in params:
                return [{"id": value, "key": "project"} for value in params["ids"]]
            super().execute(query, params=params)
            return [{"edge_type": "correlation"}]

    async def same_project_neighbor(_query, **options):
        assert options["group_ids"] == ["project"]
        return [("ordinary-b", "Nearby document", 0.75)]

    store = _NormalWriteRecorder()
    service = CorrelationService(
        CorrelationRepository(store), SimpleNamespace(search_scored=same_project_neighbor),
    )
    await service.check_correlation("ordinary-a", "Document", namespace="project")
    assert store.params["edge_write_namespaces"] == []
    await service.check_correlation(
        "ordinary-a", "Document", namespace="project", write_namespace="project",
    )
    assert store.params["edge_write_namespaces"] == ["project"]


@pytest.mark.asyncio
async def test_adjacency_uses_same_captured_clock_and_historical_knowledge():
    anchor = {"source": "alpha", "target": "beta", "weight": 2.0, "edge_uuid": "edge",
              "valid_at": "2026-01-01", "created_at": "2026-01-01",
              "invalid_at": "2026-02-01", "expired_at": "2026-02-03"}
    adapter = SimpleNamespace(fetch_adjacency_pairs=lambda *_, **__: [anchor])
    svc = SimpleNamespace(graph_adapter=adapter)
    now = datetime(2026, 3, 1, tzinfo=UTC)
    current = RecallTemporalContext.capture(now=now)
    previous = RecallTemporalContext.capture("2026-02-02", now=now, knowledge_only=True)
    assert await RecallAdjacencyMixin._compute_adjacency(
        svc, ["alpha", "beta"], temporal=current,
    ) == ({}, {})
    assert await RecallAdjacencyMixin._compute_adjacency(
        svc, ["alpha", "beta"], temporal=previous,
    ) == ({"alpha": 1.0, "beta": 1.0}, {("alpha", "beta"): ["edge"]})
