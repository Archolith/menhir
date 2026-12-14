"""Repository factory methods.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from menhir.infrastructure.graph_repository_contracts import (
    ArtifactRepositoryContract,
    BuildReportQueriesContract,
    CandidateRepositoryContract,
    ConsolidationRepositoryContract,
    CountDecisionRepositoryContract,
    EpisodeMaintenanceRepositoryContract,
    EvidencePublicationIntentRepositoryContract,
    PerceptionReversionRepositoryContract,
    PersonalMemoryRepositoryContract,
    ProjectIdentityBindingRepositoryContract,
    TodoRepositoryContract,
    TurnEvidenceRepositoryContract,
    TypedAssertionRepairRepositoryContract,
    VerifierRepositoryContract,
    ViewProjectionRepairRepositoryContract,
    WorkArtifactRepositoryContract,
)

if TYPE_CHECKING:
    from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle

class FactoriesMixin:
    """Repository factory methods."""

    def todos(self) -> TodoRepositoryContract:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository

        return FalkorTodoRepository(self._store)

    def artifacts(self) -> ArtifactRepositoryContract:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorArtifactRepository,
        )

        return FalkorArtifactRepository(self._store)

    def work_artifacts(self) -> WorkArtifactRepositoryContract:
        from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
            FalkorWorkArtifactRepository,
        )

        return FalkorWorkArtifactRepository(self._store)

    def personal_memory(self) -> PersonalMemoryRepositoryContract:
        from menhir.infrastructure.falkor_backend.misc import FalkorPersonalMemoryRepository

        return FalkorPersonalMemoryRepository(self._store)

    def candidates(self) -> CandidateRepositoryContract:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorCandidateRepository,
        )

        return FalkorCandidateRepository(self._store)

    def verifiers(self) -> VerifierRepositoryContract:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorVerifierRepository,
        )

        return FalkorVerifierRepository(self._store)

    def reversion(self) -> PerceptionReversionRepositoryContract:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorReversionRepository,
        )

        return FalkorReversionRepository(self._store)

    def episode_maintenance(self) -> EpisodeMaintenanceRepositoryContract:
        from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
            FalkorEpisodeMaintenanceRepository,
        )

        return FalkorEpisodeMaintenanceRepository(self._store)

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        return self.episode_maintenance().erasure_derived_preview(erased_uuids, twin_found=twin_found)

    def typed_assertion_repairs(self) -> TypedAssertionRepairRepositoryContract:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorTypedAssertionRepairRepository,
        )

        return FalkorTypedAssertionRepairRepository(self._store)

    def view_projection_repairs(self) -> ViewProjectionRepairRepositoryContract:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorViewProjectionRepairRepository,
        )

        return FalkorViewProjectionRepairRepository(self._store)

    def hosted_repositories(self) -> HostedRepositoryRegistry:
        from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry

        return HostedRepositoryRegistry(self._store)

    def project_identity_bindings(self) -> ProjectIdentityBindingRepositoryContract:
        from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
            FalkorProjectIdentityBindingRepository,
        )

        return FalkorProjectIdentityBindingRepository(self._store)

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> EvidencePublicationIntentRepositoryContract:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorEvidencePublicationIntentRepository,
        )

        return FalkorEvidencePublicationIntentRepository(
            repo=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> CountDecisionRepositoryContract:
        from menhir.infrastructure.falkor_backend.publication_and_counting import (
            FalkorCountDecisionRepository,
        )

        return FalkorCountDecisionRepository(self._store)

    def turn_evidence(self) -> TurnEvidenceRepositoryContract:
        from menhir.infrastructure.falkor_backend.turn_evidence import (
            FalkorTurnEvidenceRepository,
        )

        return FalkorTurnEvidenceRepository(self._store)

    def build_reports(self) -> BuildReportQueriesContract:
        from menhir.infrastructure.falkor_backend.turn_evidence import FalkorBuildReportQueries

        return FalkorBuildReportQueries(self._store)

    def consolidation(self) -> ConsolidationRepositoryContract:
        from menhir.infrastructure.falkor_backend.consolidation import (
            FalkorConsolidationRepository,
        )

        return FalkorConsolidationRepository(self._store)

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> ProjectionLifecycle:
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
