"""`menhir hook run` against the real routes and auth middleware of a server with client
restrictions (#1816, #1193)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from menhir.api.auth import BearerAuthMiddleware
from menhir.api.routes import router
from menhir.cli import app as cli_app
from menhir.cli import hook as cli_hook
from menhir.infrastructure.telemetry.store import telemetry_store

pytestmark = pytest.mark.unit

_KEY = "test-key"
_READS = ("fetch_flagged_memories", "list_todos", "list_temporal_in_window", "build_context")


class Server:
    """The app's routes and auth over a fake graph, reached through the hooks' own HTTP client."""

    def __init__(self, monkeypatch, api_key: str = _KEY) -> None:
        self.graph = SimpleNamespace(
            fetch_flagged_memories=MagicMock(return_value=[{"uuid": "p", "name": "Pinned Rule", "summary": "s"}]),
            list_todos=MagicMock(return_value=[]),
            list_temporal_in_window=MagicMock(return_value=[]),
            record_turn_evidence=MagicMock(return_value={"turn_id": "turn-1", "created": True}),
            build_context=AsyncMock(return_value={"context": "Recalled from the server."}),
        )
        app = FastAPI()
        app.include_router(router)
        app.state.runtime_ctx = SimpleNamespace(
            built=SimpleNamespace(graph_adapter=self.graph, context_builder=self.graph,
                                  settings=SimpleNamespace(graph_backend="falkor")),
            session=SimpleNamespace(session_id="s", user_id="u"),
            capabilities=SimpleNamespace(startup_mode="full", reads_ready=True, enrichment_ready=True),
        )
        guarded = BearerAuthMiddleware(app, api_key=api_key)
        self.replies: list[tuple[str, int]] = []
        client = TestClient(guarded, base_url="http://127.0.0.1")

        def handle(request: httpx.Request) -> httpx.Response:
            sent = {k: v for k, v in request.headers.items()
                    if k in ("authorization", "content-type", "x-menhir-client-name")}
            reply = client.post(request.url.path, content=request.content, headers=sent)
            self.replies.append((request.url.path.rsplit("/", 1)[-1], reply.status_code))
            return httpx.Response(reply.status_code, json=reply.json(), request=request)

        sync_client, async_client, transport = httpx.Client, httpx.AsyncClient, httpx.MockTransport(handle)
        monkeypatch.setattr("menhir.cli._backend_context.httpx", SimpleNamespace(
            Client=lambda **kw: sync_client(transport=transport, **kw),
            AsyncClient=lambda **kw: async_client(transport=transport, **kw),
            HTTPStatusError=httpx.HTTPStatusError,
        ))

    def run(self, event: str):
        self.replies.clear()
        payload = {"session_id": f"session-{event}", "prompt": "I have 25 postcards in the red box",
                   "source": "compact", "compact_summary": "Counting postcards"}
        return CliRunner().invoke(
            cli_app, ["hook", "run", "--event", event, "--frequency", "0"], input=json.dumps(payload))

    def statuses(self) -> set[int]:
        return {status for _, status in self.replies}


@pytest.fixture
def server(monkeypatch, tmp_path) -> Server:
    for name in ("MENHIR_CLIENT_NAME", "MENHIR_CLIENT_NAMESPACES", "MENHIR_CLIENT_TOOLS",
                 "MENHIR_KNOWN_CLIENTS", "MENHIR_TURN_NAMESPACE", "MENHIR_AGENT_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(telemetry_store, "db_path", tmp_path / "telemetry.db")
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "falkor")
    monkeypatch.setenv("MENHIR_FALKOR_PATH", str(tmp_path / "owned-by-server.rdb"))
    monkeypatch.setenv("MENHIR_BACKEND_URL", "http://127.0.0.1:8100")
    monkeypatch.setenv("MENHIR_API_KEY", _KEY)
    monkeypatch.setattr(cli_hook, "_load_env", lambda: None)
    return Server(monkeypatch)


def _assert_all_events_work(server: Server, namespace: str | None) -> None:
    for event in ("prompt", "postcompact"):
        result = server.run(event)
        assert "Recalled from the server." in result.output, result.output
        assert {op for op, _ in server.replies} == set(_READS)
        assert server.statuses() == {200}
        for op in _READS:
            assert getattr(server.graph, op).call_args.kwargs.get("namespace") == namespace, op
    server.run("capture")
    assert server.replies == [("record_turn_evidence", 200)]
    assert server.graph.record_turn_evidence.call_args.kwargs["namespace"] == namespace


def _assert_all_events_refused(server: Server) -> None:
    for event in ("prompt", "postcompact", "capture"):
        server.run(event)
        assert server.statuses() == {403}, (event, server.replies)
    server.graph.record_turn_evidence.assert_not_called()


@pytest.mark.parametrize(("name", "namespace"), [("client-a", "tenant_a"), ("boss", None)])
def test_hooks_of_pinned_and_known_clients_work_when_one_client_is_pinned(
    server, monkeypatch, name, namespace
):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "client-a=tenant_a")
    monkeypatch.setenv("MENHIR_KNOWN_CLIENTS", "boss")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", name)
    _assert_all_events_work(server, namespace)


def test_the_default_client_name_is_sent(server, monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "client-a=tenant_a")
    monkeypatch.setenv("MENHIR_KNOWN_CLIENTS", "claude-code")
    _assert_all_events_work(server, None)


def test_hooks_with_an_undeclared_name_are_still_refused(server, monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "client-a=tenant_a")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "stranger")
    _assert_all_events_refused(server)


def test_a_tool_restricted_agent_needs_a_separate_name_for_its_hooks(server, monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "my-agent=add_memory")
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "my-hooks=team")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-agent")
    _assert_all_events_refused(server)
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-hooks")
    _assert_all_events_work(server, "team")


def test_hooks_work_without_client_restrictions(server):
    _assert_all_events_work(server, None)


def test_a_client_name_that_cannot_be_a_header_does_not_break_the_hooks(server, monkeypatch):
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "jos\u00e9-laptop")
    _assert_all_events_work(server, None)


def test_a_server_without_a_key_applies_pins_and_tool_lists_to_hooks(server, monkeypatch):
    """The hook environment has no pin here, so the namespace can only come from the server."""
    monkeypatch.setenv("MENHIR_API_KEY", "")
    monkeypatch.setattr(cli_hook, "client_namespace_pin", lambda *_a, **_k: None)
    keyless = Server(monkeypatch, api_key="")
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "client-a=tenant_a")
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "my-agent=add_memory")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "client-a")
    _assert_all_events_work(keyless, "tenant_a")
    keyless.graph.record_turn_evidence.reset_mock()
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "my-agent")
    _assert_all_events_refused(keyless)


def test_neo4j_recall_fallback_sends_the_client_name(server, monkeypatch):
    """Graphiti is unavailable, so only recall goes through the server; it needs the name too."""
    monkeypatch.setenv("MENHIR_GRAPH_BACKEND", "neo4j")
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", "client-a=tenant_a")
    monkeypatch.setenv("MENHIR_CLIENT_NAME", "client-a")
    monkeypatch.setattr("menhir.cli.bootstrap.open_graph_store", lambda _settings: MagicMock())
    monkeypatch.setattr("menhir.core.bootstrap.build_graph_adapter", lambda *_a, **_k: MagicMock(
        fetch_flagged_memories=MagicMock(return_value=[]), list_todos=MagicMock(return_value=[]),
        list_temporal_in_window=MagicMock(return_value=[])))
    monkeypatch.setattr(
        "menhir.infrastructure.graphiti_client.GraphitiClient.from_settings_with_capabilities",
        MagicMock(side_effect=RuntimeError("graphiti unavailable")))
    result = server.run("prompt")
    assert server.replies == [("build_context", 200)], result.output
    assert "Recalled from the server." in result.output
    assert server.graph.build_context.call_args.kwargs["namespace"] == "tenant_a"
