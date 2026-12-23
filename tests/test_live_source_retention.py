from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain import legacy_snapshot as ls
from menhir.domain import merge_eligibility as me
from menhir.domain.retention import (
    destructive_retention_allowed_cypher,
    same_tenant_cypher,
    source_retention_protected_cypher,
)
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.consolidation_queries_core import (
    harmful_automatic_mutation_allowed_cypher,
    lifecycle_mutation_protection_cypher,
)
from menhir.infrastructure.correlation_queries import CorrelationRepository
from menhir.infrastructure.episode_stamping import EpisodeStampingRepository
from menhir.services.unmerge_coordinator import UnmergeCoordinator


pytestmark = pytest.mark.unit


class CaptureNeo4j:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        return self.responses.pop(0) if self.responses else []

    def execute_write(self, work: Any, **_kwargs: Any) -> Any:
        """G-copy writers (R2 CF-338) run in a transaction: the fence statements are answered
        here and every other statement is recorded and answered like ``execute``."""
        outer = self

        class _Tx:
            def execute(
                self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
            ) -> Any:
                if query.startswith("MERGE (f:EvidenceNamespaceFence"):
                    return []
                if "AS erasing_ops" in query or "AS fence_key LIMIT 1" in query:
                    return [{"fence_key": "default", "epoch": 0, "erasing_ops": 0, "marked": []}]
                if "AS flagged" in query:
                    return [{"flagged": 0}]
                return outer.execute(query, params)

        return work(_Tx())


def test_retention_predicate_is_live_and_tenant_consistent() -> None:
    predicate = source_retention_protected_cypher("entity", native=False)
    assert (
        "MATCH (retention_source:Episodic)-[:RETENTION_SOURCE]->(entity)" in predicate
    )
    assert "coalesce(retention_source.user_flagged, false)" in predicate
    assert same_tenant_cypher("retention_source", "entity") in predicate
    assert (
        "coalesce(entity.user_flagged, false) = false"
        in destructive_retention_allowed_cypher("entity", native=False)
    )


def test_record_retention_sources_is_scoped_idempotent_and_skips_structure() -> None:
    neo4j = CaptureNeo4j([[{"source_valid": True, "linked": 2, "invalid_entity_uuids": []}]])
    repo = EpisodeStampingRepository()
    repo.neo4j = neo4j

    linked = repo.record_retention_sources(
        source_episode_uuid="episode-1",
        entity_uuids=["entity-1", "entity-1", "entity-2"],
        namespace="project-a",
    )

    assert linked == 2
    query, params = neo4j.calls[0]
    assert "MERGE (source)-[retention:RETENTION_SOURCE]->(entity)" in query
    assert "SET retention.direct = true" in query
    assert "entity.structure_role IS NULL" in query
    assert "$tenant_namespaces" in query
    assert params["entity_uuids"] == ["entity-1", "entity-2"]
    assert params["tenant_namespaces"] == ["project-a"]


def test_record_retention_sources_empty_input_is_noop() -> None:
    neo4j = CaptureNeo4j()
    repo = EpisodeStampingRepository()
    repo.neo4j = neo4j
    assert (
        repo.record_retention_sources(
            source_episode_uuid="episode-1", entity_uuids=[], namespace="default"
        )
        == 0
    )
    assert neo4j.calls == []


@pytest.mark.parametrize(
    ("source_episode_uuid", "entity_uuids"),
    [("", ["entity-1"]), ("episode-1", [""])],
)
def test_record_retention_sources_rejects_empty_identity(
    source_episode_uuid: str, entity_uuids: list[str]
) -> None:
    repo = EpisodeStampingRepository()
    repo.neo4j = CaptureNeo4j()

    with pytest.raises(ValueError, match="nonempty source and entity UUIDs"):
        repo.record_retention_sources(
            source_episode_uuid=source_episode_uuid,
            entity_uuids=entity_uuids,
            namespace="default",
        )


@pytest.mark.parametrize(
    "result",
    [
        {"source_valid": False, "linked": 0, "invalid_entity_uuids": []},
        {"source_valid": True, "linked": 1, "invalid_entity_uuids": ["entity-2"]},
    ],
)
def test_record_retention_sources_rejects_missing_provenance(result: dict[str, Any]) -> None:
    repo = EpisodeStampingRepository()
    repo.neo4j = CaptureNeo4j([[result]])

    with pytest.raises(ValueError, match="Retention"):
        repo.record_retention_sources(
            source_episode_uuid="episode-1",
            entity_uuids=["entity-1", "entity-2"],
            namespace="default",
        )


@pytest.mark.asyncio
async def test_finalize_from_link_does_not_publish_ready_without_retention_links() -> None:
    from menhir.services.enrichment_steps import finalize_from_link
    from menhir.services.ingest_gate import IngestGate

    class MissingLinkAdapter:
        def linked_twin_artifact(self, episode_uuid: str) -> dict[str, object]:
            return {"resolved_episode_uuid": "resolved", "entity_uuids": ["entity"], "edge_uuids": []}

        def update_episode_processing(self, *_: object, **__: object) -> bool:
            return True

        def stamp_ingest_metadata(self, **_: object) -> SimpleNamespace:
            return SimpleNamespace(nodes_touched=1, edges_touched=0)

        def record_retention_sources(self, **_: object) -> int:
            raise ValueError("Retention provenance missing for 1 extracted entities")

        def mark_episode_ready(self, **_: object) -> bool:
            raise AssertionError("READY must not publish without retention provenance")

    ctx = SimpleNamespace(
        graph_adapter=MissingLinkAdapter(),
        episode_uuid="source",
        claimed={"name": "source", "namespace": "default", "resolved_episode_uuid": "resolved"},
        worker_id="worker",
        ingest_gate=IngestGate(1),
        claim_fence=None,
        gate_fence=None,
        processing_steps_total=5,
        settings_record_revisions=False,
        lifecycle_service=None,
        llm=None,
    )
    with pytest.raises(ValueError, match="Retention provenance missing"):
        await finalize_from_link(ctx)


@pytest.mark.asyncio
async def test_scheduler_continues_after_incomplete_retention_provenance() -> None:
    """#906: the scheduler hands a completed link to the worker and writes nothing itself, so a
    missing retention source can no longer stall it; finalize-from-link raises on it instead
    (test_finalize_from_link_* above)."""
    from menhir.services.scheduler_tasks import retry_process_candidate

    calls: list[str] = []

    class MissingLinkAdapter:
        def linked_twin_artifact(self, episode_uuid: str) -> dict[str, object]:
            return {"resolved_episode_uuid": "resolved", "entity_uuids": ["entity"], "edge_uuids": []}

        def stamp_ingest_metadata(self, **_: object) -> SimpleNamespace:
            calls.append("stamp")
            return SimpleNamespace(nodes_touched=1, edges_touched=0)

        def record_retention_sources(self, **_: object) -> int:
            calls.append("retention")
            raise ValueError("Retention provenance missing for 1 extracted entities")

        def mark_episode_ready(self, **_: object) -> bool:
            calls.append("ready")
            raise AssertionError("READY must not publish without retention provenance")

    class Ingest:
        def __init__(self) -> None:
            self.requeued: list[str] = []

        def get_queue_depth(self) -> int:
            return 0

        def get_context_window_retry_attempts(self) -> int:
            return 6

        def get_llm_session_window_seconds(self) -> int:
            return 900

        async def requeue_failed_episode(self, episode_uuid: str) -> bool:
            self.requeued.append(episode_uuid)
            return True

    ingest = Ingest()
    result = await retry_process_candidate(
        MissingLinkAdapter(),
        ingest,
        {"uuid": "source", "name": "source", "namespace": "default"},
        max_attempts=3,
        now=datetime.now(timezone.utc),
    )
    assert result == "requeued"
    assert ingest.requeued == ["source"]
    assert calls == []


def _signals(uuid: str, *, source_protected: bool = False) -> me.NodeSignals:
    return me.NodeSignals(
        uuid=uuid,
        exists=True,
        ineligible_role=False,
        namespace="default",
        freshness="ACTIVE",
        scope="PERSISTENT",
        user_flagged=False,
        conflict_status=None,
        source_retention_protected=source_protected,
    )


def test_source_retention_vetoes_merge_preflight_and_final_mutation() -> None:
    result = me.evaluate(
        _signals("survivor"), _signals("absorbed", source_protected=True)
    )
    assert result.allowed is False
    assert result.reason_code == me.SOURCE_RETENTION_PROTECTED
    predicate = me.mutable_eligibility_cypher(native=False)
    assert predicate.count("RETENTION_SOURCE") == 2


def test_only_harmful_lifecycle_paths_inherit_source_retention() -> None:
    neo4j = CaptureNeo4j(
        [
            [{"updated": 1}],
            [{"updated": 1}],
            [{"promoted_uuids": ["entity-1"]}],
            [{"newly_demoted_uuids": ["entity-1"]}],
        ]
    )
    repo = ConsolidationRepository(neo4j)

    assert repo.compress_node("entity-1", "summary", read_content="body", min_days_since_accessed=7.0, read_epoch=0) is True
    assert repo.complete_rehydration("entity-1", "content", read_summary="s", read_base=None, read_epoch=0) is True
    assert repo.promote_to_persistent(["entity-1"]) == ["entity-1"]
    assert repo.set_demote_ttl(["entity-1"], 7) == ["entity-1"]

    compress_query, rehydrate_query, promote_query, ttl_query = [
        q for q, _ in neo4j.calls
    ]
    assert "RETENTION_SOURCE" in compress_query
    assert "RETENTION_SOURCE" in ttl_query
    # Rehydrate/promote embed the memory_retired exclusion (mentions RETENTION_SOURCE only to define derived retirement), not the harmful guard.
    lifecycle_protection = " ".join(lifecycle_mutation_protection_cypher("n").split())
    harmful_allowed = " ".join(harmful_automatic_mutation_allowed_cypher("n").split())
    assert lifecycle_protection in " ".join(rehydrate_query.split())
    assert lifecycle_protection in " ".join(promote_query.split())
    assert harmful_allowed not in " ".join(rehydrate_query.split())
    assert harmful_allowed not in " ".join(promote_query.split())
    assert len(neo4j.calls) == 4


def test_explicit_delete_does_not_inherit_automatic_retention_guard() -> None:
    neo4j = CaptureNeo4j([[{"deleted_uuids": []}], [{"deleted_uuids": []}]])
    repo = ConsolidationRepository(neo4j)

    repo.delete_entities_returning_uuids(["entity-1"])
    repo.delete_entities_returning_uuids(
        ["entity-1"], require_scope="SESSION", protect_retention=True
    )

    explicit_query, automatic_query = [query for query, _ in neo4j.calls]
    assert "RETENTION_SOURCE" not in explicit_query
    assert "RETENTION_SOURCE" in automatic_query


def test_unmerge_plan_removes_only_retention_support_added_by_merge() -> None:
    coordinator = object.__new__(UnmergeCoordinator)
    absorbed = {
        "labels": ["Entity"],
        "properties": {"uuid": "absorbed"},
        "relationships": [
            {
                "type": "RETENTION_SOURCE",
                "direction": "in",
                "peer_uuid": "shared",
                "properties": {},
            },
            {
                "type": "RETENTION_SOURCE",
                "direction": "in",
                "peer_uuid": "absorbed-only",
                "properties": {},
            },
        ],
    }
    survivor = {
        "properties": {"uuid": "survivor"},
        "relationships": [
            {
                "type": "RETENTION_SOURCE",
                "direction": "in",
                "peer_uuid": "shared",
                "properties": {},
            },
        ],
    }

    plan = coordinator._build_restore_plan(survivor, absorbed)
    assert plan["rebound_retention_sources"] == ["absorbed-only"]


def test_legacy_retention_source_round_trip_metadata() -> None:
    entry = {
        "retention_sources": ["shared", "absorbed-only"],
        "survivor_retention_sources_before": ["shared"],
    }
    assert ls.absorbed_retention_sources(entry) == ["shared", "absorbed-only"]
    assert ls.rebound_retention_sources(entry) == ["absorbed-only"]


def test_merge_queries_expand_tenant_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    eligibility_rows = [
        {
            "uuid": uuid,
            "ineligible_role": False,
            "namespace": "default",
            "freshness": "ACTIVE",
            "scope": "PERSISTENT",
            "user_flagged": False,
            "source_retention_protected": False,
            "conflict_status": None,
        }
        for uuid in ("survivor", "absorbed")
    ]
    snapshot_row = {
        "uuid": "absorbed",
        "name": "absorbed",
        "source": "unit-test",
        "source_confidence": 0.5,
        "relationships": [],
        "mentioned_by_episodes": [],
        "survivor_episodes_before": [],
        "retention_sources": [],
        "survivor_retention_sources_before": [],
        "survivor_source": "unit-test",
        "survivor_source_confidence": 0.5,
    }
    neo4j = CaptureNeo4j(
        [
            eligibility_rows,
            [snapshot_row],
            [{"deleted": 1, "merge_namespace": "default"}],
        ]
    )
    monkeypatch.setattr(
        "menhir.infrastructure.telemetry.record_merge", lambda **_: None
    )

    result = CorrelationRepository(neo4j).merge_entity(
        "survivor", "absorbed", similarity=0.99, read_epoch=0
    )

    assert result["merged"] == 1
    snapshot_query = neo4j.calls[1][0]
    mutation_query = neo4j.calls[2][0]
    assert "__ABSORBED_RETENTION_TENANT__" not in snapshot_query + mutation_query
    assert "__SURVIVOR_RETENTION_TENANT__" not in snapshot_query
    assert "retention_source.namespace" in snapshot_query
    assert "retention_source.namespace" in mutation_query


def test_restore_query_expands_retention_tenant_guard() -> None:
    neo4j = CaptureNeo4j([[{"out_restored": 0}]])
    repo = CorrelationRepository(neo4j)

    result = repo.restore_merge_snapshot(
        survivor_uuid="survivor",
        absorbed_uuid="absorbed",
        absorbed_labels=["Entity"],
        absorbed_properties={"uuid": "absorbed"},
        out_rels=[],
        in_rels=[],
        survivor_properties={},
        rebound_episodes=[],
        rebound_retention_sources=["source"],
        operation_id="op-1",
        read_epoch=0,
        anchor_uuids=[],
    )

    assert result["restored"] == 1
    query = neo4j.calls[0][0]
    assert "__RETENTION_SOURCE_TENANT__" not in query
    assert "source.namespace" in query
