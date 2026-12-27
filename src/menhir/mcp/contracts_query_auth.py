"""Query-auth allowlist cache and add_memory rate limiting.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Iterable

from menhir.infrastructure.telemetry import record_destructive_op, record_mcp_event
from menhir.mcp.service_access import get_request_session

_QUERY_AUTH_ALLOWED_TOOLS_CACHE: frozenset[str] | None = None
# Tool classes pushed by ``register_query_auth_tools`` (called by menhir.mcp.tools once ALL_TOOLS
# exists), so this module never imports the tool package itself: that import is what used to
# close the contracts/tools cycle.
_QUERY_AUTH_REGISTERED_TOOLS: tuple[type, ...] = ()


def register_query_auth_tools(tools: Iterable[type]) -> None:
    """Register the tool classes the query-auth allowlist is computed from.

    Called by ``menhir.mcp.tools`` right after ``ALL_TOOLS`` is built. Registration
    invalidates the cached allowlist so a later read sees the registered tools.
    """
    global _QUERY_AUTH_REGISTERED_TOOLS, _QUERY_AUTH_ALLOWED_TOOLS_CACHE
    _QUERY_AUTH_REGISTERED_TOOLS = tuple(tools)
    _QUERY_AUTH_ALLOWED_TOOLS_CACHE = None


def _compute_query_auth_allowed_tools() -> frozenset[str]:
    """Compute the set of tools allowed with query-string auth.

    Policy: readonly tools (required_tier == "readonly") + add_memory (temporary,
    for header-less connectors; has its own rate budget).

    Cached after first computation to avoid repeated work. A result computed before any
    tool class is registered is NOT cached: it would freeze an allowlist of only
    add_memory for the rest of the process.
    """
    global _QUERY_AUTH_ALLOWED_TOOLS_CACHE
    if _QUERY_AUTH_ALLOWED_TOOLS_CACHE is not None:
        return _QUERY_AUTH_ALLOWED_TOOLS_CACHE

    registered = _QUERY_AUTH_REGISTERED_TOOLS
    readonly_tools = {
        tool_cls.name
        for tool_cls in registered
        if hasattr(tool_cls, "name") and getattr(tool_cls, "required_tier", "agent") == "readonly"
    }

    result = frozenset(readonly_tools | {"add_memory"})
    if registered:
        _QUERY_AUTH_ALLOWED_TOOLS_CACHE = result
    return result


class _QueryAuthAllowlistProxy:
    """Proxy that computes the allowlist on first access and caches it."""
    def __contains__(self, item: str) -> bool:
        return item in _compute_query_auth_allowed_tools()

    def __iter__(self):
        return iter(_compute_query_auth_allowed_tools())

    def __repr__(self):
        return repr(_compute_query_auth_allowed_tools())

    def __eq__(self, other):
        return _compute_query_auth_allowed_tools() == other


QUERY_AUTH_ALLOWED_TOOLS = _QueryAuthAllowlistProxy()


QUERY_AUTH_ADD_MEMORY_LIMIT = 10


QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS = 600.0


_QUERY_AUTH_SWEEP_BUDGET = 32


_query_add_memory_events: dict[str, deque[float]] = {}


_query_add_memory_lock = threading.Lock()


_query_add_memory_sweep_cursor = 0


def _query_auth_rate_limit_key() -> str:
    session = get_request_session()
    if session is None:
        return "query-auth:anonymous"
    return session.client_id or session.session_id or session.user_id or "query-auth:anonymous"


def _sweep_query_add_memory_keys(current_key: str, cutoff: float) -> None:
    """Remove rate-limit buckets whose window has fully expired (CF-89).

    Only deletes a bucket when pruning against *cutoff* empties it — every timestamp it
    holds is ``<= cutoff``, which is exactly the same state as a fresh deque. Removing a
    fully-expired key is therefore safe, while leaving every bucket that still holds a live
    timestamp (so a caller can never gain a free reset — that would be a rate-limit bypass).

    Work is bounded per call: a round-robin cursor examines at most
    ``_QUERY_AUTH_SWEEP_BUDGET`` keys each sweep, so cost is constant regardless of how the
    dict has grown, and the advancing cursor guarantees every stale key is eventually
    revisited. The caller's own key is never evicted during the call using it.
    """
    global _query_add_memory_sweep_cursor
    keys = list(_query_add_memory_events.keys())
    n = len(keys)
    if n == 0:
        return
    idx = _query_add_memory_sweep_cursor % n
    examined = 0
    while examined < _QUERY_AUTH_SWEEP_BUDGET:
        k = keys[idx % n]
        if k != current_key:
            bucket = _query_add_memory_events.get(k)
            if bucket is not None:
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    del _query_add_memory_events[k]
        idx += 1
        examined += 1
    _query_add_memory_sweep_cursor = idx % n


def _consume_query_add_memory_budget(now: float | None = None) -> tuple[int, float]:
    current = time.time() if now is None else now
    key = _query_auth_rate_limit_key()
    cutoff = current - QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS
    with _query_add_memory_lock:
        _sweep_query_add_memory_keys(key, cutoff)
        bucket = _query_add_memory_events.get(key)
        if bucket is None:
            bucket = deque()
            _query_add_memory_events[key] = bucket
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= QUERY_AUTH_ADD_MEMORY_LIMIT:
            retry_after = max(1.0, QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS - (current - bucket[0]))
            return len(bucket), retry_after
        bucket.append(current)
        return len(bucket), 0.0


def _try_log_query_auth_usage(tool_name: str) -> None:
    """Log query-auth tool invocation for data-driven removal (best-effort, non-blocking)."""
    try:
        record_mcp_event(
            kind="background",
            operation="query_auth_usage",
            payload={"tool": tool_name, "operation": tool_name},
            success=True,
        )
    except Exception:
        pass  # Telemetry failures must never disrupt the caller


def _try_record_destructive_op_mcp(tool_name: str, tier: str) -> None:
    """Record operator-tier MCP tool invocation for audit log (best-effort, non-blocking)."""
    try:
        session = get_request_session()
        user_id = session.user_id if session else ""
        session_id = session.session_id if session else ""
        record_destructive_op(
            surface="mcp",
            name=tool_name,
            tier=tier,
            session_id=session_id,
            user_id=user_id,
        )
    except Exception:
        pass  # Telemetry failures must never disrupt the caller
