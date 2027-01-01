from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from typing import Any, Awaitable, Callable, TypeVar, cast

from menhir.infrastructure.http_reply import reply_lost
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.telemetry.async_writer import record_completion
from menhir.infrastructure.telemetry.helpers import _safe_preview_of, _size_of, _utc_now_iso
from menhir.infrastructure.telemetry.store import McpTelemetryStore, telemetry_store
from menhir.core.request_context import (
    bind_call_time_limit,
    get_request_session,
    get_request_tier,
    reset_call_time_limit,
)
from menhir.mcp.service_access import McpOAuthInvocationDenied

#: Execution stage, so a failed row says WHERE it failed (CF-29).
#:
#: HONEST LIMIT, and the reason there is no "committed"/"rolled back" pair here: this wrapper sees
#: only the boundary of `runner()`. It cannot know whether a mutation inside the runner reached the
#: graph. `TIMEOUT` is exactly the case where that is unknown -- the runner was cancelled mid-flight
#: -- which narrows CF-28 to one stage rather than resolving it. Claiming more would be a stage
#: label that lies.
STAGE_DENIED = "denied"       # gates refused before the runner published its arguments
STAGE_FAILED = "failed"       # runner raised; the call did not return
STAGE_TIMEOUT = "timeout"     # runner cancelled at the deadline; commit state UNKNOWN
STAGE_COMPLETED = "completed"  # runner returned


class McpToolRefusal(ValueError):
    """A tool declining a request on purpose: bad input, a missing or foreign object, a refused
    state change.

    The caller receives an MCP error result (``isError``) carrying this message, ``code`` and
    ``hint`` (#669). The message is shown as written, with no exception-type prefix.
    """

    def __init__(self, message: str, *, code: str = "invalid_argument", hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint


class McpToolAccessDenied(PermissionError):
    """The client may not invoke this tool (client policy or MENHIR_CLIENT_TOOLS allowlist).

    Returned as an MCP error result (``isError``) with the same text as before, so a client that
    reads only ``isError`` cannot take the refusal for a result (#503).
    """


def _caller_identity() -> tuple[str | None, str | None, str | None, str | None]:
    """(client_name, client_id, session_id, tier) for the current request, or Nones.

    Read from the request context, which is the same source the namespace pin keys on -- so the
    recorded client is the SERVER-resolved identity, never a value the caller supplied in its
    arguments. A background or internal call has no session and yields Nones, which is the truthful
    answer for work no client invoked.
    """
    session = get_request_session()
    tier = get_request_tier() or None
    if session is None:
        return None, None, None, tier
    return (
        (getattr(session, "client_name", "") or "").strip() or None,
        (getattr(session, "client_id", "") or "").strip() or None,
        (getattr(session, "session_id", "") or "").strip() or None,
        tier,
    )

T = TypeVar("T")
logger = logging.getLogger(__name__)

DEFAULT_MCP_TIMEOUT = int(os.getenv("MENHIR_MCP_TIMEOUT", "120").strip() or "120")

#: Stand-in preview for a call refused before the authorization gates published its arguments
#: (CF-118). A marker rather than NULL: NULL would be indistinguishable from a caller that sent
#: no arguments at all, and the whole point is that this row records an ATTEMPT, not an action.
PREVIEW_UNAUTHORIZED = '{"unauthorized": true}'

#: exception type names that mean the graph store (Neo4j) is unreachable/degraded.
_GRAPH_UNREACHABLE_ERRORS = frozenset(
    {"ServiceUnavailable", "SessionExpired", "SessionError", "DatabaseUnavailable", "TransientError"}
)

#: Backend HTTP statuses that mean "try again later", not "the request was wrong" (#669 review).
_BACKEND_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})

#: Said of a write that ended without an answer. Retrying it blindly can store it twice (#1810).
_WRITE_OUTCOME_UNKNOWN = (
    "The outcome is unknown: the change may already have been made, or may still be running. "
    "Check before trying again."
)


def _graph_unreachable(exc: BaseException) -> bool:
    # By type only (#669): a substring match on "neo4j" also caught validation errors that echo
    # the caller's text.
    return type(exc).__name__ in _GRAPH_UNREACHABLE_ERRORS


def _backend_unreachable(exc: BaseException) -> bool:
    """A stdio client's HTTP call to the Menhir server failed in transport, or the server said
    it is overloaded or unreachable behind a proxy. A plain 500 is a server bug, not an outage:
    it stays ``internal`` so a client does not retry a deterministic failure."""
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a runtime dependency
        return False
    if isinstance(exc, httpx.TransportError):
        return True
    return (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code in _BACKEND_RETRYABLE_STATUSES
    )


def _timed_out(exc: BaseException) -> bool:
    import httpx

    return isinstance(exc, httpx.TimeoutException)


def _telemetry_store_busy(exc: BaseException) -> bool:
    low = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in low or "busy" in low)


def failure_code(exc: BaseException | None, *, writes: bool = False) -> str:
    """The #669 error code for a failure; ``None`` means the call timed out.

    ``unavailable`` tells a client that trying again is safe, so a write whose reply was lost is
    ``timeout`` instead.
    """
    if exc is None:
        return "timeout"
    if isinstance(exc, McpToolRefusal):
        return exc.code
    if isinstance(exc, PermissionError):
        return "access_denied"
    if reply_lost(exc) and (writes or _timed_out(exc)):
        return "timeout"
    if _graph_unreachable(exc) or _backend_unreachable(exc) or _telemetry_store_busy(exc):
        return "unavailable"
    if isinstance(exc, json.JSONDecodeError):  # a malformed server response, not bad input
        return "internal"
    if isinstance(exc, ValueError):
        return "invalid_argument"
    return "internal"


#: Builds a tool's error result: (code, message, hint, is_refusal) -> result.
ErrorResultBuilder = Callable[[str, str, "str | None", bool], Any]


def _diagnose_failure(operation: str, exc: Exception, *, writes: bool = False) -> str:
    """Turn an INFRASTRUCTURE exception into an actionable, caller-facing message, so a degraded
    server explains WHAT is wrong instead of surfacing a bare exception. Non-infra errors keep the
    plain ``Type: message`` form (callers and existing tests rely on it), so this only enriches the
    failure modes a caller cannot otherwise diagnose from the client side."""
    text = str(exc)
    if _telemetry_store_busy(exc):
        return (
            f"{operation}: memory telemetry store is busy/locked (SQLite). The server is DEGRADED "
            "-- a duplicate 'menhir serve' process or an un-checkpointed database is likely "
            "contending for .agent/mcp_telemetry.db. The graph store itself may still be reachable; "
            f"retry shortly or check server health. (original: {type(exc).__name__}: {text})"
        )
    if _graph_unreachable(exc):
        return (
            f"{operation}: graph store (Neo4j) is unreachable or timed out. The server is DEGRADED; "
            f"check the remote graph endpoint. (original: {type(exc).__name__}: {text})"
        )
    if reply_lost(exc):
        advice = _WRITE_OUTCOME_UNKNOWN if writes else "Try again."
        return (
            f"{operation}: the Menhir server did not answer before the connection ended. {advice} "
            f"(original: {type(exc).__name__}: {text})"
        )
    if _backend_unreachable(exc):
        return (
            f"{operation}: the Menhir server is unreachable or returned a server error; check that "
            f"it is running and healthy. (original: {type(exc).__name__}: {text})"
        )
    return f"{type(exc).__name__}: {text}"


def _telemetry_error(exc: Exception) -> str:
    """Return an error label safe to persist without copying arbitrary exception prose.

    Caller-facing diagnostics still use :func:`_diagnose_failure`; the sidecar only needs
    enough information to aggregate failure classes. Arbitrary exception text can contain the
    request body and must not become another durable copy of user content.
    """
    if _telemetry_store_busy(exc):
        return "SQLiteOperationalError: telemetry store busy/locked"
    if _graph_unreachable(exc):
        return f"{type(exc).__name__}: graph store unavailable"
    if reply_lost(exc):
        return f"{type(exc).__name__}: reply lost"
    if _backend_unreachable(exc):
        return f"{type(exc).__name__}: backend unavailable"
    return type(exc).__name__


def _lineage_from_payload(payload: Any) -> tuple[str, str | None]:
    """Resolve durable telemetry lineage from effective request context and structural args.

    Namespace pinning is server policy, so it wins over a caller-supplied namespace. When no
    tenant namespace exists, stamp the explicit default namespace instead of NULL: a current
    telemetry row must never look like pre-lineage historical residue merely because the call
    was global/default-scoped.
    """
    from menhir.domain.namespace import DEFAULT_NAMESPACE

    requested_namespace = ""
    node_uuid: str | None = None
    if isinstance(payload, dict):
        requested_namespace = str(payload.get("namespace") or "").strip()
        for key in ("node_uuid", "memory_uuid", "uuid"):
            value = str(payload.get(key) or "").strip()
            if value:
                node_uuid = value
                break

    pinned_namespace = ""
    try:
        from menhir.mcp.service_access import get_pinned_namespace

        pinned_namespace = str(get_pinned_namespace() or "").strip()
    except Exception:  # pragma: no cover - telemetry lineage is best-effort
        pinned_namespace = ""

    namespace = pinned_namespace or requested_namespace or DEFAULT_NAMESPACE
    return namespace, node_uuid


async def track_mcp_call(
    *,
    kind: str,
    operation: str,
    payload: Any,
    runner: Callable[[], Awaitable[T]],
    store: McpTelemetryStore = telemetry_store,
    timeout: int = DEFAULT_MCP_TIMEOUT,  # noqa: ASYNC109 -- public tool contract
    error_mapper: Callable[[str], T] | None = None,
    effective_payload: Callable[[], Any | None] | None = None,
    error_result: ErrorResultBuilder | None = None,
    writes: bool = False,
) -> T:
    """Measure and persist one MCP call around an async runner.

    Returns an error instead of raising so Claude always gets a response. With ``error_result``
    (tools, #669) every failure is built by it: one shape, flagged ``isError``. Without it
    (resources) a failure is an ``error_mapper`` value or an ``Error: ...`` string.
    Applies an async timeout (default 120s) to prevent indefinite hangs. ``writes`` marks a call
    that may change something: ending without an answer is then reported as an unknown outcome.

    ``payload`` is used only for sizing and a privacy-minimized preview. Tool callers may provide
    ``effective_payload`` to publish the structural arguments only after authorization, allowlist
    checks, and namespace pinning have completed. If a protected runner is denied before that
    point, telemetry falls back to the server-side pinned/default namespace and does not treat raw
    caller UUID/namespace arguments as ownership.

    THE PREVIEW OBEYS THE SAME RULE AS THE LINEAGE (CF-118). It used to be rendered from the RAW
    caller kwargs, eagerly, before the runner ran -- so a call refused at the tier or allowlist gate
    still persisted the identifiers that caller chose. The values are redacted and caller-known, so
    this is not a disclosure; what it is, is attacker-controlled content in the operator's durable
    audit trail, one row per attempt, indistinguishable from a namespace the server actually acted
    on. A refused call now persists ``PREVIEW_UNAUTHORIZED`` instead.

    An authorized call previews the EFFECTIVE payload, which is also strictly more accurate: the
    raw preview showed a pinned client's *requested* namespace rather than the one the server
    enforced.
    """

    started_at = _utc_now_iso()
    started = time.perf_counter()
    # Sizing stays on the raw payload: it measures what the caller actually sent, discloses
    # nothing, and is the only signal that survives a refusal.
    input_size = _size_of(payload) if payload is not None else None

    def _published_payload() -> tuple[Any, bool]:
        """(payload to describe, whether the gates published it).

        ``effective_payload is None`` means a caller with no gates to pass -- background/internal
        work -- so its raw payload IS its effective one.
        """
        if effective_payload is None:
            return payload, True
        try:
            published = effective_payload()
        except Exception:  # pragma: no cover - telemetry lineage is best-effort
            logger.warning("Failed to resolve effective MCP telemetry lineage", exc_info=True)
            return None, False
        return (published, True) if published is not None else (None, False)

    def _resolved_lineage() -> tuple[str, str | None]:
        lineage_payload, _authorized = _published_payload()
        return _lineage_from_payload(lineage_payload)

    def _resolved_preview() -> str | None:
        described, authorized = _published_payload()
        if not authorized:
            return PREVIEW_UNAUTHORIZED
        return _safe_preview_of(described) if described is not None else None

    def _resolved_stage(outcome: str) -> str:
        """DENIED wins over the outcome. A call refused at the tier/allowlist gate raises inside
        the runner like any other failure, so the exception path alone cannot tell "your request
        was rejected" from "the work broke" -- which is the distinction an operator triaging a
        failure needs first. Non-published arguments is the same signal `PREVIEW_UNAUTHORIZED`
        already keys on (CF-118), reused rather than re-derived."""
        _described, authorized = _published_payload()
        return outcome if authorized else STAGE_DENIED

    # Resolved BEFORE the runner: the request context belongs to the caller at this point, and a
    # runner that swaps or clears it must not change who the row says invoked the call.
    client_name, client_id, session_id, tier = _caller_identity()

    limit_token = bind_call_time_limit(timeout)
    try:
        result = await await_with_backoff_aware_timeout(runner(), timeout_s=timeout)
    except asyncio.TimeoutError:
        completed_at = _utc_now_iso()
        duration_ms = int((time.perf_counter() - started) * 1000)
        error_msg = (
            f"TIMEOUT: {operation} exceeded {timeout}s limit. The server may be DEGRADED -- a "
            "synchronous store call (a locked telemetry DB or an unreachable graph) can block the "
            "event loop so the call cannot return sooner. Check server health."
        )
        if writes:
            error_msg = f"{error_msg} {_WRITE_OUTCOME_UNKNOWN}"
        logger.error("%s (duration=%dms)", error_msg, duration_ms)
        namespace, node_uuid = _resolved_lineage()
        try:
            await asyncio.to_thread(store.record,
                kind=kind,
                operation=operation,
                started_at=started_at,
                completed_at=completed_at,
                duration_ms=duration_ms,
                success=False,
                error=f"TimeoutError: exceeded {timeout}s",
                input_size=input_size,
                result_size=None,
                payload_preview=_resolved_preview(),
                namespace=namespace,
                node_uuid=node_uuid,
                client_name=client_name,
                client_id=client_id,
                session_id=session_id,
                tier=tier,
                stage=_resolved_stage(STAGE_TIMEOUT),
            )
        except sqlite3.Error:
            logger.exception("Failed to record timeout telemetry")
        if error_result is not None:
            return cast(T, error_result("timeout", error_msg, None, False))
        if error_mapper is not None:
            return error_mapper(error_msg)
        return cast(T, f"Error: {error_msg}")
    except Exception as exc:
        completed_at = _utc_now_iso()
        duration_ms = int((time.perf_counter() - started) * 1000)
        error_msg = _diagnose_failure(operation, exc, writes=writes)
        if isinstance(exc, McpToolRefusal):
            logger.info("MCP %s/%s refused after %dms: %s", kind, operation, duration_ms, exc)
        else:
            logger.error("MCP %s/%s failed after %dms: %s", kind, operation, duration_ms, error_msg)
        namespace, node_uuid = _resolved_lineage()
        try:
            await asyncio.to_thread(store.record,
                kind=kind,
                operation=operation,
                started_at=started_at,
                completed_at=completed_at,
                duration_ms=duration_ms,
                success=False,
                error=_telemetry_error(exc),
                input_size=input_size,
                result_size=None,
                payload_preview=_resolved_preview(),
                namespace=namespace,
                node_uuid=node_uuid,
                client_name=client_name,
                client_id=client_id,
                session_id=session_id,
                tier=tier,
                stage=_resolved_stage(STAGE_FAILED),
            )
        except sqlite3.Error:
            logger.exception("Failed to record error telemetry")
        if isinstance(exc, McpOAuthInvocationDenied):
            from mcp.types import CallToolResult, TextContent

            return cast(
                T,
                CallToolResult(
                    content=[TextContent(type="text", text=exc.description)],
                    isError=True,
                    _meta={"mcp/www_authenticate": exc.challenge},
                ),
            )
        if error_result is not None:
            if isinstance(exc, McpToolRefusal):
                return cast(T, error_result(exc.code, str(exc), exc.hint, True))
            if isinstance(exc, McpToolAccessDenied):
                # Keep the plain PermissionError wording clients and the deploy smoke probe know.
                return cast(T, error_result("access_denied", f"PermissionError: {exc}", None, False))
            return cast(T, error_result(failure_code(exc, writes=writes), error_msg, None, False))
        if isinstance(exc, McpToolRefusal):
            from mcp.types import CallToolResult, TextContent

            return cast(
                T,
                CallToolResult(content=[TextContent(type="text", text=str(exc))], isError=True),
            )
        if isinstance(exc, McpToolAccessDenied):
            from mcp.types import CallToolResult, TextContent

            # Keep the plain PermissionError wording clients and the deploy smoke probe know.
            denial = f"PermissionError: {exc}"
            text = error_mapper(denial) if error_mapper is not None else None
            return cast(
                T,
                CallToolResult(
                    content=[TextContent(type="text", text=text or f"Error: {denial}")],
                    isError=True,
                ),
            )
        if error_mapper is not None:
            return error_mapper(error_msg)
        return cast(T, f"Error: {error_msg}")
    finally:
        reset_call_time_limit(limit_token)

    completed_at = _utc_now_iso()
    duration_ms = int((time.perf_counter() - started) * 1000)
    result_size = _size_of(result) if result is not None else None
    logger.info("MCP %s/%s completed in %dms", kind, operation, duration_ms)
    namespace, node_uuid = _resolved_lineage()
    try:
        await record_completion(store,
            kind=kind,
            operation=operation,
            started_at=started_at,
            completed_at=completed_at,
            duration_ms=duration_ms,
            success=True,
            error=None,
            input_size=input_size,
            result_size=result_size,
            payload_preview=_resolved_preview(),
            namespace=namespace,
            node_uuid=node_uuid,
            client_name=client_name,
            client_id=client_id,
            session_id=session_id,
            tier=tier,
            stage=STAGE_COMPLETED,
        )
    except sqlite3.Error:
        logger.exception("Failed to record success telemetry")
    return result
