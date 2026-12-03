"""Boundary errors stay visible through the application delegates."""

from types import SimpleNamespace

import pytest

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented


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


def test_missing_backend_operations_stop_before_accessing_a_store() -> None:
    from menhir.infrastructure.graph_backend import GraphBackend, build_graph_backend

    class PartialBackend(GraphBackend):
        @property
        def name(self) -> str:
            return "partial"

        @property
        def store(self) -> object:
            pytest.fail("checking for an unsupported operation must not touch the store")

    backend = PartialBackend()
    assert build_graph_backend(backend) is backend
    operations = {
        "memory_queries": backend.memory_queries,
        "structure": backend.structure,
        "lookup_entities_by_normalized_names": lambda: backend.lookup_entities_by_normalized_names("ns", ["name"]),
        "subject_export_nodes": lambda: backend.subject_export_nodes("ns"),
    }
    for name, call in operations.items():
        with pytest.raises(GraphOperationNotImplemented) as exc:
            call()
        assert exc.value.backend == "partial"
        assert exc.value.operation == name
