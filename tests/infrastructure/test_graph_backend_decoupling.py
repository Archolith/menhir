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
