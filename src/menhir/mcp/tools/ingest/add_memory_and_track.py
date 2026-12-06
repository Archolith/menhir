"""MCP tool: add_memory_and_track."""

from __future__ import annotations

import logging

from menhir.domain.ingest import IDEMPOTENCY_CONFLICT_MESSAGE, IdempotencyKeyConflict
from menhir.domain.turn_role import TURN_ROLES
from menhir.mcp.contracts import ToolScope
from menhir.mcp.formatters import (
    _collect_episode_status,
    _episode_status_guidance,
    _format_episode_status,
    _queue_summary,
)
from menhir.mcp.service_access import get_mcp_session
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.add_memory import failed_write_reason
from menhir.mcp.tools.base import BaseTextTool

logger = logging.getLogger(__name__)


async def add_memory_and_track(
    text: str,
    source: str = "claude-code",
    timeout_s: float = 60.0,
    poll_interval_s: float = 1.0,
    diff: str | None = None,
    turn_evidence_uuid: str | None = None,
    namespace: str = "",
    role: str | None = None,
    idempotency_key: str | None = None,
) -> str:
    """Queue a NEW memory and return a status summary after READY/FAILED/timeout.

    Use this instead of add_memory for a recall-critical write, not after add_memory.
    Timeout does not cancel enrichment; continue observing the returned episode ID.
    READY reports enrichment state and does not guarantee retrieval for a query.

    Args:
        text: Memory content to ingest.
        source: Source provenance label.
        timeout_s: Max seconds to wait for enrichment completion.
        poll_interval_s: Status polling interval in seconds.
        diff: Optional git diff to attach as context for what changed alongside this memory.
        turn_evidence_uuid: Optional UUID of the :TurnEvidence node for the turn this memory was written in the context of. For source='user'/'manual' it also grounds the user-tier claim (an ungrounded claim is downgraded). For every other source it draws the provenance edge only, which is what lets a typed-scalar assertion reach the entities extracted from this memory -- pass it whenever you know it.
        namespace: Silo to write into.
        role: Optional speaker of this text, exactly one of user, assistant, tool, agent, system. Declare it when the text is a raw conversation turn; never write the role into the text. A raw assistant turn is stored for verbatim recall and never extracted. A matching linked :TurnEvidence overrides it. Omit when unsure.
        idempotency_key: Optional key for this write, up to 256 characters. Reuse the same key when you retry a call that failed or timed out, so the memory is stored once; a key reused with different content is refused.

    Returns:
        Episode status summary plus observed state transitions.
    """

    return await AddMemoryAndTrackTool().execute(
        text=text,
        source=source,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        diff=diff,
        turn_evidence_uuid=turn_evidence_uuid,
        namespace=namespace,
        role=role,
        idempotency_key=idempotency_key,
    )


class AddMemoryAndTrackTool(BaseTextTool):
    writes_namespace = True
    write_refusal_prefix = "Cannot store memory"
    name = "add_memory_and_track"
    scope = ToolScope.NAMESPACED
    title = "Add Memory And Track"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = True
    description = (
        "Queue a new memory and observe enrichment until READY, FAILED, or timeout. "
        "To continue observing an existing write, use its episode ID with status tools instead."
    )

    def timeout_for(
        self,
        text: str,
        source: str = "claude-code",
        timeout_s: float = 60.0,
        poll_interval_s: float = 1.0,
        diff: str | None = None,
        turn_evidence_uuid: str | None = None,
        namespace: str = "",
        role: str | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        return max(30, int(timeout_s) + 5)

    async def endpoint(
        self,
        text: str,
        source: str = "claude-code",
        timeout_s: float = 60.0,
        poll_interval_s: float = 1.0,
        diff: str | None = None,
        turn_evidence_uuid: str | None = None,
        namespace: str = "",
        role: str | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Queue a NEW memory and return a status summary after READY/FAILED/timeout.

        Use this instead of add_memory for a recall-critical write, not after add_memory.
        Timeout does not cancel enrichment; continue observing the returned episode ID.
        READY reports enrichment state and does not guarantee retrieval for a query.

        Args:
            text: Memory content to ingest.
            source: Source provenance label.
            timeout_s: Max seconds to wait for enrichment completion.
            poll_interval_s: Status polling interval in seconds.
            diff: Optional git diff to attach as context for what changed alongside this memory.
            turn_evidence_uuid: Optional UUID of the :TurnEvidence node for the turn this memory was written in the context of. For source='user'/'manual' it also grounds the user-tier claim (an ungrounded claim is downgraded). For every other source it draws the provenance edge only, which is what lets a typed-scalar assertion reach the entities extracted from this memory -- pass it whenever you know it.
            namespace: Silo to write into. A pinned client has this forced, and the parameter
                existing is what makes that possible -- the pin is injected only into endpoints
                whose signature declares it.
            role: Optional speaker of this text, exactly one of user, assistant, tool, agent, system. Declare it when the text is a raw conversation turn; never write the role into the text. A raw assistant turn is stored for verbatim recall and never extracted. A matching linked :TurnEvidence overrides it. Omit when unsure.
            idempotency_key: Optional key for this write, up to 256 characters. Reuse the same key when you retry a call that failed or timed out, so the memory is stored once; a key reused with different content is refused.

        Returns:
            Episode status summary plus observed state transitions.
        """
        if role is not None and (not isinstance(role, str) or role not in TURN_ROLES):
            raise McpToolRefusal(f"Cannot store memory: invalid role {role!r}; use one of {', '.join(sorted(TURN_ROLES))}.")
        key = (idempotency_key or "").strip() or None
        if key is not None and len(key) > 256:
            raise McpToolRefusal("Cannot store memory: idempotency_key must be at most 256 characters.")
        backend = self.get_backend()
        session = get_mcp_session()
        write_kwargs: dict[str, str] = {"role": role} if role is not None else {}
        if key is not None:
            write_kwargs["idempotency_key"] = key
        try:
            queued = await backend.queue_episode(
                text,
                user_id=session.user_id,
                session_id=session.session_id,
                source=source,
                diff=diff,
                turn_evidence_uuid=turn_evidence_uuid,
                # CF-220: `add_memory` declares `namespace` and is therefore pinnable; this tool
                # performs the SAME write and did not, so a pinned client escaped its pin simply by
                # calling the sibling. `queue_episode` accepted the argument all along.
                namespace=namespace or None,
                **write_kwargs,
            )
        except ValueError as exc:  # HTTP mode returns a plain ValueError
            if isinstance(exc, IdempotencyKeyConflict) or str(exc) == IDEMPOTENCY_CONFLICT_MESSAGE:
                raise McpToolRefusal(
                    "Cannot store memory: idempotency_key was already used with different content; "
                    "use a new key for a different memory.",
                    code="idempotency_conflict",
                ) from exc
            raise
        if str(queued.get("status") or "") == "failed":
            raise McpToolRefusal(
                f"Failed to queue memory: {failed_write_reason(queued)}", code="write_failed"
            )
        episode_uuid = str(queued.get("episode_id") or "")
        replayed = bool(queued.get("idempotent_replay"))
        if replayed:
            receipt_note = "Already stored (same idempotency_key); nothing new was queued.\n"
        else:
            warning = queued.get("warning")
            receipt_note = f"{warning}\n" if warning else ""
        try:
            row, history, timed_out = await _collect_episode_status(
                backend,
                episode_uuid,
                timeout_s=timeout_s,
                poll_interval_s=poll_interval_s,
            )
            episode_status = _format_episode_status(
                episode_uuid=episode_uuid,
                row=row,
                history=history,
                timed_out=timed_out,
            )
        except Exception as exc:  # noqa: BLE001 - the write is already accepted
            # A diagnostic failure must not hide the receipt or encourage duplicate writes.
            # Do not render exception text: provider/backend errors can contain credentials.
            # CancelledError is a BaseException and deliberately continues to propagate.
            logger.warning("Enrichment tracking unavailable after accepted write (%s)", type(exc).__name__)
            guidance = _episode_status_guidance(state="UNKNOWN", timed_out=False)
            return (
                f"{receipt_note}episode_id: {episode_uuid}\n"
                "write_status: accepted\n"
                "status: UNKNOWN\n"
                "tracking_status: UNAVAILABLE\n"
                f"{guidance}"
            )
        try:
            queue_summary = await _queue_summary(backend)
        except Exception as exc:  # noqa: BLE001 - optional diagnostics cannot hide the receipt
            logger.warning("Queue diagnostics unavailable after accepted write (%s)", type(exc).__name__)
            queue_summary = "queue_status: UNAVAILABLE (accepted write; queue diagnostics unavailable)"
        # Terminal status takes precedence over the original scheduling warning, not over a replay.
        if not replayed and row and row.get("processing_state") in {"ENRICHING", "READY", "FAILED", "SKIPPED"}:
            receipt_note = ""
        return f"{receipt_note}queued_summary: {queue_summary}\n{episode_status}"
