"""MCP tool: add_memory_and_track."""

from __future__ import annotations

import asyncio
import logging
import time

from menhir.core.request_context import get_call_time_limit
from menhir.domain.erased_write import ErasedWriteRefusedError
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
from menhir.mcp.tools.ingest.add_memory import (
    failed_write_reason,
    idempotent_replay_note,
    normalize_idempotency_key,
    queue_refusal,
)
from menhir.mcp.tools.base import BaseTextTool

logger = logging.getLogger(__name__)

#: Extra wait for a status read that stalls, on top of the caller's own ``timeout_s``.
STATUS_READ_MARGIN_S = 5.0
#: Part of the call's time limit kept for the queue summary and the reply.
RECEIPT_MARGIN_S = 7.0


def _status_wait(timeout_s: float, started: float) -> tuple[float, float]:
    """How long to poll, and when to give up, so that a slow write still returns its id (#1810)."""
    limit = get_call_time_limit()
    left = float("inf") if limit is None else started + limit - time.monotonic() - RECEIPT_MARGIN_S
    poll_for = max(0.0, min(timeout_s, left - STATUS_READ_MARGIN_S))
    return poll_for, max(0.0, min(poll_for + STATUS_READ_MARGIN_S, left))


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
        idempotency_key: Optional key for this write, up to 256 characters, unique to this memory (keys are shared by every client of the namespace). Retry a call that errored or timed out with this same tool, arguments and key, so the memory is stored once; the same key with any other text or option is refused, including a retry through add_memory.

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
        # Room for the write, a stalled status read and the queue summary, so the receipt is kept.
        return max(30, int(timeout_s) + 30)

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
            idempotency_key: Optional key for this write, up to 256 characters, unique to this memory (keys are shared by every client of the namespace). Retry a call that errored or timed out with this same tool, arguments and key, so the memory is stored once; the same key with any other text or option is refused, including a retry through add_memory.

        Returns:
            Episode status summary plus observed state transitions.
        """
        if role is not None and (not isinstance(role, str) or role not in TURN_ROLES):
            raise McpToolRefusal(f"Cannot store memory: invalid role {role!r}; use one of {', '.join(sorted(TURN_ROLES))}.")
        key = normalize_idempotency_key(idempotency_key)
        started = time.monotonic()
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
                # Blank and absent must fingerprint alike, or a retry is refused as a conflict.
                diff=diff or None,
                turn_evidence_uuid=turn_evidence_uuid or None,
                # CF-220: `add_memory` declares `namespace` and is therefore pinnable; this tool
                # performs the SAME write and did not, so a pinned client escaped its pin simply by
                # calling the sibling. `queue_episode` accepted the argument all along.
                namespace=namespace or None,
                **write_kwargs,
            )
        except (ValueError, ErasedWriteRefusedError) as exc:
            refusal = queue_refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
        if str(queued.get("status") or "") == "failed":
            raise McpToolRefusal(
                f"Failed to queue memory: {failed_write_reason(queued)}", code="write_failed"
            )
        episode_uuid = str(queued.get("episode_id") or "")
        replayed = bool(queued.get("idempotent_replay"))
        if replayed:
            receipt_note = f"{idempotent_replay_note(queued)}\n"
        else:
            warning = queued.get("warning")
            receipt_note = f"{warning}\n" if warning else ""
        poll_for, give_up_after = _status_wait(timeout_s, started)
        try:
            row, history, timed_out = await asyncio.wait_for(
                _collect_episode_status(
                    backend,
                    episode_uuid,
                    timeout_s=poll_for,
                    poll_interval_s=poll_interval_s,
                ),
                give_up_after,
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
