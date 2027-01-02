"""Temporal-memory and candidate delegates.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.domain.preference import Preference
    from menhir.domain.candidate_write import CandidateWrite

class TemporalCandidateMixin:
    """Temporal-memory and candidate delegates."""

    # -------------------------------------------------------------------------
    # TEMPORAL delegates → TemporalRepository
    # -------------------------------------------------------------------------

    def create_temporal(
        self,
        *,
        content: str,
        target_date: str,
        source: str = "claude-code",
        name: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        turn_evidence_uuid: str | None = None,
    ) -> dict[str, Any]:
        return self._temporal.create_temporal(
            content=content,
            target_date=target_date,
            source=source,
            name=name,
            user_flagged=flagged,
            bootstrap_scope=bootstrap_scope,
            namespace=namespace,
            turn_evidence_uuid=turn_evidence_uuid,
            turn_evidence_repo=self._turn_evidence,
            audit_recorder=self.record_admission_audit,
        )

    def list_temporal_in_window(
        self, *, window_days: int = 30, namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._temporal.list_in_window(
            window_days=window_days, namespace=namespace, limit=limit
        )

    def complete_temporal(self, uuid: str) -> bool:
        return self._temporal.complete_temporal(uuid)

    # -------------------------------------------------------------------------
    # CANDIDATE delegates -> CandidateRepository
    # -------------------------------------------------------------------------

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
        structured: object = None,
        preference: Preference | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        return self._candidates.create_candidate(
            content=content,
            source=source,
            cluster_id=cluster_id,
            label=label,
            kind=kind,
            candidate_type=candidate_type,
            type=type,
            evidence_strength=evidence_strength,
            distinct_sessions=distinct_sessions,
            first_seen=first_seen,
            last_seen=last_seen,
            notes=notes,
            source_confidence=source_confidence,
            namespace=namespace,
            structured=structured,
            preference=preference,
            source_projects=source_projects,
            update_only=update_only,
            expected_revision=expected_revision,
        )

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        return self._candidates.list_candidates(source=source, limit=limit, namespace=namespace)

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        return self._candidates.fetch_candidate(uuid, namespace=namespace)

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool:
        return self._candidates.promote_candidate(
            uuid, namespace=namespace, name_embedding=name_embedding
        )

    def reject_candidate(
        self, uuid: str, *, namespace: str | None = None, reject_token: str | None = None
    ) -> bool:
        return self._candidates.reject_candidate(
            uuid, namespace=namespace, reject_token=reject_token
        )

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

        Lays the operation over ``GraphBackend`` exactly like ``fetch_profile_entity`` so both
        engines run the same call (design ``design-e3-approval-saga.md`` Revision 2)."""
        return self._backend.write_approved_candidate(
            candidate_uuid=candidate_uuid,
            approval_token=approval_token,
            namespace=namespace,
            subject_uuid=subject_uuid,
            write=write,
            read_epoch=read_epoch,
            extra_source_uuids=extra_source_uuids,
        )

    def read_candidate_approval(
        self, *, uuid: str, namespace: str | None
    ) -> dict[str, Any] | None:
        """Read a candidate's approval state for the approval saga."""
        return self._backend.read_candidate_approval(uuid=uuid, namespace=namespace)

    def pending_candidate_assertion_ids(
        self, *, uuid: str, namespace: str | None
    ) -> list[str]:
        """The assertion ids a candidate's turn evidence founds that are still pending."""
        return self._backend.pending_candidate_assertion_ids(uuid=uuid, namespace=namespace)

    def unembedded_candidate_assertions(
        self, *, uuid: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """Approval-founded scalar assertions still missing a name embedding."""
        return self._backend.unembedded_candidate_assertions(uuid=uuid, limit=limit)

    def store_candidate_assertion_vectors(
        self, *, rows: list[dict[str, Any]], embed_version: str
    ) -> int:
        """Set missing name embeddings on rows that still match their read snapshot."""
        return self._backend.store_candidate_assertion_vectors(
            rows=rows, embed_version=embed_version
        )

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
        return self._backend.claim_candidate_approval(
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
        )

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        """Mark a claimed candidate approval as failed with ``code``."""
        return self._backend.fail_candidate_approval(
            uuid=uuid, namespace=namespace, token=token, code=code
        )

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
        return self._backend.claim_candidate_ingest(
            uuid=uuid,
            namespace=namespace,
            token=token,
            tier=tier,
            started_at=started_at,
            allowed_from=allowed_from,
            keep_episode_uuid=keep_episode_uuid,
        )

    def set_candidate_episode(
        self, *, uuid: str, namespace: str | None, token: str, episode_uuid: str
    ) -> bool:
        """Store the evidence episode uuid on a claimed candidate ingest."""
        return self._backend.set_candidate_episode(
            uuid=uuid, namespace=namespace, token=token, episode_uuid=episode_uuid
        )

    def bind_candidate_subject(
        self, *, uuid: str, namespace: str | None, token: str, subject_uuid: str
    ) -> dict[str, Any] | None:
        """Bind the resolved subject to a claimed candidate ingest."""
        return self._backend.bind_candidate_subject(
            uuid=uuid, namespace=namespace, token=token, subject_uuid=subject_uuid
        )

    def begin_candidate_reject(
        self,
        *,
        uuid: str,
        namespace: str | None,
        token: str | None = None,
        stale_after_s: float = 300.0,
    ) -> dict[str, Any] | None:
        """Begin rejecting a structured candidate, returning its approval fields."""
        return self._backend.begin_candidate_reject(
            uuid=uuid, namespace=namespace, token=token, stale_after_s=stale_after_s
        )

    def abort_candidate_reject(
        self,
        *,
        uuid: str,
        namespace: str | None,
        code: str,
        token: str | None = None,
    ) -> bool:
        """Abort a begun candidate rejection, marking it failed with ``code``."""
        return self._backend.abort_candidate_reject(
            uuid=uuid, namespace=namespace, code=code, token=token
        )

    def list_stuck_candidate_approvals(
        self, *, binding_older_than: str, limit: int
    ) -> list[dict[str, Any]]:
        """Structured candidates the scheduler should advance, across namespaces."""
        return self._backend.list_stuck_candidate_approvals(
            binding_older_than=binding_older_than, limit=limit
        )

    def fetch_mention_candidates(
        self, *, episode_uuid: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Entities the queue episode or its twin mention, for subject resolution."""
        return self._backend.fetch_mention_candidates(
            episode_uuid=episode_uuid, namespace=namespace
        )
