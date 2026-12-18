"""Retain namespace argument provenance on the clients that build wire requests."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import mcp.types as mcp_types
import pytest
from fastapi import FastAPI
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session
from typer.testing import CliRunner

from menhir.api import mcp_remote, routes
from menhir.cli import app, hook
from menhir.cli._backend_context import BackendContextBuilder
from menhir.config import MemorySettings


pytestmark = pytest.mark.unit
_QUERY = "What color are the sample labels?"


def _hook_http_probe(monkeypatch):
    recorded = []
    sync_client = httpx.Client
    async_client = httpx.AsyncClient

    def handle(request: httpx.Request) -> httpx.Response:
        operation = request.url.path.rsplit("/", 1)[-1]
        recorded.append((operation, json.loads(request.content)))
        return httpx.Response(200, json={"context": "Synthetic color note"} if operation == "build_context" else [])

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        "menhir.cli._backend_context.httpx",
        SimpleNamespace(
            Client=lambda **kwargs: sync_client(transport=transport, **kwargs),
            AsyncClient=lambda **kwargs: async_client(transport=transport, **kwargs),
        ),
    )
    return recorded


@pytest.mark.parametrize(
    ("workspace_args", "pin", "workspace", "scope"),
    [
        ([], None, None, None),
        (["--workspace", ""], None, None, None),
        (["--workspace", "SampleProject"], None, "SampleProject", "SampleProject"),
        (["--workspace", "SampleProject"], "default", "SampleProject", "default"),
    ],
    ids=["omitted", "empty", "project", "default-pin"],
)
def test_cli_hook_serializes_flag_scope_separately_from_recall(
    monkeypatch, workspace_args, pin, workspace, scope
):
    recorded = _hook_http_probe(monkeypatch)
    backend = BackendContextBuilder("http://testserver")
    settings = MemorySettings(
        mcp_client_name="sample-client", client_namespaces={"sample-client": pin} if pin else {},
    )
    monkeypatch.setattr(hook, "_load_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr(
        "menhir.cli.bootstrap.build_hook_services",
        lambda _settings: SimpleNamespace(graph_adapter=backend, context_builder=backend),
    )

    # Use the root CLI with a recording transport; never open graph storage.
    result = CliRunner().invoke(
        app, ["hook", "run", "--query", _QUERY, "--frequency", "0", *workspace_args],
        input="{}",
    )
    assert result.exit_code == 0, result.output
    assert "Synthetic color note" in result.output
    by_op = dict(recorded)
    flagged = {"limit": 10, "workspace": workspace}
    if pin is not None:
        flagged["namespace"] = pin
    assert by_op["fetch_flagged_memories"] == flagged
    for operation in ("list_todos", "list_temporal_in_window", "build_context"):
        assert by_op[operation]["namespace"] == scope
    assert by_op["build_context"]["update_access"] is False


@pytest.mark.asyncio
async def test_mcp_sdk_forwards_presence_but_schema_defaults_can_erase_intent():
    registered = mcp_remote.create_remote_tool_only_mcp()
    tool = next(tool for tool in await registered.list_tools() if tool.name == "recall_memories")
    field = tool.inputSchema["properties"]["namespace"]
    assert field["type"] == "string" and field["default"] == ""
    assert "namespace" not in tool.inputSchema["required"]

    observed = []
    recorder = Server("namespace-wire-recorder")

    @recorder.list_tools()
    async def list_tools() -> list[mcp_types.Tool]:
        return [tool]

    @recorder.call_tool()
    async def call_tool(_name: str, arguments: dict) -> list[mcp_types.TextContent]:
        observed.append(arguments)
        return [mcp_types.TextContent(type="text", text="recorded")]

    async with create_connected_server_and_client_session(recorder) as sender:
        # The SDK sends the mapping it receives, not an auto-populated schema.
        assert not (await sender.call_tool(tool.name, {"query": _QUERY})).isError
        for scope in ("", "  ", "default", "SampleProject"):
            assert not (await sender.call_tool(tool.name, {"query": _QUERY, "namespace": scope})).isError
        # Simulate a generated caller that eagerly materializes the declared default.
        # The server cannot distinguish its bytes from a deliberately empty field.
        materialized = {"query": _QUERY, "namespace": field["default"]}
        assert not (await sender.call_tool(tool.name, materialized)).isError

    assert observed == [
        {"query": _QUERY},
        {"query": _QUERY, "namespace": ""},
        {"query": _QUERY, "namespace": "  "},
        {"query": _QUERY, "namespace": "default"},
        {"query": _QUERY, "namespace": "SampleProject"},
        {"query": _QUERY, "namespace": ""},
    ]


def test_named_rest_openapi_describes_nullable_namespace_without_blank_default():
    app = FastAPI()
    app.include_router(routes.router)
    spec = app.openapi()
    models = spec["components"]["schemas"]
    for operation in ("RecallRequest", "ContextRequest", "RecallTimelineRequest"):
        fields = models[operation]
        namespace = fields["properties"]["namespace"]
        assert "namespace" not in fields.get("required", [])
        assert {branch["type"] for branch in namespace["anyOf"]} == {"string", "null"}
        assert "default" not in namespace
