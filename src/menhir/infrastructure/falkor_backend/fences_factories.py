"""Publish/erasure fences and repository factory accessors.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.correlation_queries import CorrelationRepository
    from menhir.infrastructure.episode_repository import EpisodeRepository
    from menhir.infrastructure.memory_queries import MemoryQueryRepository
    from menhir.infrastructure.structure_queries import StructureGraphWriter
    from menhir.infrastructure.temporal_repository import TemporalRepository
    from menhir.infrastructure.tool_event_repository import ToolEventRepository
    from menhir.infrastructure.view_repository import ViewRepository
    from menhir.infrastructure.erasure_fence import ErasureFenceRepository
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.graph_repository_contracts import (
    TypedAssertionRepositoryContract,
)
from menhir.infrastructure.graph_telemetry import graph_operations

#: How long the pre-extraction check waits for a publish that holds the namespace lock.
_UNDO_CHECK_WAIT_S = 5.0


class FencesFactoriesMixin:
    """Publish/erasure fences and repository factory accessors."""

    def close(self) -> None:
        self._store.close()

    def scheduler_projection_lifecycle(self) -> ProjectionLifecycle:
        return self.projection_lifecycle()

    def client_read_timeout_seconds(self) -> float | None:
        # Embedded Falkor does not get a Neo4j server-provided socket deadline.
        return None

    def read_gate_fence(self, namespace_key: str) -> GateFence:
        from menhir.infrastructure.publish_fence import read_gate_fence

        return read_gate_fence(self._store, namespace_key)

    def check_publish_fence(self, claim: ClaimFence, gate: GateFence | None) -> None:
        from menhir.infrastructure.falkor import FalkorLiteRepository, finish_namespace_undos
        from menhir.infrastructure.publish_fence import FenceLost, check_fence, claim_lock_key

        store = self._store
        if isinstance(store, FalkorLiteRepository):
            # #1347: an earlier publish in this namespace that is not yet undone blocks this one;
            # finish it (or refuse) before the paid extraction rather than only at publish.
            reason = finish_namespace_undos(
                store, claim_lock_key(store, claim, error=FenceLost), wait_s=_UNDO_CHECK_WAIT_S
            )
            if reason is not None:
                raise FenceLost(reason)
        check_fence(store, claim, gate)

    def run_publish_fenced[T](
        self, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], T]
    ) -> T:
        from menhir.infrastructure.publish_fence import run_fenced_call

        return run_fenced_call(self._store, claim, gate, call)

    def requeue_fenced(self, claim: ClaimFence, reason: str) -> bool:
        from menhir.infrastructure.publish_fence import requeue_fenced

        return requeue_fenced(self._store, claim, reason)

    def erasure_fence(self) -> ErasureFenceRepository:
        from menhir.infrastructure.erasure_fence import ErasureFenceRepository

        store = self._store
        if not callable(getattr(store, "execute_write", None)):
            raise GraphOperationNotImplemented(self.name, "erasure_fence")
        return ErasureFenceRepository(store)

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Find real entities linked to an episode or its admission turn, including its twin."""
        rows = self._fetch_linked_entity_rows(episode_uuid)
        return [
            {"uuid": str(row["uuid"]), "name": str(row.get("name") or "")}
            for row in rows
            if row.get("uuid") and not (row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"))
        ]

    def find_cross_linked_semantic_entities(
        self, structural_uuids: list[str], *, namespace: str | None = None,
    ) -> list[str]:
        from menhir.infrastructure.structural_anchoring import (
            find_cross_linked_semantic_entities,
        )

        return find_cross_linked_semantic_entities(self._store, structural_uuids, namespace=namespace)

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        from menhir.infrastructure.evidence_lifecycle_schema import ensure_evidence_lifecycle_schema

        return ensure_evidence_lifecycle_schema(self._store)

    def begin_structure_scan(self, claim: Any) -> int:
        from menhir.infrastructure.structure_write_fence import issue_structure_scan_generation

        return issue_structure_scan_generation(self._store, claim)

    def memory_queries(self, *, vector_catalog: Any = None) -> MemoryQueryRepository:
        from menhir.infrastructure.memory_queries import MemoryQueryRepository

        return MemoryQueryRepository(self._store, vector_catalog=vector_catalog, backend=self)

    def episodes(self) -> EpisodeRepository:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store, _backend=self)

    def correlations(self) -> CorrelationRepository:
        from menhir.infrastructure.correlation_queries import CorrelationRepository

        return CorrelationRepository(self._store)

    def structure(self) -> StructureGraphWriter:
        from menhir.infrastructure.structure_queries import StructureGraphWriter

        return StructureGraphWriter(self._store, _backend=self)

    def temporal(self) -> TemporalRepository:
        from menhir.infrastructure.temporal_repository import TemporalRepository

        return TemporalRepository(self._store)

    def views(self, *, extensions: Any = None) -> ViewRepository:
        from menhir.infrastructure.view_repository import build_view_repository

        return build_view_repository(self._store, extensions=extensions)

    def tool_events(self) -> ToolEventRepository:
        from menhir.infrastructure.tool_event_repository import ToolEventRepository

        return ToolEventRepository(self._store, backend=self)

    def typed_assertions(self) -> TypedAssertionRepositoryContract:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorTypedAssertionRepairRepository,
        )
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        repairs = FalkorTypedAssertionRepairRepository(self._store)

        @graph_operations("typed_assertions")
        class _FalkorTypedAssertionRepository(TypedAssertionRepository):
            def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]:
                return repairs.orphaned_subject_uuids(limit=limit)

            def orphaned_assertions(
                self, *, namespaces: list[str] | None = None, limit: int = 200
            ) -> list[dict[str, Any]]:
                return repairs.orphaned_assertions(namespaces=namespaces, limit=limit)

        return _FalkorTypedAssertionRepository(self._store)
