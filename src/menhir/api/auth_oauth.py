"""OAuth bearer path and auth error responses.

Part of BearerAuthMiddleware; composed by menhir.api.auth.
"""

from __future__ import annotations

import json
from menhir.api.errors import error_payload, request_id_for_scope
from menhir.api.oauth import OAuthAuthenticationError
from menhir.core.request_context import bind_request_tool_allowlist, reset_request_tool_allowlist
from menhir.mcp.service_access import (
    bind_request_auth_mode, bind_request_oauth_context, bind_request_session, bind_request_tier, reset_request_auth_mode, reset_request_oauth_context, reset_request_session, reset_request_tier,
)
from menhir.api.auth_core import (
    Scope, Receive, Send, logger, _STATUS_ERROR_LABELS, ClientPolicyDenied, authenticate_oauth_bearer,
)

class BearerAuthOAuthMixin:
    """OAuth bearer path and auth error responses."""

    async def _call_with_oauth(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        headers: dict[bytes, bytes],
        auth_value: str,
        qs: dict[str, list[str]],
    ) -> None:
        try:
            principal, policy = await authenticate_oauth_bearer(
                auth_value,
                verifier=self._oauth_verifier,
                client_policy=self._client_policy,
            )
        except OAuthAuthenticationError as exc:
            await self._send_oauth_error(scope, send, exc)
            return
        except ClientPolicyDenied as exc:
            await self._send_auth_error(
                scope,
                send,
                status_code=403,
                detail=str(exc),
                code="client_policy_denied",
            )
            return

        user_id, session_id, client_id, client_name = self._request_session_headers(
            headers,
            path=scope.get("path", ""),
            api_key="",
            qs=qs,
            default_user_id=principal.subject,
            default_client_id=principal.client_id,
            default_client_name=(
                policy.label if policy is not None else principal.client_name
            ),
            trust_identity_headers=False,
        )
        auth_mode_token = bind_request_auth_mode("oauth")
        oauth_context_token = bind_request_oauth_context(
            self._oauth_config,
            principal.scopes,
        )
        session_token = bind_request_session(user_id, session_id, client_id=client_id, client_name=client_name)
        tier_token = bind_request_tier(self._effective_tier(principal.tier))
        tool_policy_token = (
            bind_request_tool_allowlist(policy.allowed_tools)
            if policy is not None
            else None
        )
        try:
            await self.app(scope, receive, send)
        finally:
            if tool_policy_token is not None:
                reset_request_tool_allowlist(tool_policy_token)
            reset_request_session(session_token)
            reset_request_oauth_context(oauth_context_token)
            reset_request_auth_mode(auth_mode_token)
            reset_request_tier(tier_token)

    async def _send_oauth_error(self, scope: Scope, send: Send, exc: OAuthAuthenticationError) -> None:
        # RFC 6750 defines only invalid_request / invalid_token / insufficient_scope
        # as Bearer challenge error codes. ``server_error`` denotes an operational
        # failure on our side — a JWKS/IdP outage or a server misconfiguration —
        # not a caller credential problem. Surface it as 503 with no Bearer error
        # challenge so clients treat it as a transient service failure to retry,
        # rather than a 401 "re-authenticate" that sends them into a token-refresh
        # loop during an outage (N-003).
        if exc.error == "server_error":
            # Log with the request id the client receives so a reported 503 can be
            # found in the server log directly (not by timestamp matching).
            cause = exc.__cause__
            logger.warning(
                "OAuth server_error -> 503: request_id=%s path=%s detail=%s cause=%s",
                request_id_for_scope(scope),
                scope.get("path", ""),
                exc.description,
                type(cause).__name__ if cause is not None else None,
            )
            await self._send_auth_error(
                scope,
                send,
                status_code=503,
                detail=exc.description,
                code="server_error",
            )
            return
        await self._send_auth_error(
            scope,
            send,
            status_code=exc.status_code,
            detail=exc.description,
            code=exc.error,
            www_authenticate=self._oauth_config.challenge(
                error=exc.error,
                description=exc.description,
                scope=exc.scope,
            ),
        )

    async def _send_auth_error(
        self,
        scope: Scope,
        send: Send,
        *,
        status_code: int,
        detail: str,
        code: str,
        www_authenticate: str | None = None,
    ) -> None:
        request_id = request_id_for_scope(scope)
        body = json.dumps(
            error_payload(
                error=_STATUS_ERROR_LABELS.get(status_code, "Forbidden"),
                detail=detail,
                code=code,
                request_id=request_id,
            )
        ).encode()
        response_headers = [
            [b"content-type", b"application/json"],
            [b"content-length", str(len(body)).encode()],
        ]
        if www_authenticate:
            response_headers.append([b"www-authenticate", www_authenticate.encode("latin-1")])
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": response_headers,
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
            }
        )
