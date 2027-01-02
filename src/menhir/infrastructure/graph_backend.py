"""Named graph operations and repository factories for application callers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from menhir.config.graph_backend_config import (
    VALID_GRAPH_BACKENDS as VALID_GRAPH_BACKENDS,
    resolve_default_falkor_db_path,
    resolve_effective_backend,
)
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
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
    TypedAssertionRepositoryContract,
    VerifierRepositoryContract,
    ViewProjectionRepairRepositoryContract,
    WorkArtifactRepositoryContract,
)
from menhir.infrastructure.saga_revocation import (
    SagaOwnershipRevoked as SagaOwnershipRevoked,
)

if TYPE_CHECKING:
    from menhir.infrastructure.namespace_erase_members import NamespaceMembers
    from menhir.infrastructure.hosted_repository_registry import HostedRepositoryRegistry
    from menhir.infrastructure.correlation_queries import CorrelationRepository
    from menhir.infrastructure.episode_repository import EpisodeRepository
    from menhir.infrastructure.graph_structure_reads import GraphStructureReads
    from menhir.infrastructure.memory_queries import MemoryQueryRepository
    from menhir.infrastructure.structure_queries import StructureGraphWriter
    from menhir.infrastructure.temporal_repository import TemporalRepository
    from menhir.infrastructure.tool_event_repository import ToolEventRepository
    from menhir.infrastructure.view_repository import ViewRepository
    from menhir.domain.facet_candidate_source import FacetGraphReader
    from menhir.infrastructure.erasure_fence import ErasureFenceRepository
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.project_identity_binding import RootBinding
    from menhir.infrastructure.projection_lifecycle_types import ProjectionLifecycle
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence
    from menhir.domain.candidate_write import CandidateWrite

class GraphOperationNotImplemented(NotImplementedError):
    """The selected backend has no implementation for a named graph operation."""

    def __init__(self, backend: str, operation: str) -> None:
        self.backend = backend
        self.operation = operation
        super().__init__(f"{backend} does not implement {operation}")


class GraphBackend(ABC):
    """Abstract factory producing a cohesive, self-contained repository family for one graph engine."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short canonical backend name."""

    @property
    @abstractmethod
    def store(self) -> Any:
        """Underlying graph driver/repository handle."""

    @property
    def dialect(self) -> CypherDialect:
        """The Cypher dialect this backend's engine accepts (``dialect_for(self)``).

        Reads the backend's ``cypher_engine`` marker, so it agrees with ``name`` and with
        ``dialect_for(self.store)``; shared query code handed a backend uses this, not a second switch.
        """
        return dialect_for(self)

    def todos(self) -> TodoRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "todos")

    def artifacts(self) -> ArtifactRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "artifacts")

    def work_artifacts(self) -> WorkArtifactRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "work_artifacts")

    def personal_memory(self) -> PersonalMemoryRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "personal_memory")

    def candidates(self) -> CandidateRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "candidates")

    def verifiers(self) -> VerifierRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "verifiers")

    def reversion(self) -> PerceptionReversionRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "reversion")

    def episode_maintenance(self) -> EpisodeMaintenanceRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "episode_maintenance")

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, object]:
        """Classify derived graph data before the erasure coordinator seals the targets."""
        raise GraphOperationNotImplemented(self.name, "episodes.erasure_derived_preview")

    def close(self) -> None:
        raise GraphOperationNotImplemented(self.name, "close")

    def build_graphiti_driver(self) -> Any:
        raise GraphOperationNotImplemented(self.name, "connection.graphiti_driver")

    async def graphiti_schema_settled(self) -> None:
        """Wait until the Graphiti driver has stopped sending index commands."""
        raise GraphOperationNotImplemented(self.name, "graphiti_schema_settled")

    def prepare_runtime(self) -> None:
        """Run backend-specific recovery before starting graph writers."""
        raise GraphOperationNotImplemented(self.name, "prepare_runtime")

    def clear_old_repair_receipts(self) -> int:
        """Clear erased names and old errors left on View repair receipts; returns the count."""
        raise GraphOperationNotImplemented(self.name, "clear_old_repair_receipts")

    def scheduler_projection_lifecycle(self) -> ProjectionLifecycle:
        raise GraphOperationNotImplemented(self.name, "scheduler_projection_lifecycle")

    def embedding_dimension_health(self, expected_dim: int) -> dict[str, object]:
        raise GraphOperationNotImplemented(self.name, "embedding_dimension_health")

    def list_episodes_missing_content_embedding(
        self,
        *,
        namespace: str | None,
        model: str | None,
        after_uuid: str | None,
        ready_only: bool,
        settled_only: bool,
        max_failures: int | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Menhir queue episodes that need a content embedding (see EpisodeEmbeddingMixin)."""
        raise GraphOperationNotImplemented(self.name, "episodes.list_episodes_missing_content_embedding")

    def list_episodes_needing_reembed(
        self,
        namespaces: list[str],
        *,
        model: str,
        uuids: list[str] | None,
        after_uuid: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Settled episodes in scope whose vector is not current for ``model`` (ADR 0011 repair)."""
        raise GraphOperationNotImplemented(self.name, "episodes.list_episodes_needing_reembed")

    def reembed_scope_state(self, namespaces: list[str]) -> dict[str, dict[str, int]]:
        """Per namespace: active erasure ops and queue episodes a worker may still embed."""
        raise GraphOperationNotImplemented(self.name, "episodes.reembed_scope_state")

    @property
    def embedded(self) -> bool:
        """Whether Menhir runs the graph server itself, on this machine."""
        raise GraphOperationNotImplemented(self.name, "connection.embedded")

    def client_read_timeout_seconds(self) -> float | None:
        raise GraphOperationNotImplemented(self.name, "connection.client_read_timeout")

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        raise GraphOperationNotImplemented(self.name, "snapshot.store_identity")

    def subject_export_nodes(self, namespace: str | None) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "subject_export_nodes")

    def subject_export_relationships(self, namespace: str | None) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "subject_export_relationships")

    def erasure_fence_states(self) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "erasure_fence_states")

    def readable_ids(self, ids: list[str], *, since: Mapping[str, int] | None) -> set[str]:
        """The ids whose text may still be served; see ``withheld_memory.fetch_readable_ids``."""
        raise GraphOperationNotImplemented(self.name, "readable_ids")

    def list_merge_survivors(self) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "list_merge_survivors")

    def read_gate_fence(self, namespace_key: str) -> GateFence:
        raise GraphOperationNotImplemented(self.name, "read_gate_fence")

    def check_publish_fence(self, claim: ClaimFence, gate: GateFence | None) -> None:
        raise GraphOperationNotImplemented(self.name, "check_publish_fence")

    def run_publish_fenced[T](
        self, claim: ClaimFence, gate: GateFence | None, call: Callable[[Any], T]
    ) -> T:
        raise GraphOperationNotImplemented(self.name, "run_publish_fenced")

    def requeue_fenced(self, claim: ClaimFence, reason: str) -> bool:
        raise GraphOperationNotImplemented(self.name, "requeue_fenced")

    def erasure_fence(self) -> ErasureFenceRepository:
        raise GraphOperationNotImplemented(self.name, "erasure_fence")

    def facet_graph_reader(self, *, namespace: str | None = None) -> FacetGraphReader:
        raise GraphOperationNotImplemented(self.name, "facet_graph_reader")

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "suppressible_provenance")

    def changed_values(
        self, *, namespace: str, episode_uuids: Collection[str] = (),
        memory_uuids: Collection[str] = (), assertion_ids: Collection[str] = (),
    ) -> dict[str, list[dict[str, Any]]]:
        raise GraphOperationNotImplemented(self.name, "changed_values")

    def find_conflict_scan_candidates(
        self, *, limit: int, cursor: str | None, namespace: str
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "find_conflict_scan_candidates")

    def read_turn_evidence_roles(self, turn_ids: list[str]) -> dict[str, str]:
        raise GraphOperationNotImplemented(self.name, "read_turn_evidence_roles")

    def list_project_identity_candidates(self) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "list_project_identity_candidates")

    def lookup_project_root_binding(
        self, root_path: str, host: str | None = None
    ) -> RootBinding | None:
        raise GraphOperationNotImplemented(self.name, "lookup_project_root_binding")

    def active_project_id_for_root(self, root_path: str, host: str | None = None) -> str | None:
        raise GraphOperationNotImplemented(self.name, "active_project_id_for_root")

    def replay_source_access(self, queue_uuid: str, twin_uuid: str) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "replay_source_access")

    def replay_published_sources(self, namespace: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "replay_published_sources")

    def count_replay_erased_twins(self, namespace: str) -> int:
        raise GraphOperationNotImplemented(self.name, "count_replay_erased_twins")

    def replay_admitted_turns(self, queue_uuid: str) -> tuple[dict[str, Any], ...]:
        raise GraphOperationNotImplemented(self.name, "replay_admitted_turns")

    def extraction_candidate_names(self, namespace: str) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "extraction_candidate_names")

    def secret_scan_page(self, namespace: str, *, after: str, limit: int) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "secret_scan_page")

    def carry_verbatim_replay(self, target: GraphBackend, namespace: str) -> int:
        raise GraphOperationNotImplemented(self.name, "replay.carry_verbatim")

    def write_replay_loose_turns(self, turns: list[dict[str, Any]]) -> None:
        raise GraphOperationNotImplemented(self.name, "replay.write_loose_turns")

    def ready_replay_projections(self, uuids: list[str]) -> set[str]:
        raise GraphOperationNotImplemented(self.name, "replay.ready_projections")

    def write_replay_verbatim_episodes(self, batch: list[dict[str, Any]]) -> None:
        raise GraphOperationNotImplemented(self.name, "replay.write_verbatim_episodes")

    def replay_target_is_empty(self) -> bool:
        raise GraphOperationNotImplemented(self.name, "replay_target_is_empty")

    def replay_target_has_twin(self, twin_uuid: str, *, migrated: bool) -> bool:
        raise GraphOperationNotImplemented(self.name, "replay_target_has_twin")

    def replay_semantic_nodes(self, namespace: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "replay_semantic_nodes")

    def replay_semantic_edges(self, namespace: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "replay_semantic_edges")

    def prepare_replay_seed(
        self, episode: Mapping[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...]]:
        """Validate and encode worker replay input for this backend before resetting the queue."""
        raise GraphOperationNotImplemented(self.name, "replay.prepare_seed")

    def replay_queue_link_state(self, queue_uuid: str) -> str | None:
        raise GraphOperationNotImplemented(self.name, "replay_queue_link_state")

    def reset_incomplete_replay_episode(self, queue_uuid: str) -> None:
        raise GraphOperationNotImplemented(self.name, "reset_incomplete_replay_episode")

    def restore_replay_episode_metadata(
        self, queue_uuid: str, carried: dict[str, Any], turns: tuple[Mapping[str, Any], ...]
    ) -> None:
        raise GraphOperationNotImplemented(self.name, "restore_replay_episode_metadata")

    def read_replay_output(self, queue_uuid: str, twin_uuid: str) -> tuple[str | None, str | None]:
        raise GraphOperationNotImplemented(self.name, "read_replay_output")

    def reextract_queue_state(self, queue_uuid: str) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "reextract_queue_state")

    def reextract_run_queues(self, namespace: str, run_id: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "reextract_run_queues")

    def namespace_entity_scopes(self, namespace: str) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "namespace_entity_scopes")

    def typed_assertion_repairs(self) -> TypedAssertionRepairRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "typed_assertion_repairs")

    def view_projection_repairs(self) -> ViewProjectionRepairRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "view_projection_repairs")

    def project_identity_bindings(self) -> ProjectIdentityBindingRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "project_identity_bindings")

    def hosted_repositories(self) -> HostedRepositoryRegistry:
        raise GraphOperationNotImplemented(self.name, "hosted_repositories")

    def publication_intents(
        self,
        *,
        tombstone_digests: Any = None,
        artifact_manifests: Any = None,
    ) -> EvidencePublicationIntentRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "publication_intents")

    def count_decisions(self) -> CountDecisionRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "count_decisions")

    def turn_evidence(self) -> TurnEvidenceRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "turn_evidence")

    def build_reports(self) -> BuildReportQueriesContract:
        raise GraphOperationNotImplemented(self.name, "build_reports")

    def consolidation(self) -> ConsolidationRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "consolidation")

    def projection_lifecycle(self, *, commit_timeout_s: float | None = None) -> ProjectionLifecycle:
        raise GraphOperationNotImplemented(self.name, "projection_lifecycle")

    def read_snapshot_receipts(
        self,
        namespaces: list[str],
        *,
        max_embedding_failures: int,
        embedding_model: str | None = None,
    ) -> tuple[Any, Any]:
        raise GraphOperationNotImplemented(self.name, "read_snapshot_receipts")

    def read_graphiti_coverage(
        self,
        namespaces: list[str],
        *,
        declared_version: str,
    ) -> Any:
        raise GraphOperationNotImplemented(self.name, "read_graphiti_coverage")

    def resolve_structural_entities(
        self,
        project: str | list[str] | None,
        file_paths: list[str],
        *,
        limit: int | None = 50,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "structural.resolve_structural_entities")

    def create_anchor_edges(
        self,
        memory_uuid: str | list[str],
        structural_uuids: list[str],
        *,
        confidence: float = 0.9,
        source: str = "structural_anchoring",
        max_edges: int = 256,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.create_anchor_edges")

    def mark_structure_files_dirty(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> int:
        raise GraphOperationNotImplemented(self.name, "structural.mark_structure_files_dirty")

    def mark_structure_files_dirty_detail(
        self,
        paths: list[str],
        project: str | None,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[int, str | None]:
        matched = self.mark_structure_files_dirty(
            paths, project, op, after_hash, mtime, source_client
        )
        return matched, (project if matched > 0 else None)

    def mark_structure_files_dirty_unknown_project(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int]:
        raise GraphOperationNotImplemented(
            self.name, "structural.mark_structure_files_dirty_unknown_project"
        )

    def mark_structure_files_dirty_unknown_project_detail(
        self,
        paths: list[str],
        project: str,
        op: str,
        after_hash: str | None,
        mtime: str | None,
        source_client: str | None,
    ) -> tuple[bool, int, str | None]:
        known, matched = self.mark_structure_files_dirty_unknown_project(
            paths, project, op, after_hash, mtime, source_client
        )
        return known, matched, None

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Find one entity or episode, optionally scoped to a namespace."""
        raise GraphOperationNotImplemented(self.name, "fetch_memory_by_uuid")

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Find real entities linked to an episode or its admission turn, including its twin."""
        raise GraphOperationNotImplemented(self.name, "fetch_linked_entities_for_episode")

    def _fetch_linked_entity_rows(self, episode_uuid: str) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "episodes.fetch_linked_entities_for_episode")

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by bounded normalized name spellings."""
        raise GraphOperationNotImplemented(self.name, "lookup_entities_by_normalized_names")

    def create_related_to_edge(
        self,
        source_uuid: str,
        target_uuid: str,
        *,
        similarity: float,
        source: str = "correlation-detected",
        write_namespace: str | None = None,
    ) -> bool:
        """Create a correlation RELATES_TO edge between two same-tenant entities.

        See ``CorrelationRepository.create_related_to_edge`` for the contract.
        """
        raise GraphOperationNotImplemented(self.name, "correlations.create_related_to_edge")

    def erasure_compensation_pending(self, episode_uuid: str) -> bool:
        """True when an erased queue node still links a twin that needs erasing."""
        raise GraphOperationNotImplemented(self.name, "episodes.erasure_compensation_pending")

    def clear_erasure_compensation(self, episode_uuid: str) -> bool:
        """Clear the pending flag once the twin no longer exists."""
        raise GraphOperationNotImplemented(self.name, "episodes.clear_erasure_compensation")

    def unlinked_erased_twin_candidates(
        self, *, episode_uuid: str, name: object, since: object, tenant: str
    ) -> list[dict[str, Any]]:
        """Graphiti twins no queue node links, named like *episode_uuid*'s node and created since."""
        raise GraphOperationNotImplemented(self.name, "episodes.unlinked_erased_twin_candidates")

    def list_unlinked_erased_queue_nodes(self, limit: int) -> list[str]:
        """Erased queue nodes with no twin link that the backstop has not yet examined."""
        raise GraphOperationNotImplemented(self.name, "episodes.list_unlinked_erased_queue_nodes")

    def get_project_root_path(self, project_name: str) -> str | None:
        """Read the last scanned root. A cross-project reference alone has no root."""
        raise GraphOperationNotImplemented(self.name, "get_project_root_path")

    def get_structure_existing_names(self, project_name: str, project_id: str) -> list[str]:
        """Other structure names the identity *project_id* already owns (rename pre-check)."""
        raise GraphOperationNotImplemented(self.name, "get_structure_existing_names")

    def list_structure_projects(self) -> list[dict[str, Any]]:
        """Return all ingested structural project entities."""
        raise GraphOperationNotImplemented(self.name, "list_structure_projects")

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        raise GraphOperationNotImplemented(self.name, "list_orphan_structure_projects")

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a normalized file path, directory prefix (trailing /), or whole project."""
        raise GraphOperationNotImplemented(self.name, "query_symbols")

    def list_dirty_files(
        self, *, project: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Files currently marked dirty by a filesystem/tool event."""
        raise GraphOperationNotImplemented(self.name, "list_dirty_files")

    def stale_anchored_memories(
        self,
        *,
        project: str | None = None,
        limit: int = 200,
        namespace: str | None = None,
        memory_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "structural.stale_anchored_memories")

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        """Count SESSION-scoped episodes currently in PENDING or ENRICHING state."""
        raise GraphOperationNotImplemented(self.name, "count_pending_episodes")

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_recent_memories")

    def fetch_flagged_memories(
        self,
        limit: int = 10,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_flagged_memories")

    def fetch_flagged_pin_counts(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_flagged_pin_counts")

    def fetch_flagged_memory_bootstrap_version(
        self,
        workspace: str | None = None,
        *,
        namespace: str | None = None,
    ) -> str:
        raise GraphOperationNotImplemented(
            self.name, "queries.fetch_flagged_memory_bootstrap_version"
        )

    def search_episode_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Any = None,
        include_retired: bool = False,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.search_episode_embeddings")

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_temporal_facts")

    def fetch_profile_entity(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_profile_entity")

    def fetch_entity_kinds(
        self, uuids: list[str], namespace: str
    ) -> dict[str, str]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_entity_kinds")

    def write_approved_candidate(
        self,
        *,
        candidate_uuid: str,
        approval_token: str,
        namespace: str | None,
        subject_uuid: str,
        write: CandidateWrite,
        read_epoch: int | None,
        extra_source_uuids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Write an approved structured candidate's rows and flip it, in ONE fenced statement.

        Provided natively by each backend (design ``design-e3-approval-saga.md`` Revision 2)."""
        raise GraphOperationNotImplemented(self.name, "write_approved_candidate")

    def read_candidate_approval(
        self, *, uuid: str, namespace: str | None
    ) -> dict[str, Any] | None:
        """Read a candidate's approval state for the approval saga."""
        raise GraphOperationNotImplemented(self.name, "read_candidate_approval")

    def pending_candidate_assertion_ids(
        self, *, uuid: str, namespace: str | None
    ) -> list[str]:
        """The assertion ids a candidate's turn evidence founds that are still pending."""
        raise GraphOperationNotImplemented(self.name, "pending_candidate_assertion_ids")

    def unembedded_candidate_assertions(
        self, *, uuid: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """Approval-founded scalar assertions still missing a name embedding."""
        raise GraphOperationNotImplemented(self.name, "unembedded_candidate_assertions")

    def store_candidate_assertion_vectors(
        self, *, rows: list[dict[str, Any]], embed_version: str
    ) -> int:
        """Set missing name embeddings on rows that still match their read snapshot."""
        raise GraphOperationNotImplemented(self.name, "store_candidate_assertion_vectors")

    def claim_candidate_approval(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
    ) -> dict[str, Any] | None:
        """Claim a candidate for approval, stamping its token, tier and start time."""
        raise GraphOperationNotImplemented(self.name, "claim_candidate_approval")

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        """Mark a claimed candidate approval as failed with ``code``."""
        raise GraphOperationNotImplemented(self.name, "fail_candidate_approval")

    def claim_candidate_ingest(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str,
        tier: str,
        started_at: str,
        allowed_from: tuple[str, ...] = ("pending", "failed"),
        keep_episode_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Claim a mention-form candidate for ingest, stamping its token, tier and start time."""
        raise GraphOperationNotImplemented(self.name, "claim_candidate_ingest")

    def set_candidate_episode(
        self, *, uuid: str, namespace: str | None, token: str, episode_uuid: str
    ) -> bool:
        """Store the evidence episode uuid on a claimed candidate ingest."""
        raise GraphOperationNotImplemented(self.name, "set_candidate_episode")

    def bind_candidate_subject(
        self, *, uuid: str, namespace: str | None, token: str, subject_uuid: str
    ) -> dict[str, Any] | None:
        """Bind the resolved subject to a claimed candidate ingest."""
        raise GraphOperationNotImplemented(self.name, "bind_candidate_subject")

    def begin_candidate_reject(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str | None = None,
        stale_after_s: float = 300.0,
    ) -> dict[str, Any] | None:
        """Begin rejecting a structured candidate, returning its approval fields."""
        raise GraphOperationNotImplemented(self.name, "begin_candidate_reject")

    def abort_candidate_reject(
        self, *, uuid: str, namespace: str | None, code: str, token: str | None = None
    ) -> bool:
        """Abort a begun candidate rejection, marking it failed with ``code``."""
        raise GraphOperationNotImplemented(self.name, "abort_candidate_reject")

    def list_stuck_candidate_approvals(
        self, *, binding_older_than: str, limit: int
    ) -> list[dict[str, Any]]:
        """Structured candidates the scheduler should advance, across namespaces."""
        raise GraphOperationNotImplemented(self.name, "list_stuck_candidate_approvals")

    def fetch_mention_candidates(
        self, *, episode_uuid: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Entities the queue episode or its twin mention, for subject resolution."""
        raise GraphOperationNotImplemented(self.name, "fetch_mention_candidates")

    def find_entities_by_relation_said(
        self, *, namespace: str, role: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.find_entities_by_relation_said")

    def list_profile_entities(
        self, *, namespace: str, kind: str | None = None, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.list_profile_entities")

    def fetch_profile_facts(
        self, *, node_uuids: list[str], namespace: str, limit: int
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_profile_facts")

    def fetch_profile_facts_by_uuid(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_profile_facts_by_uuid")

    def fetch_fact_conflicts(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_fact_conflicts")

    def fetch_profile_mentions(
        self, *, node_uuids: list[str], namespace: str, surface_limit: int
    ) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_profile_mentions")

    def fetch_identity_evidence(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        """Raw surface strings of the node's newest ``edge_limit`` MENTIONS edges (bounded)."""
        raise GraphOperationNotImplemented(self.name, "queries.fetch_identity_evidence")

    def fetch_mention_bands(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 500
    ) -> dict[str, Any]:
        """Bounded per-(episode, surface) MENTIONS rows plus the existence of proposed uuids.

        Returns ``{"mentions": [{"episode_uuid", "surfaces"}], "existing_uuids": [...],
        "sampled": bool}``. The LIMIT applies to the (newest-first) edges before the ``UNWIND``
        of ``m.surfaces``; ``sampled`` is True when the edge cap was hit. ``existing_uuids``
        is a separate bounded existence read (the caller collects ``p`` uuids from the
        surfaces and asks which still exist in the namespace here, so no reader does one
        lookup per proposal).
        """
        raise GraphOperationNotImplemented(self.name, "queries.fetch_mention_bands")

    def fetch_identity_proposals(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded identity proposals from the ``p`` keys on the newest MENTIONS surfaces.

        Returns ``{"proposals": [{"entity_uuid", "proposed_uuid", "namespace", "episode_uuid",
        "name", "b", "c"}], "sampled": bool}``. Both the mentioning episode and the mentioned
        ``person`` entity are filtered; with ``namespace=None`` the two nodes' normalised
        namespaces are compared so no cross-namespace pair is listed (I5). The LIMIT applies to
        the (newest-first) edges; ``sampled`` is True when the edge cap was hit. ``entity_uuids``
        (optional) restricts the read to the mentioning entities named (``n.uuid IN $entity_uuids``).
        """
        raise GraphOperationNotImplemented(self.name, "queries.fetch_identity_proposals")

    def fetch_self_relation_evidence(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded self-relation evidence, read-only.

        Returns ``{"mentions": [{"entity_uuid", "namespace", "episode_uuid", "role"}],
        "facts": [<profile fact row>], "sampled": bool}``: the newest ``limit`` live ``r``
        mentions of visible ``person`` entities and the newest ``limit`` profile facts between a
        self entity and a non-self ``person``. ``sampled`` is True when either cap was hit.
        ``entity_uuids`` (optional) restricts both reads; an empty list returns nothing.
        """
        raise GraphOperationNotImplemented(self.name, "queries.fetch_self_relation_evidence")

    def fetch_candidate_metadata(self, node_uuids: list[str]) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_candidate_metadata")

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_candidate_fact_edges")

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
        vector_catalog: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.search_assertion_embeddings")

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced :TypedAssertion observations by id."""
        raise GraphOperationNotImplemented(self.name, "fetch_assertion_candidate_metadata")

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope)."""
        raise GraphOperationNotImplemented(self.name, "fetch_candidate_provenance")

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Resolve a subject thread anchor among visible non-View :Entity nodes in scope."""
        raise GraphOperationNotImplemented(self.name, "resolve_timeline_subject")

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; deferred items go behind the rest."""
        raise GraphOperationNotImplemented(self.name, "list_pending_derived_rederive")

    def load_derived_rederive_item(
        self, item_kind: str, item_uuid: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.load_derived_rederive_item")

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_result_provenance")

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node: mentioning episodes, SUPPORTED_BY evidence, and ANCHORED_TO paths."""
        raise GraphOperationNotImplemented(self.name, "fetch_node_receipts")

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, Any]]]:
        """RELATES_TO facts attached to the page's episodes, grouped per episode."""
        raise GraphOperationNotImplemented(self.name, "timeline_facts")

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "queries.fetch_memory_overview")

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Any = None,
    ) -> list[dict[str, object]]:
        raise GraphOperationNotImplemented(self.name, "queries.get_session_episode_neighbors")

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "queries.timeline_page")

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        raise GraphOperationNotImplemented(self.name, "queries.timeline_anchor")

    def structure_reads(self) -> GraphStructureReads:
        raise GraphOperationNotImplemented(self.name, "structure_reads")

    def memory_queries(self, *, vector_catalog: Any = None) -> MemoryQueryRepository:
        raise GraphOperationNotImplemented(self.name, "memory_queries")

    def episodes(self) -> EpisodeRepository:
        raise GraphOperationNotImplemented(self.name, "episodes")

    def correlations(self) -> CorrelationRepository:
        raise GraphOperationNotImplemented(self.name, "correlations")

    def structure(self) -> StructureGraphWriter:
        raise GraphOperationNotImplemented(self.name, "structure")

    def temporal(self) -> TemporalRepository:
        raise GraphOperationNotImplemented(self.name, "temporal")

    def views(self, *, extensions: Any = None) -> ViewRepository:
        raise GraphOperationNotImplemented(self.name, "views")

    def tool_events(self) -> ToolEventRepository:
        raise GraphOperationNotImplemented(self.name, "tool_events")

    def typed_assertions(self) -> TypedAssertionRepositoryContract:
        raise GraphOperationNotImplemented(self.name, "typed_assertions")

    def phase_one_schema_ready(self, *, require_graphiti: bool = True, schema_only: bool = False) -> bool:
        raise GraphOperationNotImplemented(self.name, "schema.phase_one_schema_ready")

    def phase_one_constraint_duplicates(self) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "phase_one_constraint_duplicates")

    def scalar_state_schema_ready(self) -> bool:
        raise GraphOperationNotImplemented(self.name, "schema.scalar_state_schema_ready")

    def bootstrap_phase_one(self, *, require_graphiti: bool = False, schema_only: bool = False) -> Any:
        raise GraphOperationNotImplemented(self.name, "schema.bootstrap_phase_one")

    def retire_obsolete_indexes(self) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "schema.retire_obsolete_indexes")

    def ensure_evidence_lifecycle_schema(self) -> dict[str, Any]:
        raise GraphOperationNotImplemented(self.name, "ensure_evidence_lifecycle_schema")

    def ensure_vector_indexes(self, *, embedding_dimensions: int | None = None) -> dict[str, str]:
        raise GraphOperationNotImplemented(self.name, "schema.ensure_vector_indexes")

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        raise GraphOperationNotImplemented(self.name, "count_namespace")

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "count_namespace_by_label")

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        raise GraphOperationNotImplemented(self.name, "fetch_node_namespaces")

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        raise GraphOperationNotImplemented(self.name, "live_node_uuids")

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        raise GraphOperationNotImplemented(self.name, "live_relationship_uuids")

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        raise GraphOperationNotImplemented(self.name, "reserved_episode_uuids_among")

    def oldest_item_created_at(self) -> str | None:
        raise GraphOperationNotImplemented(self.name, "oldest_item_created_at")

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "capture_namespace_uuids")

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "namespace_reserved_episode_uuids")

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        """(namespace_key, erasure_epoch) of every namespace fence with an erase epoch >= 1."""
        raise GraphOperationNotImplemented(self.name, "namespace_erasure_epochs")

    def capture_namespace_members(
        self, group_id: str, *, namespace: str | None = None
    ) -> NamespaceMembers:
        raise GraphOperationNotImplemented(self.name, "capture_namespace_members")

    def fetch_artifact_source_owner(self, source_uuid: str) -> str | None:
        raise GraphOperationNotImplemented(self.name, "fetch_artifact_source_owner")

    def begin_structure_scan(self, claim: Any) -> int:
        raise GraphOperationNotImplemented(self.name, "begin_structure_scan")

    def write_project_structure(
        self,
        scan: Any,
        session_id: str,
        user_id: str,
        *,
        host: str | None = None,
        observation_at: int | None = None,
        attribution: object | None = None,
    ) -> dict[str, int]:
        raise GraphOperationNotImplemented(self.name, "structure.write_project_structure")

    def write_document(
        self,
        file_path: str,
        content: str,
        *,
        project: str,
        structure_path: str,
        project_id: str,
        identity_generation: int,
        identity_root: str,
        session_id: str,
        user_id: str,
        document_type: str = "generic",
    ) -> None:
        raise GraphOperationNotImplemented(self.name, "structure.write_document")

    def refresh_indexed_binding(
        self,
        project_name: str,
        fingerprint: str,
        commit: str,
        repository: str,
        dirty: bool,
        *,
        claim: Any,
        scan_generation: int,
        observation_at: int | None = None,
        attribution: object | None = None,
    ) -> bool:
        raise GraphOperationNotImplemented(self.name, "structure.refresh_indexed_binding")

    def remote_structure_project_names(self) -> set[str]:
        """Names of structure projects whose identity is bound to a remote host (any state)."""
        raise GraphOperationNotImplemented(self.name, "remote_structure_project_names")

    def find_cross_linked_semantic_entities(
        self, structural_uuids: list[str], *, namespace: str | None = None,
    ) -> list[str]:
        raise GraphOperationNotImplemented(self.name, "find_cross_linked_semantic_entities")

    def nominate_retire_candidates(
        self,
        *,
        namespace: str | None,
        idle_days: int,
        max_edge_count: int,
        scan_cap: int,
    ) -> list[dict[str, Any]]:
        raise GraphOperationNotImplemented(self.name, "retire.nominate_candidates")


def is_server_rolled_back_error(exc: BaseException) -> bool:
    """Return True when ``exc`` proves the graph server rolled the statement back."""
    from menhir.infrastructure.falkor_atomic import (
        is_statement_rejected,
        is_statement_timeout,
    )

    if is_statement_timeout(exc) or is_statement_rejected(exc):
        return True
    try:
        from neo4j.exceptions import ClientError, TransientError
    except ImportError:
        return False
    return isinstance(exc, (ClientError, TransientError))


def is_store_busy_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates an exclusive embedded store lock conflict."""
    from menhir.infrastructure.falkor import FalkorStoreBusy

    return isinstance(exc, FalkorStoreBusy)


def selected_graph_backend(settings: object) -> str:
    """Return the validated graph backend name from *settings* ('neo4j' or 'falkor')."""
    return resolve_effective_backend(settings=settings, include_process_env=False)


def resolve_falkor_db_path(settings: object) -> Path:
    """Resolve the embedded FalkorDBLite .rdb path from *settings*.

    Explicit ``MENHIR_FALKOR_PATH`` values must be absolute (after ``~`` expansion) so server
    and hook processes with different working directories always open the same store. Without
    one, the default is ``<state dir>/menhir.rdb``, matching
    ``config.graph_backend_config.resolve_default_falkor_db_path`` used by ``menhir setup``.
    """
    raw = str(getattr(settings, "falkor_db_path", "") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            raise ValueError(
                f"MENHIR_FALKOR_PATH must be an absolute path (got relative path {raw!r}); "
                "relative paths resolve differently across server and hook working directories."
            )
        path = candidate.resolve()
    else:
        path = resolve_default_falkor_db_path()
    if path.exists() and path.is_dir():
        raise ValueError(f"MENHIR_FALKOR_PATH must point to a file, not a directory: {path}")
    return path


def resolve_falkor_database(settings: object) -> str:
    """Resolve the canonical FalkorDBLite graph name (default 'menhir', independent of Neo4j)."""
    configured = str(getattr(settings, "falkor_database", "") or "").strip()
    return configured or "menhir"


def _ignored_falkor_arguments(
    database: str | None,
    user: str | None,
    password: str | None,
    kwargs: Mapping[str, Any],
) -> list[str]:
    """Names of connection arguments the embedded Falkor backend cannot accept."""
    ignored: list[str] = []
    if database is not None:
        ignored.append("database")
    if user is not None:
        ignored.append("user")
    if password is not None:
        ignored.append("password")
    ignored.extend(sorted(kwargs))
    return ignored


def _missing_neo4j_connection_arguments(
    uri: str | None,
    database: str | None,
    user: str | None,
    password: str | None,
) -> list[str]:
    """Names of the connection arguments Neo4j needs that the caller left unset."""
    candidates = (("uri", uri), ("database", database), ("user", user), ("password", password))
    return [name for name, value in candidates if value is None]


def open_graph_store(
    settings: Any = None,
    *,
    uri: str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    **kwargs: Any,
) -> Any:
    """Open the configured graph repository behind the backend boundary."""
    if uri is None and settings is not None and selected_graph_backend(settings) == "falkor":
        ignored = _ignored_falkor_arguments(database, user, password, kwargs)
        if ignored:
            raise ValueError(
                "the embedded Falkor backend accepts no connection arguments: "
                + ", ".join(ignored)
            )
        try:
            import redislite.falkordb_client  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "MENHIR_GRAPH_BACKEND=falkor requires the optional 'falkordblite' runtime "
                "(pip install 'archolith-menhir[falkor]' on Linux/macOS/WSL), or set "
                "MENHIR_GRAPH_BACKEND=neo4j."
            ) from exc

        from menhir.infrastructure.falkor import FalkorLiteRepository

        path = resolve_falkor_db_path(settings)
        return FalkorLiteRepository(path=path, database=resolve_falkor_database(settings))

    if settings is None:
        missing = _missing_neo4j_connection_arguments(uri, database, user, password)
        if missing:
            raise ValueError(
                "open_graph_store requires settings or explicit connection arguments; "
                "missing: " + ", ".join(missing)
            )

    from menhir.infrastructure.neo4j import Neo4jRepository

    return Neo4jRepository(
        **neo4j_connection_options(settings, uri=uri, database=database, user=user, password=password),
        **kwargs,
    )


def release_graph_store(store: object) -> None:
    """Close a store whose owner will not retry."""
    if getattr(type(store), "__exit__", None) is not None:
        store.__exit__(None, None, None)  # type: ignore[attr-defined]
    else:
        store.close()  # type: ignore[attr-defined]


def release_runtime_graph_store(artifacts: object) -> None:
    """Release the graph store of a partly built runtime."""
    store = getattr(artifacts, "neo4j", None)
    if store is not None:
        release_graph_store(store)


@contextmanager
def open_graph_snapshot(
    settings: Any, *, uri: str, embedded_path: Path | None, read_only: bool,
) -> Iterator[Any]:
    """Open an explicitly selected offline snapshot repository."""
    if embedded_path is None:
        with open_graph_store(settings, uri=uri) as graph:
            yield graph
        return

    from menhir.infrastructure.falkor import open_embedded_snapshot

    with open_embedded_snapshot(embedded_path, read_only=read_only) as graph:
        yield graph


def initialize_embedded_graph_snapshot(path: Path, *, source: Path | None = None) -> tuple[str, str]:
    from menhir.infrastructure.falkor import initialize_embedded_snapshot

    return initialize_embedded_snapshot(path, source=source)


def copy_embedded_store(store_path: Path, destination: Path) -> None:
    """Copy an existing embedded store without opening it or leaving a new lock file behind.

    Raises the busy-store error (see ``is_store_busy_error``) when a running owner holds it.
    """
    import shutil

    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.falkor_write_log import has_log

    source = FalkorLiteRepository(store_path)
    # A write log beside the store holds writes the RDB lacks: copy it too, under the lock.
    if not source.lock_path.exists() and not has_log(store_path):
        # Every owner creates the lock file before opening the store, so none has it open;
        # taking the lock here would leave a new file behind.
        shutil.copyfile(store_path, destination)
        if not source.lock_path.exists():
            return
        # A server started during the copy, so those bytes may be torn: drop them and take the
        # snapshot the owner's lock protects.
        destination.unlink(missing_ok=True)
    with source.frozen_snapshot_copy(destination):
        pass


def embedded_snapshot_sha256(graph: FalkorLiteRepository) -> str:
    import hashlib

    from menhir.infrastructure.falkor_write_log import has_log

    if graph.source_digest is not None:
        return graph.source_digest  # the source's own bytes, stable across runs
    if has_log(graph.path):
        graph.persist_snapshot()  # the RDB must hold what the log holds before it is hashed
    with graph.path.open("rb") as snapshot_file:
        return hashlib.file_digest(snapshot_file, "sha256").hexdigest()


def persist_embedded_snapshot(graph: FalkorLiteRepository) -> None:
    graph.persist_snapshot()


def neo4j_connection_options(
    settings: Any,
    *,
    uri: str | None = None,
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
) -> dict[str, str]:
    """Resolve Neo4j connection settings at the backend boundary."""
    return {
        "uri": uri if uri is not None else settings.neo4j_uri,
        "database": database if database is not None else settings.neo4j_database,
        "user": user if user is not None else settings.neo4j_user,
        "password": password if password is not None else settings.neo4j_password,
    }


def acquire_graph_store_ownership(store: object) -> None:
    """Eagerly acquire exclusive ownership for an embedded store (no-op for Neo4j)."""
    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(store, FalkorLiteRepository):
        store.execute("RETURN 1 AS ok")


def probe_neo4j_connection(uri: str, user: str, password: str) -> bool:
    """Check a configured Neo4j connection before the runtime is assembled."""
    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend._probe_connection(uri, user, password)


def probe_falkor_connection(
    path: Path,
    *,
    database: str = "menhir",
    expected_embedding_dim: int | None = None,
    health_out: dict[str, Any] | None = None,
) -> bool:
    """Check that an embedded FalkorDBLite store can open, answer a query, and close.

    When ``expected_embedding_dim`` and ``health_out`` are supplied, also collects
    ``embedding_dimension_health`` on the same embedded instance to avoid paying a second
    FalkorDBLite startup/shutdown cycle during preflight.
    """
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "MENHIR_GRAPH_BACKEND=falkor requires the optional 'falkordblite' runtime "
            "(pip install 'archolith-menhir[falkor]' on Linux/macOS/WSL)."
        ) from exc

    from menhir.infrastructure.falkor import FalkorLiteRepository

    # The probe only reads, so it starts no write log; a log with a marker is still recovered.
    with FalkorLiteRepository(path=path, database=database, write_log=False) as repo:
        rows = repo.execute("RETURN 1 AS ok")
        ok = bool(rows and rows[0].get("ok") == 1)
        if ok and expected_embedding_dim is not None and health_out is not None:
            try:
                health_out["health"] = build_graph_backend(repo).embedding_dimension_health(
                    expected_embedding_dim
                )
            except GraphOperationNotImplemented:
                raise
            except Exception:
                import logging

                logging.getLogger(__name__).debug(
                    "Falkor embedding dimension health probe failed", exc_info=True
                )
                health_out["health"] = None
        return ok


def runtime_graph_backend(artifacts: Any) -> GraphBackend | None:
    """Resolve the runtime's adapter backend, including legacy assembly inputs."""
    adapter = getattr(artifacts, "graph_adapter", None)
    backend = getattr(adapter, "backend", None)
    if backend is not None:
        return backend
    store = getattr(artifacts, "neo4j", None)
    if store is None:
        store = getattr(adapter, "neo4j", None)
    return build_graph_backend(store) if store is not None else None


def graph_driver_errors() -> tuple[type[BaseException], ...]:
    """Return the backend driver/transport error classes caught by CLI commands."""
    from menhir.infrastructure.neo4j_version import Neo4jServerTooOld

    errors: list[type[BaseException]] = [OSError, Neo4jServerTooOld]
    try:
        from neo4j.exceptions import DriverError, Neo4jError

        errors.extend([DriverError, Neo4jError])
    except ImportError:
        pass
    return tuple(errors)


def is_graph_unavailable_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates the graph backend is unreachable."""
    if isinstance(exc, OSError):
        return True
    try:
        from neo4j.exceptions import ServiceUnavailable

        return isinstance(exc, ServiceUnavailable)
    except ImportError:
        return False


def is_transient_graph_error(exc: BaseException) -> bool:
    """Return True when retrying the same statement later may succeed."""
    from menhir.infrastructure.falkor_atomic import is_statement_timeout

    if is_statement_timeout(exc) or is_store_busy_error(exc) or is_graph_unavailable_error(exc):
        return True
    try:
        from neo4j.exceptions import SessionExpired, TransientError
    except ImportError:
        return False
    return isinstance(exc, (SessionExpired, TransientError))


def revocation_scope(should_continue: Callable[[], bool] | None = None) -> Any:
    """Backend-neutral re-export of saga writer revocation context."""
    from menhir.infrastructure.neo4j import revocation_scope as _revocation_scope

    return _revocation_scope(should_continue)


def build_graph_backend(store: Any) -> GraphBackend:
    """Return the self-contained ``GraphBackend`` matching ``store``."""
    if isinstance(store, GraphBackend):
        return store

    from menhir.infrastructure.falkor import FalkorLiteRepository

    if isinstance(store, FalkorLiteRepository):
        from menhir.infrastructure.falkor_backend import FalkorBackend

        return FalkorBackend(store)

    from menhir.infrastructure.neo4j_backend import Neo4jBackend

    return Neo4jBackend(store)
