"""Repository factory methods.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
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
from menhir.infrastructure.graph_telemetry import graph_operations

if TYPE_CHECKING:
    from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry
    from menhir.infrastructure.project_identity_binding import BindingState


class FactoriesMixin:
    """Repository factory methods."""

    def todos(self) -> TodoRepositoryContract:
        from menhir.infrastructure.todo_repository import TodoRepository

        return TodoRepository(self._store)

    def artifacts(self) -> ArtifactRepositoryContract:
        from menhir.infrastructure.artifact_repository import ArtifactRepository

        return ArtifactRepository(self._store)

    def work_artifacts(self) -> WorkArtifactRepositoryContract:
        from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

        return WorkArtifactRepository(self._store)

    def personal_memory(self) -> PersonalMemoryRepositoryContract:
        from menhir.infrastructure.personal_memory_queries import PersonalMemoryRepository

        return PersonalMemoryRepository(self._store)

    def candidates(self) -> CandidateRepositoryContract:
        from menhir.infrastructure.candidate_repository import CandidateRepository

        return CandidateRepository(self._store)

    def verifiers(self) -> VerifierRepositoryContract:
        from menhir.infrastructure.verifier_repository import VerifierRepository

        return VerifierRepository(self._store)

    def reversion(self) -> PerceptionReversionRepositoryContract:
        from menhir.infrastructure.reversion_repository import PerceptionReversionRepository

        return PerceptionReversionRepository(self._store)

    def episode_maintenance(self) -> EpisodeMaintenanceRepositoryContract:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        repo = EpisodeRepository(self._store)

        @graph_operations("episode_maintenance")
        class _Neo4jEpisodeMaintenanceFacade:
            def reset_zero_extraction_episodes(self) -> int:
                return repo.reset_zero_extraction_episodes()

            def fetch_orphan_episode_uuids(
                self, session_id: str | None = None, *, min_age_days: int = 7
            ) -> list[str]:
                return repo.fetch_orphan_episode_uuids(session_id, min_age_days=min_age_days)

            def cleanup_orphan_episodes(
                self, session_id: str | None = None, *, min_age_days: int = 7, dry_run: bool = False
            ) -> int:
                return repo.cleanup_orphan_episodes(session_id, dry_run=dry_run, min_age_days=min_age_days)

        return _Neo4jEpisodeMaintenanceFacade()

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store).erasure_derived_preview(
            erased_uuids, twin_found=twin_found
        )

    def typed_assertion_repairs(self) -> TypedAssertionRepairRepositoryContract:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        repo = TypedAssertionRepository(self._store)

        @graph_operations("typed_assertion_repairs")
        class _Neo4jTypedAssertionRepairFacade:
            def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]:
                return repo.orphaned_subject_uuids(limit=limit)

            def orphaned_assertions(
                self, *, namespaces: list[str] | None = None, limit: int = 200
            ) -> list[dict[str, Any]]:
                return repo.orphaned_assertions(namespaces=namespaces, limit=limit)

        return _Neo4jTypedAssertionRepairFacade()

    def view_projection_repairs(self) -> ViewProjectionRepairRepositoryContract:
        from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository

        return ViewProjectionRepairRepository(self._store)

    def hosted_repositories(self) -> HostedRepositoryRegistry:
        from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry

        return HostedRepositoryRegistry(self._store)

    def project_identity_bindings(self) -> ProjectIdentityBindingRepositoryContract:
        from menhir.infrastructure.project_identity_binding import bind_project_identity

        store = self._store

        @graph_operations("project_identity_bindings")
        class _Neo4jProjectIdentityBindingFacade:
            def bind_project_identity(
                self,
                *,
                project_id: str,
                root_path: str,
                rebind: bool = False,
                resolve_conflict: bool = False,
                publication_pending: bool = False,
                repository: str | None = None,
                host: str | None = None,
            ) -> BindingState:
                return bind_project_identity(
                    store,
                    project_id=project_id,
                    root_path=root_path,
                    rebind=rebind,
                    resolve_conflict=resolve_conflict,
                    publication_pending=publication_pending,
                    repository=repository,
                    host=host,
                )

        return _Neo4jProjectIdentityBindingFacade()

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> EvidencePublicationIntentRepositoryContract:
        from menhir.infrastructure.evidence_publication_intents import (
            EvidencePublicationIntentRepository,
        )

        return EvidencePublicationIntentRepository(
            neo4j=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> CountDecisionRepositoryContract:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository

        return CountDecisionRepository(self._store)

    def turn_evidence(self) -> TurnEvidenceRepositoryContract:
        from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

        return TurnEvidenceRepository(self._store)

    def build_reports(self) -> BuildReportQueriesContract:
        from menhir.infrastructure.build_report_queries import BuildReportQueries

        return BuildReportQueries(self._store)

    def consolidation(self) -> ConsolidationRepositoryContract:
        from menhir.infrastructure.consolidation_queries import ConsolidationRepository

        return ConsolidationRepository(self._store)
