"""BaseJsonResource contract.

Part of menhir.mcp.contracts; re-exported by that facade.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from functools import wraps
from typing import TYPE_CHECKING, Any, Awaitable
from menhir.core.backend_protocol import MemoryBackend
from menhir.core.request_context import get_request_tool_allowlist
from menhir.mcp.service_access import (
    build_memory_backend, get_pinned_namespace, get_request_tier, request_uses_query_auth, require_trusted_client_identity,
)
from menhir.mcp.telemetry import track_mcp_call
from menhir.mcp.contracts_core import _safe_precompute, render_json, _tier_allows
from menhir.mcp.contracts_scope import tool_allowed_for_request
if TYPE_CHECKING:
    from fastmcp import FastMCP

class BaseJsonResource(ABC):
    """Contract-enforcing base for JSON MCP resources."""

    uri: str
    name: str
    description: str
    mime_type = "application/json"

    #: Minimum tier required to read this resource. "readonly" is the floor tier, so this
    #: is permissive by default and exists so an individual resource can raise its own bar
    #: (and so an unrecognised tier string is refused -- see _tier_allows).
    required_tier: str = "readonly"

    #: The tool whose per-client allowlist decides who may read this resource. Every
    #: resource must set it; a resource without one is refused.
    governing_tool: str = ""

    #: True for a system-wide view the backend cannot filter by namespace: a pinned
    #: client is refused it instead of reading every silo's rows.
    refuse_when_pinned: bool = False

    @property
    def kind(self) -> str:
        return "resource_template" if "{" in self.uri else "resource"

    @property
    def operation(self) -> str:
        return self.uri

    def get_backend(self) -> MemoryBackend:
        return build_memory_backend()

    def pinned_namespace(self) -> str | None:
        """Return the server-side namespace pin for this resource read, if any.

        Resource endpoint signatures expose URI-template arguments only, so the
        tool path's signature-aware ``_apply_pinned_namespace`` cannot protect
        them. Content-reading resources must pass this value into the backend read
        explicitly; an unpinned client returns ``None`` and keeps legacy behavior.
        """
        return get_pinned_namespace() or None

    def error_mapper(self, error_text: str) -> str:
        return render_json(
            {
                "ok": False,
                "resource": self.operation,
                "error": {"message": error_text},
            }
        )

    async def execute(self, *args: Any, **kwargs: Any) -> str:
        telemetry_effective_payload: dict[str, Any] | None = None

        async def _run() -> str:
            nonlocal telemetry_effective_payload
            # Query-string auth is a legacy compatibility exception for the tool
            # surface. QUERY_AUTH_ALLOWED_TOOLS is built from ALL_TOOLS only, so
            # resources have no established query-auth compatibility contract;
            # refuse them outright instead of extending or overloading that policy.
            if request_uses_query_auth():
                raise PermissionError(
                    f"query-string auth cannot read `{self.uri}`; use Authorization header for resources"
                )
            tier = get_request_tier()
            if not tier:
                raise PermissionError(
                    f"No request tier is bound; refusing to read `{self.uri}`. "
                    "Every caller must bind one -- HTTP via the auth middleware, stdio via "
                    "bind_stdio_local_trust()."
                )
            # Same order as BaseTool.execute: identity, tier, then the per-client allowlist.
            require_trusted_client_identity()
            if not _tier_allows(tier, self.required_tier):
                raise PermissionError(
                    f"Token tier '{tier}' cannot read `{self.uri}` (requires '{self.required_tier}')"
                )
            # A resource is readable by exactly the clients allowed its governing tool, the
            # tool that serves the same data. Without this a client restricted to one tool
            # read every resource. Plain PermissionError: a resource renders a JSON error,
            # not a CallToolResult.
            governing = getattr(self, "governing_tool", "")
            if not governing:
                raise PermissionError(f"`{self.uri}` declares no governing tool; refusing")
            if not tool_allowed_for_request(governing):
                if get_request_tool_allowlist() is not None:
                    raise PermissionError(
                        f"Client is not permitted to read `{self.uri}` (needs `{governing}`; "
                        "restricted by the server's client policy)"
                    )
                raise PermissionError(
                    f"Client is not permitted to read `{self.uri}` (needs `{governing}`; "
                    "restricted by MENHIR_CLIENT_TOOLS allowlist)"
                )
            # A system view with no per-namespace filter is refused to a pinned client
            # before any backend read; the governing tool serves it scoped.
            if self.refuse_when_pinned and self.pinned_namespace():
                raise PermissionError(
                    f"`{self.uri}` spans every namespace and this client is pinned to one; "
                    f"use `{governing}`"
                )
            telemetry_effective_payload = self.call_payload(*args, **kwargs)
            payload = await self.build_payload(*args, **kwargs)
            return render_json(payload)

        preview_payload = _safe_precompute(
            "call_payload", self.uri, lambda: self.call_payload(*args, **kwargs), {}
        )
        return await track_mcp_call(
            kind=self.kind,
            operation=self.operation,
            payload=preview_payload,
            runner=_run,
            error_mapper=self.error_mapper,
            effective_payload=lambda: telemetry_effective_payload,
        )

    def call_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs:
            return dict(kwargs)
        if not args:
            return {}
        return {"args": list(args)}

    @abstractmethod
    async def build_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Return the JSON payload to render for this resource."""

    @abstractmethod
    def endpoint(self, *args: Any, **kwargs: Any) -> Awaitable[dict[str, Any]]:
        """Typed signature anchor used for MCP registration."""

    def register(self, mcp: FastMCP) -> None:
        target = self.endpoint

        @wraps(target)
        async def handler(*args: Any, **kwargs: Any) -> str:
            return await self.execute(*args, **kwargs)

        mcp.resource(
            self.uri,
            name=self.name,
            description=self.description,
            mime_type=self.mime_type,
        )(handler)
