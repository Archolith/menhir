"""Pure ASGI auth middleware — avoids BaseHTTPMiddleware SSE stream buffering."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import re
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from menhir.api.client_policy import ClientPolicyAuthority
from menhir.api.client_token_store import ClientTokenStore
from menhir.api.errors import error_payload, request_id_for_scope
from menhir.api.oauth import OAuthAuthenticationError, OAuthTokenVerifier
from menhir.config.auth_mode import AuthMode, auth_mode_from
from menhir.config.oauth import OAuthConfig
from menhir.config.settings import is_loopback_host
from menhir.core.request_context import (
    bind_request_tool_allowlist,
    reset_request_tool_allowlist,
)
from menhir.mcp.service_access import (
    bind_request_auth_mode,
    bind_request_oauth_context,
    bind_request_session,
    bind_request_tier,
    require_trusted_client_identity,
    reset_request_auth_mode,
    reset_request_oauth_context,
    reset_request_session,
    reset_request_tier,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.api.auth.
from menhir.api.auth_core import (
    ASGIApp, Scope, Receive, Send, _EXEMPT_PATHS, _CONTROL_CHAR_RE, _EXEMPT_PATH_PREFIXES, _ADMIN_PATH_PREFIX, _ADMIN_MINT_PATH, LOOPBACK_BOOTSTRAP_ID, _PROXY_FORWARDING_HEADERS, logger, _STATUS_ERROR_LABELS, _SENSITIVE_SINGLETON_HEADERS, _duplicate_sensitive_headers, ClientPolicyDenied, authenticate_oauth_bearer, _identity_header, _is_mcp_path,
)
from menhir.api.auth_session import BearerAuthSessionMixin
from menhir.api.auth_dispatch import BearerAuthDispatchMixin
from menhir.api.auth_client_token import BearerAuthClientTokenMixin
from menhir.api.auth_oauth import BearerAuthOAuthMixin

__all__ = [
    'ASGIApp',
    'Scope',
    'Receive',
    'Send',
    '_EXEMPT_PATHS',
    '_CONTROL_CHAR_RE',
    '_EXEMPT_PATH_PREFIXES',
    '_ADMIN_PATH_PREFIX',
    '_ADMIN_MINT_PATH',
    'LOOPBACK_BOOTSTRAP_ID',
    '_PROXY_FORWARDING_HEADERS',
    'logger',
    '_STATUS_ERROR_LABELS',
    '_SENSITIVE_SINGLETON_HEADERS',
    '_duplicate_sensitive_headers',
    'ClientPolicyDenied',
    'authenticate_oauth_bearer',
    '_identity_header',
    '_is_mcp_path',
    'BearerAuthMiddleware',
    'annotations',
    'asyncio',
    'hashlib',
    'hmac',
    'ipaddress',
    'json',
    'logging',
    're',
    'Callable',
    'Sequence',
    'Any',
    'parse_qs',
    'urlencode',
    'urlsplit',
    'ClientPolicyAuthority',
    'ClientTokenStore',
    'error_payload',
    'request_id_for_scope',
    'OAuthAuthenticationError',
    'OAuthTokenVerifier',
    'AuthMode',
    'auth_mode_from',
    'OAuthConfig',
    'is_loopback_host',
    'bind_request_tool_allowlist',
    'reset_request_tool_allowlist',
    'bind_request_auth_mode',
    'bind_request_oauth_context',
    'bind_request_session',
    'bind_request_tier',
    'require_trusted_client_identity',
    'reset_request_auth_mode',
    'reset_request_oauth_context',
    'reset_request_session',
    'reset_request_tier',
]


class BearerAuthMiddleware(
    BearerAuthSessionMixin,
    BearerAuthDispatchMixin,
    BearerAuthClientTokenMixin,
    BearerAuthOAuthMixin,
):
    """Checks bearer credentials on protected API and MCP requests.

    Two authentication modes coexist:

    **Static bearer keys** (default when OAuth is disabled)
      - ``MENHIR_API_KEY`` / ``MENHIR_AGENT_KEY`` / ``MENHIR_READONLY_KEY`` /
        ``MENHIR_OPERATOR_KEY``
      - MCP paths additionally accept ``?api_key=`` for query-string auth
      - Skipped entirely when no keys are configured (local dev mode), respecting
        the loopback safety guard in settings

    **OAuth resource-server mode** (all protected HTTP surfaces)
      - ``MENHIR_OAUTH_ENABLED=true``
      - Validates JWT access tokens against a configured IdP JWKS for ``/api/*``,
        ``/mcp``, ``/mcp/*``, and ``/mcp-http``
      - Static bearer keys and wildcard/``?api_key=`` are not accepted on
        OAuth-protected routes
      - Scope ``menhir:read`` → readonly, ``menhir:write`` → agent,
        ``menhir:admin`` → operator
      - Raw OAuth tokens are never used as session identifiers or persisted

    **Per-client token tier** (enforced provenance)
      - Enabled by passing a ``client_token_store``; owns protected auth when
        set (like OAuth): static keys and self-declared identity headers are not
        trusted on protected routes.
      - Each bearer token resolves (by sha256 lookup) to a *registered*
        ``client_id``/``client_name``/``tier``. The registered identity is bound
        with ``trust_identity_headers=False`` so a caller cannot relabel itself
        via ``x-menhir-*`` headers — this is the tamper-proof property.
      - Unknown or revoked tokens are rejected 401.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        api_key: str = "",
        operator_key: str = "",
        agent_key: str = "",
        readonly_key: str = "",
        oauth_config: OAuthConfig | None = None,
        oauth_verifier: OAuthTokenVerifier | None = None,
        client_token_store: ClientTokenStore | None = None,
        loopback_bound: bool = True,
        auth_mode: AuthMode | None = None,
        force_readonly: bool = False,
        client_policy: ClientPolicyAuthority | None = None,
        loopback_tool_allowlist: frozenset[str] | None = None,
        allowed_origins: Sequence[str] = (),
    ) -> None:
        self.app = app
        # Browser origins a credential-free loopback grant accepts besides loopback ones
        # (MENHIR_CORS_ORIGINS). Compared exactly, case-insensitively, without a trailing slash.
        self._allowed_origins = frozenset(
            o.strip().lower().rstrip("/") for o in allowed_origins if o.strip()
        )
        # #439: the MCP tools a keyless loopback caller may see and call; None is every tool.
        self._loopback_tool_allowlist = loopback_tool_allowlist
        self._operator_key = operator_key or api_key  # backwards compat: api_key -> operator
        self._agent_key = agent_key
        self._readonly_key = readonly_key
        self._reject_duplicate_tier_keys()
        self._oauth_config = oauth_config or OAuthConfig()
        self._oauth_verifier = oauth_verifier or (
            OAuthTokenVerifier(self._oauth_config) if self._oauth_config.enabled else None
        )
        self._client_token_store = client_token_store
        # Loopback-origin admin is only trusted when the server itself is
        # loopback-bound; on a network bind a same-host reverse proxy would make
        # every request appear to originate from loopback.
        self._loopback_admin_ok = loopback_bound
        self.api_key = self._operator_key
        self._force_readonly = bool(force_readonly)
        self._client_policy = client_policy
        # Single gate: the effective auth mode. The server passes the
        # settings-resolved mode (SSOT); when constructed directly (tests) we
        # derive it from the same signals via the one precedence function, so
        # object-driven and settings-driven callers can never disagree.
        self._auth_mode = auth_mode or auth_mode_from(
            oauth_enabled=self._oauth_config.enabled,
            client_tokens_enabled=self._client_token_store is not None,
            static_keys_present=bool(
                self._operator_key or self._agent_key or self._readonly_key
            ),
        )

    def _reject_duplicate_tier_keys(self) -> None:
        """Refuse to start when two configured tier keys are the same value (CF-31).

        `_resolve_tier` returns on the first match and tries operator first, so a shared value
        silently resolves every caller holding it to the HIGHEST tier it appears in: set
        MENHIR_READONLY_KEY to the operator key and every readonly client is an operator.
        Nothing anywhere validated distinctness, and there is no runtime symptom -- the
        privilege is simply granted.

        Checked here rather than in settings because this is where the three values are finally
        resolved, including the `api_key -> operator` backwards-compatibility fallback above.
        A check on the settings fields alone would miss a legacy `api_key` colliding with a
        separately configured agent or readonly key.

        Empty keys are not configured keys, so they are excluded rather than compared -- the
        ordinary single-key deployment leaves two of the three blank.
        """
        configured = {
            "operator": self._operator_key,
            "agent": self._agent_key,
            "readonly": self._readonly_key,
        }
        names_by_value: dict[str, list[str]] = {}
        for tier_name, key in configured.items():
            if key:
                names_by_value.setdefault(key, []).append(tier_name)
        collisions = sorted(
            tuple(names) for names in names_by_value.values() if len(names) > 1
        )
        if collisions:
            joined = "; ".join(" == ".join(names) for names in collisions)
            raise ValueError(
                "Menhir tier keys must be distinct: "
                f"{joined}. A shared value resolves to the highest matching tier, so the "
                "lower tier grants the higher one's authority."
            )

    @staticmethod
    def _token_matches(token: str, key: str) -> bool:
        """Constant-time token comparison (tracker Q5 — no timing side-channel)."""
        return bool(key) and hmac.compare_digest(token.encode("utf-8"), key.encode("utf-8"))

    @staticmethod
    def _client_is_loopback(scope: Scope) -> bool:
        """Return True when the ASGI request originates from a loopback address."""
        client = scope.get("client")
        host = client[0] if client else ""
        return is_loopback_host(host)

    @staticmethod
    def _host_header_is_loopback(headers: dict[bytes, bytes]) -> bool:
        """Return True unless the request names a non-loopback host.

        DNS rebinding: a web page whose own hostname re-resolves to 127.0.0.1 reaches a
        loopback-bound server from the user's browser, from a loopback peer, with no forwarding
        header, but its Host header still names the attacker's domain. Every credential-free
        loopback grant must therefore also see a loopback Host. A request without Host is not
        a browser request and is left to the peer and forwarding checks.
        """
        raw = headers.get(b"host")
        if raw is None:
            return True
        host = raw.decode("latin-1").strip().lower()
        if host.startswith("["):
            host = host[1:host.find("]")] if "]" in host else host[1:]
        elif host.count(":") == 1:
            host = host.rsplit(":", 1)[0]
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def _is_cross_origin_browser_request(
        self, scope: Scope, headers: dict[bytes, bytes]
    ) -> bool:
        """Return True when a browser page on another origin sent this request.

        The Host check stops DNS rebinding, but a page on any site can still send a body-less
        cross-site POST to http://localhost:<port>/ (Host is localhost). Every credential-free
        loopback grant must refuse it. Non-browser clients (stdio bridge, CLI, BackendClient)
        send no Origin and no Sec-Fetch-Site, so they are unaffected.
        """
        raw_origin = headers.get(b"origin")
        if raw_origin is not None:
            origin = raw_origin.decode("latin-1").strip().lower().rstrip("/")
            if origin in self._allowed_origins:
                return False
            parts = urlsplit(origin)
            host = parts.hostname or ""
            if parts.scheme not in ("http", "https") or not host:
                return True  # includes the opaque "null" origin
            if host == "localhost":
                return False
            try:
                return not ipaddress.ip_address(host).is_loopback
            except ValueError:
                return True
        # Origin can be absent on older browsers; Sec-Fetch-Site still marks a cross-site
        # request. GET/HEAD are excluded so following a link to the explorer keeps working.
        site = headers.get(b"sec-fetch-site", b"").decode("latin-1").strip().lower()
        if site != "cross-site":
            return False
        method = str(scope.get("method", "GET")).upper()
        return scope.get("type") == "websocket" or method not in ("GET", "HEAD")

    @staticmethod
    def _has_proxy_forwarding_header(headers: dict[bytes, bytes]) -> bool:
        """Return True when the request carries a reverse-proxy forwarding header.

        A genuine local caller (loopback ``curl``) never sets these; a same-host
        reverse proxy always appends one that the external client cannot strip.
        Used to close the loopback bootstrap window on a proxied deployment,
        where every external request otherwise presents peer ``127.0.0.1`` and
        would satisfy the loopback check (CT-001).
        """
        return any(h in headers for h in _PROXY_FORWARDING_HEADERS)

    def _resolve_tier(self, token: str) -> str | None:
        """Map a bearer token to its tier, or None if the token is invalid."""
        if self._token_matches(token, self._operator_key):
            return "operator"
        if self._token_matches(token, self._agent_key):
            return "agent"
        if self._token_matches(token, self._readonly_key):
            return "readonly"
        return None

    def _effective_tier(self, tier: str) -> str:
        """Clamp authenticated authority while the candidate fence is active."""
        return "readonly" if self._force_readonly else tier
