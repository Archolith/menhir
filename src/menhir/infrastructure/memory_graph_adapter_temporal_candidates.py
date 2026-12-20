"""Temporal-memory and candidate delegates.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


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
        structured: Any = None,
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

    def reject_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        return self._candidates.reject_candidate(uuid, namespace=namespace)

    def write_approved_candidate(
        self,
        *,
        candidate_uuid: str,
        approval_token: str,
        namespace: str | None,
        subject_uuid: str,
        write: Any,
        read_epoch: int | None,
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

    def claim_candidate_approval(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str,
        token: str,
        tier: str,
        started_at: str,
    ) -> dict[str, Any] | None:
        """Claim a candidate for approval, stamping its token, tier and start time."""
        return self._backend.claim_candidate_approval(
            uuid=uuid,
            namespace=namespace,
            subject_uuid=subject_uuid,
            token=token,
            tier=tier,
            started_at=started_at,
        )

    def fail_candidate_approval(
        self, *, uuid: str, namespace: str | None, token: str, code: str
    ) -> bool:
        """Mark a claimed candidate approval as failed with ``code``."""
        return self._backend.fail_candidate_approval(
            uuid=uuid, namespace=namespace, token=token, code=code
        )
