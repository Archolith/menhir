"""Tool-search mode on the remote MCP surface (pinned tools + search_tools/call_tool).

The mode only changes what is advertised. These tests pin the safety property: no tool above
the caller's tier, or outside its allowlist, may be listed, found by search_tools, or run
through call_tool.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from menhir.api import mcp_remote

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def real_server():
    return mcp_remote.create_remote_tool_only_mcp()


@pytest.fixture
def search_on(monkeypatch):
    monkeypatch.setenv(mcp_remote.TOOL_SEARCH_ENV, "1")
    monkeypatch.setattr(mcp_remote, "get_client_tool_allowlist", lambda: frozenset())
    monkeypatch.setattr(mcp_remote, "get_request_tool_allowlist", lambda: None)


@pytest.fixture
def as_tier(monkeypatch):
    def bind(tier: str) -> None:
        monkeypatch.setattr(mcp_remote, "get_request_tier", lambda: tier)

    return bind


async def _search(server, query: str) -> list[str]:
    result = await server.call_tool(mcp_remote.SEARCH_TOOL_NAME, {"query": query})
    return [item["name"] for item in json.loads(result[0].text)]


async def test_list_is_pinned_plus_synthetic(real_server, search_on, as_tier):
    as_tier("operator")
    names = [t.name for t in await real_server.list_tools()]
    assert names[-2:] == ["search_tools", "call_tool"]
    assert set(names[:-2]) == set(mcp_remote.ALWAYS_VISIBLE_TOOLS)


async def test_switch_off_restores_full_catalog(real_server, monkeypatch, as_tier):
    monkeypatch.delenv(mcp_remote.TOOL_SEARCH_ENV, raising=False)
    as_tier("operator")
    names = {t.name for t in await real_server.list_tools()}
    assert len(names) == len(mcp_remote.production_tool_catalog())
    assert "search_tools" not in names
    with pytest.raises(ToolError):
        await real_server.call_tool("search_tools", {"query": "delete"})


async def test_readonly_never_sees_higher_tier_tools(real_server, search_on, as_tier):
    as_tier("readonly")
    required = mcp_remote._required_tier_by_name()
    listed = [t.name for t in await real_server.list_tools()]
    found = set()
    for query in ("delete namespace", "add memory", "force enrichment lease", "scheduler pause"):
        found.update(await _search(real_server, query))
    for name in [*listed, *found]:
        if name in mcp_remote._SYNTHETIC_TOOL_NAMES:
            continue
        assert required.get(name, "agent") == "readonly", name


async def test_operator_search_finds_operator_tool(real_server, search_on, as_tier):
    as_tier("operator")
    assert "delete_namespace" in await _search(real_server, "delete namespace")


async def test_search_excludes_pinned_and_synthetic(real_server, search_on, as_tier):
    as_tier("operator")
    found = await _search(real_server, "recall memories search tools call tool")
    assert not set(found) & set(mcp_remote.ALWAYS_VISIBLE_TOOLS)
    assert not set(found) & mcp_remote._SYNTHETIC_TOOL_NAMES
    assert len(found) <= mcp_remote.SEARCH_MAX_RESULTS


async def test_call_tool_refuses_tool_above_tier(real_server, search_on, as_tier):
    as_tier("readonly")
    with pytest.raises(ToolError, match="Unknown tool"):
        await real_server.call_tool("call_tool", {"name": "delete_namespace", "arguments": {}})


async def test_call_tool_refuses_tool_outside_allowlist(real_server, search_on, monkeypatch, as_tier):
    as_tier("operator")
    monkeypatch.setattr(
        mcp_remote, "get_request_tool_allowlist", lambda: frozenset({"recall_memories"})
    )
    assert [t.name for t in await real_server.list_tools()] == [
        "recall_memories",
        "search_tools",
        "call_tool",
    ]
    assert await _search(real_server, "delete namespace") == []
    with pytest.raises(ToolError, match="Unknown tool"):
        await real_server.call_tool("call_tool", {"name": "delete_namespace", "arguments": {}})


@pytest.mark.parametrize("target", ["search_tools", "call_tool", "", None])
async def test_call_tool_rejects_synthetic_and_missing_names(real_server, search_on, as_tier, target):
    as_tier("operator")
    with pytest.raises(ToolError):
        await real_server.call_tool("call_tool", {"name": target, "arguments": {}})


async def test_call_tool_delegates_to_visible_tool(search_on, monkeypatch, as_tier):
    server = mcp_remote.TierFilteredFastMCP("tool-search-test")

    @server.tool(name="echo_value")
    def echo_value(value: str) -> str:
        return f"echo:{value}"

    monkeypatch.setattr(mcp_remote, "_required_tier_by_name", lambda: {"echo_value": "readonly"})
    as_tier("readonly")
    assert await _search(server, "echo value") == ["echo_value"]
    result = await server.call_tool("call_tool", {"name": "echo_value", "arguments": {"value": "x"}})
    assert "echo:x" in json.dumps([getattr(block, "text", None) for block in result[0]])


def _fake_request(monkeypatch, server, headers=None, query=None):
    request = SimpleNamespace(headers=headers or {}, query_params=query or {})
    monkeypatch.setattr(
        type(server._mcp_server),
        "request_context",
        property(lambda self: SimpleNamespace(request=request)),
    )


@pytest.mark.parametrize(
    ("env", "headers", "query", "expected"),
    [
        (None, {}, {}, False),
        ("1", {}, {}, True),
        (None, {"x-menhir-tool-search": "1"}, {}, True),
        ("1", {"x-menhir-tool-search": "off"}, {}, False),
        (None, {}, {"tool_search": "true"}, True),
        (None, {"x-menhir-tool-search": "0"}, {"tool_search": "1"}, False),
        (None, {"x-menhir-tool-search": "maybe"}, {}, False),
    ],
)
def test_activation_order(monkeypatch, env, headers, query, expected):
    server = mcp_remote.TierFilteredFastMCP("tool-search-switch")
    if env is None:
        monkeypatch.delenv(mcp_remote.TOOL_SEARCH_ENV, raising=False)
    else:
        monkeypatch.setenv(mcp_remote.TOOL_SEARCH_ENV, env)
    _fake_request(monkeypatch, server, headers, query)
    assert server._tool_search_active() is expected


def test_pinned_list_matches_stdio_gateway():
    source = (mcp_remote.__file__.replace("api\\mcp_remote.py", "mcp\\server.py")
              .replace("api/mcp_remote.py", "mcp/server.py"))
    text = open(source, encoding="utf-8").read()
    for name in mcp_remote.ALWAYS_VISIBLE_TOOLS:
        assert f'"{name}"' in text, name
