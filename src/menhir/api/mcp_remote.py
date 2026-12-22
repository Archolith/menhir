"""MCP remote transport — SSE mount for the combined FastAPI server."""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ContentBlock, TextContent
from mcp.types import Resource as MCPResource
from mcp.types import ResourceTemplate as MCPResourceTemplate
from mcp.types import Tool as MCPTool
from starlette.types import ASGIApp

from menhir.mcp import instructions as _instructions_module
from menhir.mcp.contracts import _tier_allows, resource_listed_for_request
from menhir.mcp.feedback import suspend_receipt_feedback
from menhir.mcp.instructions import SERVER_INSTRUCTIONS
from menhir.mcp.resources import register_memory_resources
from menhir.core.request_context import get_request_tool_allowlist
from menhir.mcp.service_access import get_client_tool_allowlist, get_request_tier
from menhir.mcp.tools import register_all_tools

_INSTRUCTIONS = SERVER_INSTRUCTIONS


def _served_instructions() -> str:
    """The instructions text, read when a server is built rather than bound at import."""
    return _instructions_module.SERVER_INSTRUCTIONS


@lru_cache(maxsize=1)
def _required_tier_by_name() -> dict[str, str]:
    """Map tool name -> required_tier, mirroring the invocation gate's default."""
    from menhir.mcp.tools import ALL_TOOLS

    return {
        tool_cls.name: getattr(tool_cls, "required_tier", "agent")
        for tool_cls in ALL_TOOLS
        if hasattr(tool_cls, "name")
    }


def production_tool_catalog() -> frozenset[str]:
    """Return the canonical MCP tool names for immutable production policy validation."""
    return frozenset(_required_tier_by_name())


@lru_cache(maxsize=1)
def _resource_type_by_uri() -> dict[str, type]:
    """Map resource URI (or URI template) -> its resource class."""
    from menhir.mcp.resources import RESOURCE_TYPES

    return {resource_type.uri: resource_type for resource_type in RESOURCE_TYPES}


def _listed(uri: str) -> bool:
    resource_type = _resource_type_by_uri().get(uri)
    # An entry with no matching class is dropped: fail closed.
    return resource_type is not None and resource_listed_for_request(resource_type)


def _stamp_server_version(server: FastMCP) -> None:
    """Report Menhir's version in MCP ``serverInfo`` instead of the SDK's own.

    The SDK's ``FastMCP`` takes no ``version``; the low-level server it wraps does and falls
    back to ``pkg_version("mcp")``, which is what clients were shown (``1.30.0`` for a
    ``0.2.0`` Menhir). A known build commit is appended as ``+<commit>`` (#498).
    """

    from menhir import __version__
    from menhir.mcp.served_metadata import served_server_version

    low_level = getattr(server, "_mcp_server", None)
    if low_level is not None:
        low_level.version = served_server_version(__version__)


# --- Tool-search mode --------------------------------------------------------
# A remote client can ask for a small catalog: the pinned tools plus ``search_tools`` and
# ``call_tool``, the same shape the stdio gateway serves. It only changes what is advertised;
# every search and every call runs over the caller's tier- and allowlist-filtered catalog,
# and BaseTool.execute still gates the invocation itself.

SEARCH_TOOL_NAME = "search_tools"
CALL_TOOL_NAME = "call_tool"
_SYNTHETIC_TOOL_NAMES = frozenset({SEARCH_TOOL_NAME, CALL_TOOL_NAME})
# Keep in step with ``always_visible`` in menhir.mcp.server (the stdio gateway).
ALWAYS_VISIBLE_TOOLS: tuple[str, ...] = (
    "recall_memories",
    "add_memory",
    "query_structure",
    "build_context",
    "read_flagged_memories",
    "recall_context_memories",
    "list_todos",
    "add_todo",
    "get_provenance",
)
TOOL_SEARCH_HEADER = "x-menhir-tool-search"
TOOL_SEARCH_QUERY_PARAM = "tool_search"
TOOL_SEARCH_ENV = "MENHIR_REMOTE_TOOL_SEARCH"
SEARCH_MAX_RESULTS = 10
_TRUE = frozenset({"1", "true", "on", "yes"})
_FALSE = frozenset({"0", "false", "off", "no"})


def _parse_switch(value: str | None) -> bool | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    return None


def _search_tool_definition() -> MCPTool:
    return MCPTool(
        name=SEARCH_TOOL_NAME,
        description=(
            "Search Menhir's other tools by what you want to do. Returns up to "
            f"{SEARCH_MAX_RESULTS} matches with their parameters; run one with call_tool."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language query to search for tools",
                }
            },
            "required": ["query"],
        },
    )


def _call_tool_definition() -> MCPTool:
    return MCPTool(
        name=CALL_TOOL_NAME,
        description="Run a tool found with search_tools, by name, with its arguments.",
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The tool name from search_tools"},
                "arguments": {
                    "type": "object",
                    "description": "The tool's arguments",
                    "additionalProperties": True,
                },
            },
            "required": ["name"],
        },
    )


_TOKEN = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower().replace("_", " "))


def _tool_document(tool: MCPTool) -> list[str]:
    params = list(((tool.inputSchema or {}).get("properties") or {}).keys())
    # Name twice: a match on the tool name is the strongest signal.
    return _tokens(f"{tool.name} {tool.name} {tool.description or ''} {' '.join(params)}")


def _rank_tools(query: str, tools: Sequence[MCPTool], limit: int) -> list[MCPTool]:
    """BM25 over name, description and parameter names; ties keep catalog order."""

    query_terms = set(_tokens(query))
    if not query_terms or not tools:
        return []
    docs = [Counter(_tool_document(tool)) for tool in tools]
    avg_len = (sum(sum(doc.values()) for doc in docs) / len(docs)) or 1.0
    k1, b = 1.5, 0.75
    scored: list[tuple[float, int]] = []
    for index, doc in enumerate(docs):
        length = sum(doc.values())
        score = 0.0
        for term in query_terms:
            freq = doc.get(term, 0)
            if not freq:
                continue
            containing = sum(1 for other in docs if term in other)
            idf = math.log(1 + (len(docs) - containing + 0.5) / (containing + 0.5))
            score += idf * freq * (k1 + 1) / (freq + k1 * (1 - b + b * length / avg_len))
        if score > 0:
            scored.append((score, index))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [tools[index] for _, index in scored[:limit]]


def _compact_schema(tool: MCPTool) -> dict[str, Any]:
    schema = tool.inputSchema or {}
    properties = schema.get("properties") or {}
    required = [name for name in schema.get("required") or [] if name in properties]
    optional = {
        name: spec.get("default") if isinstance(spec, dict) else None
        for name, spec in properties.items()
        if name not in required
    }
    return {
        "name": tool.name,
        "description": tool.description or "",
        "required": required,
        "optional": optional,
    }


class TierFilteredFastMCP(FastMCP):
    """FastMCP whose advertised tool list is scoped to the caller's auth tier.

    Invocation was already gated in ``contracts.py`` (a low-tier token calling an
    operator tool raises PermissionError), but ``tools/list`` advertised all tools
    to every caller. Filtering the catalog too gives defense in depth and — the
    practical win — stops small models from spending prompt budget on, and
    mis-selecting from, tools they are not allowed to invoke.

    Note the SDK's ``FastMCP`` (``mcp.server.fastmcp``) has no tool-transform hook
    like the ``fastmcp`` v2 package used by archolith_mcp_framework's gateway, so we
    override ``list_tools`` directly — that is the only seam available here.
    """

    async def list_tools(self) -> list[MCPTool]:
        tools = await self._filtered_tools()
        if not self._tool_search_active():
            return tools
        pinned = [t for t in tools if t.name in ALWAYS_VISIBLE_TOOLS]
        return [*pinned, _search_tool_definition(), _call_tool_definition()]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name in _SYNTHETIC_TOOL_NAMES and self._tool_search_active():
            if name == SEARCH_TOOL_NAME:
                return await self._search_tools((arguments or {}).get("query", ""))
            return await self._call_hidden_tool(arguments or {})
        return await super().call_tool(name, arguments)

    def _tool_search_active(self) -> bool:
        """Header, then query parameter, then MENHIR_REMOTE_TOOL_SEARCH (default off)."""

        try:
            request = self._mcp_server.request_context.request
        except (LookupError, AttributeError):
            request = None
        if request is not None:
            headers = getattr(request, "headers", None)
            choice = _parse_switch(headers.get(TOOL_SEARCH_HEADER) if headers is not None else None)
            if choice is None:
                params = getattr(request, "query_params", None)
                choice = _parse_switch(
                    params.get(TOOL_SEARCH_QUERY_PARAM) if params is not None else None
                )
            if choice is not None:
                return choice
        return _parse_switch(os.environ.get(TOOL_SEARCH_ENV)) is True

    async def _search_tools(self, query: Any) -> list[TextContent]:
        tools = [
            t
            for t in await self._filtered_tools()
            if t.name not in ALWAYS_VISIBLE_TOOLS and t.name not in _SYNTHETIC_TOOL_NAMES
        ]
        matches = _rank_tools(str(query or ""), tools, SEARCH_MAX_RESULTS)
        payload = [_compact_schema(tool) for tool in matches]
        return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]

    async def _call_hidden_tool(self, arguments: dict[str, Any]) -> Any:
        target = arguments.get("name")
        if not isinstance(target, str) or not target:
            raise ToolError("call_tool needs the name of a tool from search_tools.")
        if target in _SYNTHETIC_TOOL_NAMES:
            raise ToolError(f"call_tool cannot run {target}.")
        # Only a tool this caller could list may run; the invocation gate checks again.
        visible = {t.name for t in await self._filtered_tools()}
        if target not in visible:
            raise ToolError(f"Unknown tool: {target}")
        inner = arguments.get("arguments") or {}
        if not isinstance(inner, dict):
            raise ToolError("call_tool arguments must be an object.")
        return await super().call_tool(target, inner)

    async def _filtered_tools(self) -> list[MCPTool]:
        """The registered catalog narrowed to this caller's allowlist and tier."""

        tools = await super().list_tools()
        # Per-client allowlist (MENHIR_CLIENT_TOOLS) narrows the catalog to a
        # fixed set for named clients, independent of tier. Applied first so it
        # composes with the tier filter below: a tool must survive BOTH gates.
        # Empty = unrestricted, so unnamed/unconfigured callers are untouched.
        # A bound client policy filters even when empty (deny-all), matching the invocation gate.
        policy_allowlist = get_request_tool_allowlist()
        allowlist = policy_allowlist if policy_allowlist is not None else get_client_tool_allowlist()
        if allowlist or policy_allowlist is not None:
            tools = [t for t in tools if t.name in allowlist]
        tier = get_request_tier()
        # Empty tier = local stdio trust or no-auth loopback (CT-002): the
        # invocation gate skips too, so the catalog must not be filtered either.
        if not tier:
            return tools
        required = _required_tier_by_name()
        # Unknown tools default to "agent", matching the invocation gate — an
        # unmapped tool is hidden from readonly rather than leaked.
        return [t for t in tools if _tier_allows(tier, required.get(t.name, "agent"))]

    async def list_resources(self) -> list[MCPResource]:
        """Advertise only the resources this caller could read (same gates as the read)."""
        resources = await super().list_resources()
        return [r for r in resources if _listed(str(r.uri))]

    async def list_resource_templates(self) -> list[MCPResourceTemplate]:
        templates = await super().list_resource_templates()
        return [t for t in templates if _listed(t.uriTemplate)]


class StatelessHTTPFastMCP(TierFilteredFastMCP):
    """Stateless HTTP cannot prove continuity with the receipt's issuing session."""

    async def _filtered_tools(self) -> list[MCPTool]:
        return [tool for tool in await super()._filtered_tools() if tool.name != "rate_recall"]

    async def call_tool(
        self, name: str, arguments: dict[str, Any],
    ) -> Sequence[ContentBlock] | dict[str, Any]:
        if name == "rate_recall":
            raise ToolError("Recall ratings are unavailable on stateless HTTP.")
        # Also applies to recalls dispatched through the optional tool search wrapper.
        with suspend_receipt_feedback():
            return await super().call_tool(name, arguments)


def create_remote_tool_only_mcp() -> FastMCP:
    """Build the remote MCP surface.

    Exposes every tool and resource, but ``tools/list`` is filtered per-request to
    the caller's auth tier (see :class:`TierFilteredFastMCP`).
    Lifecycle is NOT managed here; the parent FastAPI app's lifespan owns
    start/stop for both SSE and streamable-HTTP mounts.
    """

    remote_mcp = TierFilteredFastMCP(
        "menhir",
        instructions=_served_instructions(),
    )
    _stamp_server_version(remote_mcp)
    register_all_tools(remote_mcp)
    register_memory_resources(remote_mcp)
    return remote_mcp


def create_mcp_sse_app() -> ASGIApp:
    """Build a FastMCP instance for remote SSE transport and return its ASGI app.

    Remote MCP is tool-only by design. Lifecycle is NOT managed here — the
    parent FastAPI server's lifespan owns start/stop.
    """
    remote_mcp = create_remote_tool_only_mcp()
    return remote_mcp.sse_app(mount_path="/mcp")


def create_mcp_streamable_http_app() -> tuple[ASGIApp, "FastMCP"]:
    """Build a FastMCP instance for Streamable HTTP transport.

    Returns (starlette_app, fastmcp_instance) so the caller can manage
    the session manager lifecycle in the parent app's lifespan.

    DNS rebinding protection is disabled because the parent server handles
    auth via BearerAuthMiddleware and the endpoint is intended for remote
    access through tunnels/proxies.
    """
    remote_mcp = StatelessHTTPFastMCP(
        "menhir",
        instructions=_served_instructions(),
        host="0.0.0.0",  # disables DNS rebinding protection — auth via BearerAuthMiddleware
        stateless_http=True,
    )
    _stamp_server_version(remote_mcp)
    register_all_tools(remote_mcp)
    register_memory_resources(remote_mcp)
    return remote_mcp.streamable_http_app(), remote_mcp
