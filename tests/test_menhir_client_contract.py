"""archolith-menhir-client stays in step with the server it calls (#725 Phase 5).

The client lives in ``client/`` as its own distribution and imports nothing from Menhir. These
tests load it from the source tree and check, for every client method, that the server
dispatches its operation, that the backend method accepts every argument the client sends, and
that a no-argument call of each method still sends a complete request. The online test drives
the todo methods through the real HTTP runtime.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from menhir.api.routes_support import _BACKEND_METHODS, _required_tier_for_operation
from menhir.core.backend_protocol import MemoryBackend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.structure_queries import StructureGraphWriter
from menhir.mcp.tool_profiles import CORE, TOOL_PROFILE

CLIENT_SRC = Path(__file__).resolve().parents[1] / "client" / "src"
if str(CLIENT_SRC) not in sys.path:
    sys.path.insert(0, str(CLIENT_SRC))
from menhir_client import CLIENT_OPERATIONS, MenhirClient  # noqa: E402

#: One sample call per client method, filling every optional argument the method takes.
SAMPLE_CALLS = {
    "recall": (("q",), {"namespace": "ns", "limit": 5, "file_context": "a.py", "file_context_project": "p",
                         "include_invalidated": True, "source_memory_limit": 3}),
    "recall_history": (("q",), {"namespace": "ns", "limit": 5}),
    "recall_timeline": ((), {"namespace": "ns", "query": "q", "subject": "s", "at": "2026-01-01",
                             "window_from": "2026-01-01", "window_to": "2026-02-01", "cursor": "c", "limit": 5}),
    "build_context": (("q",), {"namespace": "ns", "max_tokens": 500}),
    "get_scalar_view_items": (("v1",), {"namespace": "ns", "offset": 1, "limit": 2}),
    "query_structure": (("p", "files"), {"params": {"path_filter": "src"}}),
    "add_memory": (("text",), {"namespace": "ns", "occurred_at": "2026-01-01T00:00:00Z", "role": "user",
                               "user_statement": "text", "idempotency_key": "k"}),
    "read_flagged_memories": ((), {"namespace": "ns", "workspace": "w", "limit": 5}),
    "get_memory": (("m1",), {"namespace": "ns"}),
    "get_receipts": (("m1",), {}),
    "add_todo": (("do it",), {"namespace": "ns", "priority": "high", "code_ref": "a.py:1",
                              "structure_project": "p", "due_date": "2026-01-01"}),
    "list_todos": ((), {"namespace": "ns", "status": "open", "limit": 5}),
    "get_todo": (("t1",), {"namespace": "ns"}),
    "close_todo": (("t1",), {}),
    "close_stale_todos": ((), {"namespace": "ns", "older_than_days": 5, "dry_run": False}),
}


async def _captured(method: str, args: tuple, kwargs: dict) -> tuple[str, dict]:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(base_url="http://menhir.test", transport=httpx.MockTransport(handler))
    async with MenhirClient("http://menhir.test", http_client=http) as client:
        await getattr(client, method)(*args, **kwargs)
    (call,) = seen
    return call


#: The MCP tool in the core profile that each client method stands in for.
CORE_TOOL_FOR_METHOD = {
    "recall": "recall_memories",
    "recall_history": "recall_history",
    "recall_timeline": "recall_timeline",
    "build_context": "build_context",
    "get_scalar_view_items": "get_scalar_view_items",
    "query_structure": "query_structure",
    "add_memory": "add_memory",
    "read_flagged_memories": "read_flagged_memories",
    "get_memory": "get_provenance",
    "get_receipts": "get_provenance",
    "add_todo": "add_todo",
    "list_todos": "list_todos",
    "get_todo": "get_todo",
    "close_todo": "close_todo",
    "close_stale_todos": "close_stale_todos",
}


def test_samples_cover_every_client_method() -> None:
    assert set(SAMPLE_CALLS) == set(CLIENT_OPERATIONS) == set(CORE_TOOL_FOR_METHOD)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(SAMPLE_CALLS))
@pytest.mark.parametrize("filled", [True, False])
async def test_server_accepts_what_the_client_sends(method: str, filled: bool) -> None:
    args, kwargs = SAMPLE_CALLS[method]
    operation, body = await _captured(method, args, kwargs if filled else {})
    assert operation == CLIENT_OPERATIONS[method]
    assert operation in _BACKEND_METHODS
    parameters = inspect.signature(getattr(MemoryBackend, operation)).parameters
    assert set(body) <= set(parameters) - {"self"}, f"{operation} does not accept {set(body) - set(parameters)}"
    required = {
        name for name, p in parameters.items()
        if name != "self" and p.default is inspect.Parameter.empty
        and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
    }
    assert required <= set(body), f"{method} omits required {required - set(body)}"


def test_client_operations_stay_inside_the_core_profile() -> None:
    # Writes need agent tier and reads readonly; nothing the client calls is operator-only.
    assert {_required_tier_for_operation(op) for op in CLIENT_OPERATIONS.values()} <= {"readonly", "agent"}
    core = {tool for tool, (profile, _) in TOOL_PROFILE.items() if profile == CORE}
    outside = {m: tool for m, tool in CORE_TOOL_FOR_METHOD.items() if tool not in core}
    assert not outside, f"client methods whose tool left the core profile: {outside}"


@pytest.mark.asyncio
async def test_query_structure_sample_params_match_the_structure_query() -> None:
    # The backend passes `params` through as keyword arguments to `query_<type>`; the top-level
    # body check cannot see a wrong name inside it.
    args, kwargs = SAMPLE_CALLS["query_structure"]
    _, body = await _captured("query_structure", args, kwargs)
    assert body["query_type"] in MemoryGraphAdapter.STRUCTURE_QUERY_TYPES
    query = getattr(StructureGraphWriter, f"query_{body['query_type']}")
    accepted = set(inspect.signature(query).parameters) - {"self", "project"}
    assert set(body["params"]) <= accepted, f"query_{body['query_type']} does not accept {set(body['params']) - accepted}"


def test_importing_the_client_loads_no_server_code() -> None:
    probe = (
        f"import sys; sys.path.insert(0, {str(CLIENT_SRC)!r}); import menhir_client; "
        "print(sorted({m.split('.')[0] for m in sys.modules} & "
        "{'menhir', 'graphiti_core', 'fastapi', 'uvicorn', 'neo4j', 'dotenv', 'fastmcp', 'typer'}))"
    )
    result = subprocess.run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


@pytest.mark.online
@pytest.mark.asyncio
async def test_client_round_trips_todos_through_the_http_runtime(test_neo4j_repo, monkeypatch, tmp_path) -> None:
    from menhir.api import server
    from menhir.config import MemorySettings
    from menhir.core import bootstrap, runtime
    from menhir.core.runtime_preflight import RuntimeCapabilities

    monkeypatch.setenv("MENHIR_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        runtime, "collect_runtime_capabilities",
        lambda *_a, **_kw: RuntimeCapabilities(
            venv_ready=True, neo4j_ready=True, graphiti_dependency_ready=True,
            graphiti_llm_ready=True, reranker_ready=True, embedder_ready=True, failures=(),
        ),
    )
    monkeypatch.setattr(
        bootstrap.GraphitiClient, "from_settings_with_capabilities",
        lambda *_a, **_kw: bootstrap.UnavailableGraphitiClient("client contract test"),
    )
    monkeypatch.setattr(
        bootstrap.LLMAdapter, "from_settings",
        lambda *_a, **_kw: bootstrap.UnavailableLLMAdapter("client contract test"),
    )
    monkeypatch.setattr("menhir.services.cross_encoder_rerank.start_model_fetch", lambda *_a, **_kw: None)
    monkeypatch.setattr("menhir.core.runtime_init._run_startup_saga_observe", AsyncMock())
    settings = replace(
        MemorySettings.from_env(), artifact_reconcile_mode="off", structure_watcher_enabled=False,
        experience_counter_enabled=False, personal_memory_scalar_state_enabled=False,
        personal_memory_counting_enabled=False, verifier_sync_enabled=False,
    )
    app = server.create_app(settings=settings).app.app
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        http = httpx.AsyncClient(base_url="http://127.0.0.1", transport=transport)
        async with MenhirClient("http://127.0.0.1", http_client=http) as client:
            created = await client.add_todo("client contract todo", namespace="client-contract")
            todo_uuid = created.get("uuid") or created.get("todo_uuid")
            assert todo_uuid, created
            listed = await client.list_todos(namespace="client-contract")
            assert any(item.get("uuid") == todo_uuid for item in listed)
            fetched = await client.get_todo(todo_uuid, namespace="client-contract")
            assert fetched and fetched.get("content") == "client contract todo"
            assert await client.close_todo(todo_uuid) is True
            assert not any(item.get("uuid") == todo_uuid for item in await client.list_todos(namespace="client-contract"))
