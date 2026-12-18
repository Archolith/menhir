"""Verify the context packer and both repository implementations without a live graph."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from menhir.api import routes_admin, routes_bootstrap
from menhir.config.settings import MemorySettings
from menhir.core.backend_client import BackendClient
from menhir.core.backend_runtime_data_ops_recall import RecallReadsMixin
from menhir.core.request_context import (
    bind_request_auth_mode,
    bind_request_session,
    bind_request_tier,
    reset_request_auth_mode,
    reset_request_session,
    reset_request_tier,
)

from menhir.domain.recall import RecallResult
from menhir.domain.session import new_session
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorTodoRepository
from menhir.infrastructure.memory_graph_adapter_work_artifacts import WorkArtifactsMixin
from menhir.infrastructure.todo_repository import TodoRepository
from menhir.mcp.tools.recall.build_context import BuildContextTool
from menhir.services.context_builder import ContextBuilderService


class _Adapter(WorkArtifactsMixin):
    def __init__(self, repo):
        self._todos = repo


def _service(repo):
    result = RecallResult(
        query="ceramic glaze", preset="knowledge", results=[],
        candidates_evaluated=0, nodes_touched=0,
    )
    return ContextBuilderService(
        recall_service=SimpleNamespace(recall=AsyncMock(return_value=result)),
        graph_adapter=_Adapter(repo),
    )


@pytest.mark.parametrize("repo_type", [TodoRepository, FalkorTodoRepository])
@pytest.mark.parametrize(
    ("namespace", "stored_owner", "bound_scope"),
    [
        ("Pottery", "Pottery", ["Pottery"]),
        ("default", "default", ["default", ""]),
        ("default", "", ["default", ""]),
        ("", "", ["default", ""]),
        (None, "default", None),
    ],
)
@pytest.mark.asyncio
async def test_context_uses_effective_todo_scope(repo_type, namespace, stored_owner, bound_scope):
    execute = Mock(return_value=[{
        "uuid": "glaze-check", "content": "Check the ceramic glaze",
        "priority": "normal", "code_ref": None, "ns": stored_owner,
    }])
    result = await _service(repo_type(SimpleNamespace(execute=execute))).build_context(
        "ceramic glaze", namespace=namespace, max_tokens=500,
    )
    assert "Check the ceramic glaze" in result.context
    ((cypher, params), _) = execute.call_args
    if bound_scope is None:
        assert "tenant_namespaces" not in params
    else:
        assert params["tenant_namespaces"] == bound_scope
        assert cypher.index("t.namespace IN $tenant_namespaces") < cypher.index("LIMIT $limit")
    assert params["limit"] == 3


@pytest.mark.parametrize("repo_type", [TodoRepository, FalkorTodoRepository])
def test_scoped_context_requires_owner_projection(repo_type):
    execute = Mock(return_value=[{"uuid": "unverified", "content": "Check the ceramic glaze"}])
    repo = repo_type(SimpleNamespace(execute=execute))

    assert repo.search_context_todos("ceramic glaze", namespace="default") == []


@pytest.mark.parametrize("repo_type", [TodoRepository, FalkorTodoRepository])
def test_scoped_context_skips_input_without_concrete_owner(repo_type):
    execute = Mock()
    repo = repo_type(SimpleNamespace(execute=execute))

    assert repo.search_context_todos("ceramic glaze", namespace=" ") == []
    execute.assert_not_called()


@pytest.mark.parametrize("repo_type", [TodoRepository, FalkorTodoRepository])
def test_standalone_named_todo_search_keeps_shared_default(repo_type):
    execute = Mock(return_value=[{
        "uuid": "shared-turn", "content": "Check the ceramic glaze", "ns": "default",
    }])
    repo = repo_type(SimpleNamespace(execute=execute))

    assert repo.search_by_query("ceramic glaze", namespace="Pottery") == [{
        "uuid": "shared-turn", "content": "Check the ceramic glaze",
    }]


class _ContextBackend(RecallReadsMixin):
    def __init__(self, builder):
        self.built = SimpleNamespace(context_builder=builder)

    def _effective_session_id(self):
        return "synthetic-session"


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["rest", "mcp", "remote_backend"])
@pytest.mark.parametrize("pin", ["Pottery", "default"])
async def test_pinned_context_entrypoints_bind_todo_lookup(surface, pin, monkeypatch):
    execute = Mock(return_value=[{
        "uuid": "glaze-check", "content": "Check the ceramic glaze",
        "priority": "normal", "code_ref": None, "ns": pin,
    }])
    backend = _ContextBackend(_service(TodoRepository(SimpleNamespace(execute=execute))))
    monkeypatch.setenv("MENHIR_CLIENT_NAMESPACES", f"synthetic-context={pin}")
    monkeypatch.setenv("MENHIR_CLIENT_TOOLS", "")
    monkeypatch.setenv("MENHIR_BENCHMARK_MODE", "true")
    session = bind_request_session(new_session("synthetic-user", client_name="synthetic-context"))
    mode = bind_request_auth_mode("client_token")
    tier = bind_request_tier("readonly")
    try:
        if surface in {"rest", "remote_backend"}:
            routes = routes_bootstrap if surface == "rest" else routes_admin
            monkeypatch.setattr(routes, "_get_backend", lambda _request: backend)
            app = FastAPI()
            app.include_router(routes.router)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as http:
                if surface == "rest":
                    response = await http.post("/api/context", json={"query": "ceramic glaze"})
                    assert response.status_code == 200, response.text
                    output = response.json()["context"]
                else:
                    remote = BackendClient(
                        "http://testserver",
                        client=http,
                        settings=MemorySettings(api_key="synthetic-test-key"),
                    )
                    output = (await remote.build_context("ceramic glaze"))["context"]
        else:
            tool = BuildContextTool()
            monkeypatch.setattr(tool, "get_backend", lambda: backend)
            output = await tool.execute(query="ceramic glaze")

        assert "Check the ceramic glaze" in output
        expected = ["default", ""] if pin == "default" else [pin]
        assert execute.call_args.args[1]["tenant_namespaces"] == expected
    finally:
        reset_request_tier(tier)
        reset_request_auth_mode(mode)
        reset_request_session(session)
