"""BaseTool contracts.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

import inspect
import json
from functools import wraps
from typing import TYPE_CHECKING, Any, Awaitable
from menhir.core.backend_protocol import MemoryBackend
from menhir.core.request_context import get_request_tool_allowlist
from menhir.core.tenancy import NAMESPACE_TARGET_OPERATIONS, namespace_target_refusal
from menhir.mcp.service_access import (
    build_memory_backend, get_client_tool_allowlist, get_pinned_namespace, oauth_tool_scope_denial, get_request_tier, request_uses_query_auth, require_trusted_client_identity,
)
from menhir.mcp.telemetry import track_mcp_call
from menhir.mcp.telemetry.tracker import McpToolAccessDenied, McpToolRefusal
from menhir.mcp.contracts_core import (
    logger, _safe_precompute, _as_fastmcp_tool_result, render_json, _tier_allows,
)
from menhir.mcp.contracts_query_auth import (
    QUERY_AUTH_ALLOWED_TOOLS, QUERY_AUTH_ADD_MEMORY_LIMIT, QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS, _consume_query_add_memory_budget, _try_log_query_auth_usage, _try_record_destructive_op_mcp,
)
if TYPE_CHECKING:
    from fastmcp import FastMCP


def _attach_background_warnings(result: str, warnings: list[str]) -> str:
    """Append buffered background warnings to a text tool result.

    A result that parses as a JSON object stays JSON: the warnings go under a
    ``"background_errors"`` list key (key order and ASCII escaping are kept), so a caller that
    parses the result is not broken by trailing text. Plain text, an array, or invalid JSON keeps the ``[background-error]`` line append.
    """
    stripped = result.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            existing = parsed.get("background_errors")
            parsed["background_errors"] = [
                *(existing if isinstance(existing, list) else []),
                *warnings,
            ]
            return json.dumps(parsed, ensure_ascii=stripped.isascii())
    warn_block = "\n".join(f"[background-error] {w}" for w in warnings)
    return f"{result or ''}\n\n{warn_block}"


class BaseTool:
    """Contract base for MCP tools."""

    name: str
    description: str

    #: Human-facing display name surfaced to clients (e.g. ChatGPT tool UI).
    title: str

    #: Exact OAuth scopes the connector must grant to invoke this tool. Must match
    #: required_tier per _TIER_OAUTH_SCOPES; enforced by validate_tool_metadata.
    oauth_scopes: tuple[str, ...]

    #: MCP ToolAnnotations safety hints -- declared per tool, never defaulted, so a
    #: new tool cannot ship without a human deciding what each hint claims.
    read_only_hint: bool
    destructive_hint: bool
    open_world_hint: bool

    response_kind = "text"
    required_tier: str = "agent"  # minimum tier required to invoke this tool

    #: True when this tool's `namespace` names the graphiti group a write lands in. Such a
    #: namespace must be a valid group_id, checked at call time (#671); a read only gets a note.
    writes_namespace: bool = False
    #: How a refused write names itself ("Cannot store memory: ...").
    write_refusal_prefix: str = "Cannot store"

    #: How this tool relates to tenant data. See :class:`ToolScope`.
    #:
    #: Deliberately declared with NO default that grants reach. `None` means "nobody has
    #: decided", and `assert_tool_scopes_declared` refuses to start on it -- so the failure mode
    #: for a newly added tool is a loud startup error rather than a tool silently outside the
    #: pin's reach, which is how every finding in this cluster came to exist.
    scope: str | None = None

    def get_backend(self) -> MemoryBackend:
        return build_memory_backend()

    @property
    def operation(self) -> str:
        return self.name

    def error_mapper(self, error_text: str) -> str | None:
        return None

    def error_result(self, code: str, message: str, hint: str | None, refusal: bool) -> Any:
        """This tool's failure, in the one shape every tool uses (#669).

        ``isError`` is set and ``structuredContent`` carries ``{ok: false, tool, error: {code,
        message, hint?}}``. The text is that envelope for a JSON tool; for a text tool it is the
        message (``Error: `` first unless the tool refused on purpose), plus a hint line.
        """
        from mcp.types import CallToolResult, TextContent

        error: dict[str, Any] = {"code": code, "message": message}
        if hint:
            error["hint"] = hint
        envelope = {"ok": False, "tool": self.operation, "error": error}
        if self.response_kind == "json":
            text = render_json(envelope)
        else:
            text = message if refusal else f"Error: {message}"
            if hint:
                text = f"{text}\nHint: {hint}"
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structuredContent=envelope,
            isError=True,
        )

    def call_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs:
            return dict(kwargs)
        if not args:
            return {}
        return {"args": list(args)}

    def timeout_for(self, *args: Any, **kwargs: Any) -> int:
        return 120

    def endpoint(self, *args: Any, **kwargs: Any) -> Awaitable[str]:
        """Typed MCP signature plus tool implementation."""
        raise NotImplementedError(f"{type(self).__name__} must implement endpoint()")

    def _accepts_namespace(self) -> bool:
        """True when this tool's endpoint takes a `namespace` parameter."""
        cached = getattr(type(self), "_namespace_param_cached", None)
        if cached is None:
            try:
                cached = "namespace" in inspect.signature(self.endpoint).parameters
            except (TypeError, ValueError):
                cached = False
            type(self)._namespace_param_cached = cached
        return cached

    def _apply_pinned_namespace(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Force a pinned client's namespace, overriding whatever it passed.

        Server-side config (MENHIR_CLIENT_NAMESPACES) wins over the caller's own
        argument -- that is the point. A client pinned to a namespace cannot escape
        it, whether by passing another namespace or by omitting the argument
        entirely (a small model does both). Unpinned clients are untouched, so
        default behavior is unchanged.

        The one exception is a tool whose namespace is the TARGET of a whole-silo mutation
        (`NAMESPACE_TARGET_OPERATIONS`). Forcing the pin there would delete or reset the
        caller's own silo when it named another, so a foreign value is refused instead
        (#1380). An omitted value still gets the pin.
        """
        pinned = get_pinned_namespace()
        if not pinned or not self._accepts_namespace():
            return kwargs
        requested = str(kwargs.get("namespace") or "").strip()
        action = NAMESPACE_TARGET_OPERATIONS.get(self.name)
        if action is not None:
            refusal = namespace_target_refusal(requested, pin=pinned, action=action)
            if refusal:
                raise McpToolRefusal(refusal, code="outside_namespace")
        if requested and requested != pinned:
            logger.warning(
                "namespace pin: client requested namespace=%r for `%s`; forcing %r",
                requested,
                self.name,
                pinned,
            )
        return {**kwargs, "namespace": pinned}

    async def execute(self, *args: Any, **kwargs: Any) -> str:
        error_mapper = None
        if type(self).error_mapper is not BaseTool.error_mapper:
            error_mapper = self.error_mapper
        telemetry_effective_payload: dict[str, Any] | None = None

        async def _runner() -> str:
            nonlocal telemetry_effective_payload
            if request_uses_query_auth() and self.name not in QUERY_AUTH_ALLOWED_TOOLS:
                raise PermissionError(
                    f"query-string auth cannot invoke `{self.name}`; use Authorization header for write/admin tools"
                )
            if request_uses_query_auth():
                # Log query-auth usage for data-driven removal decision
                _try_log_query_auth_usage(self.name)
                if self.name == "add_memory":
                    count, retry_after = _consume_query_add_memory_budget()
                    if retry_after > 0:
                        raise PermissionError(
                            "query-string auth rate limit exceeded for `add_memory`; "
                            f"retry in about {int(retry_after)}s (limit {QUERY_AUTH_ADD_MEMORY_LIMIT} per "
                            f"{int(QUERY_AUTH_ADD_MEMORY_WINDOW_SECONDS)}s)"
                        )
            # CF-32: identity BEFORE policy. Both gates below key on `client_name`, and under
            # static-key auth the caller supplies that value itself -- so without this check a
            # holder of the shared key selected its own pin and its own allowlist by naming
            # itself something unconfigured, and an unknown name meant unrestricted.
            require_trusted_client_identity()

            # CF-34: FAIL CLOSED ON AN ABSENT TIER.
            #
            # The old form conjoined a truthiness check with the allows check, so an unbound
            # tier short-circuited to a PASS. (Described rather than quoted: the guard test
            # greps this function's source, so quoting the defect re-trips it.) The safe
            # default for an authorization check is to deny when it cannot determine the subject,
            # and this one admitted. It was never network-reachable -- HTTP binds a tier in the auth
            # middleware -- but it made the gate conditional on the transport having done its job,
            # which is the shape that turns a future refactor moving a call off that path into a
            # silent authorization hole rather than a crash.
            #
            # The empty tier used to be a DOCUMENTED supported state for local stdio. It is not any
            # more: `bind_stdio_local_trust()` (mcp/server.py:63) binds operator explicitly for that
            # process, which is the same trust decision made visibly instead of implicitly. Owner
            # ruling 2026-08-22: absent tier becomes denial, and every legitimate in-process path
            # binds one deliberately.
            tier = get_request_tier()
            if not tier:
                raise PermissionError(
                    f"No request tier is bound; refusing to invoke `{self.name}`. "
                    "Every caller must bind one -- HTTP via the auth middleware, stdio via "
                    "bind_stdio_local_trust()."
                )
            if not _tier_allows(tier, self.required_tier):
                declared_oauth_scopes = getattr(self, "oauth_scopes", ())
                oauth_denial = (
                    oauth_tool_scope_denial(
                        tool_name=self.name,
                        minimum_scope=declared_oauth_scopes[0],
                    )
                    if declared_oauth_scopes
                    else None
                )
                if oauth_denial is not None:
                    raise oauth_denial
                raise PermissionError(
                    f"Token tier '{tier}' cannot invoke `{self.name}` (requires '{self.required_tier}')"
                )
            # Per-client tool allowlist (MENHIR_CLIENT_TOOLS): defense in depth for
            # the list_tools filter. A restricted client that calls a tool outside
            # its allowlist -- whether it guessed the name or ignored tools/list --
            # is refused. Empty allowlist = unrestricted, so unnamed/unconfigured
            # callers are untouched.
            # A bound production client policy decides alone, and an empty one denies all; only
            # without one does MENHIR_CLIENT_TOOLS apply. The message names whichever refused, and
            # the refusal returns isError (#503).
            policy_allowlist = get_request_tool_allowlist()
            if policy_allowlist is not None:
                if self.name not in policy_allowlist:
                    raise McpToolAccessDenied(
                        f"Client is not permitted to invoke `{self.name}` "
                        "(restricted by the server's client policy)"
                    )
            else:
                allowlist = get_client_tool_allowlist()
                if allowlist and self.name not in allowlist:
                    raise McpToolAccessDenied(
                        f"Client is not permitted to invoke `{self.name}` "
                        "(restricted by MENHIR_CLIENT_TOOLS allowlist)"
                    )
            # Before the audit record: a namespace-target refusal (#1380) changes nothing, and
            # the audit must not show a delete that never ran.
            call_kwargs = self._apply_pinned_namespace(kwargs)
            # Record destructive ops (operator tier) for audit
            if self.required_tier == "operator":
                _try_record_destructive_op_mcp(self.name, tier)
            if self.writes_namespace:
                from menhir.domain.namespace import namespace_group_id_error

                namespace_error = namespace_group_id_error(call_kwargs.get("namespace"))
                if namespace_error is not None:
                    raise McpToolRefusal(f"{self.write_refusal_prefix}: {namespace_error}")
            telemetry_effective_payload = self.call_payload(*args, **call_kwargs)
            return await self.endpoint(*args, **call_kwargs)

        preview_payload = _safe_precompute(
            "call_payload", self.name, lambda: self.call_payload(*args, **kwargs), {}
        )
        call_timeout = _safe_precompute(
            "timeout_for", self.name, lambda: self.timeout_for(*args, **kwargs), 120
        )
        result = await track_mcp_call(
            kind="tool",
            operation=self.operation,
            payload=preview_payload,
            runner=_runner,
            timeout=call_timeout,
            error_mapper=error_mapper,
            effective_payload=lambda: telemetry_effective_payload,
            error_result=self.error_result,
        )
        try:
            from menhir.core.backend_impl import drain_client_warnings
            warnings = drain_client_warnings()
        except Exception:
            # Runs AFTER track_mcp_call already returned a successful result -- a
            # failure here must not turn a completed call into an undiagnosable
            # error for the caller. Log and treat as "no background warnings".
            logger.exception(
                "drain_client_warnings failed after tool `%s`; omitting background warnings",
                self.name,
            )
            warnings = []
        if warnings and isinstance(result, str):
            result = _attach_background_warnings(result, warnings)
        elif warnings:
            logger.warning(
                "Background client warnings omitted from non-text MCP result for %s",
                self.name,
            )
        return result or ""

    def registered_description(self) -> str:
        """The description handed to FastMCP at registration.

        The curated class attribute leads, because it is the one line written to be read by a
        model choosing a tool. The endpoint docstring follows when there is one, since it
        carries the argument documentation the class attribute does not. Before this, neither
        reached the client: `mcp.tool()` was called with no `description=`, and 36 of the 54
        endpoints have no docstring for `@wraps` to copy.

        A docstring that opens with the curated sentence would repeat it, as 13 tools did, so
        that leading repeat is dropped and only the rest of the docstring follows.
        """
        curated = (self.description or "").strip()
        detail = (self.endpoint.__doc__ or "").strip()
        if curated and detail:
            first, sep, rest = detail.partition("\n\n")
            flat_first, flat_curated = " ".join(first.split()), " ".join(curated.split())
            if flat_first.lower().startswith(flat_curated.lower()):
                remainder = flat_first[len(flat_curated):].strip()
                detail = f"{remainder}{sep}{rest}".strip() if remainder else rest.strip()
        if detail and detail != curated:
            return f"{curated}\n\n{detail}" if curated else detail
        return curated

    def register(self, mcp: FastMCP) -> None:
        target = self.endpoint

        # Standalone fastmcp (the stdio gateway) serializes a returned CallToolResult into the
        # text and leaves isError unset; its own ToolResult carries isError through, directly
        # and via the gateway's call_tool proxy (#669). The MCP SDK passes CallToolResult as is.
        standalone_fastmcp = "structured_output" not in inspect.signature(mcp.tool).parameters

        @wraps(target)
        async def handler(*args: Any, **kwargs: Any) -> str:
            result = await self.execute(*args, **kwargs)
            if standalone_fastmcp:
                return _as_fastmcp_tool_result(result)
            return result

        handler.__name__ = self.name
        handler.__qualname__ = self.name
        from mcp.types import ToolAnnotations

        tool_options: dict[str, Any] = dict(
            title=self.title,
            description=self.registered_description(),
            annotations=ToolAnnotations(
                title=self.title,
                readOnlyHint=self.read_only_hint,
                destructiveHint=self.destructive_hint,
                openWorldHint=self.open_world_hint,
            ),
            meta={
                "securitySchemes": [
                    {"type": "oauth2", "scopes": list(self.oauth_scopes)},
                ],
            },
        )
        # Menhir runs on the MCP SDK's FastMCP implementation, while some
        # descriptor-only tests use the standalone fastmcp package. Disable
        # inferred output schemas through the option supported by each runtime
        # so a protocol-native CallToolResult is passed through unchanged.
        tool_parameters = inspect.signature(mcp.tool).parameters
        if "structured_output" in tool_parameters:
            tool_options["structured_output"] = False
        elif "output_schema" in tool_parameters:
            tool_options["output_schema"] = None
        mcp.tool(**tool_options)(handler)


class BaseTextTool(BaseTool):
    """Base class for prose/text-returning tools."""

    response_kind = "text"


class BaseJsonTool(BaseTool):
    """Base class for tools that intentionally return JSON strings."""

    response_kind = "json"

    def render_json(self, payload: dict[str, Any]) -> str:
        return render_json(payload)

    def render_recall_json(
        self, payload: dict[str, Any], *, log_context: dict[str, Any] | None = None
    ) -> str:
        """Render a recall payload after stamping a ratable ``recall_id`` token.

        Use this on the *success* path of recall tools so the agent can later call
        ``rate_recall`` to report whether the result was useful. Best-effort — the
        receipt never blocks the response (see ``menhir.mcp.feedback``).
        """
        from menhir.mcp.feedback import attach_recall_receipt

        attach_recall_receipt(self.operation, payload, log_context=log_context)
        return render_json(payload)

    def error_mapper(self, error_text: str) -> str:
        return self.render_json(
            {
                "ok": False,
                "tool": self.operation,
                "error": {"message": error_text},
            }
        )
