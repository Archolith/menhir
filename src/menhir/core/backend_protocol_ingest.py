"""Ingest and destructive memory/namespace operations.

Part of menhir.core.backend_protocol; composed by that facade.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class IngestBackend(Protocol):
    """Ingest and destructive memory/namespace operations."""

    async def queue_episode(
        self,
        text: str,
        *,
        user_id: str,
        session_id: str,
        source: str = "mcp",
        diff: str | None = None,
        flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        occurred_at: str | None = None,
        turn_evidence_uuid: str | None = None,
        user_statement: str | None = None,
        role: str | None = None,
        idempotency_key: str | None = None,
        store_only: bool = False,
        applies_to: str | None = None,
        project: str | None = None,
        situation: str | None = None,
        explicit: bool = False,
    ) -> dict[str, Any]:
        """Queue an episode for enrichment. Returns QueueResult-shaped dict.

        Args:
            idempotency_key: Optional client key; a repeat with the same content returns the
                            existing anchor (idempotent_replay) instead of a second episode.
            role: Optional structured speaker of the episode (never inferred from text).
            turn_evidence_uuid: Optional UUID of a :TurnEvidence node for grounding
                               source='user'/'manual' claims at the top trust tier.
            user_statement: The user's verbatim words the memory is based on; recorded as
                            agent-quoted evidence (provenance only, never a user-tier ground).
        """
        ...

    async def record_turn_evidence(
        self,
        text: str,
        *,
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
    ) -> dict[str, Any]:
        """Capture one turn as a :TurnEvidence node, as `POST /api/turn-evidence` does (#717).

        Idempotent on turn_key (or prompt_id). Returns {turn_id, created, recorded_at,
        occurred_at}; pass turn_id to queue_episode(turn_evidence_uuid=...). Empty text or an
        unknown role raises ValueError.
        """
        ...

    async def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        """Mark a memory node as permanently retained; pin_priority (0-100) orders startup pins."""
        ...

    async def unflag_memory(self, node_uuid: str) -> bool:
        """Remove the permanent retention flag from a memory node."""
        ...

    async def promote_memory(self, node_uuid: str) -> bool:
        """Promote a PERSISTENT memory to PROMOTED: operator-curated, verified ground truth (SSOT-08)."""
        ...

    async def retire_memory(self, node_uuid: str, reason: str = "") -> dict[str, Any]:
        """Hide a memory from default recall (visibility only; reversible with restore_memory).

        Returns ``{"status": "retired" | "already_retired" | "not_found" | "refused", ...}``;
        a refusal carries ``code`` and ``detail``.
        """
        ...

    async def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        """Undo retire_memory. Returns ``{"status": "restored" | "not_retired" | "not_found"}``."""
        ...

    async def delete_memory(self, node_uuid: str) -> bool:
        """Erase a memory by UUID. True if anything was erased.

        Kept boolean for compatibility; use :meth:`erase_memory` when the caller needs to know
        WHICH outcome occurred.
        """
        ...

    async def erase_memory(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, Any]:
        """Erase a memory and report the outcome (CF-165).

        Distinguishes ``erased`` from ``graph_already_absent`` (the node was gone from the
        graph but sidecar content was erased -- the state a merge leaves its absorbed
        participant in) and from ``nothing_to_erase``. A bare bool collapses the middle case
        into "not found", which is exactly wrong: something WAS erased.
        """
        ...

    async def delete_namespace(
        self,
        namespace: str,
        *,
        max_nodes: int = 200,
        force: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete all memory in a namespace silo. Refuses the default namespace.

        Args:
            max_nodes: Safety gate -- refuses (ValueError) when the namespace has more
                nodes than this, unless force=True.
            force: Bypass the max_nodes gate.
            dry_run: Report the node count and would-delete decision without deleting.
        """
        ...

    async def fetch_namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        """Per-namespace build counts: {namespace, state, scalar, integrity}.

        `sections` limits the read to some of "state", "scalar", "integrity" (default all);
        omitted sections are absent from the result. An unknown section raises ValueError.

        `namespace` is required (blank raises ValueError). `episodes_valid_at_unsubmitted` is
        None unless submitted_epoch_millis is given. A failed or empty read raises.
        """
        ...

    async def list_failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        """FAILED evidence-projection episodes in a namespace: [{uuid, processing_error}], by uuid."""
        ...

    async def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        """Promote SESSION-scope entities and RELATES_TO edges of one namespace to PERSISTENT.

        Refuses the default/shared namespace. Returns {namespace, entities_promoted, edges_promoted}.
        """
        ...

    async def reset_namespace(self, namespace: str, *, force: bool = False) -> dict[str, Any]:
        """Delete a namespace as a reset, then purge its turn evidence.

        The delete has delete_namespace's refusals, and `force` lifts its max_nodes gate, but it is
        journaled as a reset, not an erase. Returns {namespace, nodes_deleted, turn_evidence_deleted}.
        """
        ...

    async def enqueue_pending_episode(
        self, episode_uuid: str, *, namespace: str | None = None
    ) -> bool:
        """Re-queue a pending episode for enrichment processing."""
        ...
