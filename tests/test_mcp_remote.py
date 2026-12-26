from __future__ import annotations

import pytest

from menhir.api import mcp_remote


def test_create_remote_mcp_registers_tools_and_resources(monkeypatch):
    created = {}
    tools_registered = []
    resources_registered = []

    class FakeFastMCP:
        def __init__(self, name: str, instructions: str) -> None:
            created["name"] = name
            created["instructions"] = instructions

        def sse_app(self, *, mount_path: str):
            return {"mount_path": mount_path}

    def fake_register_all_tools(mcp) -> None:
        tools_registered.append(mcp)

    def fake_register_memory_resources(mcp) -> None:
        resources_registered.append(mcp)

    # The remote surface is built from TierFilteredFastMCP (a FastMCP subclass
    # that scopes tools/list to the caller's auth tier), so patch that symbol.
    monkeypatch.setattr(mcp_remote, "TierFilteredFastMCP", FakeFastMCP)
    monkeypatch.setattr(mcp_remote, "register_all_tools", fake_register_all_tools)
    monkeypatch.setattr(mcp_remote, "register_memory_resources", fake_register_memory_resources)

    remote_mcp = mcp_remote.create_remote_tool_only_mcp()

    assert created["name"] == "menhir"
    from menhir.mcp.instructions import SERVER_INSTRUCTIONS

    assert created["instructions"] == SERVER_INSTRUCTIONS
    assert tools_registered == [remote_mcp]
    assert resources_registered == [remote_mcp]


def test_create_mcp_sse_app_uses_tool_only_builder(monkeypatch):
    built = []

    class FakeRemoteMcp:
        def sse_app(self, *, mount_path: str):
            built.append(mount_path)
            return {"mount_path": mount_path}

    monkeypatch.setattr(mcp_remote, "create_remote_tool_only_mcp", lambda: FakeRemoteMcp())

    app = mcp_remote.create_mcp_sse_app()

    assert app == {"mount_path": "/mcp"}
    assert built == ["/mcp"]


# --- tools/list is scoped to the caller's auth tier -------------------------


class _FakeTool:
    def __init__(self, name: str) -> None:
        self.name = name


async def _list_as(
    monkeypatch, tier: str, allowlist: frozenset[str] = frozenset()
) -> list[str]:
    """Run TierFilteredFastMCP.list_tools() as *tier* over a fixed catalog.

    *allowlist* mirrors MENHIR_CLIENT_TOOLS: empty = unrestricted (the default),
    otherwise the returned catalog is narrowed to those tool names.
    """
    catalog = [
        _FakeTool("recall_memories"),   # readonly
        _FakeTool("add_memory"),        # agent
        _FakeTool("delete_namespace"),  # operator
        _FakeTool("unmapped_tool"),     # not in registry -> defaults to "agent"
    ]

    monkeypatch.setattr(
        mcp_remote,
        "_required_tier_by_name",
        lambda: {
            "recall_memories": "readonly",
            "add_memory": "agent",
            "delete_namespace": "operator",
        },
    )
    monkeypatch.setattr(mcp_remote, "get_request_tier", lambda: tier)
    monkeypatch.setattr(mcp_remote, "get_client_tool_allowlist", lambda: allowlist)

    async def fake_super_list(self):
        return catalog

    monkeypatch.setattr(mcp_remote.FastMCP, "list_tools", fake_super_list, raising=False)

    mcp = mcp_remote.TierFilteredFastMCP.__new__(mcp_remote.TierFilteredFastMCP)
    return [t.name for t in await mcp_remote.TierFilteredFastMCP.list_tools(mcp)]


@pytest.mark.anyio
async def test_readonly_tier_sees_only_readonly_tools(monkeypatch):
    names = await _list_as(monkeypatch, "readonly")
    assert names == ["recall_memories"]


@pytest.mark.anyio
async def test_agent_tier_hides_operator_tools(monkeypatch):
    names = await _list_as(monkeypatch, "agent")
    assert "add_memory" in names
    assert "recall_memories" in names
    assert "delete_namespace" not in names
    # unmapped tools default to "agent" (same default as the invocation gate)
    assert "unmapped_tool" in names


@pytest.mark.anyio
async def test_operator_tier_sees_everything(monkeypatch):
    names = await _list_as(monkeypatch, "operator")
    assert "delete_namespace" in names
    assert len(names) == 4


@pytest.mark.anyio
async def test_empty_tier_is_not_filtered(monkeypatch):
    """Empty tier = local stdio trust / no-auth loopback (CT-002).

    The invocation gate skips filtering there, so the catalog must too — otherwise
    the local stdio surface would silently lose its operator tools.
    """
    names = await _list_as(monkeypatch, "")
    assert len(names) == 4


# --- tools/list is also scoped to the per-client allowlist ------------------


@pytest.mark.anyio
async def test_empty_allowlist_is_unrestricted(monkeypatch):
    """No configured allowlist -> the full (tier-filtered) catalog, unchanged."""
    names = await _list_as(monkeypatch, "operator", frozenset())
    assert len(names) == 4


@pytest.mark.anyio
async def test_allowlist_narrows_catalog_within_tier(monkeypatch):
    """An allowlisted client (e.g. Chip) sees only its named tools."""
    names = await _list_as(
        monkeypatch, "operator", frozenset({"recall_memories", "add_memory"})
    )
    assert names == ["recall_memories", "add_memory"]


@pytest.mark.anyio
async def test_allowlist_composes_with_tier_gate(monkeypatch):
    """A tool must survive BOTH gates: allowlisting an operator tool does not
    lift the tier gate for an agent-tier caller."""
    names = await _list_as(
        monkeypatch, "agent", frozenset({"add_memory", "delete_namespace"})
    )
    assert names == ["add_memory"]  # delete_namespace still hidden by tier


@pytest.mark.anyio
async def test_allowlist_applies_regardless_of_tier(monkeypatch):
    """The allowlist is checked before the empty-tier early return, so a bound
    client restriction narrows the catalog even on the untiered local surface."""
    names = await _list_as(
        monkeypatch, "", frozenset({"recall_memories"})
    )
    assert names == ["recall_memories"]


@pytest.mark.asyncio
async def test_stateless_http_has_no_rate_recall_and_logs_recall_queries(monkeypatch):
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from httpx import ASGITransport, AsyncClient
    from starlette.applications import Starlette
    from starlette.routing import Route

    from menhir.mcp.contracts import BaseJsonTool, ToolScope

    class _RecallProbeTool(BaseJsonTool):
        name = "recall_probe"
        scope = ToolScope.NAMESPACED
        required_tier = "readonly"
        title = "Recall Probe"
        description = "Return a small recall payload."
        oauth_scopes = ("menhir:read",)
        read_only_hint = True
        destructive_hint = False
        open_world_hint = False

        async def endpoint(self, query: str) -> str:
            return self.render_recall_json(
                {"query": query, "items": [{"uuid": "probe-1"}]},
                log_context={"namespace": "probe-ns", "limit": 1},
            )

    monkeypatch.delenv(mcp_remote.TOOL_SEARCH_ENV, raising=False)
    monkeypatch.setenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "true")
    monkeypatch.setattr(mcp_remote, "get_request_tier", lambda: "operator")
    monkeypatch.setattr(mcp_remote, "get_client_tool_allowlist", lambda: frozenset())
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_request_tier", lambda: "operator")
    monkeypatch.setattr("menhir.mcp.contracts_tool.get_client_tool_allowlist", lambda: frozenset())
    monkeypatch.setattr("menhir.mcp.contracts_tool.require_trusted_client_identity", lambda: None)
    monkeypatch.setattr(
        "menhir.mcp.service_access.get_request_session",
        lambda: SimpleNamespace(session_id="derived-session", client_id="shared-app"),
    )
    store = MagicMock()
    monkeypatch.setattr("menhir.mcp.telemetry.telemetry_store", store)
    mounted, server = mcp_remote.create_mcp_streamable_http_app()
    _RecallProbeTool().register(server)

    # The combined server mounts this handler directly, not the factory's outer app.
    app = Starlette(routes=[Route("/mcp-http", endpoint=mounted.routes[0].app)])
    async with server.session_manager.run(), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        async def rpc(method: str, params: dict | None = None) -> dict:
            response = await client.post(
                "/mcp-http",
                headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            )
            response.raise_for_status()
            if response.headers["content-type"].startswith("application/json"):
                return response.json()
            return json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith("data: ")))

        catalog = await rpc("tools/list")
        assert "rate_recall" not in {tool["name"] for tool in catalog["result"]["tools"]}

        refusal = await rpc(
            "tools/call", {"name": "rate_recall", "arguments": {"score": "useful"}}
        )
        assert refusal["result"]["isError"] is True
        assert "Unknown tool" in json.dumps(refusal)
        assert "unavailable on stateless HTTP" not in json.dumps(refusal)

        plain = await rpc(
            "tools/call", {"name": "recall_probe", "arguments": {"query": "probe query"}}
        )
        assert "probe query" in json.dumps(plain) and "recall_id" not in json.dumps(plain)
        assert store.record_recall_query.call_count == 1
        direct_kwargs = store.record_recall_query.call_args.kwargs
        assert (direct_kwargs["operation"], direct_kwargs["query"]) == (
            "recall_probe",
            "probe query",
        )

        monkeypatch.setenv(mcp_remote.TOOL_SEARCH_ENV, "1")
        wrapped = await rpc("tools/call", {
            "name": mcp_remote.CALL_TOOL_NAME,
            "arguments": {"name": "recall_probe", "arguments": {"query": "probe query"}},
        })
        assert "probe query" in json.dumps(wrapped) and "recall_id" not in json.dumps(wrapped)
        assert store.record_recall_query.call_count == 2
        wrapped_kwargs = store.record_recall_query.call_args.kwargs
        assert (wrapped_kwargs["operation"], wrapped_kwargs["query"]) == (
            "recall_probe",
            "probe query",
        )

        refused_wrapper = await rpc("tools/call", {
            "name": mcp_remote.CALL_TOOL_NAME,
            "arguments": {"name": "rate_recall", "arguments": {"score": "useful"}},
        })
        assert refused_wrapper["result"]["isError"] is True
        assert "Unknown tool" in json.dumps(refused_wrapper)
