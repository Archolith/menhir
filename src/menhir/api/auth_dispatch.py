"""ASGI dispatch across auth modes.

Part of BearerAuthMiddleware; composed by menhir.api.auth.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlencode
from menhir.config.auth_mode import AuthMode
from menhir.core.request_context import bind_request_tool_allowlist, reset_request_tool_allowlist
from menhir.mcp.service_access import (
    bind_request_auth_mode, bind_request_session, bind_request_tier, require_trusted_client_identity, reset_request_auth_mode, reset_request_session, reset_request_tier,
)
from menhir.api.auth_core import (
    Scope, Receive, Send, _EXEMPT_PATHS, _CONTROL_CHAR_RE, _EXEMPT_PATH_PREFIXES, _duplicate_sensitive_headers, _is_mcp_path,
)

class BearerAuthDispatchMixin:
    """ASGI dispatch across auth modes."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        # Route regexes end in `$`, which also matches before a trailing newline, so the
        # router can match a path this gate did not recognise. Refuse control characters.
        if _CONTROL_CHAR_RE.search(path):
            await self._send_auth_error(
                scope,
                send,
                status_code=400,
                detail="Request path contains a control character",
                code="invalid_path",
            )
            return
        is_mcp = _is_mcp_path(path)
        is_api = path.startswith("/api/")
        is_explorer = path == "/explorer" or path.startswith("/explorer/")
        raw_headers = list(scope.get("headers", []))
        headers = dict(raw_headers)

        # Exempt static assets from auth
        if any(path.startswith(prefix) for prefix in _EXEMPT_PATH_PREFIXES):
            await self.app(scope, receive, send)
            return

        if not is_api and not is_mcp and not is_explorer:
            await self.app(scope, receive, send)
            return

        if path in _EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        duplicate_headers = _duplicate_sensitive_headers(raw_headers)
        if duplicate_headers:
            await self._send_auth_error(
                scope,
                send,
                status_code=400,
                detail=f"Duplicate security-sensitive header: {', '.join(duplicate_headers)}",
                code="duplicate_header",
            )
            return

        # Explorer is open to a direct loopback browser, whatever the auth mode. This
        # covers both a loopback-only bind and a local connection to a LAN-bound server;
        # browsers cannot attach a bearer token to ordinary navigation. Forwarded
        # requests are excluded so a same-host reverse proxy cannot turn remote clients
        # into apparent loopback callers.
        #
        # Remote clients remain enforced exactly like /api/* (graph reads AND candidate
        # approve/reject writes), so LAN exposure still requires a credential.
        # CF-8: the forwarding exclusion is now unconditional, which is what the comment above
        # always claimed and the code did not do.
        #
        # It read `(self._loopback_admin_ok or direct_loopback)`. `_loopback_admin_ok` is
        # `loopback_bound` -- a static SERVER-configuration boolean, permanently True on a
        # loopback-bound server -- so the `or` short-circuited and `direct_loopback`, the only
        # term excluding proxy-forwarded requests, was never evaluated. A same-host reverse proxy
        # connects from 127.0.0.1, so it satisfies every remaining condition.
        #
        # Note what is NOT changed: on a loopback bind the BIND is still the boundary, and the
        # peer is not separately required to be loopback. That is deliberate and documented --
        # the explorer is a browser UI and a browser cannot attach a bearer token, so gating it
        # on the peer would make it unreachable rather than hardened. Three existing tests
        # encode that intent, and a first attempt at this fix that copied the admin-mint path's
        # stricter three-way `and` broke all three. The mint path is stricter because it issues
        # credentials; this one has a different contract, and the defect was only ever the
        # unevaluated forwarding term.
        # A loopback Host is also required: a DNS-rebound page is a loopback peer with no
        # forwarding header, and only its Host names the attacker's domain.
        explorer_loopback_ok = (
            (self._loopback_admin_ok or self._client_is_loopback(scope))
            and not self._has_proxy_forwarding_header(headers)
            and self._host_header_is_loopback(headers)
            and not self._is_cross_origin_browser_request(scope, headers)
        )
        if is_explorer and explorer_loopback_ok:
            await self.app(scope, receive, send)
            return

        auth_value = headers.get(b"authorization", b"").decode("latin-1")
        qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))

        # CORS preflight: browsers send OPTIONS with an Origin header and never
        # attach Authorization to a preflight. Let it through untouched so the
        # inner CORSMiddleware (when MENHIR_CORS_ORIGINS is configured) can answer
        # it. A preflight carries no data and no credentials, so this is not an
        # auth bypass — without it the middleware would 401 every preflight before
        # CORS could respond, blocking browser clients on protected routes (N-002).
        if scope.get("method") == "OPTIONS" and b"origin" in headers:
            await self.app(scope, receive, send)
            return

        # Single gate: dispatch on the one resolved auth mode. Only /api/* and
        # /mcp* reach here (other paths returned above), so each mode fully owns
        # protected auth for this request.
        if self._auth_mode is AuthMode.OAUTH:
            await self._call_with_oauth(scope, receive, send, headers=headers, auth_value=auth_value, qs=qs)
            return

        if self._auth_mode is AuthMode.CLIENT_TOKEN:
            await self._call_with_client_token(
                scope, receive, send, headers=headers, auth_value=auth_value, qs=qs, path=path, is_mcp=is_mcp
            )
            return

        if self._auth_mode is AuthMode.NONE:
            # CF-34: a loopback BIND is not proof the CALLER is local.
            #
            # This mode grants unauthenticated access on the reasoning that startup guarantees a
            # loopback bind, so only a local process can connect. A same-host reverse proxy
            # defeats that: it IS a local process, it connects from 127.0.0.1, and it forwards
            # requests from anywhere. Every protected surface is then reachable with no
            # credential at all -- the widest bypass in this cluster, because there is no
            # credential to get wrong.
            #
            # CF-8 fixed the explorer half of exactly this assumption and its commit recorded
            # that the no-auth half was left open. This is that half. A forwarding header is
            # positive evidence the request was relayed, so the peer address proves nothing
            # about the origin and the mode's own precondition does not hold.
            #
            # Refused rather than downgraded to another mode: there is no credential to fall
            # back to, and silently serving a proxied caller is the defect. The message names
            # the fix, because an operator who genuinely wants remote access needs to configure
            # auth, not remove the header.
            if self._has_proxy_forwarding_header(headers):
                await self._send_auth_error(
                    scope,
                    send,
                    status_code=401,
                    detail=(
                        "This server runs with authentication disabled, which is only safe for "
                        "directly-connected local callers. This request carries a proxy "
                        "forwarding header, so it was relayed and its origin cannot be "
                        "established. Configure an API key or per-client tokens to serve "
                        "proxied or remote clients."
                    ),
                    code="proxied_request_without_auth",
                )
                return
            # DNS rebinding: a browser page can reach a loopback bind with a non-loopback Host.
            if not self._host_header_is_loopback(headers):
                await self._send_auth_error(
                    scope,
                    send,
                    status_code=401,
                    detail=(
                        "This server runs with authentication disabled and only answers requests "
                        "addressed to localhost, 127.0.0.1 or [::1]. This request names another "
                        "host. Configure an API key or per-client tokens to serve other hosts."
                    ),
                    code="non_loopback_host_without_auth",
                )
                return
            # A page on another site can reach a loopback bind from the user's browser with a
            # loopback Host; only its Origin (or Sec-Fetch-Site) says where it came from.
            if self._is_cross_origin_browser_request(scope, headers):
                await self._send_auth_error(
                    scope,
                    send,
                    status_code=403,
                    detail=(
                        "This server runs with authentication disabled and does not accept "
                        "requests from web pages on other origins. Add the origin to "
                        "MENHIR_CORS_ORIGINS, or configure an API key or per-client tokens."
                    ),
                    code="cross_origin_without_auth",
                )
                return

            # Loopback no-auth: no tokens, but still capture self-declared per-client
            # identity for provenance/telemetry. Safe because startup guarantees a
            # loopback bind (bind-safety guard). Labels are cooperative, not an
            # enforced security boundary.
            user_id, session_id, client_id, client_name = self._request_session_headers(
                headers, path=path, api_key="", qs=qs, trust_identity_headers=True
            )
            session_token = bind_request_session(
                user_id, session_id, client_id=client_id, client_name=client_name
            )
            # Tool contracts refuse to run without a bound tier, so this mode must bind one
            # or "open access on loopback" lists tools and then rejects every call. The
            # unauthenticated loopback caller is the operator of a single-operator
            # deployment -- the same authority the loopback bootstrap mint grants -- still
            # clamped to readonly while the candidate fence is active.
            tier_token = bind_request_tier(self._effective_tier("operator"))
            # #439: on MCP paths a keyless caller gets the loopback tool set, not every tool.
            # /api/* keeps the operator tier for the CLI and explorer.
            allowlist_token = (
                bind_request_tool_allowlist(self._loopback_tool_allowlist)
                if is_mcp and self._loopback_tool_allowlist is not None
                else None
            )
            try:
                await self.app(scope, receive, send)
            finally:
                if allowlist_token is not None:
                    reset_request_tool_allowlist(allowlist_token)
                reset_request_tier(tier_token)
                reset_request_session(session_token)
            return

        # AuthMode.STATIC — static bearer keys (header or ?api_key= on MCP paths).
        # Query-string API key for MCP paths
        used_query_api_key = False
        if not auth_value.startswith("Bearer ") and is_mcp:
            qs_key = (qs.get("api_key") or [None])[0]
            if qs_key:
                auth_value = f"Bearer {qs_key}"
                used_query_api_key = True

        token_str = auth_value[7:] if auth_value.startswith("Bearer ") else ""
        tier = self._resolve_tier(token_str) if token_str else None
        if tier is not None:
            if used_query_api_key and "api_key" in qs:
                sanitized_qs = {key: values for key, values in qs.items() if key != "api_key"}
                scope = dict(scope)
                scope["query_string"] = urlencode(sanitized_qs, doseq=True).encode("latin-1")
            user_id, session_id, client_id, client_name = self._request_session_headers(
                headers, path=path, api_key=token_str, qs=qs
            )
            auth_mode_token = bind_request_auth_mode("query" if used_query_api_key else "header")
            session_token = bind_request_session(user_id, session_id, client_id=client_id, client_name=client_name)
            tier_token = bind_request_tier(self._effective_tier(tier))
            try:
                # CF-32 at the TRANSPORT boundary, not per-tool. Under static-key auth the
                # caller supplies `client_name`, and both the namespace pin and the tool
                # allowlist key on it with an unknown name meaning "unrestricted" -- so the
                # party being restricted chose whether the restriction applied.
                #
                # `BaseTool.execute` already refuses this, and that check STAYS as
                # defense-in-depth. But it only covers MCP tools: MCP resources and every REST
                # route reached this point with the name already bound and never validated. The
                # boundary belongs here, above dispatch, because every surface passes through
                # it and none of them can opt out.
                try:
                    require_trusted_client_identity()
                except PermissionError as exc:
                    await self._send_auth_error(
                        scope, send, status_code=403, detail=str(exc),
                        code="unknown_client",
                    )
                    return
                await self.app(scope, receive, send)
            finally:
                reset_request_session(session_token)
                reset_request_auth_mode(auth_mode_token)
                reset_request_tier(tier_token)
            return

        await self._send_auth_error(
            scope,
            send,
            status_code=401,
            detail="Missing or invalid API key",
            code="unauthorized",
        )
