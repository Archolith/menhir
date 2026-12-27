"""Typed contracts for the repository families returned by ``GraphBackend``.

Engine-specific implementations share structural protocols. Repositories that
use a single implementation on both engines retain their concrete type.

This module is a leaf: it imports no repository implementation at runtime.
``ViewProjectionRepairClaim`` is imported only under ``TYPE_CHECKING`` because
``view_projection_repair`` imports ``neo4j``, which imports ``graph_backend``,
which imports this module -- a runtime import here would close that cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from menhir.domain.preference import Preference
    from collections.abc import Callable, Collection, Mapping, Sequence
    from datetime import datetime
    from menhir.infrastructure.graph_tx_types import GraphExecutor
    from menhir.infrastructure.project_identity_binding import BindingState

    from menhir.domain.artifact_reconciliation_model import (
        ArtifactSourceSnapshot,
        SourceObservation,
        WorkArtifactIdentitySnapshot,
    )
    from menhir.domain.artifact_shape import ShapeReport
    from menhir.domain.structured_candidate import StructuredCandidate
    from menhir.domain.typed_assertion import TypedAssertion
    from menhir.domain.work_artifact import ArtifactSourceSpec
    from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
    from menhir.infrastructure.evidence_publication_intents_models import (
        EpisodeArtifact,
        PublicationActivationStatus,
        PublicationIntent,
        PublicationTransition,
    )
    from menhir.infrastructure.publish_fence import ClaimFence, GateFence
    from menhir.infrastructure.view_projection_repair import ViewProjectionRepairClaim

__all__ = [
    "ArtifactRepositoryContract",
    "WorkArtifactRepositoryContract",
    "PersonalMemoryRepositoryContract",
    "PerceptionReversionRepositoryContract",
    "EpisodeMaintenanceRepositoryContract",
    "TypedAssertionRepairRepositoryContract",
    "ProjectIdentityBindingRepositoryContract",
    "EvidencePublicationIntentRepositoryContract",
    "CountDecisionRepositoryContract",
    "TurnEvidenceRepositoryContract",
    "BuildReportQueriesContract",
    "ConsolidationRepositoryContract",
    "ExplorerRepositoryContract",
    "TypedAssertionRepositoryContract",
    "CandidateRepositoryContract",
    "VerifierRepositoryContract",
    "TodoRepositoryContract",
    "ViewProjectionRepairRepositoryContract",
    "CandidatesContract",
    "VerifiersContract",
    "TodosContract",
    "ViewProjectionRepairsContract",
    "CandidateRepositoryProtocol",
    "VerifierRepositoryProtocol",
    "TodoRepositoryProtocol",
    "ViewProjectionRepairRepositoryProtocol",
]


@runtime_checkable
class CandidateRepositoryContract(Protocol):
    """Review-tier CANDIDATE :Entity operations (Neo4j ``CandidateRepository``)."""

    def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
        structured: StructuredCandidate | None = None,
        preference: Preference | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]: ...

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool: ...

    def reject_candidate(
        self, uuid: str, *, namespace: str | None = None, reject_token: str | None = None
    ) -> bool: ...

    def list_candidates(
        self,
        *,
        source: str | None = None,
        limit: int = 100,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def fetch_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class VerifierRepositoryContract(Protocol):
    """Graph-native verifier binding operations (Neo4j ``VerifierRepository``)."""

    def upsert_verifier(
        self,
        *,
        kind: str,
        params: dict[str, Any],
        register_subject: str,
        register_counter: str,
        namespace: str = "agent-status",
    ) -> str: ...

    def link_reference(self, *, belief_uuid: str, register_uuid: str) -> bool: ...

    def list_verifiers(self) -> list[dict[str, Any]]: ...

    def ensure_verified_edge(
        self, *, register_uuid: str, verifier_uuid: str
    ) -> bool: ...

    def stamp_verifier(
        self, *, verifier_uuid: str, value: float, display: str, at: str
    ) -> None: ...

    def stamp_probe(self, *, verifier_uuid: str, status: str, at: str) -> None: ...

    def flag_referencing_beliefs(
        self, *, verifier_uuid: str, new_value: float, display: str, at: str
    ) -> int: ...


@runtime_checkable
class TodoRepositoryContract(Protocol):
    """Direct :Todo operations (Neo4j ``TodoRepository``)."""

    def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...

    def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]: ...

    def todo_inbound_links(
        self, todo_uuid: str, *, namespaces: list[str] | None = None
    ) -> list[dict[str, Any]]: ...

    def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]: ...

    def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]: ...

    def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]: ...

    def todo_supersession(
        self, todo_uuid: str, namespaces: list[str] | None = None
    ) -> dict[str, Any]: ...

    def close_todo(self, uuid: str) -> bool: ...

    def delete_todo(self, uuid: str) -> bool: ...

    def list_todos(
        self,
        *,
        status: str = "open",
        limit: int = 50,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_todo(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...

    def search_context_todos(
        self, query: str, *, limit: int = 3, namespace: str
    ) -> list[dict[str, Any]]: ...

    def search_by_query(
        self,
        query: str,
        *,
        limit: int = 3,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def close_stale_todos(
        self,
        *,
        older_than_days: int = 60,
        dry_run: bool = True,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class ViewProjectionRepairRepositoryContract(Protocol):
    """View projection repair receipt operations (Neo4j ``ViewProjectionRepairRepository``)."""

    def claim_pending(
        self,
        *,
        owner_id: str,
        limit: int = 25,
        lease_seconds: int = 300,
        namespaces: list[str] | None = None,
        operation_id: str | None = None,
    ) -> list[ViewProjectionRepairClaim]: ...

    def list_scalar_rebuild_subjects(
        self, namespaces: list[str]
    ) -> list[dict[str, str]]: ...

    def produce_scalar_rebuild_receipts(
        self, *, operation_id: str, targets: list[dict[str, str]]
    ) -> int: ...

    def receipt_status_counts(self, operation_id: str) -> dict[str, int]: ...

    def complete(self, claim: ViewProjectionRepairClaim) -> bool: ...

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool: ...

    def release(self, claim: ViewProjectionRepairClaim) -> bool: ...

    def terminal_not_rebuildable(
        self, claim: ViewProjectionRepairClaim, reason: str
    ) -> bool: ...


# Short aliases matching the GraphBackend accessor names, and the
# ``*Protocol`` spelling used elsewhere in the codebase.
CandidatesContract = CandidateRepositoryContract
VerifiersContract = VerifierRepositoryContract
TodosContract = TodoRepositoryContract
ViewProjectionRepairsContract = ViewProjectionRepairRepositoryContract

CandidateRepositoryProtocol = CandidateRepositoryContract
VerifierRepositoryProtocol = VerifierRepositoryContract
TodoRepositoryProtocol = TodoRepositoryContract
ViewProjectionRepairRepositoryProtocol = ViewProjectionRepairRepositoryContract


@runtime_checkable
class ArtifactRepositoryContract(Protocol):
    def create_artifact(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        summary: str,
        source: str,
        status: str,
        body: str = "",
        evidence: list[dict[str, Any]] | None = None,
        anchors: list[str] | None = None,
        source_confidence: float = 0.5,
    ) -> dict[str, Any]: ...
    def fetch_artifact(self, artifact_id: str) -> dict[str, Any] | None: ...
    def find_artifacts(
        self,
        *,
        tokens: list[str] | None = None,
        anchors: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...
    def promote_artifact(
        self, artifact_id: str, *, trusted_confidence: float = 0.9
    ) -> bool: ...
    def supersede_artifact(self, old_id: str, new_id: str) -> bool: ...


@runtime_checkable
class WorkArtifactRepositoryContract(Protocol):
    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]: ...
    def add_open_questions(
        self, artifact_uuid: str, texts: list[str]
    ) -> list[dict[str, Any]]: ...
    def advance_artifact_reconciliation_cursor(
        self,
        *,
        repository: str,
        expected_commit: str | None,
        observed_commit: str,
        observed_at: str,
    ) -> dict[str, Any]: ...
    def answer_question(
        self, question_uuid: str, answering_artifact_uuid: str
    ) -> dict[str, Any]: ...
    def artifact_reconciliation_preflight(self) -> dict[str, int]: ...
    def artifact_relationships(
        self, artifact_uuid: str
    ) -> dict[str, list[dict[str, Any]]]: ...
    def attach_artifact_source(
        self,
        *,
        artifact_uuid: str,
        expected_artifact_type: str,
        repository: str,
        path: str,
        medium: str,
        observation: SourceObservation,
    ) -> dict[str, Any]: ...
    def backfill_current_locator_keys(self) -> int: ...
    def backfill_source_uuids(self) -> int: ...
    def create_artifact(
        self,
        *,
        artifact_type: str,
        title: str,
        source: ArtifactSourceSpec | None = None,
        code_refs: str | None = None,
        namespace: str | None = None,
        status: str | None = None,
        status_raw: str | None = None,
        status_unresolved_reason: str | None = None,
        document: str | None = None,
        structure_project: str | None = None,
        artifact_uuid: str | None = None,
    ) -> dict[str, Any]: ...
    def declarations(self, artifact_uuid: str) -> list[dict[str, Any]]: ...
    def declare_from_frontmatter(
        self, artifact_uuid: str, declarations: dict[str, Any] | None
    ) -> dict[str, Any]: ...
    def defer_question(self, question_uuid: str) -> dict[str, Any]: ...
    def delete_artifact(self, artifact_uuid: str) -> bool: ...
    def get_artifact(
        self, artifact_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...
    def get_artifact_reconciliation_cursor(self, *, repository: str) -> str | None: ...
    def link_artifacts(
        self, source_uuid: str, target_uuid: str, relation: str
    ) -> dict[str, Any]: ...
    def link_subject(self, artifact_uuid: str, entity_uuid: str) -> dict[str, Any]: ...
    def link_todo(self, artifact_uuid: str, todo_uuid: str) -> dict[str, Any]: ...
    def list_artifact_source_snapshots(
        self, *, repository: str | None = None, namespace: str | None = None
    ) -> list[ArtifactSourceSnapshot]: ...
    def list_artifacts(
        self,
        *,
        artifact_type: str | None = None,
        status: str | None = None,
        namespace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...
    def list_unscoped_artifact_source_snapshots(
        self,
        *,
        paths: Sequence[str],
        artifact_uuids: Sequence[str],
        namespace: str | None = None,
    ) -> list[ArtifactSourceSnapshot]: ...
    def list_work_artifact_identities(
        self, *, artifact_uuids: Sequence[str], namespace: str | None = None
    ) -> list[WorkArtifactIdentitySnapshot]: ...
    def mark_artifact_source_unresolved(
        self,
        *,
        source_uuid: str,
        reason: str,
        expected_artifact_uuid: str | None,
        expected_locator: Mapping[str, str | None],
        expected_integrity: str | None,
        expected_last_reconciled_at: str | None,
        observed_commit: str | None = None,
    ) -> dict[str, Any]: ...
    def nonconforming_artifacts(
        self, *, namespace: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]: ...
    def open_questions(
        self,
        *,
        artifact_uuid: str | None = None,
        status: str | None = "open",
        namespace: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...
    def record_shape(
        self, artifact_uuid: str, artifact_type: str, document: str | None
    ) -> ShapeReport: ...
    def refresh_artifact_source(
        self,
        *,
        source_uuid: str,
        observation: SourceObservation,
        expected_integrity: str | None = None,
    ) -> dict[str, Any]: ...
    def refresh_artifact_source_by_locator(
        self, *, repository: str, medium: str, path: str, observation: SourceObservation
    ) -> dict[str, Any]: ...
    def register_work_artifact(
        self,
        *,
        artifact_type: str,
        title: str,
        repository: str,
        path: str,
        medium: str,
        observation: SourceObservation,
        namespace: str | None = None,
        status: str | None = None,
        status_raw: str | None = None,
        status_unresolved_reason: str | None = None,
        artifact_uuid: str | None = None,
        structure_project: str | None = None,
    ) -> dict[str, Any]: ...
    def relocate_artifact_source(
        self,
        *,
        source_uuid: str,
        old_locator: dict[str, str],
        new_locator: dict[str, str],
        observation: SourceObservation,
        expected_integrity: str | None = None,
    ) -> dict[str, Any]: ...
    def relocate_artifact_source_by_locator(
        self,
        *,
        repository: str,
        medium: str,
        old_path: str,
        new_path: str,
        observation: SourceObservation,
    ) -> dict[str, Any]: ...
    def relocate_source(
        self,
        artifact_uuid: str,
        medium: str,
        locator: dict[str, str],
        version: str | None = None,
    ) -> bool: ...
    def resolve_declarations(self, artifact_uuid: str) -> list[dict[str, Any]]: ...
    def supersede_artifact(self, new_uuid: str, old_uuid: str) -> dict[str, Any]: ...
    def transition_status(
        self, artifact_uuid: str, to_status: str, *, namespace: str | None = None
    ) -> dict[str, Any]: ...


@runtime_checkable
class PersonalMemoryRepositoryContract(Protocol):
    def advance_scalar_cursor(
        self,
        namespace: str,
        *,
        cursor_at: str,
        cursor_uuid: str,
        perceiver_version: str,
        at: str,
        evaluated: list[dict[str, str]] | None = None,
    ) -> None: ...
    def mark_consolidated(self, namespace: str, *, at: str) -> None: ...


@runtime_checkable
class PerceptionReversionRepositoryContract(Protocol):
    def retire_scalar_prior_version(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_rank: int,
        perceiver_version: str,
        keep_ids: list[str] | None = None,
    ) -> dict[str, Any]: ...
    def scalar_current_version_spans(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]: ...
    def scalar_owed_subjects(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int
    ) -> list[str]: ...
    def scalar_prior_version_rows(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class EpisodeMaintenanceRepositoryContract(Protocol):
    def cleanup_orphan_episodes(
        self,
        session_id: str | None = None,
        *,
        min_age_days: int = 7,
        dry_run: bool = False,
    ) -> int: ...
    def fetch_orphan_episode_uuids(
        self, session_id: str | None = None, *, min_age_days: int = 7
    ) -> list[str]: ...
    def reset_zero_extraction_episodes(self) -> int: ...


@runtime_checkable
class TypedAssertionRepairRepositoryContract(Protocol):
    def orphaned_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]: ...
    def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]: ...


@runtime_checkable
class ProjectIdentityBindingRepositoryContract(Protocol):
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
    ) -> BindingState: ...


@runtime_checkable
class EvidencePublicationIntentRepositoryContract(Protocol):
    def activation_status(self) -> PublicationActivationStatus: ...
    def begin(
        self,
        *,
        episode_uuid: str,
        namespace: str | None,
        expected_name: str,
        source_description: str,
        reference_time: datetime,
    ) -> PublicationIntent: ...
    def claim_pending(
        self, *, owner_id: str, limit: int = 25, lease_seconds: int = 60
    ) -> list[PublicationIntent]: ...
    def discover_exact_remote_uuids(
        self, intent: PublicationIntent
    ) -> tuple[str, ...]: ...
    def fetch_episode_artifact(
        self, intent: PublicationIntent, remote_episode_uuid: str
    ) -> EpisodeArtifact | None: ...
    def finalize_remote_outcome(
        self, intent: PublicationIntent, *, remote_episode_uuid: str | None
    ) -> PublicationTransition: ...
    def get(self, episode_uuid: str) -> PublicationIntent | None: ...
    def reconcile_claim(
        self, intent: PublicationIntent
    ) -> PublicationTransition | None: ...
    def release_pending(self, intent: PublicationIntent) -> bool: ...
    def require_activation(self) -> None: ...


@runtime_checkable
class CountDecisionRepositoryContract(Protocol):
    def cosine_related_counted(
        self,
        namespace: str,
        probes: list[dict[str, Any]],
        *,
        embed_version: str,
        min_cosine: float,
        per_probe: int,
    ) -> list[dict[str, Any]]: ...
    def counted_occurrences_for_subjects(
        self, namespace: str, subject_uuids: list[str], *, limit: int
    ) -> list[dict[str, Any]]: ...
    def occurrences_by_ids(
        self, namespace: str, assertion_ids: list[str], *, perceiver_version: str
    ) -> list[dict[str, Any]]: ...
    def pending_decision_namespaces(
        self, *, perceiver_version: str, max_attempts: int, limit: int, cooldown_s: int
    ) -> list[str]: ...
    def record_count_decisions(
        self,
        namespace: str,
        decisions: list[dict[str, Any]],
        *,
        perceiver_version: str,
        run_id: str,
        incarnation: str,
        epoch: int,
        swaps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...
    def redecide_occurrences(
        self,
        namespace: str,
        *,
        perceiver_version: str,
        max_attempts: int,
        limit: int,
        exclude_run_id: str = "",
        cooldown_s: int | None = None,
    ) -> list[dict[str, Any]]: ...
    def related_counted_occurrences(
        self, namespace: str, probes: list[dict[str, Any]], *, limit: int
    ) -> list[dict[str, Any]]: ...
    def undecided_occurrences(
        self, namespace: str, *, perceiver_version: str, limit: int
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class TurnEvidenceRepositoryContract(Protocol):
    def advance_counting_cursor(
        self,
        namespace: str,
        *,
        cursor_at: str,
        cursor_uuid: str,
        perceiver_version: str,
        at: str,
        run_id: str,
        incarnation: str,
        epoch: int,
    ) -> None: ...
    def claim_counting_namespace(
        self, namespace: str, *, run_id: str, lease_seconds: int, now: str
    ) -> dict[str, Any] | None: ...
    def count_namespace(self, namespace: str) -> int: ...
    def counting_flag_sweep_targets(
        self,
        *,
        enabled: bool,
        namespaces: list[str] | None,
        limit: int,
        match: bool = False,
    ) -> list[str]: ...
    def counting_sweep_subjects(
        self, namespace: str, *, limit: int, after: str = ""
    ) -> list[str]: ...
    def current_version_occurrence_spans(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]: ...
    def evidence_exists(self) -> bool: ...
    def evidence_stats(self) -> dict[str, Any]: ...
    def fetch_by_uuid(self, turn_id: str) -> dict[str, Any] | None: ...
    def list_counting_dirty_evidence_namespaces(
        self, *, perceiver_version: str, scalar_perceiver_version: str, limit: int = 200
    ) -> list[str]: ...
    def list_counting_owed_namespaces(self, *, limit: int = 200) -> list[str]: ...
    def list_dirty_evidence_namespaces(self, *, limit: int = 200) -> list[str]: ...
    def list_scalar_dirty_evidence_namespaces(
        self, *, perceiver_version: str, limit: int = 200
    ) -> list[str]: ...
    def load_next_counting_evidence_batch(
        self,
        namespace: str,
        *,
        perceiver_version: str,
        scalar_perceiver_version: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]: ...
    def load_next_scalar_evidence_batch(
        self, namespace: str, *, perceiver_version: str, limit: int = 500
    ) -> list[dict[str, Any]]: ...
    def load_preceding_context(
        self, turn_id: str, *, namespace: str, limit: int = 2
    ) -> list[dict[str, Any]]: ...
    def load_user_evidence(
        self, namespace: str, *, limit: int = 500
    ) -> list[dict[str, Any]]: ...
    def mark_counting_flag_state(
        self,
        namespace: str,
        *,
        enabled: bool,
        at: str,
        create_only: bool = False,
        match: bool = False,
    ) -> None: ...
    def overlapping_version_occurrences(
        self, namespaces: list[str] | None
    ) -> list[dict[str, Any]]: ...
    def prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str
    ) -> list[dict[str, Any]]: ...
    def purge_namespace(self, namespace: str, *, attempt: ErasureAttempt | None = None) -> int: ...
    def record_turn_evidence(
        self,
        *,
        text: str,
        role: str = "user",
        declarant: str | None = None,
        session_id: str | None = None,
        occurred_at: str | None = None,
        namespace: str | None = None,
        source_kind: str = "unknown",
        source_id: str | None = None,
        source_client: str | None = None,
        hook_version: str | None = None,
        cwd: str | None = None,
        transcript_path: str | None = None,
        triage_reason: list[str] | None = None,
        triage_version: str | None = None,
        metadata: dict[str, Any] | None = None,
        turn_key: str | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]: ...
    def release_counting_claim(
        self,
        namespace: str,
        *,
        run_id: str,
        incarnation: str,
        rebuilt_subjects: list[str] | None = None,
    ) -> None: ...
    def renew_counting_claim(
        self,
        namespace: str,
        *,
        run_id: str,
        incarnation: str,
        epoch: int,
        lease_seconds: int,
        now: str,
    ) -> bool: ...
    def retire_overlapping_version_occurrences(
        self,
        namespace: str,
        pairs: list[tuple[str, str]],
        *,
        run_id: str,
        incarnation: str,
        epoch: int,
    ) -> list[str]: ...
    def retire_prior_version_occurrences(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_version: str,
        run_id: str,
        incarnation: str,
        epoch: int,
        keep_ids: list[str] | None = None,
        promote_ids: list[str] | None = None,
    ) -> list[str]: ...
    def scalar_claims_for_turns(
        self, namespace: str, turn_ids: list[str], *, limit: int = 200
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class BuildReportQueriesContract(Protocol):
    def failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]: ...
    def namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]: ...
    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]: ...


@runtime_checkable
class ConsolidationRepositoryContract(Protocol):
    def auto_resolve_settled_conflict_group(self, group_id: str) -> list[str]: ...
    def bridge_and_delete(
        self,
        node_uuid: str,
        *,
        min_days: float,
        max_edge_count: int,
        max_sharpness: float,
        read_type: str,
        read_edge_count: int,
        read_sharpness: float,
        read_recency: str,
        requires_target_date: bool,
        read_rel_count: int,
        read_rel_signatures: list[str],
    ) -> dict[str, Any]: ...
    def bridge_edges_for_node(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> int: ...
    def bridge_edges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> int: ...
    def bridge_edges_for_nodes_detailed(
        self,
        node_uuids: list[str],
        *,
        namespace: str | None = None,
        tx: GraphExecutor | None = None,
    ) -> dict[str, Any]: ...
    def complete_rehydration(
        self,
        node_uuid: str,
        updated_content: str | None = None,
        *,
        read_summary: str | None,
        read_base: str | None,
        source_uuids: tuple[str, ...] = (),
        read_epoch: int,
        namespace: str | None = None,
    ) -> bool: ...
    def compress_node(
        self,
        node_uuid: str,
        compressed_summary: str,
        *,
        read_content: str | None,
        min_days_since_accessed: float,
        read_summary: str | None = None,
        read_epoch: int,
        fence_key: str | None = None,
    ) -> bool: ...
    def count_persistent_edges(self, node_uuid: str) -> int: ...
    def decay_delete_gate_passes(
        self,
        node_uuid: str,
        *,
        min_days: float,
        max_edge_count: int,
        max_sharpness: float,
        read_type: str,
        read_edge_count: int,
        read_sharpness: float,
        read_recency: str,
        requires_target_date: bool,
        read_rel_count: int,
        read_rel_signatures: list[str],
    ) -> bool: ...
    def delete_entities_returning_uuids(
        self,
        node_uuids: list[str],
        *,
        require_scope: str | None = None,
        protect_retention: bool = False,
        require_expired_ttl: bool = False,
    ) -> list[str]: ...
    def delete_session_nodes(self, node_uuids: list[str]) -> int: ...
    def estimate_bridges_for_nodes(
        self, node_uuids: list[str], *, namespace: str | None = None
    ) -> dict[str, Any]: ...
    def fetch_decay_candidates(
        self,
        freshness: str,
        *,
        min_days_since_accessed: float,
        max_edge_count: int,
        max_sharpness: float | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]: ...
    def fetch_node_freshness(self, node_uuids: list[str]) -> dict[str, str]: ...
    def fetch_rehydration_state(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, object]: ...
    def fetch_session_entities(
        self,
        session_id: str | None = None,
        max_age_hours: float = 0,
        *,
        leave_out_erasing: bool = False,
    ) -> list[dict[str, Any]]: ...
    def fetch_ttl_expired_session_uuids(
        self, session_id: str | None = None
    ) -> list[dict[str, Any]]: ...
    def increment_edge_weight(self, edge_uuid: str) -> bool: ...
    def increment_edge_weights(self, edge_uuids: list[str], *, namespace: str | None = None) -> int: ...
    def list_conflict_groups(
        self,
        *,
        status: str | None = "unresolved",
        limit: int = 25,
        namespace: str | None = None,
        created_before: datetime | None = None,
        oldest_first: bool = False,
        include_all_members: bool = False,
        group_id: str | None = None,
    ) -> list[dict[str, Any]]: ...
    def list_conflict_pairs(
        self, *, status: str | None = "unresolved", limit: int = 25
    ) -> list[dict[str, Any]]: ...
    def mark_decay_candidates_selected(self, node_uuids: list[str]) -> int: ...
    def newly_unreferenced_evidence(self, node_uuids: list[str]) -> list[str]: ...
    def promote_to_persistent(self, node_uuids: list[str]) -> list[str]: ...
    def remove_conflict_member(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        resolution_status: str = "false_positive",
        namespace: str | None = None,
        reviewed_uuids: list[str] | None = None,
    ) -> dict[str, Any]: ...
    def requeue_conflicts_for_llm_review(
        self,
        *,
        from_status: str = "unresolved",
        limit: int = 200,
        namespace: str | None = None,
    ) -> int: ...
    def resolve_conflict_group(
        self,
        conflict_group_id: str,
        action: str,
        *,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        resolution_status: str = "resolved",
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...
    def set_conflict(
        self,
        node_uuid_a: str,
        node_uuid_b: str,
        new_group_id: str,
        *,
        initial_status: str = "pending_llm_review",
    ) -> tuple[str, int]: ...
    def set_conflict_group_status(self, group_id: str, status: str) -> int: ...
    def set_conflict_member_status(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        to_status: str,
        namespace: str | None = None,
    ) -> bool: ...
    def set_demote_ttl(self, node_uuids: list[str], ttl_days: int) -> list[str]: ...
    def sync_edge_counts(self) -> int: ...
    def update_edge_facts(
        self,
        updates: list[dict[str, str]],
        *,
        claim: ClaimFence | None = None,
        gate: GateFence | None = None,
    ) -> int: ...
    def update_sharpness(self, node_uuid: str, sharpness: float) -> bool: ...


@runtime_checkable
class ExplorerRepositoryContract(Protocol):
    def candidates(self, limit: int = 50) -> list[dict[str, Any]]: ...
    def failed_episodes(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def flagged_nodes(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def graph_elements(
        self, uuid: str, depth: int
    ) -> dict[str, list[dict[str, Any]]]: ...
    def node_detail(self, uuid: str) -> dict[str, Any] | None: ...
    def queued_episodes(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def recent_episodes(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def recent_sessions(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def recovered_episodes(self, limit: int = 12) -> list[dict[str, Any]]: ...
    def search_entities(self, query: str, limit: int = 25) -> list[dict[str, Any]]: ...
    def session_detail(self, session_id: str) -> dict[str, Any] | None: ...
    def session_graph_elements(
        self, session_id: str
    ) -> dict[str, list[dict[str, Any]]]: ...
    def successful_episodes(self, limit: int = 12) -> list[dict[str, Any]]: ...


@runtime_checkable
class TypedAssertionRepositoryContract(Protocol):
    def activate_scalar_state(self) -> dict[str, Any]: ...
    def assert_scalar_state_activatable(self) -> None: ...
    def assertions_for_entity(
        self,
        subject_uuid: str,
        *,
        include_superseded: bool = False,
        materializable_only: bool = False,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...
    def backfill_assertion_embeddings(
        self,
        embed: Callable[[str], "list[float] | None"],
        *,
        embed_version: str,
        batch: int = 200,
        namespace: str | None = None,
    ) -> dict[str, int]: ...
    def claim_due_scalar_activations(
        self, *, as_of: str, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]: ...
    def current_for_claim(self, claim_key: str) -> dict[str, Any] | None: ...
    def entity_exists(self, uuid: str) -> bool: ...
    def fetch_assertion_contributors(
        self,
        *,
        assertion_ids: list[str],
        relations: dict[str, str] | None = None,
        limit: int = 8,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...
    def head_uuids_for_source_key(self, source_key: str) -> list[dict[str, Any]]: ...
    def incompatible_identity_nodes_exist(self) -> dict[str, int]: ...
    def mark_binding_repair_attempted(
        self, assertion_ids: list[str], *, at: str
    ) -> int: ...
    def mark_orphan_repair_attempted(
        self, work_items: list[dict[str, Any]], *, at: str
    ) -> int: ...
    def mark_projection_complete(self, assertion_ids: list[str]) -> int: ...
    def mark_projection_repair_complete(self, repair_key: str) -> bool: ...
    def materializable_assertions_for_entity(
        self, subject_uuid: str, *, namespace: str | None = None, read_guarded: bool = False,
    ) -> list[dict[str, Any]]: ...
    def namespaces_for_operation(
        self, *, merge_op_id: str, absorbed_uuid: str | None = None
    ) -> list[str]: ...
    def namespaces_for_unmerge(
        self, *, unmerge_op_id: str, merge_op_id: str
    ) -> list[str]: ...
    def namespaces_for_split(
        self, *, split_op_id: str, original_uuid: str, source_keys: list[str]
    ) -> list[str]: ...
    def namespaces_for_split_undo(
        self, *, undo_op_id: str, split_op_id: str, new_uuid: str
    ) -> list[str]: ...
    def orphaned_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]: ...
    def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]: ...
    def pending_advisory_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200,
        assertion_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]: ...
    def pending_projection_repairs(
        self,
        *,
        operation_id: str | None = None,
        namespaces: list[str] | None = None,
        limit: int = 200,
        erase_op_id: str | None = None,
        operation_kinds: list[str] | None = None,
        skip_erasing: bool = False,
    ) -> list[dict[str, Any]]: ...
    def purge_scalar_state_nodes(self) -> dict[str, Any]: ...
    # Raises AssertionRebindFenced, with nothing moved, when a touched namespace is closed or unlocked.
    def rebind_assertions(
        self,
        *,
        absorbed_uuid: str,
        survivor_uuid: str,
        merge_op_id: str,
        namespace: str | None = None,
        operation_kind: str = "ENTITY_MERGE",
    ) -> dict[str, Any]: ...
    def rebind_split_assertions(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        split_op_id: str,
        source_keys: list[str],
        namespace: str | None = None,
    ) -> dict[str, Any]: ...
    def split_claim_state(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        split_op_id: str,
        source_keys: list[str],
        namespace: str | None = None,
    ) -> dict[str, Any]: ...
    def split_rebound_source_keys(self, split_op_id: str) -> list[str]: ...
    def reconcile_complete(
        self,
        operation_id: str,
        *,
        operation_kind: str | None = None,
        namespace: str | None = None,
        any_namespace: bool = False,
    ) -> bool: ...
    def record_assertion(
        self, assertion: TypedAssertion, *, read_epoch: int
    ) -> dict[str, Any]: ...
    def record_reconcile_intent(
        self,
        *,
        operation_id: str,
        operation_kind: str,
        merge_op_id: str | None = None,
        namespace: str | None = None,
    ) -> None: ...
    def record_reconcile_receipt(
        self,
        *,
        operation_id: str,
        operation_kind: str,
        merge_op_id: str | None = None,
        namespace: str | None = None,
    ) -> None: ...
    def restore_rebound_assertions(
        self, *, merge_op_id: str, namespace: str | None = None
    ) -> dict[str, Any]: ...
    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]: ...
    def changed_values(
        self, *, namespace: str, episode_uuids: Collection[str] = (),
        memory_uuids: Collection[str] = (), assertion_ids: Collection[str] = (),
    ) -> dict[str, list[dict[str, Any]]]: ...
