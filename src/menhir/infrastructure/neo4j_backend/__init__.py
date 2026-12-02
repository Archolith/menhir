"""Self-contained Neo4j backend package (zero FalkorDB imports or branches)."""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.graph_backend import GraphBackend


class Neo4jBackend(GraphBackend):
    """Concrete ``GraphBackend`` producing pure Neo4j repository implementations."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "neo4j"

    @property
    def store(self) -> Any:
        return self._store

    def todos(self) -> Any:
        from menhir.infrastructure.todo_repository import TodoRepository

        return TodoRepository(self._store)

    def artifacts(self) -> Any:
        from menhir.infrastructure.artifact_repository import ArtifactRepository

        return ArtifactRepository(self._store)

    def work_artifacts(self) -> Any:
        from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

        return WorkArtifactRepository(self._store)

    def personal_memory(self) -> Any:
        from menhir.infrastructure.personal_memory_queries import PersonalMemoryRepository

        return PersonalMemoryRepository(self._store)

    def candidates(self) -> Any:
        from menhir.infrastructure.candidate_repository import CandidateRepository

        return CandidateRepository(self._store)

    def verifiers(self) -> Any:
        from menhir.infrastructure.verifier_repository import VerifierRepository

        return VerifierRepository(self._store)

    def reversion(self) -> Any:
        from menhir.infrastructure.reversion_repository import PerceptionReversionRepository

        return PerceptionReversionRepository(self._store)

    def episode_maintenance(self) -> Any:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        repo = EpisodeRepository(self._store)

        class _Neo4jEpisodeMaintenanceFacade:
            def reset_zero_extraction_episodes(self) -> int:
                return repo.reset_zero_extraction_episodes()

            def fetch_orphan_episode_uuids(
                self, *, session_id: str | None = None, min_age_days: int = 7
            ) -> list[str]:
                return repo.fetch_orphan_episode_uuids(session_id=session_id)

            def cleanup_orphan_episodes(
                self, *, session_id: str | None = None, min_age_days: int = 7, dry_run: bool = False
            ) -> int:
                _ = min_age_days
                return repo.cleanup_orphan_episodes(session_id=session_id, dry_run=dry_run)

        return _Neo4jEpisodeMaintenanceFacade()

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        from menhir.infrastructure.episode_repository import EpisodeRepository

        return EpisodeRepository(self._store).erasure_derived_preview(
            erased_uuids, twin_found=twin_found
        )

    def typed_assertion_repairs(self) -> Any:
        from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

        repo = TypedAssertionRepository(self._store)

        class _Neo4jTypedAssertionRepairFacade:
            def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]:
                return repo.orphaned_subject_uuids(limit=limit)

            def orphaned_assertions(
                self, *, namespaces: list[str] | None = None, limit: int = 200
            ) -> list[dict[str, Any]]:
                return repo.orphaned_assertions(namespaces=namespaces, limit=limit)

        return _Neo4jTypedAssertionRepairFacade()

    def view_projection_repairs(self) -> Any:
        from menhir.infrastructure.view_projection_repair import ViewProjectionRepairRepository

        return ViewProjectionRepairRepository(self._store)

    def project_identity_bindings(self) -> Any:
        from menhir.infrastructure.project_identity_binding import bind_project_identity

        store = self._store

        class _Neo4jProjectIdentityBindingFacade:
            def bind_project_identity(
                self,
                *,
                project_id: str,
                root_path: str,
                rebind: bool = False,
                resolve_conflict: bool = False,
                repository: str | None = None,
            ) -> Any:
                return bind_project_identity(
                    store,
                    project_id=project_id,
                    root_path=root_path,
                    rebind=rebind,
                    resolve_conflict=resolve_conflict,
                    repository=repository,
                )

        return _Neo4jProjectIdentityBindingFacade()

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> Any:
        from menhir.infrastructure.evidence_publication_intents import (
            EvidencePublicationIntentRepository,
        )

        return EvidencePublicationIntentRepository(
            neo4j=self._store,
            tombstone_digests=tombstone_digests,
            artifact_manifests=artifact_manifests,
        )

    def count_decisions(self) -> Any:
        from menhir.infrastructure.count_decision_repository import CountDecisionRepository

        return CountDecisionRepository(self._store)

    def turn_evidence(self) -> Any:
        from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

        return TurnEvidenceRepository(self._store)

    def build_reports(self) -> Any:
        from menhir.infrastructure.build_report_queries import BuildReportQueries

        return BuildReportQueries(self._store)

    def consolidation(self) -> Any:
        from menhir.infrastructure.consolidation_queries import ConsolidationRepository

        return ConsolidationRepository(self._store)

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> Any:
        from menhir.infrastructure.projection_lifecycle_repository import (
            ProjectionLifecycleRepository,
        )

        if commit_timeout_s is not None:
            return ProjectionLifecycleRepository(self._store, commit_timeout_s=commit_timeout_s)
        return ProjectionLifecycleRepository(self._store)

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        from menhir.infrastructure.ingest_receipt_inventory import read_snapshot_receipts

        return read_snapshot_receipts(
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
        from menhir.infrastructure.structural_anchoring import resolve_structural_entities

        results = resolve_structural_entities(
            self._store,
            file_paths,
            project_filter=project,
        )
        return results if limit is None else results[: int(limit)]

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        from menhir.infrastructure.structural_anchoring import create_anchor_edges

        semantic_uuids = [memory_uuid] if isinstance(memory_uuid, str) else list(memory_uuid)
        return create_anchor_edges(
            self._store,
            semantic_uuids,
            structural_uuids,
            anchor_source=source,
            weight=confidence,
            max_edges=max_edges,
        )
