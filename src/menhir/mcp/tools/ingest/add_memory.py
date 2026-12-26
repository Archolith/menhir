"""MCP tool: add_memory."""

from __future__ import annotations

from typing import Any

from menhir.core.backend_protocol import MemoryBackend
from menhir.mcp.formatters import _queue_summary
from menhir.mcp.service_access import get_mcp_session
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope
from menhir.domain.erased_write import (
    ERASE_IN_PROGRESS_CODE,
    ERASED_CODE,
    ErasedWriteRefusedError,
)
from menhir.domain.ingest import (
    IDEMPOTENCY_CONFLICT_MESSAGE,
    IdempotencyKeyConflict,
    normalize_idempotency_key as _normalize_idempotency_key,
)
from menhir.domain.turn_role import TURN_ROLES


def failed_write_reason(result: dict) -> str:
    """Why queue_episode returned FAILED (#669); an older server sends no reason."""
    return str(result.get("error") or "").strip() or "reason unavailable (see the server log)"


def normalize_idempotency_key(idempotency_key: str | None) -> str | None:
    """The stripped key, None when blank; refuses one over the limit before anything is written.

    Delegates to the shared domain helper so REST, MCP, and direct intake normalize identically;
    the domain's ``ValueError`` becomes an MCP refusal with the same message.
    """

    try:
        return _normalize_idempotency_key(idempotency_key)
    except ValueError as exc:
        raise McpToolRefusal(f"Cannot store memory: {exc}") from exc


def idempotency_conflict_refusal(exc: ValueError) -> McpToolRefusal | None:
    """The refusal for a reused key, or None for any other error.

    HTTP mode re-raises the conflict as a plain ValueError, so it is also matched by its message."""
    if not (isinstance(exc, IdempotencyKeyConflict) or str(exc) == IDEMPOTENCY_CONFLICT_MESSAGE):
        return None
    return McpToolRefusal(
        "Cannot store memory: idempotency_key was already used for a different request (other text "
        "or options). To retry, repeat the original call exactly, with the same tool; use a new key "
        "only for a different memory.",
        code="idempotency_conflict",
    )


def queue_refusal(exc: ValueError | ErasedWriteRefusedError) -> McpToolRefusal | None:
    """The refusal for a queue_episode error: a write an erase forbids, or a reused key.

    Built from the code, so it reads the same in local and HTTP mode."""
    if not isinstance(exc, ErasedWriteRefusedError):
        return idempotency_conflict_refusal(exc)
    advice = (
        "the content was erased. Do not retry this call; use a new idempotency_key only if the "
        "user wants it stored again."
        if exc.code == ERASED_CODE
        else "an erase is in progress. Try the same call again later."
    )
    return McpToolRefusal(f"Cannot store memory: it was not stored, {advice}", code=exc.code)


def idempotent_replay_note(result: dict) -> str:
    """Receipt line for a retry that matched an earlier write."""
    note = "Already stored (same idempotency_key); nothing new was queued."
    if str(result.get("processing_state") or "").upper() == "FAILED":
        note += " That write failed: inspect or repair its episode instead of writing again."
    return note


#: What a direct write an erase forbids says: nothing was stored, and unlike the queue path there
#: is no idempotency key to advise on, so the advice names only the erasure.
ERASE_WRITE_ADVICE = {
    ERASED_CODE: "it cites erased content. Do not retry with that citation.",
    ERASE_IN_PROGRESS_CODE: "an erase is in progress. Try again later.",
}


def erase_write_refusal(
    prefix: str,
    exc: ErasedWriteRefusedError,
    *,
    erased: str = ERASE_WRITE_ADVICE[ERASED_CODE],
) -> McpToolRefusal:
    """The refusal for a direct write (a dated reminder, a todo) an erase forbade.

    ``erased`` is what a permanent refusal advises: it differs per caller, because what the write
    cited and what may be done instead are not the same for a reminder, a todo and a candidate.
    """
    advice = erased if exc.code == ERASED_CODE else ERASE_WRITE_ADVICE[exc.code]
    return McpToolRefusal(f"{prefix}: it was not stored, {advice}", code=exc.code)


async def create_temporal_guarded(
    backend: MemoryBackend,
    *,
    text: str,
    valid_at: str,
    source: str,
    flagged: bool,
    namespace: str,
    turn_evidence_uuid: str | None,
    bootstrap_scope: str | None,
    refusal_prefix: str,
) -> dict[str, Any]:
    """Run the direct TEMPORAL write, turning an erase refusal into an MCP refusal."""
    scope_kwargs: dict[str, object] = {}
    if bootstrap_scope is not None:
        scope_kwargs["bootstrap_scope"] = bootstrap_scope
    try:
        return await backend.create_temporal(
            content=text,
            target_date=valid_at,
            source=source,
            flagged=flagged,
            namespace=namespace or None,
            turn_evidence_uuid=turn_evidence_uuid,
            **scope_kwargs,
        )
    except ErasedWriteRefusedError as exc:
        raise erase_write_refusal(refusal_prefix, exc) from exc


async def add_memory(
    text: str,
    source: str = "claude-code",
    diff: str | None = None,
    type: str = "SEMANTIC",
    valid_at: str | None = None,
    namespace: str = "",
    flagged: bool = False,
    bootstrap_scope: str = "",
    turn_evidence_uuid: str | None = None,
    user_statement: str | None = None,
    role: str | None = None,
    idempotency_key: str | None = None,
) -> str:
    """Queue a memory for enrichment. Use this for facts and decisions. Use add_preference for standing preferences.

    Args:
        text: The memory content to store. Be specific and self-contained.
        source: Where this memory came from (default: claude-code).
        diff: Optional git diff to attach as context for what changed alongside this memory.
        type: Memory type. Use "TEMPORAL" with valid_at to create a time-bound reminder.
        valid_at: ISO date for TEMPORAL memories (YYYY-MM-DD), e.g. "2027-02-16".
                  Required when type="TEMPORAL". Ignored for other types.
                  TEMPORAL + valid_at bypasses the enrichment queue and writes directly:
                  the memory persists immediately but receives no graph enrichment.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        flagged: If True, mark this memory as permanently retained (exempt from decay).
        bootstrap_scope: Optional startup pin: general or workspace:<registered-key>.
        turn_evidence_uuid: Optional UUID of the :TurnEvidence node for the turn this memory was written in the context of. For source='user'/'manual' it also grounds the user-tier claim (an ungrounded claim is downgraded). For every other source it draws the provenance edge only, which is what lets a typed-scalar assertion reach the entities extracted from this memory -- pass it whenever you know it.
                           Required for the user tier; omit to use agent_inference tier.
        user_statement: The user's exact words when this memory records something the user told you (an event, a count, a value, a change: "the deploy failed again", "we moved to Postgres"). Set it whenever you have those words: counts and current values are built only from user statements. Verbatim only, never paraphrased, never your own summary or a third party's words; omit when the memory is your own note. Mutually exclusive with turn_evidence_uuid.
        role: Optional speaker of this text, exactly one of user, assistant, tool, agent, system. Declare it when the text is a raw conversation turn; never write the role into the text. A raw assistant turn is stored for verbatim recall and never extracted. A matching linked :TurnEvidence overrides it. Omit when unsure. Checked on every path, but has no effect for TEMPORAL + valid_at (no extraction).
        idempotency_key: Optional key for this write, up to 256 characters, unique to this memory (keys are shared by every client of the namespace). Retry a call that errored or timed out with the same tool, arguments and key, so the memory is stored (and counted) once; the same key with any other text or option is refused. Not used for TEMPORAL + valid_at.

    Returns:
        Confirmation with the episode ID and counts of nodes/edges created.
    """

    return await AddMemoryTool().execute(text=text, source=source, diff=diff, type=type, valid_at=valid_at, namespace=namespace, flagged=flagged, bootstrap_scope=bootstrap_scope, turn_evidence_uuid=turn_evidence_uuid, user_statement=user_statement, role=role, idempotency_key=idempotency_key)


class AddMemoryTool(BaseTextTool):
    writes_namespace = True
    write_refusal_prefix = "Cannot store memory"
    name = "add_memory"
    scope = ToolScope.NAMESPACED
    title = "Add Memory"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = True
    description = "Queue a memory for enrichment (TEMPORAL + valid_at writes directly instead). Use add_preference for standing preferences."

    async def endpoint(
        self,
        text: str,
        source: str = "claude-code",
        diff: str | None = None,
        type: str = "SEMANTIC",
        valid_at: str | None = None,
        namespace: str = "",
        flagged: bool = False,
        bootstrap_scope: str = "",
        turn_evidence_uuid: str | None = None,
        user_statement: str | None = None,
        role: str | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        """Queue a memory for enrichment. Use this for facts and decisions. Use add_preference for standing preferences.

        Args:
            text: The memory content to store. Be specific and self-contained.
            source: Where this memory came from (default: claude-code).
            diff: Optional git diff to attach as context for what changed alongside this memory.
            type: Memory type. Use "TEMPORAL" with valid_at to create a time-bound reminder.
            valid_at: ISO date for TEMPORAL memories (YYYY-MM-DD), e.g. "2027-02-16".
                      Required when type="TEMPORAL". Ignored for other types.
                      TEMPORAL + valid_at bypasses the enrichment queue and writes directly:
                      the memory persists immediately but receives no graph enrichment.
            namespace: Optional silo to scope this operation to. Empty = default/global behavior.
            flagged: If True, mark this memory as permanently retained (exempt from decay).
            bootstrap_scope: Optional startup pin: general or workspace:<registered-key>.
            turn_evidence_uuid: Optional UUID of the :TurnEvidence node for the turn this memory was written in the context of. For source='user'/'manual' it also grounds the user-tier claim (an ungrounded claim is downgraded). For every other source it draws the provenance edge only, which is what lets a typed-scalar assertion reach the entities extracted from this memory -- pass it whenever you know it.
            user_statement: The user's exact words when this memory records something the user told you (an event, a count, a value, a change: "the deploy failed again", "we moved to Postgres"). Set it whenever you have those words: counts and current values are built only from user statements. Verbatim only, never paraphrased, never your own summary or a third party's words; omit when the memory is your own note. Mutually exclusive with turn_evidence_uuid.
            role: Optional speaker of this text, exactly one of user, assistant, tool, agent, system. Declare it when the text is a raw conversation turn; never write the role into the text. A raw assistant turn is stored for verbatim recall and never extracted. A matching linked :TurnEvidence overrides it. Omit when unsure. Checked on every path, but has no effect for TEMPORAL + valid_at (no extraction).
            idempotency_key: Optional key for this write, up to 256 characters, unique to this memory (keys are shared by every client of the namespace). Retry a call that errored or timed out with the same tool, arguments and key, so the memory is stored (and counted) once; the same key with any other text or option is refused. Not used for TEMPORAL + valid_at.

        Returns:
            Confirmation with the episode ID and counts of nodes/edges created.
        """
        backend = self.get_backend()
        from menhir.domain.bootstrap_scope import normalize_bootstrap_scope
        if role is not None and (not isinstance(role, str) or role not in TURN_ROLES):
            raise McpToolRefusal(f"Cannot store memory: invalid role {role!r}; use one of {', '.join(sorted(TURN_ROLES))}.")

        if (user_statement or "").strip() and turn_evidence_uuid:
            raise McpToolRefusal(
                "Cannot store memory: user_statement and turn_evidence_uuid are mutually "
                "exclusive. Pass the user's verbatim words via user_statement, or the UUID "
                "of an existing :TurnEvidence node via turn_evidence_uuid -- not both."
            )

        normalized_bootstrap_scope = normalize_bootstrap_scope(bootstrap_scope)
        if normalized_bootstrap_scope is not None and not flagged:
            raise McpToolRefusal("Cannot store memory: bootstrap_scope requires flagged=true.")

        # #670: TEMPORAL without valid_at used to queue an ordinary memory with nothing said.
        if type.upper() == "TEMPORAL":
            valid_at = (valid_at or "").strip()
            if not valid_at:
                raise McpToolRefusal(
                    "Cannot store memory: type=TEMPORAL requires valid_at (YYYY-MM-DD).",
                    hint="Pass valid_at for a time-bound reminder, or omit type for an ordinary memory.",
                )

        # TEMPORAL direct-write path — bypasses Graphiti enrichment queue
        if type.upper() == "TEMPORAL" and valid_at:
            result = await create_temporal_guarded(
                backend,
                text=text,
                valid_at=valid_at,
                source=source,
                flagged=flagged,
                namespace=namespace,
                turn_evidence_uuid=turn_evidence_uuid,
                bootstrap_scope=normalized_bootstrap_scope,
                refusal_prefix=self.write_refusal_prefix,
            )
            flag_note = ", flagged=true" if flagged else ""
            if normalized_bootstrap_scope is not None:
                flag_note += f", bootstrap_scope={normalized_bootstrap_scope}"
            return (
                f"Created TEMPORAL memory uuid={result.get('uuid')}, "
                f"target_date={result.get('target_date')}, status=open{flag_note}"
            )

        key = normalize_idempotency_key(idempotency_key)
        session = get_mcp_session()
        scope_kwargs = {}
        if normalized_bootstrap_scope is not None:
            scope_kwargs["bootstrap_scope"] = normalized_bootstrap_scope
        if (user_statement or "").strip():
            scope_kwargs["user_statement"] = user_statement
        if role is not None:
            scope_kwargs["role"] = role
        if key is not None:
            scope_kwargs["idempotency_key"] = key
        try:
            result = await backend.queue_episode(
                text,
                user_id=session.user_id,
                session_id=session.session_id,
                source=source,
                # Blank and absent must fingerprint alike, or a retry is refused as a conflict.
                diff=diff or None,
                namespace=namespace or None,
                flagged=flagged,
                turn_evidence_uuid=turn_evidence_uuid or None,
                **scope_kwargs,
            )
        except (ValueError, ErasedWriteRefusedError) as exc:
            refusal = queue_refusal(exc)
            if refusal is not None:
                raise refusal from exc
            raise
        if str(result.get("status") or "") == "failed":
            raise McpToolRefusal(
                f"Failed to store memory: {failed_write_reason(result)}", code="write_failed"
            )
        flag_note = ", flagged=true" if flagged else ""
        if normalized_bootstrap_scope is not None:
            flag_note += f", bootstrap_scope={normalized_bootstrap_scope}"
        receipt = result.get("warning") or "Queued."
        state = "PENDING"
        if result.get("idempotent_replay"):
            receipt = idempotent_replay_note(result)
            state = str(result.get("processing_state") or "PENDING")
        return (
            f"{receipt} episode_id={result.get('episode_id')}, "
            f"state={state}, nodes={int(result.get('nodes_touched') or 0)}, edges={int(result.get('edges_touched') or 0)}, "
            f"{await _queue_summary(backend)}{flag_note}"
        )
