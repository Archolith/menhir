"""Self-contained FalkorDBLite backend package (zero Neo4j driver/Cypher imports)."""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_backend import GraphBackend


class FalkorBackend(GraphBackend):
    """Concrete ``GraphBackend`` producing self-contained FalkorDBLite repositories."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "falkor"

    @property
    def store(self) -> Any:
        return self._store

    def todos(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository

        return FalkorTodoRepository(self._store)

    def artifacts(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorArtifactRepository,
        )

        return FalkorArtifactRepository(self._store)

    def work_artifacts(self) -> Any:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorWorkArtifactRepository,
        )

        return FalkorWorkArtifactRepository(self._store)

    def personal_memory(self) -> Any:
        from menhir.infrastructure.falkor_backend.misc import FalkorPersonalMemoryRepository

        return FalkorPersonalMemoryRepository(self._store)

    def candidates(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorCandidateRepository,
        )

        return FalkorCandidateRepository(self._store)

    def verifiers(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorVerifierRepository,
        )

        return FalkorVerifierRepository(self._store)

    def reversion(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorReversionRepository,
        )

        return FalkorReversionRepository(self._store)

    def episode_maintenance(self) -> Any:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorEpisodeMaintenanceRepository,
        )

        return FalkorEpisodeMaintenanceRepository(self._store)

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        return self.episode_maintenance().erasure_derived_preview(erased_uuids, twin_found=twin_found)

    def typed_assertion_repairs(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorTypedAssertionRepairRepository,
        )

        return FalkorTypedAssertionRepairRepository(self._store)

    def view_projection_repairs(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorViewProjectionRepairRepository,
        )

        return FalkorViewProjectionRepairRepository(self._store)

    def project_identity_bindings(self) -> Any:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorProjectIdentityBindingRepository,
        )

        return FalkorProjectIdentityBindingRepository(self._store)

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorEvidencePublicationIntentRepository,
        )

        return FalkorEvidencePublicationIntentRepository(
            repo=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> Any:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorCountDecisionRepository,
        )

        return FalkorCountDecisionRepository(self._store)

    def turn_evidence(self) -> Any:
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            FalkorTurnEvidenceRepository,
        )

        return FalkorTurnEvidenceRepository(self._store)

    def build_reports(self) -> Any:
        from menhir.infrastructure.falkor_backend.turn_evidence import FalkorBuildReportQueries

        return FalkorBuildReportQueries(self._store)

    def consolidation(self) -> Any:
        from menhir.infrastructure.falkor_backend.consolidation import (
            FalkorConsolidationRepository,
        )

        return FalkorConsolidationRepository(self._store)

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any:
        from menhir.infrastructure.falkor_backend.projection_lifecycle import (
            FalkorProjectionLifecycleRepository,
        )

        return FalkorProjectionLifecycleRepository(
            self._store, commit_timeout_s=commit_timeout_s
        )

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            read_snapshot_receipts_falkor,
        )

        return read_snapshot_receipts_falkor(
            self._store,
            namespaces,
            max_embedding_failures=max_embedding_failures,
            embedding_model=embedding_model,
        )

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        from menhir.infrastructure.falkor_backend.misc import (
            resolve_structural_entities_falkor,
        )

        return resolve_structural_entities_falkor(
            self._store, project, file_paths, limit=limit
        )

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.falkor_backend.misc import create_anchor_edges_falkor

        return create_anchor_edges_falkor(
            self._store,
            memory_uuid,
            structural_uuids,
            confidence=confidence,
            source=source,
            max_edges=max_edges,
        )
