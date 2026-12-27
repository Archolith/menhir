"""The namespace erase reply's own op_id, and the residual-content failure (Unit 3c)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI

from menhir.api.server_support import register_exception_handlers
from menhir.core.backend_client import BackendClient
from menhir.core.backend_impl import RuntimeProvider
from menhir.mcp.tools.ops.delete_namespace import DeleteNamespaceTool
from menhir.services.erasure_coordinator import (
    ERASED,
    ERASED_INCOMPLETE,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
    RESIDUAL_CONTENT,
)
from menhir.services.erasure_ended_mark import EraseRefusedError, ErasureUnfinishedError
from menhir.services.erasure_resend import (
    ERASE_IN_PROGRESS,
    ERASE_NEEDS_OPERATOR,
    NAMESPACE_ERASE_UNFINISHED,
    unfinished_reply,
)

RESIDUAL_OP_ID = "op-residual-1"
RESIDUAL = {"memory_revisions.old_value": 4, "saved_queries.query": 1}


def _rename(provider: RuntimeProvider, erase: MagicMock, adapter: SimpleNamespace) -> RuntimeProvider:
    provider._erasure = lambda: SimpleNamespace(erase_namespace=erase)  # type: ignore[method-assign]
    return provider


def _backend(outcome: dict | None = None, *, erase: MagicMock | None = None):
    adapter = SimpleNamespace(
        count_namespace=MagicMock(return_value=3),
        delete_namespace=MagicMock(return_value=3),
        capture_namespace_uuids=MagicMock(return_value=[]),
        live_node_uuids=MagicMock(return_value=set()),
        namespace_reserved_episode_uuids=MagicMock(return_value=[]),
        purge_turn_evidence=MagicMock(return_value=0),
        promote_namespace_scope=MagicMock(return_value={}),
    )
    erase_mock = erase or MagicMock(return_value=outcome)
    provider = RuntimeProvider(
        built=SimpleNamespace(graph_adapter=adapter), process_session=None
    )
    return _rename(provider, erase_mock, adapter), adapter, erase_mock


# --- in-process backend: own op_id, dry run, blocking erase, residual ----------------------


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(
    ("outcome", "own"),
    [
        (
            {"reason": ERASED, "op_id": "op-erased", "graph_deleted": 3},
            "op-erased",
        ),
        (
            {"reason": NOTHING_TO_ERASE, "op_id": "op-nothing", "graph_deleted": 0},
            "op-nothing",
        ),
        (
            {
                "reason": ERASED_INCOMPLETE,
                "op_id": "op-incomplete",
                "graph_deleted": 3,
                "unaddressable": ["mcp_events.payload_preview"],
                "incomplete_reasons": ["unaddressable_content"],
            },
            "op-incomplete",
        ),
        (
            {"reason": GRAPH_ALREADY_ABSENT, "op_id": "op-absent", "graph_deleted": 0},
            "op-absent",
        ),
    ],
    ids=["erased", "nothing_to_erase", "erased_incomplete", "graph_already_absent"],
)
async def test_delete_namespace_reports_its_own_op_id(outcome: dict, own: str) -> None:
    backend, _, _ = _backend(outcome)

    result = await backend.delete_namespace("alpha")

    assert result["reason"] == outcome["reason"]
    assert result["op_id"] == own


@pytest.mark.asyncio
@pytest.mark.unit
async def test_delete_namespace_dry_run_has_no_op_id() -> None:
    backend, _, erase = _backend()

    result = await backend.delete_namespace("alpha", dry_run=True)

    assert result["dry_run"] is True
    assert "op_id" not in result
    erase.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(
    "reason", [NAMESPACE_ERASE_UNFINISHED, ERASE_IN_PROGRESS, ERASE_NEEDS_OPERATOR]
)
async def test_delete_namespace_never_presents_the_blocking_erases_id(reason: str) -> None:
    outcome = unfinished_reply(reason, "op-blocker")
    backend, _, erase = _backend(outcome)

    with pytest.raises(EraseRefusedError) as caught:
        await backend.delete_namespace("alpha")

    assert (caught.value.reason, caught.value.op_id) == (reason, "op-blocker")
    assert "op-blocker" in str(caught.value)
    erase.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_residual_content_raises_typed_error_with_fixed_text(caplog) -> None:
    outcome = {"reason": RESIDUAL_CONTENT, "op_id": RESIDUAL_OP_ID, "residual": RESIDUAL}
    backend, _, _ = _backend(outcome)

    with caplog.at_level(logging.ERROR, logger="menhir.core.backend_runtime_data_ops"):
        with pytest.raises(ErasureUnfinishedError) as caught:
            await backend.delete_namespace("alpha")

    message = str(caught.value)
    assert RESIDUAL_OP_ID in message
    assert "left content behind" in message
    assert "operator" in message
    assert f"menhir saga complete-erasure {RESIDUAL_OP_ID} --by NAME" in message
    assert "--apply" in message
    assert "retries" not in message.lower()
    for table in ("memory_revisions", "old_value", "saved_queries"):
        assert table not in message
    # The residual table names stay in the log line only.
    logged = caplog.text
    assert "memory_revisions.old_value" in logged
    assert "saved_queries.query" in logged
    assert RESIDUAL_OP_ID in logged


# --- namespace reset -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(
    ("outcome", "own"),
    [
        ({"reason": ERASED, "op_id": "op-reset", "graph_deleted": 2}, "op-reset"),
        ({"reason": ERASED, "graph_deleted": 2}, None),
    ],
    ids=["with-op-id", "without-op-id"],
)
async def test_reset_namespace_passes_its_op_id_through(outcome: dict, own: str | None) -> None:
    backend, adapter, _ = _backend(outcome)

    result = await backend.reset_namespace("alpha", force=True)

    assert result["nodes_deleted"] == 2
    if own is None:
        assert "op_id" not in result
    else:
        assert result["op_id"] == own
    adapter.purge_turn_evidence.assert_called_once_with("alpha")


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reset_namespace_passes_the_blocking_refusal_and_purges_no_turns() -> None:
    backend, adapter, _ = _backend(unfinished_reply(ERASE_NEEDS_OPERATOR, "op-blocker"))

    with pytest.raises(EraseRefusedError):
        await backend.reset_namespace("alpha", force=True)

    adapter.purge_turn_evidence.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reset_namespace_passes_the_residual_error_and_purges_no_turns() -> None:
    outcome = {"reason": RESIDUAL_CONTENT, "op_id": RESIDUAL_OP_ID, "residual": RESIDUAL}
    backend, adapter, _ = _backend(outcome)

    with pytest.raises(ErasureUnfinishedError, match=RESIDUAL_OP_ID):
        await backend.reset_namespace("alpha", force=True)

    adapter.purge_turn_evidence.assert_not_called()


# --- MCP delete_namespace ------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unit
async def test_mcp_delete_namespace_passes_its_op_id_on() -> None:
    backend, _, _ = _backend({"reason": ERASED, "op_id": "op-mcp", "graph_deleted": 2})
    tool = DeleteNamespaceTool()
    with patch.object(DeleteNamespaceTool, "get_backend", return_value=backend):
        result = await tool.execute(namespace="alpha")

    assert '"op_id": "op-mcp"' in result or '"op_id":"op-mcp"' in result


@pytest.mark.asyncio
@pytest.mark.unit
async def test_mcp_delete_namespace_dry_run_has_no_op_id() -> None:
    backend, _, _ = _backend()
    tool = DeleteNamespaceTool()
    with patch.object(DeleteNamespaceTool, "get_backend", return_value=backend):
        result = await tool.execute(namespace="alpha", dry_run=True)

    assert "op_id" not in result


@pytest.mark.asyncio
@pytest.mark.unit
async def test_mcp_delete_namespace_passes_the_residual_error_on() -> None:
    outcome = {"reason": RESIDUAL_CONTENT, "op_id": RESIDUAL_OP_ID, "residual": RESIDUAL}
    backend, _, _ = _backend(outcome)
    tool = DeleteNamespaceTool()
    with patch.object(DeleteNamespaceTool, "get_backend", return_value=backend):
        result = await tool.execute(namespace="alpha")

    text = result.content[0].text if hasattr(result, "content") else str(result)
    assert result.isError is True
    assert RESIDUAL_OP_ID in text
    assert "left content behind" in text
    assert "retries" not in text.lower()
    assert "memory_revisions" not in text and "old_value" not in text


# --- REST DELETE /namespace/{ns} and BackendClient over HTTP -------------------------------


def _rest_client(backend) -> httpx.AsyncClient:
    from menhir.api.routes_core import router

    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver"), patch


def _patched_rest(backend):
    from menhir.api import routes_mutations

    return patch.object(routes_mutations, "_get_backend", return_value=backend)


@pytest.mark.asyncio
@pytest.mark.unit
async def test_rest_delete_namespace_passes_its_own_op_id_and_omits_it_on_dry_run() -> None:
    backend, _, _ = _backend({"reason": ERASED, "op_id": "op-rest", "graph_deleted": 2})
    client, _ = _rest_client(backend)
    async with client:
        with _patched_rest(backend):
            resp = await client.delete("/api/namespace/alpha")
            dry = await client.delete("/api/namespace/alpha", params={"dry_run": True})

    assert resp.status_code == 200
    assert resp.json()["op_id"] == "op-rest"
    assert dry.status_code == 200
    assert "op_id" not in dry.json()


@pytest.mark.asyncio
@pytest.mark.unit
async def test_rest_delete_namespace_returns_residual_error_over_http() -> None:
    outcome = {"reason": RESIDUAL_CONTENT, "op_id": RESIDUAL_OP_ID, "residual": RESIDUAL}
    backend, _, _ = _backend(outcome)
    client, _ = _rest_client(backend)
    async with client:
        with _patched_rest(backend):
            resp = await client.delete("/api/namespace/alpha")

    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == "erasure_unfinished"
    assert RESIDUAL_OP_ID in body["detail"]
    assert "memory_revisions" not in body["detail"]
    assert "retries" not in body["detail"].lower()


def _mock_backend_app(backend) -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/api/internal/backend/delete_namespace")
    async def _dispatch(payload: dict) -> dict:
        return await backend.delete_namespace(
            payload["namespace"],
            max_nodes=payload.get("max_nodes", 200),
            force=payload.get("force", False),
            dry_run=payload.get("dry_run", False),
        )

    return app


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(
    ("outcome", "own"),
    [
        ({"reason": ERASED, "op_id": "op-http", "graph_deleted": 2}, "op-http"),
        ({"reason": ERASED, "graph_deleted": 2}, None),
    ],
    ids=["with-op-id", "without-op-id"],
)
async def test_backend_client_delete_namespace_passes_its_op_id_over_http(
    outcome: dict, own: str | None
) -> None:
    backend, _, _ = _backend(outcome)
    app = _mock_backend_app(backend)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        client = BackendClient("http://testserver", client=http)
        result = await client.delete_namespace("alpha")

    if own is None:
        assert "op_id" not in result
    else:
        assert result["op_id"] == own


@pytest.mark.asyncio
@pytest.mark.unit
async def test_backend_client_delete_namespace_raises_residual_error_over_http() -> None:
    outcome = {"reason": RESIDUAL_CONTENT, "op_id": RESIDUAL_OP_ID, "residual": RESIDUAL}
    backend, _, _ = _backend(outcome)
    app = _mock_backend_app(backend)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as http:
        client = BackendClient("http://testserver", client=http)
        with pytest.raises(ErasureUnfinishedError) as caught:
            await client.delete_namespace("alpha")

    message = str(caught.value)
    assert RESIDUAL_OP_ID in message
    assert "left content behind" in message
    assert f"menhir saga complete-erasure {RESIDUAL_OP_ID} --by NAME" in message
    assert "retries" not in message.lower()
    assert "memory_revisions" not in message and "old_value" not in message
