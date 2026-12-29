"""Request-scoped caller context shared by API, MCP, and backend adapters.

This module owns only neutral context propagation. Transport-specific session
creation, telemetry, namespace policy, and trust decisions remain with their
adapters.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

from menhir.domain.session import MemorySession

_request_session: ContextVar[MemorySession | None] = ContextVar(
    "menhir_request_session", default=None
)
_request_auth_mode: ContextVar[str] = ContextVar(
    "menhir_request_auth_mode", default="none"
)
_request_tier: ContextVar[str] = ContextVar("menhir_request_tier", default="")
_request_tool_allowlist: ContextVar[frozenset[str] | None] = ContextVar(
    "menhir_request_tool_allowlist", default=None
)
_call_time_limit: ContextVar[float | None] = ContextVar("menhir_call_time_limit", default=None)


def bind_request_session(session: MemorySession) -> Token[MemorySession | None]:
    """Bind an already-resolved caller session to the current request context."""

    return _request_session.set(session)


def reset_request_session(token: Token[MemorySession | None]) -> None:
    """Restore the previous request-scoped caller session."""

    _request_session.reset(token)


def get_request_session() -> MemorySession | None:
    """Return the caller session bound to the current request, if any."""

    return _request_session.get()


def bind_request_auth_mode(mode: str) -> Token[str]:
    """Bind the current transport authentication mode."""

    return _request_auth_mode.set(mode)


def reset_request_auth_mode(token: Token[str]) -> None:
    """Restore the previous authentication mode."""

    _request_auth_mode.reset(token)


def get_request_auth_mode() -> str:
    """Return the authentication mode bound to the current request."""

    return _request_auth_mode.get()


#: Auth modes whose caller identity the server itself established (a registered client token or an
#: OAuth grant). Every other mode -- the shared static key (``header``/``query``/``admin``) or no
#: auth at all -- takes the user id from a header the caller chose.
_VERIFIED_IDENTITY_AUTH_MODES = frozenset({"client_token", "oauth"})


def request_write_auth() -> str:
    """``verified`` or ``self_declared``: how far this request's user id can be trusted.

    Values match ``structure_write_fence.WRITE_AUTH_*``. Background writes with no request do
    not call this; they pass the ``system`` label explicitly.
    """
    if _request_auth_mode.get() in _VERIFIED_IDENTITY_AUTH_MODES:
        return "verified"
    return "self_declared"


def bind_request_tier(tier: str) -> Token[str]:
    """Bind the resolved authorization tier for the current request."""

    return _request_tier.set(tier)


def reset_request_tier(token: Token[str]) -> None:
    """Restore the previous authorization tier."""

    _request_tier.reset(token)


def get_request_tier() -> str:
    """Return the bound authorization tier, or an empty string when unbound."""

    return _request_tier.get()


def bind_request_tool_allowlist(
    tools: frozenset[str],
) -> Token[frozenset[str] | None]:
    """Bind the immutable client-policy tool allowlist for one request."""
    return _request_tool_allowlist.set(frozenset(tools))


def reset_request_tool_allowlist(token: Token[frozenset[str] | None]) -> None:
    _request_tool_allowlist.reset(token)


def get_request_tool_allowlist() -> frozenset[str] | None:
    """Return a policy allowlist, distinguishing unbound from deny-all."""
    return _request_tool_allowlist.get()


def bind_call_time_limit(seconds: float) -> Token[float | None]:
    """Bind how long the current MCP call may run, so an HTTP client under it waits as long."""
    return _call_time_limit.set(seconds)


def reset_call_time_limit(token: Token[float | None]) -> None:
    _call_time_limit.reset(token)


def get_call_time_limit() -> float | None:
    """Return the current MCP call's limit in seconds, or None outside one."""
    return _call_time_limit.get()
