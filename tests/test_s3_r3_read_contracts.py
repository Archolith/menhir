"""Offline contract recordings and benign recall timing cases for R3."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from menhir.domain.temporal import RecallTemporalContext
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.falkor_backend.reads_provenance import ReadsProvenanceMixin
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.neo4j_backend.pending_reads import PendingReadMixin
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

    _Query(store).fetch_adjacency_pairs(["alpha", "beta"], ["gamma"], namespace=namespace)
    assert store.params["tenant_namespaces"] == owners
    assert store.params["candidate_uuids"] == ["alpha", "beta"]
    assert "a.uuid < b.uuid" in store.query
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


@pytest.mark.asyncio
async def test_adjacency_uses_same_captured_clock_and_historical_knowledge():
    anchor = {"source": "alpha", "target": "beta", "weight": 2.0, "edge_uuid": "edge",
              "valid_at": "2026-01-01", "created_at": "2026-01-01",
              "invalid_at": "2026-02-01", "expired_at": "2026-02-03"}
    adapter = SimpleNamespace(fetch_adjacency_pairs=lambda *_: [anchor])
    svc = SimpleNamespace(graph_adapter=adapter)
    now = datetime(2026, 3, 1, tzinfo=UTC)
    current = RecallTemporalContext.capture(now=now)
    previous = RecallTemporalContext.capture("2026-02-02", now=now, knowledge_only=True)
    assert await RecallAdjacencyMixin._compute_adjacency(
        svc, ["alpha", "beta"], None, temporal=current,
    ) == ({}, {})
    assert await RecallAdjacencyMixin._compute_adjacency(
        svc, ["alpha", "beta"], None, temporal=previous,
    ) == ({"alpha": 1.0, "beta": 1.0}, {("alpha", "beta"): ["edge"]})
