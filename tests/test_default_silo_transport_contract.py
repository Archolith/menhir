"""The pre-cutover namespace contract at real REST/MCP transport boundaries."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.routing import Route

from menhir.api import mcp_remote, routes_admin, routes_recall
from menhir.config import MemorySettings
from menhir.core.backend_client import BackendClient
from menhir.core.request_context import (
    bind_request_auth_mode,
    bind_request_session,
    bind_request_tier,
    reset_request_auth_mode,
    reset_request_session,
    reset_request_tier,
)
from menhir.core.tenancy import _active_namespace_pin_for, pinned_namespace_for
from menhir.domain.session import new_session
from menhir.mcp.resources import LifecycleTraceResource, RecentMemoriesResource
from menhir.mcp.tools.recall.build_context import BuildContextTool
from menhir.services import scalar_view_items


_PIN_CONFIG = "blank-client=  , default-client= default , named-client= SampleSilo"
_QUERY = "synthetic color note"
_VIEW_UUID = "11111111-1111-4111-8111-111111111111"
_PINS = (("blank-client", None), ("default-client", "default"), ("named-client", "SampleSilo"))
pytestmark = pytest.mark.unit


@pytest.fixture
def bind_policy(monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", _PIN_CONFIG)
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "")
    monkeypatch.setenv("MENHIR_BENCHMARK_MODE", "true")
    monkeypatch.setenv("MENHIR_REMOTE_TOOL_SEARCH", "true")

    def bind(client_name):
        return bind_request_session(new_session("synthetic-user", client_name=client_name))

    mode = bind_request_auth_mode("client_token")
    tier = bind_request_tier("readonly")
    try:
        yield bind
    finally:
        reset_request_tier(tier)
        reset_request_auth_mode(mode)


@pytest.mark.parametrize(
    ("client_name", "expected"),
    [("", None), ("missing-client", None), ("blank-client", None),
     (" Default-Client ", "default"), ("Named-Client", "SampleSilo")],
)
def test_active_pin_representation_preserves_legacy_marker(
    bind_policy, client_name: str, expected: str | None
) -> None:
    settings = MemorySettings.from_env()
    assert "blank-client" not in settings.client_namespaces
    assert _active_namespace_pin_for(client_name, settings) == expected
    assert pinned_namespace_for(client_name, settings) == ("" if expected is None else expected)


def test_explicit_empty_in_programmatic_pin_config_is_inactive() -> None:
    settings = MemorySettings(client_namespaces={"blank-client": ""})
    assert _active_namespace_pin_for("blank-client", settings) is None
    assert pinned_namespace_for("blank-client", settings) == ""


@pytest.mark.asyncio
async def test_named_rest_reads_preserve_body_query_and_header_precedence(
    bind_policy, monkeypatch
) -> None:
    backend = SimpleNamespace(recall=AsyncMock(return_value={"results": []}))
    adapter = object()
    fetch_items = Mock(return_value={"items": []})
    monkeypatch.setattr(routes_recall, "_get_backend", lambda _request: backend)
    monkeypatch.setattr(
        routes_recall, "_require_runtime_context",
        lambda _request: SimpleNamespace(built=SimpleNamespace(graph_adapter=adapter)),
    )
    monkeypatch.setattr(scalar_view_items, "fetch_scalar_view_items", fetch_items)
    app = FastAPI()
    app.include_router(routes_recall.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
        for client_name, pin in _PINS:
            token = bind_policy(client_name)
            try:
                for body, query, header, unpinned in (
                    ({}, {}, {}, None),
                    ({"namespace": None}, {}, {}, None),
                    ({"namespace": ""}, {"namespace": ""}, {}, None),
                    ({}, {}, {"X-Menhir-Namespace": " HeaderSilo "}, "HeaderSilo"),
                    ({"namespace": None}, {}, {"X-Menhir-Namespace": "HeaderSilo"}, "HeaderSilo"),
                    ({"namespace": ""}, {"namespace": ""},
                     {"X-Menhir-Namespace": "HeaderSilo"}, "HeaderSilo"),
                    ({"namespace": "  "}, {"namespace": "  "},
                     {"X-Menhir-Namespace": "HeaderSilo"}, "  "),
                    ({"namespace": "default"}, {"namespace": "default"},
                     {"X-Menhir-Namespace": "HeaderSilo"}, "default"),
                    ({"namespace": " OtherSilo "}, {"namespace": " OtherSilo "},
                     {"X-Menhir-Namespace": "HeaderSilo"}, " OtherSilo "),
                ):
                    expected = unpinned if pin is None else pin
                    count = backend.recall.await_count
                    response = await http.post("/api/recall", json={"query": _QUERY, **body}, headers=header)
                    assert response.status_code == 200, response.text
                    assert backend.recall.await_count == count + 1
                    assert backend.recall.await_args.kwargs["namespace"] == expected
                    count = fetch_items.call_count
                    response = await http.get(
                        f"/api/scalar-views/{_VIEW_UUID}/items",
                        params={**query, "offset": 2, "limit": 3}, headers=header,
                    )
                    assert response.status_code == 200, response.text
                    assert fetch_items.call_count == count + 1
                    fetch_items.assert_called_with(
                        adapter, view_uuid=_VIEW_UUID, namespace=expected, offset=2, limit=3,
                    )
            finally:
                reset_request_session(token)


@pytest.mark.asyncio
async def test_registered_mcp_read_preserves_wire_defaults_and_pins(
    bind_policy, monkeypatch
) -> None:
    backend = SimpleNamespace(
        build_context=AsyncMock(return_value={"context": "synthetic bundle"}),
        fetch_recent_memories=AsyncMock(return_value=[]),
        fetch_recent_lifecycle_events=AsyncMock(return_value=[]),
    )
    for endpoint in (BuildContextTool, RecentMemoriesResource, LifecycleTraceResource):
        monkeypatch.setattr(endpoint, "get_backend", lambda _endpoint: backend)
    mounted, server = mcp_remote.create_mcp_streamable_http_app()
    app = Starlette(routes=[Route("/mcp-http", endpoint=mounted.routes[0].app)])
    async with server.session_manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        async def rpc(method: str, params: dict) -> dict:
            response = await http.post(
                "/mcp-http", headers={"Accept": "application/json, text/event-stream"},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            response.raise_for_status()
            if response.headers["content-type"].startswith("application/json"):
                return response.json()["result"]
            data = next(line[6:] for line in response.text.splitlines() if line.startswith("data: "))
            return json.loads(data)["result"]

        async def call_tool(name: str, arguments: dict) -> dict:
            return await rpc("tools/call", {"name": name, "arguments": arguments})

        for client_name, pin in _PINS:
            token = bind_policy(client_name)
            try:
                listed = (await rpc("tools/list", {}))["tools"]
                schema = next(tool["inputSchema"] for tool in listed if tool["name"] == "build_context")
                field = schema["properties"]["namespace"]
                assert field["default"] == "" and field["type"] == "string"
                assert "namespace" not in schema["required"]

                for values, unpinned in (({}, None), ({"namespace": ""}, None),
                                         ({"namespace": "  "}, "  "),
                                         ({"namespace": "default"}, "default"),
                                         ({"namespace": "OtherSilo"}, "OtherSilo")):
                    arguments = {"query": _QUERY, **values}
                    expected = unpinned if pin is None else pin
                    for name, payload in (
                        ("build_context", arguments),
                        (mcp_remote.CALL_TOOL_NAME, {"name": "build_context", "arguments": arguments}),
                    ):
                        count = backend.build_context.await_count
                        result = await call_tool(name, payload)
                        assert not result.get("isError"), result
                        assert backend.build_context.await_count == count + 1
                        assert backend.build_context.await_args.kwargs["namespace"] == expected

                null_args = {"query": _QUERY, "namespace": None}
                for name, payload in (
                    ("build_context", null_args),
                    (mcp_remote.CALL_TOOL_NAME, {"name": "build_context", "arguments": null_args}),
                ):
                    count = backend.build_context.await_count
                    bad_result = await call_tool(name, payload)
                    assert bad_result["isError"] is True
                    assert backend.build_context.await_count == count

                resource_uris = {item["uri"] for item in (await rpc("resources/list", {}))["resources"]}
                recent_uri = RecentMemoriesResource.uri
                global_uri = LifecycleTraceResource.uri
                assert recent_uri in resource_uris
                assert (global_uri in resource_uris) == (pin is None)
                count = backend.fetch_recent_memories.await_count
                scoped = await rpc("resources/read", {"uri": recent_uri})
                assert json.loads(scoped["contents"][0]["text"]) == {"count": 0, "items": []}
                assert backend.fetch_recent_memories.await_count == count + 1
                backend.fetch_recent_memories.assert_awaited_with(limit=10, namespace=pin)

                count = backend.fetch_recent_lifecycle_events.await_count
                global_read = await rpc("resources/read", {"uri": global_uri})
                payload = json.loads(global_read["contents"][0]["text"])
                if pin is None:
                    assert payload == {"count": 0, "items": []}
                    assert backend.fetch_recent_lifecycle_events.await_count == count + 1
                else:
                    assert payload["ok"] is False
                    assert backend.fetch_recent_lifecycle_events.await_count == count
            finally:
                reset_request_session(token)


@pytest.mark.asyncio
async def test_internal_recall_dispatch_preserves_unpinned_json_presence(
    bind_policy, monkeypatch
) -> None:
    omitted = object()
    observed: list[object] = []

    async def recall(query: str, *, namespace: object = omitted) -> dict:
        assert query == _QUERY
        observed.append(namespace)
        return {"results": []}

    backend = SimpleNamespace(recall=recall)
    monkeypatch.setattr(routes_admin, "_get_backend", lambda _request: backend)
    app = FastAPI()
    app.include_router(routes_admin.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as http:
        for client_name, pin in _PINS:
            token = bind_policy(client_name)
            try:
                for value in (omitted, None, "", "  ", "default", "SampleSilo", " OtherSilo "):
                    body = {"query": _QUERY}
                    if value is not omitted:
                        body["namespace"] = value
                    response = await http.post(
                        "/api/internal/backend/recall", json=body,
                        headers={"X-Menhir-Namespace": "HeaderSilo"},
                    )
                    assert response.status_code == 200, response.text
                    assert response.json() == {"results": []}
                    assert len(observed) == 1
                    downstream = observed.pop()
                    if pin is None and value is omitted:
                        assert downstream is omitted
                    else:
                        assert downstream == (value if pin is None else pin)
            finally:
                reset_request_session(token)


@pytest.mark.asyncio
async def test_bundled_backend_client_preserves_null_and_empty_json_values() -> None:
    observed = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/internal/backend/recall"
        observed.append(json.loads(request.content))
        return httpx.Response(200, json={"results": []})

    async with httpx.AsyncClient(
        base_url="http://testserver", transport=httpx.MockTransport(handle)
    ) as http:
        backend = BackendClient("http://testserver", client=http, settings=MemorySettings())
        await backend.recall(_QUERY)
        await backend.recall(_QUERY, namespace="")
        await backend.recall(_QUERY, namespace="default")
        await backend.recall(_QUERY, namespace="SampleSilo")
    assert [body["namespace"] for body in observed] == [None, "", "default", "SampleSilo"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (True, {"status": "rejected", "uuid": "c1"}),
        (False, {"status": "not_found", "uuid": "c1"}),
        ({"status": "in_progress", "uuid": "c1"}, {"status": "in_progress", "uuid": "c1"}),
    ],
)
async def test_reject_candidate_reads_an_older_servers_boolean(
    reply: Any, expected: dict[str, Any]
) -> None:
    """Fails if a client newer than its server hands callers a bare bool instead of a status."""

    async with httpx.AsyncClient(
        base_url="http://testserver",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=reply)),
    ) as http:
        backend = BackendClient("http://testserver", client=http, settings=MemorySettings())
        assert await backend.reject_candidate("c1") == expected
