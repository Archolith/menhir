"""Shared constants and helpers for the API auth modules.

Part of menhir.api.auth; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from typing import Any
from menhir.api.client_policy import ClientPolicyAuthority
from menhir.api.oauth import OAuthAuthenticationError, OAuthTokenVerifier

type ASGIApp = Callable


type Scope = dict


type Receive = Callable


type Send = Callable


_EXEMPT_PATHS = frozenset({"/api/health", "/api/ready"})


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


_EXEMPT_PATH_PREFIXES = frozenset({"/explorer/static"})


_ADMIN_PATH_PREFIX = "/api/admin/"


_ADMIN_MINT_PATH = "/api/admin/clients"


LOOPBACK_BOOTSTRAP_ID = "loopback-bootstrap"


_PROXY_FORWARDING_HEADERS = (b"x-forwarded-for", b"x-real-ip", b"forwarded")


logger = logging.getLogger("menhir.api.auth")


_STATUS_ERROR_LABELS = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    503: "Service Unavailable",
}


_SENSITIVE_SINGLETON_HEADERS = frozenset(
    {
        b"authorization",
        *(f"x-menhir-{suffix}".encode() for suffix in (
            "user-id",
            "session-id",
            "client-id",
            "client-name",
            "namespace",
        )),
    }
)


def _duplicate_sensitive_headers(headers: Sequence[tuple[bytes, bytes]]) -> list[str]:
    """Return duplicated auth/identity header names.

    Different HTTP stacks disagree about whether the first or last duplicate wins.
    Rejecting ambiguity prevents a proxy and Menhir from authenticating or attributing
    the same request differently.
    """

    counts: dict[bytes, int] = {}
    for raw_name, _ in headers:
        name = raw_name.lower()
        if name in _SENSITIVE_SINGLETON_HEADERS:
            counts[name] = counts.get(name, 0) + 1
    return sorted(name.decode("ascii", errors="replace") for name, count in counts.items() if count > 1)


class ClientPolicyDenied(PermissionError):
    """The client policy refused a token that otherwise verified."""


async def authenticate_oauth_bearer(
    auth_value: str,
    *,
    verifier: OAuthTokenVerifier | None,
    client_policy: ClientPolicyAuthority | None,
) -> tuple[Any, Any]:
    """Run the OAuth checks for one Authorization value; return (principal, policy entry).

    BearerAuthMiddleware and /readyz both use this, so the public route cannot drift from the
    protected one. Raises OAuthAuthenticationError for the verifier, scheme and token checks, and
    ClientPolicyDenied when the policy refuses. With no policy it accepts, as the middleware
    always has; a caller that needs a policy must check for one first.
    """

    if verifier is None:
        raise OAuthAuthenticationError("server_error", "OAuth verifier is not configured")
    if not auth_value.startswith("Bearer "):
        raise OAuthAuthenticationError("invalid_token", "Missing bearer token")
    principal = await verifier.verify_access_token(auth_value[7:])
    if client_policy is None:
        return principal, None
    try:
        policy = client_policy.require_client(
            client_id=principal.client_id,
            scopes=principal.scopes,
            tier=principal.tier,
        )
    except PermissionError as exc:
        raise ClientPolicyDenied(str(exc)) from exc
    return principal, policy


def _identity_header(headers: dict[bytes, bytes], suffix: bytes) -> str:
    """Read a caller identity header.

    ``x-menhir-*`` is the only accepted spelling. A deprecated ``x-yawn-*`` alias was
    honoured while older client configurations still sent it; none do, and carrying a second
    accepted spelling for caller identity means two ways to assert who you are. Callers must
    apply the same trust gate to the result that they would to any identity header -- this
    helper does no authorization.
    """
    return headers.get(b"x-menhir-" + suffix, b"").decode("latin-1").strip()


def _is_mcp_path(path: str) -> bool:
    """Return True when *path* is an MCP endpoint (SSE root, sub-path, or Streamable HTTP)."""
    return path == "/mcp" or path.startswith("/mcp/") or path == "/mcp-http"
