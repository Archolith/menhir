"""Verify decoupled GraphBackend routing and GraphOperationNotImplemented propagation (#1158)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.infrastructure.graph_backend import GraphBackend, GraphOperationNotImplemented
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter


@pytest.mark.online
def test_falkor_structural_anchoring_and_orphan_maintenance_routed_through_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant

    repo = FalkorLiteRepository(tmp_path / "decoupling.rdb")
    try:
        adapter = MemoryGraphAdapter(neo4j=repo)

        # 1. Seed a structural file + semantic memory and exercise anchor_semantic_to_structural
        # and StructureQueryRepository.resolve_structural_neighbors_bulk on FalkorDBLite.
        repo.execute(
            """
            CREATE (f:Entity {
                uuid: 'file-struct-1', name: 'router.py',
                structure_role: 'file', structure_project: 'menhir',
                structure_path: 'src/menhir/router.py', namespace: 'ns1'
            }),
            (m:Entity {
                uuid: 'mem-sem-1', name: 'Router design',
                scope: 'PERSISTENT', namespace: 'ns1'
            })
            """
        )
        linked = adapter.anchor_semantic_to_structural(
            ["mem-sem-1"],
            ["src/menhir/router.py"],
            project_filter=["menhir"],
            max_edges=10,
        )
        assert linked == 1

        neighbors = adapter._structure.resolve_structural_neighbors_bulk(
            ["menhir"], "src/menhir/router.py"
        )
        assert neighbors == ("menhir", ["file-struct-1"])

        # Missing-operation error must surface when backend omits structural resolution
        with monkeypatch.context() as mp:
            mp.setattr(
                type(adapter._backend),
                "resolve_structural_entities",
                GraphBackend.resolve_structural_entities,
            )
            with pytest.raises(GraphOperationNotImplemented) as exc_info:
                adapter.anchor_semantic_to_structural(
                    ["mem-sem-1"],
                    ["src/menhir/router.py"],
                    project_filter=["menhir"],
                    max_edges=10,
                )
            assert exc_info.value.backend == "falkor"
            assert exc_info.value.operation == "structural.resolve_structural_entities"

        # 2. Seed an old orphan episode and exercise fetch/cleanup/dry_run through MemoryGraphAdapter
        old_ts = encode_instant(datetime.now(UTC) - timedelta(days=14))
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: 'orphan-ep-1', scope: 'SESSION', processing_state: 'READY',
                user_flagged: false, content: '', session_id: 'sess-orph',
                created_at: $old_ts
            })
            """,
            {"old_ts": old_ts},
        )
        orphans = adapter.fetch_orphan_episode_uuids("sess-orph")
        assert orphans == ["orphan-ep-1"]
        assert adapter.cleanup_orphan_episodes("sess-orph", dry_run=True) == 1
        assert adapter.cleanup_orphan_episodes("sess-orph", dry_run=False) == 1
        assert adapter.fetch_orphan_episode_uuids("sess-orph") == []
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_graph_operation_not_implemented_propagates_through_best_effort_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Best-effort handlers in lifecycle_consolidation and enrichment_steps must not swallow GraphOperationNotImplemented."""
    from menhir.services import auto_mutation_policy as amp
    from menhir.services.enrichment_steps import _anchor_to_structural_entities
    from menhir.services.lifecycle_consolidation import LifecycleConsolidationMixin

    class _RaisingAdapter:
        def fetch_orphan_episode_uuids(self, session_id: str | None = None) -> list[str]:
            raise GraphOperationNotImplemented("stub", "episodes.fetch_orphan_episode_uuids")

        def list_structure_projects(self) -> list[dict[str, str]]:
            return [{"name": "menhir", "root_path": "/repo"}]

        def anchor_semantic_to_structural(self, *args: object, **kwargs: object) -> int:
            raise GraphOperationNotImplemented("stub", "structural.resolve_structural_entities")

    class _DummyLifecycle(LifecycleConsolidationMixin):
        def __init__(self, graph_adapter: object) -> None:
            self.graph_adapter = graph_adapter

    # 1. lifecycle_consolidation._cleanup_orphan_episodes (propose mode)
    monkeypatch.setattr(amp, "auto_delete_mode", lambda: "propose")
    svc = _DummyLifecycle(graph_adapter=_RaisingAdapter())
    with pytest.raises(GraphOperationNotImplemented) as exc_orphan:
        await svc._cleanup_orphan_episodes("sess-1")
    assert exc_orphan.value.operation == "episodes.fetch_orphan_episode_uuids"

    # 2. enrichment_steps._anchor_to_structural_entities
    ctx = SimpleNamespace(
        episode_uuid="ep-1",
        graph_adapter=_RaisingAdapter(),
    )
    with pytest.raises(GraphOperationNotImplemented) as exc_anchor:
        _anchor_to_structural_entities(ctx, ["mem-1"], "See src/menhir/router.py for details")  # type: ignore[arg-type]
    assert exc_anchor.value.operation == "structural.resolve_structural_entities"


@pytest.mark.skipif(
    __import__("sys").platform == "win32",
    reason="FalkorDBLite requires Linux",
)
def test_falkor_tool_events_overview_neighbors_and_timeline_routed_through_backend(
    tmp_path: Path,
) -> None:
    """Paths 4, 5, 6, 8 execute natively on FalkorDBLite via GraphBackend without Neo4j-only Cypher."""
    from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
    from menhir.infrastructure.tool_event_repository import ToolEventRepository

    repo = FalkorLiteRepository(tmp_path / "decoupling_paths_4568.rdb")
    try:
        adapter = MemoryGraphAdapter(neo4j=repo)
        tool_repo = ToolEventRepository(repo)

        # --- Path 8: ToolEventRepository.record_file_event (direct + unknown-project fallback) ---
        repo.execute(
            """
            CREATE (f:Entity {
                uuid: 'file-1', name: 'app.py',
                structure_role: 'file', structure_project: 'menhir',
                structure_path: 'src/menhir/app.py', namespace: 'ns1'
            })
            """
        )
        res_direct = tool_repo.record_file_event(
            path="src/menhir/app.py",
            operation="edit",
            project="menhir",
            after_hash="sha256:abc",
        )
        assert res_direct["accepted"] is True
        assert res_direct["matched"] == 1
        assert res_direct["project_fallback_used"] is False

        res_fallback = tool_repo.record_file_event(
            path="src/menhir/app.py",
            operation="edit",
            project="renamed-worktree-name",
            after_hash="sha256:def",
        )
        assert res_fallback["accepted"] is True
        assert res_fallback["matched"] == 1
        assert res_fallback["project_fallback_used"] is True

        # --- Path 5: get_session_episode_neighbors ---
        t1 = encode_instant(datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC))
        t2 = encode_instant(datetime(2026, 1, 1, 10, 1, 0, tzinfo=UTC))
        t3 = encode_instant(datetime(2026, 1, 1, 10, 2, 0, tzinfo=UTC))
        t4 = encode_instant(datetime(2026, 1, 1, 10, 3, 0, tzinfo=UTC))
        repo.execute(
            """
            CREATE (e1:Episodic {
                uuid: 'ep-1', content: 'first', source: 'user', session_id: 'sess-nb',
                processing_state: 'READY', created_at: $t1, reference_time: $t1,
                namespace: 'ns1', group_id: 'ns1', scope: 'SESSION'
            }),
            (e2:Episodic {
                uuid: 'ep-2', content: 'second', source: 'user', session_id: 'sess-nb',
                processing_state: 'READY', created_at: $t2, reference_time: $t2,
                namespace: 'ns1', group_id: 'ns1', scope: 'SESSION'
            }),
            (e3:Episodic {
                uuid: 'ep-3', content: 'third', source: 'user', session_id: 'sess-nb',
                processing_state: 'READY', created_at: $t3, reference_time: $t3,
                namespace: 'ns1', group_id: 'ns1', scope: 'SESSION'
            }),
            (e4:Episodic {
                uuid: 'ep-4', content: 'fourth', source: 'user', session_id: 'sess-nb',
                processing_state: 'READY', created_at: $t4, reference_time: $t4,
                namespace: 'ns1', group_id: 'ns1', scope: 'SESSION'
            })
            """,
            {"t1": t1, "t2": t2, "t3": t3, "t4": t4},
        )
        neighbors = adapter.get_session_episode_neighbors(
            "sess-nb", "ep-2", window=1, namespace="ns1"
        )
        assert [row["uuid"] for row in neighbors] == ["ep-1", "ep-3"]

        # --- Path 6: timeline_page & timeline_anchor ---
        repo.execute(
            """
            CREATE (s:Entity {uuid: 'subj-1', name: 'Alice', namespace: 'ns1', group_id: 'ns1'}),
            (g1:Episodic {
                uuid: 'graph-ep-1', content: 'alpha', source: 'user', session_id: 'sess-tl',
                valid_at: $t1, created_at: $t1, namespace: 'ns1', group_id: 'ns1'
            }),
            (q1:Episodic {
                uuid: 'queue-ep-1', resolved_episode_uuid: 'graph-ep-1',
                processing_state: 'READY', namespace: 'ns1', group_id: 'ns1',
                memory_retired: false
            }),
            (g2:Episodic {
                uuid: 'graph-ep-2', content: 'beta', source: 'user', session_id: 'sess-tl',
                valid_at: $t2, created_at: $t2, namespace: 'ns1', group_id: 'ns1'
            }),
            (q2:Episodic {
                uuid: 'queue-ep-2', resolved_episode_uuid: 'graph-ep-2',
                processing_state: 'READY', namespace: 'ns1', group_id: 'ns1',
                memory_retired: true
            }),
            (g1)-[:MENTIONS]->(s),
            (g2)-[:MENTIONS]->(s)
            """,
            {"t1": t1, "t2": t2},
        )
        page = adapter._memory_queries.timeline_page(
            namespace="ns1", subject_uuid="subj-1", limit=10
        )
        assert [row["uuid"] for row in page] == ["graph-ep-1", "graph-ep-2"]
        assert page[0]["memory_retired"] is False
        assert page[1]["memory_retired"] is True

        page_after = adapter._memory_queries.timeline_page(
            namespace="ns1",
            subject_uuid="subj-1",
            after=(page[0]["valid_at"], page[0]["created_at"], page[0]["uuid"]),
            limit=10,
        )
        assert [row["uuid"] for row in page_after] == ["graph-ep-2"]

        page_before = adapter._memory_queries.timeline_page(
            namespace="ns1",
            subject_uuid="subj-1",
            before=(page[1]["valid_at"], page[1]["created_at"], page[1]["uuid"]),
            limit=10,
        )
        assert [row["uuid"] for row in page_before] == ["graph-ep-1"]

        anchor_by_receipt = adapter._memory_queries.timeline_anchor(
            uuid="queue-ep-2", namespace="ns1", subject_uuid="subj-1"
        )
        assert anchor_by_receipt is not None
        assert anchor_by_receipt["uuid"] == "graph-ep-2"
        assert anchor_by_receipt["memory_retired"] is True

        # --- Path 4: fetch_memory_overview ---
        stale_ts = encode_instant(datetime.now(UTC) - timedelta(days=5))
        repo.execute(
            """
            CREATE (c1:Entity {
                uuid: 'conf-1', name: 'Conf1', namespace: 'ns1', group_id: 'ns1',
                conflict_group_id: 'cg-stale', conflict_status: 'pending_llm_review',
                conflict_pending_since: $stale_ts
            }),
            (te:TurnEvidence {turn_id: 'turn-1', namespace: 'ns1'}),
            (e1:Entity {uuid: 'adm-1', name: 'Adm1', namespace: 'ns1', group_id: 'ns1'}),
            (e1)-[:ADMITTED_ON]->(te)
            """,
            {"stale_ts": stale_ts},
        )
        overview = adapter.fetch_memory_overview(namespace="ns1")
        assert overview["total_memories"] > 0
        assert overview["entity_count"] >= 3
        assert overview["episode_count"] >= 6
        assert overview["pending_conflict_groups"] == 1
        assert overview["stale_pending_conflict_groups"] == 1
        assert overview["latest_conflict_attention_at"] is not None
        assert overview["turn_evidence_count"] == 1
        assert overview["admission_edge_count"] == 1
        assert overview["admission_provenance"] == "linked"
    finally:
        repo.close()
