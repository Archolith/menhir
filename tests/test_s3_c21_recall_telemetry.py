"""C21 regression coverage through recall and telemetry entry points."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from menhir.mcp.tools.recall.build_context import BuildContextTool
from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool
from menhir.mcp.tools.recall.recall_history import RecallHistoryTool
from menhir.mcp.tools.recall.recall_timeline import RecallTimelineTool


@pytest.fixture
def recall_log(monkeypatch):
    monkeypatch.setenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "true")
    monkeypatch.setenv("MENHIR_PRIVACY_REDACT", "true")
    store = Mock()
    monkeypatch.setattr("menhir.mcp.telemetry.telemetry_store", store)
    return store.record_recall_query


@pytest.mark.asyncio
async def test_history_logs_returned_memories_cosine_scope_and_applied_limit(monkeypatch, recall_log):
    tool = RecallHistoryTool()
    backend = SimpleNamespace(recall_history=AsyncMock(return_value={
        "memories": [{"uuid": "old", "cosine": 0.2}, {"uuid": "new", "cosine": 0.8}],
    }))
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    result = json.loads(await tool.endpoint("subject", namespace="work", limit=70))
    assert result["limit_applied"] == 50
    assert "cosine" not in result["memories"][0]
    logged = recall_log.call_args.kwargs
    assert logged["result_ids"] == ["old", "new"]
    assert logged["result_scores"] == [0.2, 0.8]
    assert logged["limit"] == 50 and logged["namespace"] == "work"


@pytest.mark.asyncio
async def test_timeline_logs_query_without_adding_it_to_response(monkeypatch, recall_log):
    tool = RecallTimelineTool()
    backend = SimpleNamespace(recall_timeline=AsyncMock(return_value={
        "entries": [{"uuid": "first"}, {"uuid": "second"}],
    }))
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    result = json.loads(await tool.endpoint(query="subject", namespace="work", limit=4))
    assert "query" not in result
    logged = recall_log.call_args.kwargs
    assert logged["query"] == "subject"
    assert logged["result_ids"] == ["first", "second"]
    assert logged["result_scores"] == [None, None]
    assert logged["limit"] == 4 and logged["namespace"] == "work"


@pytest.mark.asyncio
async def test_context_memories_logs_actual_similarity_and_default_limit(monkeypatch, recall_log):
    tool = RecallContextMemoriesTool()
    backend = SimpleNamespace(
        fetch_flagged_memory_bootstrap_version=AsyncMock(return_value="v1"),
        recall=AsyncMock(return_value={
            "results": [{"uuid": "a", "breakdown": {"semantic_similarity": 0.0}}],
        }),
        fetch_memory_by_uuid=AsyncMock(return_value={"uuid": "a", "user_flagged": False}),
        list_todos=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    monkeypatch.setattr("menhir.mcp.tools.recall.recall_context_memories._has_recent_flagged_bootstrap_read", lambda *a, **k: True)
    monkeypatch.setattr("menhir.mcp.tools.recall.recall_context_memories.session_start_warning_lines", AsyncMock(return_value=[]))
    await tool.endpoint(query="subject", namespace="work", recent_limit=0)
    backend.fetch_memory_by_uuid.assert_awaited_once_with("a", namespace="work")
    logged = recall_log.call_args.kwargs
    assert logged["result_ids"] == ["a"]
    assert logged["result_scores"] == [0.0]
    assert logged["limit"] == backend.recall.await_args.kwargs["limit"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_build_context_logs_only_opted_in_actual_memory_ids(monkeypatch, recall_log, enabled):
    if not enabled:
        monkeypatch.setenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "false")
    tool = BuildContextTool()
    backend = SimpleNamespace(build_context=AsyncMock(return_value={
        "context": "ordinary prose", "memory_count": 2, "memory_ids": ["a", "b"],
    }))
    monkeypatch.setattr(tool, "get_backend", lambda: backend)
    def temporal_header(effective_session_id):
        assert effective_session_id == "session"
        return ""

    monkeypatch.setattr("menhir.mcp.tools.recall.build_context._build_temporal_header", temporal_header)
    monkeypatch.setattr("menhir.mcp.formatters.session_start_warning_lines", AsyncMock(return_value=[]))
    result = await tool.endpoint(query="subject", namespace="work", max_tokens=123, session_id="session")
    assert "ordinary prose" in result
    if not enabled:
        recall_log.assert_not_called()
        return
    logged = recall_log.call_args.kwargs
    assert logged["query"] == "subject"
    assert logged["result_ids"] == ["a", "b"] and logged["result_scores"] == [None, None]
    assert logged["limit"] is None and logged["namespace"] == "work"
    assert logged["store_query_text"] is False


@pytest.mark.asyncio
async def test_rest_recall_uses_server_bound_identity(monkeypatch, recall_log):
    from menhir.api import routes_recall
    from menhir.core.request_context import bind_request_session, reset_request_session
    from menhir.domain.session import MemorySession

    backend = SimpleNamespace(recall=AsyncMock(return_value={
        "results": [{"uuid": "a", "final_score": 0.0}],
    }))
    monkeypatch.setattr(routes_recall, "_get_backend", lambda _request: backend)
    monkeypatch.setattr(routes_recall, "_resolve_namespace", lambda _request, _ns: "pinned")
    token = bind_request_session(MemorySession(user_id="user", session_id="session", client_id="client", started_at=datetime.now(UTC)))
    try:
        result = await routes_recall.recall(object(), routes_recall.RecallRequest(query="subject"))
    finally:
        reset_request_session(token)
    assert result.results[0].uuid == "a"
    logged = recall_log.call_args.kwargs
    assert logged["client_id"] == "client" and logged["session_id"] == "session"
    assert logged["namespace"] == "pinned" and logged["result_scores"] == [0.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/explorer/features", "/explorer/api/features"])
async def test_explorer_feature_queries_run_off_loop(monkeypatch, path):
    from menhir.explorer import explorer_app_router

    caller_thread = get_ident()
    reads = []

    def report(window):
        reads.append(get_ident())
        return {"historical": "report"}

    monkeypatch.setattr(explorer_app_router, "_require_explorer_readonly", lambda: None)
    monkeypatch.setattr(explorer_app_router, "_feature_report", report)
    if "/api/" not in path:
        from fastapi.responses import HTMLResponse
        monkeypatch.setattr(
            explorer_app_router.TEMPLATES, "TemplateResponse",
            lambda _request, _name, context: HTMLResponse(context["report"]["historical"]),
        )
    app = FastAPI()
    app.include_router(explorer_app_router.create_explorer_router())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://example.invalid",
    ) as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert len(reads) == 1 and reads[0] != caller_thread
