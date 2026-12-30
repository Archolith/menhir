"""A write an erase forbids reaches every caller as itself (ADR 0028 decision 4), offline.

The REST route's own two answers are pinned in ``tests/test_api_routes.py`` and the intake's in
``tests/services/test_ingest_intake_validation.py``; the graph behaviour is proven in
``tests/test_erased_turn_retry_online.py``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from menhir.api import routes_handlers
from menhir.api.routes_handlers import backend_invoke_impl
from menhir.api.routes_support import _BACKEND_METHODS, _required_tier_for_operation
from menhir.api.server_support import register_exception_handlers
from menhir.cli import _backend_context
from menhir.cli.turn_capture import _record_with_deadline
from menhir.core.backend_impl import BackendClient
from menhir.core.backend_scrub import wrap_backend
from menhir.domain.erased_write import ErasedWriteRefusedError, erased_write_refusal
from tests.test_backend_record_turn_evidence import _Adapter, _client, _provider

pytestmark = pytest.mark.unit

#: admission reason -> (code, permanent, status)
REFUSALS = {
    "retry_key_erased": ("erased", True, 410),
    "source_marked": ("erased", True, 410),
    "erasing_ops": ("erase_in_progress", False, 503),
}


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_the_map_names_each_refusal(reason: str) -> None:
    refusal = erased_write_refusal(reason)
    assert refusal is not None and not isinstance(refusal, ValueError)
    code, permanent, _ = REFUSALS[reason]
    assert (refusal.reason, refusal.code, refusal.permanent) == (reason, code, permanent)
    assert ("must not be retried" in str(refusal)) is permanent
    assert ("try again later" in str(refusal)) is not permanent


@pytest.mark.parametrize("reason", ["key_node_missing", "epoch_moved"])
def test_the_map_leaves_other_reasons_alone(reason: str) -> None:
    assert erased_write_refusal(reason) is None


def _server(exc: Exception, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """The real dispatch and exception handlers over an adapter that raises ``exc``."""
    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "")
    monkeypatch.setattr(routes_handlers, "get_request_tool_allowlist", lambda: None)
    monkeypatch.setattr(routes_handlers, "get_client_tool_allowlist", lambda: frozenset())
    backend = wrap_backend(_provider(_Adapter(exc)))
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/api/internal/backend/{operation}")
    async def invoke(operation: str, request: Request) -> Any:
        return await backend_invoke_impl(
            request, operation, await request.json(),
            backend_methods=_BACKEND_METHODS,
            required_tier_for_operation=_required_tier_for_operation,
            require_tier=lambda _tier: None,
            try_record_destructive_op_rest=lambda _op: None,
            resolve_caller_session=lambda _req: type("S", (), {"session_id": "s"})(),
            get_backend=lambda _req: backend,
            drain_background_errors=lambda _sid: [],
            logger=logging.getLogger("menhir.api.routes_handlers"),
        )

    return app


def _assert_restored(raised: ErasedWriteRefusedError, reason: str) -> None:
    code, permanent, _ = REFUSALS[reason]
    assert (raised.reason, raised.code, raised.permanent) == (reason, code, permanent)


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_dispatch_answers_the_status_and_the_async_client_restores_the_type(
    reason: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = _server(erased_write_refusal(reason), monkeypatch)
    code, permanent, status = REFUSALS[reason]
    with caplog.at_level(logging.WARNING):
        response = TestClient(app).post(
            "/api/internal/backend/record_turn_evidence", json={"text": "my private words"}
        )
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert response.headers.get("Retry-After") == (None if permanent else "5")
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert any(f"reason={reason}" in r.getMessage() for r in caplog.records)
    assert "my private words" not in caplog.text + response.text

    async def call() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(base_url="http://menhir.test", transport=transport) as http:
            await BackendClient("http://menhir.test", client=http).record_turn_evidence("x")

    with pytest.raises(ErasedWriteRefusedError) as raised:
        asyncio.run(call())
    _assert_restored(raised.value, reason)


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_the_sync_capture_client_restores_the_type_and_prints_it(
    reason: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = TestClient(_server(erased_write_refusal(reason), monkeypatch))

    def forward(request: httpx.Request) -> httpx.Response:
        # TestClient need not be built on the same httpx the client under test uses.
        reply = server.post(request.url.path, content=request.content)
        return httpx.Response(reply.status_code, content=reply.content)

    real_client = httpx.Client
    monkeypatch.setattr(
        _backend_context.httpx, "Client",
        lambda **_kw: real_client(transport=httpx.MockTransport(forward)),
    )
    client = _backend_context.BackendContextBuilder("http://testserver")
    with pytest.raises(ErasedWriteRefusedError) as raised:
        client.record_turn_evidence(text="x")
    _assert_restored(raised.value, reason)

    recorded = _record_with_deadline(
        lambda: (client.record_turn_evidence, lambda: None), {"text": "x"}, 30.0
    )
    assert recorded is False
    assert f"ErasedWriteRefusedError: {erased_write_refusal(reason)}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, {"detail": "turn-evidence capture unavailable"}),
        (503, {"detail": "x", "code": "erased"}),
        (410, {"detail": "gone"}),
        (410, {"detail": "x", "code": "erase_in_progress"}),
    ],
    ids=["plain-503", "503-wrong-code", "plain-410", "410-wrong-code"],
)
def test_any_other_410_or_503_stays_an_http_error_in_both_clients(
    status: int, body: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(_client(handler).record_turn_evidence("x"))

    real_client = httpx.Client
    monkeypatch.setattr(
        _backend_context.httpx, "Client",
        lambda **_kw: real_client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        _backend_context.BackendContextBuilder("http://menhir.test").record_turn_evidence(text="x")
