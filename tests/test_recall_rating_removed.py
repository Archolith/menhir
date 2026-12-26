"""Removing recall rating: no rate_recall tool, recall_id, or receipt writes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.api.mcp_remote import (
    create_mcp_streamable_http_app,
    create_remote_tool_only_mcp,
    production_tool_catalog,
)
from menhir.core.request_context import (
    bind_request_auth_mode,
    bind_request_session,
    bind_request_tier,
    reset_request_auth_mode,
    reset_request_session,
    reset_request_tier,
)
from menhir.domain.session import new_session
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp.tool_profiles import TOOL_PROFILE
from menhir.mcp.tools import ALL_TOOLS
from menhir.mcp.tools.recall.build_context import BuildContextTool
from menhir.mcp.tools.recall.read_flagged_memories import ReadFlaggedMemoriesTool
from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool
from menhir.mcp.tools.recall.recall_history import RecallHistoryTool
from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool
from menhir.mcp.tools.recall.recall_timeline import RecallTimelineTool

pytestmark = pytest.mark.unit

_DRAIN_TIMEOUT_S = 30.0
_NAMESPACE = "ns-rating-removed"


def _new_store(tmp_path) -> McpTelemetryStore:
    store = McpTelemetryStore(db_path=tmp_path / "telemetry.db")
    store._ensure_ready()
    return store


def _select(store: McpTelemetryStore, sql: str, *params: object) -> list[sqlite3.Row]:
    TELEMETRY_WRITER.drain_strict(_DRAIN_TIMEOUT_S)
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


@contextmanager
def _agent_request(monkeypatch):
    session = new_session(
        "recall-rating-test", session_id="sess-rating", client_id="client-rating"
    )
    session_token = bind_request_session(session)
    tier_token = bind_request_tier("agent")
    auth_token = bind_request_auth_mode("none")
    monkeypatch.setattr(
        "menhir.mcp.service_access.get_client_tool_allowlist", lambda: frozenset()
    )
    try:
        yield session
    finally:
        reset_request_auth_mode(auth_token)
        reset_request_tier(tier_token)
        reset_request_session(session_token)


def _backend() -> SimpleNamespace:
    return SimpleNamespace(
        recall=AsyncMock(
            return_value={
                "query": "probe query",
                "preset": "knowledge",
                "results": [
                    {
                        "uuid": "mem-1",
                        "name": "Memory 1",
                        "final_score": 0.9,
                        "summary": "summary",
                        "scope": "GLOBAL",
                        "memory_type": "fact",
                    }
                ],
                "candidates_evaluated": 1,
            }
        ),
        recall_history=AsyncMock(
            return_value={
                "query": "probe query",
                "memories": [
                    {
                        "uuid": "mem-1",
                        "content": "content",
                        "reference_time": "2026-01-01T00:00:00Z",
                        "source": "s",
                    }
                ],
            }
        ),
        recall_timeline=AsyncMock(
            return_value={
                "thread": "namespace",
                "entries": [
                    {
                        "uuid": "mem-1",
                        "headline": "headline",
                        "recorded_at": "2026-01-01T00:00:00Z",
                        "source": "s",
                    }
                ],
            }
        ),
        fetch_flagged_memories=AsyncMock(
            return_value=[
                {
                    "uuid": "mem-1",
                    "content": "pinned",
                    "scope": "GLOBAL",
                    "memory_type": "fact",
                }
            ]
        ),
        fetch_flagged_memory_bootstrap_version=AsyncMock(return_value="v1"),
        fetch_memory_by_uuid=AsyncMock(return_value={"uuid": "mem-1", "content": "content"}),
        list_todos=AsyncMock(return_value=[]),
        build_context=AsyncMock(
            return_value={
                "context": "packed context",
                "memory_count": 1,
                "token_estimate": 5,
                "estimation_mode": "tokenizer",
                "memory_ids": ["mem-1"],
                "truncated": False,
                "preset": "knowledge",
            }
        ),
    )


async def _call_tool(tool_cls, backend, **kwargs) -> str:
    tool = tool_cls()
    tool.get_backend = lambda: backend
    return await tool.endpoint(**kwargs)


async def _call_all_tools(backend) -> dict[str, str]:
    outputs = {
        "recall_memories": await _call_tool(
            RecallMemoriesTool, backend, query="probe query", namespace=_NAMESPACE
        ),
        "recall_history": await _call_tool(
            RecallHistoryTool, backend, query="probe query", namespace=_NAMESPACE
        ),
        "recall_timeline": await _call_tool(
            RecallTimelineTool, backend, query="probe query", namespace=_NAMESPACE
        ),
        "read_flagged_memories": await _call_tool(
            ReadFlaggedMemoriesTool, backend, reader_id="default", namespace=_NAMESPACE
        ),
    }
    outputs["recall_context_memories"] = await _call_tool(
        RecallContextMemoriesTool,
        backend,
        reader_id="default",
        query="probe query",
        namespace=_NAMESPACE,
        recent_limit=0,
    )
    outputs["build_context"] = await _call_tool(
        BuildContextTool, backend, query="probe query", namespace=_NAMESPACE
    )
    return outputs


@pytest.mark.asyncio
async def test_rate_recall_is_not_in_any_surface_or_server_tools_list(monkeypatch):
    monkeypatch.delenv("MENHIR_REMOTE_TOOL_SEARCH", raising=False)
    assert "rate_recall" not in {tool.name for tool in ALL_TOOLS}
    assert "rate_recall" not in TOOL_PROFILE
    assert "rate_recall" not in production_tool_catalog()

    sse_server = create_remote_tool_only_mcp()
    _http_app, http_server = create_mcp_streamable_http_app()
    for server in (sse_server, http_server):
        names = {tool.name for tool in await server.list_tools()}
        assert "rate_recall" not in names


@pytest.mark.asyncio
async def test_recall_tools_return_no_recall_id_and_write_no_receipts(tmp_path, monkeypatch):
    monkeypatch.delenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", raising=False)
    store = _new_store(tmp_path)
    backend = _backend()
    monkeypatch.setattr("menhir.mcp.telemetry.telemetry_store", store)

    with _agent_request(monkeypatch):
        outputs = await _call_all_tools(backend)

    for operation, output in outputs.items():
        assert "recall_id" not in output, operation
    rows = _select(store, "SELECT COUNT(*) AS count FROM recall_receipts")
    assert rows[0]["count"] == 0


@pytest.mark.asyncio
async def test_query_log_still_records_every_operation_that_logs_today(tmp_path, monkeypatch):
    monkeypatch.setenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "true")
    monkeypatch.delenv("MENHIR_PRIVACY_REDACT", raising=False)
    store = _new_store(tmp_path)
    backend = _backend()
    monkeypatch.setattr("menhir.mcp.telemetry.telemetry_store", store)

    with _agent_request(monkeypatch):
        await _call_all_tools(backend)

    rows = _select(
        store, "SELECT operation, namespace, token FROM recall_query_log ORDER BY id"
    )
    assert [row["operation"] for row in rows] == [
        "recall_memories",
        "recall_history",
        "recall_timeline",
        "recall_context_memories",
        "build_context",
    ]
    assert all(row["namespace"] == _NAMESPACE for row in rows)
    assert all(row["token"] is None for row in rows)


def test_existing_receipts_and_tokenised_query_rows_survive_reopen(tmp_path):
    store = _new_store(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_cf165_recall_reason_insert")
        conn.execute(
            "INSERT INTO recall_receipts "
            "(token, operation, client_id, session_id, created_at, score_label, score_value, "
            "reason, rated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "r-legacy",
                "recall_memories",
                "c-1",
                "sess-legacy",
                "2026-01-01T00:00:00",
                "useful",
                1.0,
                "private note",
                "2026-01-01T00:01:00",
            ),
        )
        conn.execute(
            "INSERT INTO recall_query_log "
            "(token, operation, created_at, client_id, session_id, namespace, query, query_sha256) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "r-legacy",
                "recall_memories",
                "2026-01-01T00:00:00",
                "c-1",
                "sess-legacy",
                _NAMESPACE,
                "legacy query",
                "hash",
            ),
        )
        conn.commit()

    reopened = _new_store(tmp_path)
    receipts = _select(
        reopened,
        "SELECT token, session_id, score_label, score_value, reason, rated_at "
        "FROM recall_receipts",
    )
    assert len(receipts) == 1
    assert receipts[0]["token"] == "r-legacy"
    assert receipts[0]["session_id"] == "sess-legacy"
    assert receipts[0]["score_label"] == "useful"
    assert receipts[0]["score_value"] == 1.0
    assert receipts[0]["reason"] is None
    assert receipts[0]["rated_at"] is not None

    logs = _select(
        reopened, "SELECT token, operation, namespace, query FROM recall_query_log"
    )
    assert len(logs) == 1
    assert logs[0]["token"] == "r-legacy"
    assert logs[0]["operation"] == "recall_memories"
    assert logs[0]["namespace"] == _NAMESPACE
    assert logs[0]["query"] == "legacy query"


def test_legacy_receipts_age_out_with_diagnostic_retention(tmp_path):
    store = _new_store(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "INSERT INTO recall_receipts (token, operation, created_at) VALUES "
            "('r-old', 'recall_memories', '2020-01-01T00:00:00'), "
            "('r-new', 'recall_memories', datetime('now'))"
        )
        conn.commit()

    deleted = store.prune_telemetry_tables(observability_days=30, diagnostic_days=90)

    assert deleted["recall_receipts"] == 1
    assert [row["token"] for row in _select(store, "SELECT token FROM recall_receipts")] == ["r-new"]


def test_v3_profiles_load_but_explicit_rate_recall_allow_is_unknown(tmp_path):
    from tests.test_client_policy_v3 import _load, _payload

    authority = _load(tmp_path, _payload())
    assert authority.version == 3

    payload = _payload()
    payload["clients"]["example-web-client-1"]["allow"].append("rate_recall")
    with pytest.raises(ValueError, match="unknown tools"):
        _load(tmp_path, payload)
