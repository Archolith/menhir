"""Temporal-memory and candidate operations.

Part of menhir.core.backend_protocol; composed by that facade.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TemporalBackend(Protocol):
    """Temporal-memory and candidate operations."""

    async def create_temporal(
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
        """Create a TEMPORAL :Entity node with a target_date. Bypasses enrichment queue.

        Args:
            turn_evidence_uuid: Optional UUID of a :TurnEvidence node for grounding
                               source='user'/'manual' claims at the top trust tier.
        """
        ...

    async def list_temporal_in_window(
        self,
        *,
        window_days: int = 30,
        namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return open TEMPORAL nodes whose target_date is within ±window_days of today.

        ``namespace`` is opt-in and scopes the read to one silo.
        """
        ...

    async def complete_temporal(self, uuid: str) -> bool:
        """Mark a TEMPORAL node as completed. Suppresses hook surfacing."""
        ...

    async def create_candidate(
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
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
        user_statement: str | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Create/refresh a CANDIDATE :Entity node (review tier). Bypasses enrichment queue.

        Idempotent on (source, cluster_id). Candidates are not recalled until approved.
        ``structured`` carries an optional typed payload, written as facts when it is approved.
        """
        ...

    async def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return CANDIDATE nodes for review, newest activity first.

        ``namespace`` is opt-in: omitted lists every silo, supplied narrows to that silo. It is
        declared so the internal backend dispatch can force a pinned client's silo onto it.
        """
        ...

    async def host_repository(
        self, remote_url: str, *, hosted_by: str = ""
    ) -> dict[str, Any]:
        """Mark a remote repository as hosted in the graph."""
        ...

    async def apply_project_observation(
        self,
        observation: dict[str, Any],
        *,
        host_label: str,
        root_path: str,
        name: str,
        scan_started_at: int,
        principal: str,
        upload_id: str,
    ) -> dict[str, Any]:
        """Apply a client-supplied project observation to the structure graph."""
        ...

    async def unhost_repository(self, remote_url: str) -> dict[str, Any]:
        """Mark a hosted repository as no longer hosted."""
        ...

    async def list_hosted_repositories(
        self, *, include_unhosted: bool = False
    ) -> list[dict[str, Any]]:
        """List repositories marked as hosted in the graph."""
        ...

    async def fetch_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Return a single CANDIDATE node by uuid, or None if not a candidate.

        ``namespace`` is opt-in; supplied, a candidate in another silo reads as None. It is
        declared so the internal backend dispatch can force a pinned client's silo onto it.
        """
        ...

    async def promote_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        """Approve: flip a CANDIDATE node to PERSISTENT scope. Returns True on success."""
        ...

    async def reject_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        """Reject through CandidateService.reject; returns its status dict (``rejected`` etc.)."""
        ...

    async def approve_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any]:
        """Approve via the service path: embed the name, promote, then the contradiction check."""
        ...

    async def decide_merge_proposal(
        self,
        keep_uuid: str,
        merge_uuid: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Answer an identity proposal for ``(keep_uuid, merge_uuid)``: approve, keep apart or clear.

        ``keep_uuid`` is the survivor to keep, ``merge_uuid`` the node absorbed. Both must be
        visible ``person`` entities in one silo and in scope, else the call refuses
        (``reason = "not_found"``). Returns a ``{"status": ...}`` dict; diagnostics are uuids and
        codes only. Nothing changes by default: the caller invokes it explicitly."""
        ...

    async def decide_split_suggestion(
        self,
        entity_uuid: str,
        conflict_key: str,
        *,
        decision: str,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Answer a split suggestion for ``(entity_uuid, conflict_key)``: same person or clear.

        ``same_person`` records that the entity is one person, ``clear`` clears that decision.
        Refusals are ``status = "refused"`` with ``reason`` one of
        ``not_found``, ``no_suggestion`` or ``invalid_decision``. Returns a ``{"status": ...}``
        dict; diagnostics are uuids and codes only."""
        ...

    async def request_entity_split(
        self,
        entity_uuid: str,
        *,
        episode_uuids: list[str],
        new_name: str,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        """Preview or split ``entity_uuid`` into itself plus a new entity.

        Preview is the default at every layer; only ``execute=True`` may write, and it requires
        a real embedding of the scrubbed, normalized new name. Refusals are
        ``{"status": "refused", "reason": ...}`` dicts carrying uuids, codes and counts only.
        """
        ...

    async def request_entity_split_undo(
        self,
        split_op_id: str,
        *,
        entity_uuid: str | None = None,
        namespace: str | None = None,
        execute: bool = False,
    ) -> dict[str, Any]:
        """Preview or undo a committed split by op id.

        Without an op id but with ``entity_uuid``, refuses ``op_id_required`` listing the
        entity's standing splits (uuids and states only), filtered to the caller's silo when
        one is given. Only ``execute=True`` may write.
        """
        ...
