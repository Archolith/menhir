"""Unit tests for targeted graph adapter methods."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter, PolicyStampResult


@dataclass
class _StubNeo4jRepository:
    responses: list[list[dict[str, object]]] = field(default_factory=list)
    calls: list[dict[str, object]] = field(default_factory=list)
    orphan_read_rows: list[dict[str, object]] = field(default_factory=list)

    def execute(
        self, query: str, params: dict[str, object] | None = None, timeout_s: float | None = None
    ) -> list[dict[str, object]]:
        # ``cleanup_orphan_episodes`` reads the eligible rows with their fence key and records
        # them before deleting. Where a test supplies those rows, answer that read without
        # recording it, so calls[0] stays the mutation.
        if self.orphan_read_rows and "AS fence_key" in query:
            return self.orphan_read_rows
        self.calls.append({"query": query, "params": params or {}})
        if self.responses:
            return self.responses.pop(0)
        return []

    def execute_write(self, work: Any) -> Any:
        """G-copy transaction (R2 CF-332): the fence lock and recheck pass; other statements are
        recorded and answered like ``execute``."""
        stub = self

        class _Tx:
            def execute(self, query: str, params: dict[str, object] | None = None) -> Any:
                if query.startswith("MERGE (f:EvidenceNamespaceFence"):
                    return []
                if "AS erasing_ops" in query or "AS fence_key LIMIT 1" in query:
                    return [{"fence_key": "default", "epoch": 0, "erasing_ops": 0, "marked": []}]
                if "AS flagged" in query:
                    return [{"flagged": 0}]
                return stub.execute(query, params)

        return work(_Tx())


@pytest.mark.unit
def test_stamp_ingest_metadata_deduplicates_uuids_and_returns_counts() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            [{"nodes_touched": 1}],
            [{"nodes_touched": 1}],
            [{"edges_touched": 1}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.stamp_ingest_metadata(
        node_uuids=["episode-1", "entity-1", "entity-1"],
        edge_uuids=["rel-1", "rel-1"],
        session_id="session-1",
        user_id="user-1",
        source="unit-test",
        source_confidence=0.5,
    )

    assert result == PolicyStampResult(nodes_touched=2, edges_touched=1)
    assert len(neo4j.calls) == 3
    assert neo4j.calls[0]["params"]["uuids"] == ["episode-1", "entity-1"]
    assert "MATCH (n:Episodic)" in neo4j.calls[0]["query"]
    assert neo4j.calls[1]["params"]["uuids"] == ["episode-1", "entity-1"]
    assert "MATCH (n:Entity)" in neo4j.calls[1]["query"]
    assert "AS locked" in neo4j.calls[1]["query"]
    assert "CASE WHEN locked THEN n.session_id" in neo4j.calls[1]["query"]
    assert neo4j.calls[2]["params"]["uuids"] == ["rel-1"]


@pytest.mark.unit
def test_sync_edge_counts_recounts_all_entity_relationships() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"synced": 4}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.sync_edge_counts()

    assert result == 4
    assert neo4j.calls[0]["params"] == {}
    assert "MATCH (n:Entity)" in neo4j.calls[0]["query"]
    assert "OPTIONAL MATCH (n)-[r]-()" in neo4j.calls[0]["query"]
    assert "SET n.edge_count = edge_count" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_stamp_ingest_metadata_skips_empty_batches() -> None:
    neo4j = _StubNeo4jRepository()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.stamp_ingest_metadata(
        node_uuids=[],
        edge_uuids=[],
        session_id="session-1",
        user_id="user-1",
        source="unit-test",
        source_confidence=0.5,
    )

    assert result == PolicyStampResult(nodes_touched=0, edges_touched=0)
    assert neo4j.calls == []


@pytest.mark.unit
@pytest.mark.unit
def test_count_namespace_includes_namespace_keyed_episode_lifecycle_rows() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"total": 3}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    assert adapter.count_namespace("eval-ns", namespace="eval-ns") == 3
    query = neo4j.calls[0]["query"]
    assert "(n:Episodic AND" in query
    assert "coalesce(n.namespace, n.group_id, '')" in query
    assert "$namespace_key" in query
    assert neo4j.calls[0]["params"] == {
        "group_id": "eval-ns",
        "namespace": "eval-ns",
        "namespace_key": "eval-ns",
    }


@pytest.mark.unit
def test_count_namespace_counts_durable_event_log_in_namespace() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"total": 5}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    assert adapter.count_namespace("eval-ns", namespace="eval-ns") == 5
    query = neo4j.calls[0]["query"]
    assert "(n:TypedEventAssertion AND" in query
    assert "(n:TypedEventAssertionHead AND EXISTS {" in query
    assert "MATCH (n)-[:HAS_VERSION]->(ev:TypedEventAssertion)" in query
    assert "ev.namespace" in query and "$namespace_key" in query
    assert "ev2.namespace" in query and "<> $namespace_key" in query


_CLEAN_PROBE: dict[str, object] = {
    "structural": False,
    "is_view": False,
    "evidence_projection": False,
    "erased": False,
    "retired": False,
    "role": "unknown",
}


@pytest.mark.unit
def test_flag_memory_returns_true_when_a_node_is_updated() -> None:
    # The flag is a read-only probe over the episode pair, then one guarded write.
    neo4j = _StubNeo4jRepository(responses=[[dict(_CLEAN_PROBE)], [{"nodes_updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.flag_memory("entity-123")

    assert result is True
    assert neo4j.calls[0]["params"] == {"node_uuid": "entity-123"}
    assert "structure_role" in neo4j.calls[0]["query"]
    assert "'directory:'" in neo4j.calls[0]["query"]
    assert neo4j.calls[1]["params"] == {"node_uuid": "entity-123"}
    # Same property as before, against the pair write (x iterates the twins): the flag is set
    # and an unspecified scope leaves the stored bootstrap_scope untouched.
    assert "SET x.user_flagged = true" in neo4j.calls[1]["query"]
    assert "bootstrap_scope" not in neo4j.calls[1]["query"]


@pytest.mark.unit
def test_flag_memory_rejects_unmarked_legacy_structural_node() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{**_CLEAN_PROBE, "structural": True, "role": "legacy_project_scan"}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    with pytest.raises(ValueError, match="role=legacy_project_scan"):
        adapter.flag_memory("legacy-directory")

    assert len(neo4j.calls) == 1
    assert "'directory:'" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_unflag_memory_returns_true_when_a_node_is_updated() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"nodes_updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.unflag_memory("entity-123")

    assert result is True
    assert neo4j.calls[0]["params"] == {"node_uuid": "entity-123"}
    # Same property against the pair write: every twin (x) is unflagged and its scope cleared.
    assert "SET x.user_flagged = false" in neo4j.calls[0]["query"]
    assert "x.bootstrap_scope = null" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_flag_memory_sets_explicit_workspace_bootstrap_scope() -> None:
    neo4j = _StubNeo4jRepository(responses=[[dict(_CLEAN_PROBE)], [{"nodes_updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    assert adapter.flag_memory(
        "entity-123", bootstrap_scope="workspace:Archolith"
    )
    assert neo4j.calls[1]["params"] == {
        "node_uuid": "entity-123",
        "bootstrap_scope": "workspace:archolith",
    }
    assert "x.bootstrap_scope = $bootstrap_scope" in neo4j.calls[1]["query"]


@pytest.mark.unit
def test_unflag_memory_returns_false_when_no_node_matched() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"nodes_updated": 0}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.unflag_memory("nonexistent-uuid")

    assert result is False
    assert neo4j.calls[0]["params"] == {"node_uuid": "nonexistent-uuid"}


@pytest.mark.unit
def test_unflag_memory_returns_false_on_empty_response() -> None:
    neo4j = _StubNeo4jRepository(responses=[[]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.unflag_memory("empty-uuid")

    assert result is False


@pytest.mark.unit
def test_fetch_candidate_metadata_returns_scoring_fields() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[
            {
                "uuid": "e-1", "name": "Alice", "scope": "PERSISTENT",
                "type": "SEMANTIC", "content": "stuff", "summary": "sum",
                "last_accessed": None, "edge_count": 3,
                "sharpness": 0.5, "freshness": "ACTIVE", "user_flagged": False,
                "entity_kind": "person",
            },
        ]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_candidate_metadata(["e-1"])

    assert len(result) == 1
    assert result[0]["uuid"] == "e-1"
    assert result[0]["scope"] == "PERSISTENT"
    assert result[0]["entity_kind"] == "person"
    assert "MATCH (n:Entity)" in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"]["uuids"] == ["e-1"]
    assert "n[$belief_commit_key] AS belief_commit" in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"]["belief_commit_key"] == "belief_commit"


@pytest.mark.unit
def test_fetch_decay_candidates_returns_decay_fields() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[
            {
                "uuid": "e-1",
                "name": "Alpha",
                "content": "content",
                "summary": None,
                "scope": "PERSISTENT",
                "sharpness": 0.2,
                "edge_count": 1,
                "freshness": "ACTIVE",
                "user_flagged": False,
                "last_accessed": None,
                "created_at": None,
            }
        ]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_decay_candidates(
        "ACTIVE",
        min_days_since_accessed=30,
        max_edge_count=5,
    )

    assert len(result) == 1
    assert result[0]["uuid"] == "e-1"
    assert neo4j.calls[0]["params"]["freshness"] == "ACTIVE"
    assert neo4j.calls[0]["params"]["min_days_since_accessed"] == 30
    assert neo4j.calls[0]["params"]["max_edge_count"] == 5
    assert "n.scope = 'PERSISTENT'" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_fetch_candidate_metadata_empty_returns_empty() -> None:
    neo4j = _StubNeo4jRepository()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_candidate_metadata([])

    assert result == []
    assert neo4j.calls == []


@pytest.mark.unit
def test_fetch_adjacency_pairs_returns_connected_pairs() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[
            {"source": "a", "target": "b", "weight": 1.5, "edge_uuid": "r-1"},
        ]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_adjacency_pairs(["a", "b"])

    assert len(result) == 1
    assert result[0]["source"] == "a"
    assert result[0]["weight"] == 1.5
    # CF-247 typed this pattern deliberately: it was `-[r]-`, which made every relationship type
    # in the graph establish adjacency. The types now come from `ADJACENCY_EDGE_TYPES`.
    assert f"MATCH (a:Entity)-[r:{adjacency_edge_pattern()}]-(b:Entity)" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_fetch_adjacency_pairs_single_uuid_returns_empty() -> None:
    neo4j = _StubNeo4jRepository()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_adjacency_pairs(["a"])

    assert result == []
    assert neo4j.calls == []


@pytest.mark.unit
def test_fetch_adjacency_pairs_forwards_namespace_to_query_layer() -> None:
    # SSOT-04 regression: the adapter previously dropped namespace entirely, so
    # MemoryQueryRepository's namespace-constrained Cypher was unreachable from
    # recall's adjacency scoring even though the repository itself supported it.
    neo4j = _StubNeo4jRepository(
        responses=[[{"source": "a", "target": "b", "weight": 1.0, "edge_uuid": "r-1"}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    adapter.fetch_adjacency_pairs(["a", "b"], namespace="alpha")

    query, params = neo4j.calls[0]["query"], neo4j.calls[0]["params"]
    assert "coalesce(a.namespace, a.group_id, '') IN $tenant_namespaces" in query
    assert "coalesce(b.namespace, b.group_id, '') IN $tenant_namespaces" in query
    assert params["tenant_namespaces"] == ["alpha"]


@pytest.mark.unit
def test_touch_retrieved_nodes_returns_count() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"touched": 2}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.touch_retrieved_nodes(["e-1", "e-2"])

    assert result == 2
    assert "SET n.last_accessed = datetime()" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_touch_retrieved_nodes_empty_returns_zero() -> None:
    neo4j = _StubNeo4jRepository()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.touch_retrieved_nodes([])

    assert result == 0
    assert neo4j.calls == []


@pytest.mark.unit
def test_fetch_flagged_memories_filters_to_user_flagged_rows() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"uuid": "e-1", "user_flagged": True}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_flagged_memories(limit=7)

    assert len(result) == 1
    assert result[0]["uuid"] == "e-1"
    assert "coalesce(n.user_flagged, false) = true" in neo4j.calls[0]["query"]
    assert "n.bootstrap_scope IN $allowed_scopes" in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"]["limit"] == 7
    assert neo4j.calls[0]["params"]["allowed_scopes"] == ["general"]


@pytest.mark.unit
def test_fetch_flagged_memory_bootstrap_version_hashes_sorted_uuids() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"uuids": ["z-uuid", "a-uuid"]}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    version = adapter.fetch_flagged_memory_bootstrap_version()

    assert version.startswith("general:2:")
    assert len(version.rsplit(":", 1)[1]) == 16
    assert "collect(n.uuid) AS uuids" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_fetch_recent_memories_excludes_structure_and_scopes_namespace() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"uuid": "semantic-1"}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    rows = adapter.fetch_recent_memories(limit=4, namespace="archolith")

    assert rows == [{"uuid": "semantic-1"}]
    query = neo4j.calls[0]["query"]
    assert "WHERE (n:Entity OR n:Episodic)" in query
    assert "n.structure_role IS NULL" in query
    assert "coalesce(n.source, '') CONTAINS 'project-scan'" in query
    assert "'directory:'" in query
    assert "'file:'" in query
    assert "'project:'" in query
    assert tenant_scope_cypher("n") in query
    assert neo4j.calls[0]["params"] == {
        "limit": 4,
        **tenant_scope_params("archolith"),
    }


@pytest.mark.unit
def test_claim_pending_episode_sets_owner_and_lease() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            [{"uuid": "episode-1", "processing_state": "PENDING", "processing_attempts": 0, "processing_error": None}],
            [{"uuid": "episode-1", "processing_owner": "worker-1", "processing_lease_expires_at": "later"}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.claim_pending_episode(
        "episode-1",
        max_attempts=3,
        worker_id="worker-1",
        lease_seconds=900,
    )

    assert result is not None
    assert neo4j.calls[1]["params"]["worker_id"] == "worker-1"
    assert neo4j.calls[1]["params"]["lease_seconds"] == 900
    assert neo4j.calls[1]["params"]["context_retry_attempts"] == 3
    assert neo4j.calls[1]["params"]["context_error_markers"] == [
        "cannot truncate prompt",
        "n_keep",
        "n_ctx",
        "available context window",
        "exceeds the available context window",
        "exceeds the available context",
    ]
    assert "n.processing_owner = $worker_id" in neo4j.calls[1]["query"]
    assert "n.processing_lease_expires_at = datetime() + duration({seconds: $lease_seconds})" in neo4j.calls[1]["query"]
    assert "coalesce(toInteger(n.processing_attempts), 0) < $context_retry_attempts" in neo4j.calls[1]["query"]
    assert "ANY(" in neo4j.calls[1]["query"]


@pytest.mark.unit
def test_reset_stale_enriching_episodes_returns_reset_count() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"reset": 2}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.reset_stale_enriching_episodes(max_attempts=3)

    assert result == 2
    assert neo4j.calls[0]["params"] == {"max_attempts": 3}
    assert "n.processing_state = 'ENRICHING'" in neo4j.calls[0]["query"]
    assert "n.processing_lease_expires_at < datetime()" in neo4j.calls[0]["query"]
    assert "coalesce(toInteger(n.processing_attempts), 0) >= $max_attempts" in neo4j.calls[0]["query"]
    assert "lease_expired_reset_attempts_exhausted" in neo4j.calls[0]["query"]
    assert "n.processing_lease_expires_at IS NULL" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_reset_orphaned_enriching_episodes_returns_reset_count() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"reset": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.reset_orphaned_enriching_episodes(max_attempts=3)

    assert result == 1
    assert neo4j.calls[0]["params"] == {"max_attempts": 3}
    assert "n.processing_state = 'ENRICHING'" in neo4j.calls[0]["query"]
    assert "n.processing_owner IS NULL" in neo4j.calls[0]["query"]
    assert "orphaned_reset_attempts_exhausted" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_list_episode_processing_filters_by_state() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"uuid": "episode-1", "processing_state": "ENRICHING"}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.list_episode_processing(processing_states=["ENRICHING"], limit=10)

    assert len(result) == 1
    assert result[0]["uuid"] == "episode-1"
    assert "n.processing_state IN $states" in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"] == {"states": ["ENRICHING"], "limit": 10}


@pytest.mark.unit
def test_fetch_stale_enriching_episodes_includes_missing_leases() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"uuid": "episode-1", "processing_state": "ENRICHING"}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_stale_enriching_episodes(include_missing_lease=True, limit=20)

    assert len(result) == 1
    assert result[0]["uuid"] == "episode-1"
    assert "$include_missing_lease = true" in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"] == {"include_missing_lease": True, "limit": 20}


@pytest.mark.unit
def test_force_release_episode_lease_returns_true_when_row_released() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"released": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    released = adapter.force_release_episode_lease("episode-1", max_attempts=3)

    assert released is True
    assert neo4j.calls[0]["params"] == {"uuid": "episode-1", "max_attempts": 3}
    assert "WHERE n.processing_state = 'ENRICHING'" in neo4j.calls[0]["query"]
    assert "n.processing_substage = CASE" in neo4j.calls[0]["query"]
    assert "manual_lease_release_attempts_exhausted" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_release_worker_episode_leases_returns_count() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"released": 2}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.release_worker_episode_leases("worker-1", max_attempts=3)

    assert result == 2
    assert neo4j.calls[0]["params"] == {"worker_id": "worker-1", "max_attempts": 3}
    assert "n.processing_owner = $worker_id" in neo4j.calls[0]["query"]
    assert "worker_shutdown_release_attempts_exhausted" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_increment_episode_llm_usage_updates_attempt_and_total() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    updated = adapter.increment_episode_llm_usage(
        "episode-1",
        task_delta=2,
        phase="started",
        kind="chat",
        model="test-model",
        endpoint="chat.completions.create",
        task="memory: graphiti add_episode",
    )

    assert updated is True
    params = neo4j.calls[0]["params"]
    assert params["episode_uuid"] == "episode-1"
    assert params["task_delta"] == 2
    assert params["substage"] == "llm_request_started"
    assert params["kind"] == "chat"
    assert params["model"] == "test-model"
    assert params["endpoint"] == "chat.completions.create"
    assert params["task"] == "memory: graphiti add_episode"
    query = neo4j.calls[0]["query"]
    assert "processing_llm_tasks_attempt" in query
    assert "processing_llm_tasks_total" in query
    assert "n.processing_substage = $substage" in query


@pytest.mark.unit
def test_delete_memory_returns_true_when_node_is_deleted() -> None:
    neo4j = _StubNeo4jRepository(responses=[
        [{"namespace_keys": ["default"]}],
        [{"memory_touched": 1, "assertions_deleted": 0, "heads_deleted": 0, "repairs": []}],
    ])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.delete_memory("entity-123")

    assert result is True
    mutation = neo4j.calls[1]
    assert mutation["params"]["node_uuid"] == "entity-123"
    assert mutation["params"]["operation_id"]
    assert "ScalarProjectionRepair" in mutation["query"]
    assert "deleted_by_user" in mutation["query"]
    assert "DETACH DELETE" in mutation["query"]
    assert "ADMITTED_ON" in mutation["query"]


@pytest.mark.unit
def test_delete_memory_returns_false_when_no_node_found() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"namespace_keys": []}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.delete_memory("nonexistent")

    assert result is False


@pytest.mark.unit
def test_delete_memory_returns_true_for_a_surfaced_assertion() -> None:
    neo4j = _StubNeo4jRepository(responses=[
        [{"namespace_keys": ["ns"]}],
        [{"memory_touched": 0, "assertions_deleted": 1, "heads_deleted": 1,
          "repairs": [{"subject_uuid": "ent-1", "namespace": "ns"}]}],
        [],
    ])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    assert adapter.delete_memory("assertion-1") is True
    assert "matched_assertion.assertion_id = $node_uuid" in neo4j.calls[1]["query"]
    assert "as_of" not in neo4j.calls[1]["params"]


@pytest.mark.unit
def test_linked_twin_artifact_returns_the_linked_twin_set() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            [
                {
                    "resolved_episode_uuid": "episode-existing-1",
                    "entity_uuids": ["entity-1", "entity-2", "entity-1"],
                    "edge_uuids": ["edge-1"],
                    "namespace": "ns-1",
                    "fence_namespace_key": "ns-1",
                    "extraction_outcome": "extracted",
                    "policy_empty_reason": None,
                    "self_bound": False,
                    "completed": True,
                    "entities": [{"uuid": "entity-1", "name": "Alice", "content": None}],
                    "edges": [{"uuid": "edge-1", "name": "KNOWS", "fact": "Alice knows Bob",
                               "fact_source": None, "source_node_uuid": "entity-1",
                               "target_node_uuid": "entity-2"}],
                }
            ],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.linked_twin_artifact("pending-1")

    assert result == {
        "resolved_episode_uuid": "episode-existing-1",
        "entity_uuids": ["entity-1", "entity-2"],
        "edge_uuids": ["edge-1"],
        "episodic_edge_uuids": [],
        "namespace": "ns-1",
        "fence_namespace_key": "ns-1",
        "extraction_outcome": "extracted",
        "policy_empty_reason": None,
        "self_bound": False,
        "completed": True,
        "entity_details": {"entity-1": {"uuid": "entity-1", "name": "Alice", "content": None}},
        "edge_details": {"edge-1": {"uuid": "edge-1", "name": "KNOWS", "fact": "Alice knows Bob",
                                    "fact_source": None, "source_node_uuid": "entity-1",
                                    "target_node_uuid": "entity-2"}},
    }
    assert neo4j.calls[0]["params"] == {"episode_uuid": "pending-1"}


@pytest.mark.unit
def test_linked_twin_artifact_is_none_without_a_live_link() -> None:
    adapter = MemoryGraphAdapter(neo4j=_StubNeo4jRepository(responses=[[]]))

    assert adapter.linked_twin_artifact("pending-1") is None


@pytest.mark.unit
def test_compress_node_returns_true_when_node_updated() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.compress_node("entity-123", "short summary", read_content="body", min_days_since_accessed=7.0, read_epoch=0)

    assert result is True
    assert neo4j.calls[0]["params"]["node_uuid"] == "entity-123"
    assert neo4j.calls[0]["params"]["compressed_summary"] == "short summary"
    assert "SET n.original_content = $source_text" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_fetch_node_freshness_returns_mapping() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"uuid": "entity-123", "freshness": "COMPRESSED"}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.fetch_node_freshness(["entity-123"])

    assert result == {"entity-123": "COMPRESSED"}
    assert neo4j.calls[0]["params"]["uuids"] == ["entity-123"]
    assert "coalesce(n.freshness, 'ACTIVE')" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_complete_rehydration_returns_true_when_node_updated() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.complete_rehydration("entity-123", "merged summary", read_summary="s", read_base=None, read_epoch=0)

    assert result is True
    assert neo4j.calls[0]["params"]["node_uuid"] == "entity-123"
    assert neo4j.calls[0]["params"]["updated_content"] == "merged summary"
    assert "n.freshness = 'ACTIVE'" in neo4j.calls[0]["query"]
    assert "n.last_accessed = datetime()" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_bridge_and_delete_returns_counts() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"edges_bridged": 2, "deleted": 1, "bridge_uuids": ["b1", "b2"]}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.bridge_and_delete(
        "entity-123", min_days=30, max_edge_count=3, max_sharpness=0.1, read_type="SEMANTIC",
        read_edge_count=0, read_sharpness=0.05, read_recency="2024-01-01T00:00:00Z",
        requires_target_date=False, read_rel_count=0, read_rel_signatures=[])

    assert result == {"edges_bridged": 2, "deleted": 1, "bridge_uuids": ["b1", "b2"]}
    assert neo4j.calls[0]["params"]["node_uuid"] == "entity-123"
    assert "MERGE (a)-[r:RELATES_TO]-(b)" in neo4j.calls[0]["query"]
    assert "DETACH DELETE n" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_cleanup_orphan_episodes_excludes_flagged_rows() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"deleted": 2}]],
        orphan_read_rows=[
            {"uuid": "ep-1", "fence_key": "default"},
            {"uuid": "ep-2", "fence_key": "default"},
        ],
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.cleanup_orphan_episodes("session-1")

    assert result == 2
    assert neo4j.calls[0]["params"] == {
        "session_id": "session-1", "recorded_uuids": ["ep-1", "ep-2"]}
    assert "coalesce(n.user_flagged, false) = false" in neo4j.calls[0]["query"]
    assert "n.processing_state = 'READY'" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_increment_edge_weight_returns_true_when_an_edge_is_updated() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"edges_updated": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.increment_edge_weight("rel-123")

    assert result is True
    assert neo4j.calls[0]["params"] == {"edge_uuid": "rel-123"}
    assert "last_traversed = datetime()" in neo4j.calls[0]["query"]
    assert "ELSE 5.0" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_list_conflict_groups_applies_safe_limit_and_status_filter() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"group_id": "g-1", "created_at": "2026-03-10T00:00:00Z", "members": []}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    rows = adapter.list_conflict_groups(status="unresolved", limit=999)

    assert len(rows) == 1
    assert rows[0]["group_id"] == "g-1"
    assert neo4j.calls[0]["params"] == {
        "status": "unresolved",
        "limit": 200,
        # The canonical tenant predicate is bound on
        # every call; None is the "do not filter" value that preserves prior behavior.
        "tenant_namespaces": None,
    }
    assert "MATCH (n:Entity)" in neo4j.calls[0]["query"]
    assert "$tenant_namespaces" in neo4j.calls[0]["query"]
    assert "collect({" in neo4j.calls[0]["query"]


@pytest.mark.unit
def test_list_conflict_groups_default_scope_accepts_both_persisted_spellings() -> None:
    neo4j = _StubNeo4jRepository(responses=[[]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    adapter.list_conflict_groups(status=None, namespace="default")

    assert neo4j.calls[0]["params"]["tenant_namespaces"] == ["default", ""]
    assert (
        "coalesce(n.namespace, n.group_id, '') IN $tenant_namespaces"
        in neo4j.calls[0]["query"]
    )


@pytest.mark.unit
def test_list_conflict_pairs_wrapper_delegates_to_grouped_query() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[[{"group_id": "g-2", "created_at": "2026-03-10T00:00:00Z", "members": []}]]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    rows = adapter.list_conflict_pairs(status="unresolved", limit=5)

    assert len(rows) == 1
    assert rows[0]["group_id"] == "g-2"


@pytest.mark.unit
def test_bridge_edges_for_nodes_forwards_namespace_to_every_endpoint() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"total_edges_bridged": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.bridge_edges_for_nodes(["gone-1"], namespace="tenant_a")

    assert result == 1
    call = neo4j.calls[0]
    assert call["params"] == {
        "node_uuids": ["gone-1"],
        "tenant_namespaces": ["tenant_a"],
        "edge_write_namespace": "tenant_a",
        "edge_write_namespaces": ["tenant_a"],
    }
    for variable in ("n", "neighbor", "a", "b"):
        assert (
            f"coalesce({variable}.namespace, {variable}.group_id, '') "
            "IN $tenant_namespaces"
        ) in call["query"]


@pytest.mark.unit
def test_bridge_edges_for_node_forwards_namespace_to_every_endpoint() -> None:
    neo4j = _StubNeo4jRepository(responses=[[{"total_edges_bridged": 1}]])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.bridge_edges_for_node("gone-1", namespace="tenant_a")

    assert result == 1
    call = neo4j.calls[0]
    assert call["params"] == {
        "node_uuids": ["gone-1"],
        "tenant_namespaces": ["tenant_a"],
        "edge_write_namespace": "tenant_a",
        "edge_write_namespaces": ["tenant_a"],
    }
    for variable in ("n", "neighbor", "a", "b"):
        assert (
            f"coalesce({variable}.namespace, {variable}.group_id, '') "
            "IN $tenant_namespaces"
        ) in call["query"]


def _early_members(*members: tuple[str, str, str]) -> list[dict[str, object]]:
    """The early read: uuid, scope, name, plus the fence key and epoch."""
    return [
        {"uuid": u, "scope": scope, "name": name, "fence_key": "default", "fence_epoch": 0}
        for u, scope, name in members
    ]


def _locked_members(*members: tuple[str, str, str, str | None]) -> list[dict[str, object]]:
    """The read under the member lock: the same plus the content the absorb works from."""
    return [
        {"uuid": u, "scope": scope, "name": name, "fence_key": "default", "freshness": "ACTIVE",
         "content": content, "original_content": None, "marker": None, "absorbed_from": None}
        for u, scope, name, content in members
    ]


@pytest.mark.unit
def test_resolve_conflict_group_keep_both_clears_group_and_sets_status() -> None:
    neo4j = _StubNeo4jRepository(responses=[
        [{"locked": 3}],  # lock members
        [{"resolved": 3, "member_uuids": ["m3", "m1", "m2"]}],  # keep_both SET, reports what it changed
    ])
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "keep_both",
        resolution_status="auto-resolved",
        namespace="default",
    )

    assert result == {
        "action": "keep_both",
        "group_id": "group-1",
        "resolved": 3,
        "removed_uuid": None,
        "removed_uuids": [],
        "bridged_edges": 0,
        "member_uuids": ["m1", "m2", "m3"],
    }
    assert len(neo4j.calls) == 2
    assert "_conflict_resolve_lock" in neo4j.calls[0]["query"]
    assert neo4j.calls[1]["params"] == {
        "group_id": "group-1",
        "resolution_status": "auto-resolved",
        "tenant_namespaces": ["default", ""],
    }
    assert all("$tenant_namespaces" in call["query"] for call in neo4j.calls)
    assert all(
        call["params"]["tenant_namespaces"] == ["default", ""]
        for call in neo4j.calls
    )
    assert "n.conflict_status = $resolution_status" in neo4j.calls[1]["query"]
    assert "n.conflict_group_id = null" in neo4j.calls[1]["query"]


@pytest.mark.unit
def test_resolve_conflict_group_replace_requires_keep_uuid() -> None:
    neo4j = _StubNeo4jRepository()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    with pytest.raises(ValueError, match="requires keep_uuid"):
        adapter.resolve_conflict_group("group-1", "replace")

    assert neo4j.calls == []  # refused before any statement


@pytest.mark.unit
def test_resolve_conflict_group_replace_absorbs_content_resolves_and_bridges() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(("keep-1", "PERSISTENT", "Keep"), ("remove-1", "PERSISTENT", "Remove")),
            [{"locked": 2}],
            _locked_members(
                ("keep-1", "PERSISTENT", "Keep", "Keep text"),
                ("remove-1", "PERSISTENT", "Remove", "Removed text"),
            ),
            [{"absorbed": 1}],
            [{"removed_uuids": ["remove-1"]}],
            [{"resolved": 2}],
            [{"total_edges_bridged": 1, "skipped_hubs": []}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "replace",
        keep_uuid="keep-1",
        remove_uuid="remove-1",
        namespace="tenant_a",
    )

    assert result == {
        "action": "replace",
        "group_id": "group-1",
        "resolved": 2,
        "removed_uuid": "remove-1",
        "removed_uuids": ["remove-1"],
        "bridged_edges": 1,
        "bridge_skipped_hubs": [],
        "member_uuids": ["keep-1", "remove-1"],
    }
    assert len(neo4j.calls) == 7
    assert "_conflict_resolve_lock" in neo4j.calls[1]["query"]
    absorption_call = neo4j.calls[3]
    assert absorption_call["params"]["uuid"] == "keep-1"
    assert absorption_call["params"]["target"] == "remove-1"
    assert absorption_call["params"]["content"].startswith("Keep text")
    assert "Absorbed from superseded memory (remove-1)" in absorption_call["params"]["content"]
    assert absorption_call["params"]["content"].endswith("Removed text")
    assert absorption_call["params"]["original"] == "Keep text"
    assert "n.original_content = $original" in absorption_call["query"]
    assert "NOT $target IN coalesce(n.absorbed_from, [])" in absorption_call["query"]
    gone_call = neo4j.calls[4]
    assert gone_call["params"] == {
        "group_id": "group-1",
        "remove_uuids": ["remove-1"],
        "resolution_status": "resolved",
        "allow_promoted": False,
        "tenant_namespaces": ["tenant_a"],
    }
    for scoped_call in neo4j.calls:
        assert "$tenant_namespaces" in scoped_call["query"]
        assert scoped_call["params"]["tenant_namespaces"] == ["tenant_a"]
    bridge_call = neo4j.calls[6]
    for variable in ("n", "neighbor", "a", "b"):
        assert (
            f"coalesce({variable}.namespace, {variable}.group_id, '') "
            "IN $tenant_namespaces"
        ) in bridge_call["query"]
    assert "n.freshness = 'GONE'" in gone_call["query"]
    assert "n.conflict_status = $resolution_status" in gone_call["query"]


@pytest.mark.unit
def test_resolve_conflict_group_replace_without_remove_uuid_gones_all_non_keep() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(
                ("keep-1", "PERSISTENT", "Keep"),
                ("remove-1", "PERSISTENT", "Remove One"),
                ("remove-2", "PERSISTENT", "Remove Two"),
            ),
            [{"locked": 3}],
            _locked_members(
                ("keep-1", "PERSISTENT", "Keep", "Keep text"),
                ("remove-1", "PERSISTENT", "Remove One", "Removed text one"),
                ("remove-2", "PERSISTENT", "Remove Two", "Removed text two"),
            ),
            [{"absorbed": 1}],
            [{"absorbed": 1}],
            [{"removed_uuids": ["remove-1", "remove-2"]}],
            [{"resolved": 1}],
            [{"total_edges_bridged": 3, "skipped_hubs": []}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "replace",
        keep_uuid="keep-1",
    )

    assert result["removed_uuids"] == ["remove-1", "remove-2"]
    assert result["removed_uuid"] == "remove-1"
    assert result["bridged_edges"] == 3
    absorbs = [call for call in neo4j.calls if "count(n) AS absorbed" in call["query"]]
    assert [call["params"]["target"] for call in absorbs] == ["remove-1", "remove-2"]
    final_content = absorbs[-1]["params"]["content"]
    assert final_content.startswith("Keep text")
    assert "Removed text one" in final_content and "Removed text two" in final_content
    gone_call = next(
        call for call in neo4j.calls if "AND n.uuid IN $remove_uuids" in call["query"]
    )
    assert gone_call["params"] == {
        "group_id": "group-1",
        "remove_uuids": ["remove-1", "remove-2"],
        "resolution_status": "resolved",
        "allow_promoted": False,
        "tenant_namespaces": None,
    }


@pytest.mark.unit
def test_resolve_conflict_group_blocks_promoted_removal_by_default() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(("keep-1", "PERSISTENT", "Keep"), ("remove-1", "PROMOTED", "Pinned Fact")),
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    with pytest.raises(ValueError, match="Pinned Fact \\(remove-1\\)"):
        adapter.resolve_conflict_group(
            "group-1",
            "replace",
            keep_uuid="keep-1",
            remove_uuid="remove-1",
        )

    assert len(neo4j.calls) == 1  # the early read only; no lock, absorb or GONE ran


@pytest.mark.unit
def test_resolve_conflict_group_allows_promoted_removal_with_override() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(("keep-1", "PERSISTENT", "Keep"), ("remove-1", "PROMOTED", "Pinned Fact")),
            [{"locked": 2}],
            _locked_members(
                ("keep-1", "PERSISTENT", "Keep", "Keep text"),
                ("remove-1", "PROMOTED", "Pinned Fact", "Promoted text"),
            ),
            [{"absorbed": 1}],
            [{"removed_uuids": ["remove-1"]}],
            [{"resolved": 1}],
            [{"total_edges_bridged": 0, "skipped_hubs": []}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "replace",
        keep_uuid="keep-1",
        remove_uuid="remove-1",
        allow_promoted_removal=True,
    )

    assert result["removed_uuids"] == ["remove-1"]
    assert result["resolved"] == 1
    gone_call = next(call for call in neo4j.calls if "n.uuid IN $remove_uuids" in call["query"])
    assert gone_call["params"]["allow_promoted"] is True


@pytest.mark.unit
def test_resolve_conflict_group_discard_new_skips_absorption_on_high_overlap() -> None:
    text = "scheduler acquire uses localhost 8082 and llama endpoint"
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(("keep-1", "PERSISTENT", "Keep"), ("remove-1", "PERSISTENT", "Remove")),
            [{"locked": 2}],
            _locked_members(
                ("keep-1", "PERSISTENT", "Keep", text),
                ("remove-1", "PERSISTENT", "Remove", text),
            ),
            [{"removed_uuids": ["remove-1"]}],
            [{"resolved": 1}],
            [],
            [{"total_edges_bridged": 0, "skipped_hubs": []}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "discard_new",
        keep_uuid="keep-1",
        remove_uuid="remove-1",
        namespace="tenant_a",
    )

    assert result["action"] == "discard_new"
    assert result["removed_uuids"] == ["remove-1"]
    assert all("count(n) AS absorbed" not in call["query"] for call in neo4j.calls)
    assert all("SET n.content = $content" not in call["query"] for call in neo4j.calls)
    assert any("n.pending_review = true" in call["query"] for call in neo4j.calls)
    for scoped_call in neo4j.calls:
        assert "$tenant_namespaces" in scoped_call["query"]
        assert scoped_call["params"]["tenant_namespaces"] == ["tenant_a"]


@pytest.mark.unit
def test_resolve_conflict_group_discard_new_absorbs_on_low_overlap_and_marks_review() -> None:
    neo4j = _StubNeo4jRepository(
        responses=[
            _early_members(("keep-1", "PERSISTENT", "Keep"), ("remove-1", "PERSISTENT", "Remove")),
            [{"locked": 2}],
            _locked_members(
                ("keep-1", "PERSISTENT", "Keep", "alpha beta gamma"),
                ("remove-1", "PERSISTENT", "Remove", "different tokens only"),
            ),
            [{"absorbed": 1}],
            [{"removed_uuids": ["remove-1"]}],
            [{"resolved": 1}],
            [],
            [{"total_edges_bridged": 1, "skipped_hubs": []}],
        ]
    )
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    result = adapter.resolve_conflict_group(
        "group-1",
        "discard_new",
        keep_uuid="keep-1",
        remove_uuid="remove-1",
    )

    assert result["bridged_edges"] == 1
    absorb = next(call for call in neo4j.calls if "count(n) AS absorbed" in call["query"])
    assert absorb["params"]["content"].startswith("alpha beta gamma")
    assert absorb["params"]["content"].endswith("different tokens only")
    assert any("SET n.content = $content" in call["query"] for call in neo4j.calls)
    assert any("n.pending_review = true" in call["query"] for call in neo4j.calls)
