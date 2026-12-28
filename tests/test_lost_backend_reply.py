"""#1810: the HTTP client waits as long as the tool may run, and a lost reply reads as unknown.

``MockTransport`` receives the timeout httpx would apply, so an answer that takes 45 s is played
by raising ``ReadTimeout`` whenever the client would not have waited that long.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from menhir.config import MemorySettings
from menhir.core.backend_impl import BackendClient
from menhir.core.backend_scrub import wrap_backend
from menhir.core.request_context import get_call_time_limit
from menhir.mcp.telemetry.tracker import failure_code
from menhir.mcp.tools.ingest.add_memory import AddMemoryTool
from menhir.mcp.tools.ingest.ingest_document import IngestDocumentTool
from menhir.mcp.tools.ingest.ingest_project import IngestProjectTool
from menhir.mcp.tools.ops.add_todo import AddTodoTool
from menhir.mcp.tools.ops.list_todos import ListTodosTool
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("ingest_project", "ingest_document"):
        monkeypatch.setattr(
            f"menhir.mcp.tools.ingest.{module}.get_mcp_session",
            lambda: SimpleNamespace(session_id="s", user_id="u"),
        )


ANSWER_AFTER_S = 45.0

NEVER_SENT = [
    httpx.ConnectError("refused"),
    httpx.ConnectTimeout("slow connect"),
    httpx.PoolTimeout("no free connection"),
]
REPLY_LOST = [
    httpx.ReadTimeout("no answer"),
    httpx.WriteTimeout("stalled"),
    httpx.ReadError("reset"),
    httpx.WriteError("reset"),
    httpx.RemoteProtocolError("Server disconnected without sending a response."),
]


def _name(value: object) -> str:
    return type(value).__name__


def _run(tool_cls: type, handler: Any, *, deadline: int | None = None, **arguments: Any) -> Any:
    """Run a tool the way a client of a separate server does, answered by ``handler``."""

    async def call() -> Any:
        async with httpx.AsyncClient(
            base_url="http://menhir.test", transport=httpx.MockTransport(handler), timeout=30.0
        ) as http:
            backend = wrap_backend(
                BackendClient("http://menhir.test", client=http, settings=MemorySettings())
            )
            tool = tool_cls()
            tool.get_backend = lambda: backend  # type: ignore[method-assign]
            if deadline is not None:
                tool.timeout_for = lambda *a, **k: deadline  # type: ignore[method-assign]
            return await tool.execute(**arguments)

    return asyncio.run(call())


def _raising(exc: Exception) -> Any:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


def test_ingest_project_gets_an_answer_that_takes_45_seconds(tmp_path) -> None:
    waits: dict[str, dict[str, float]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        operation = request.url.path.rsplit("/", 1)[-1]
        waits[operation] = request.extensions["timeout"]
        if operation == "scan_and_write_project":
            if request.extensions["timeout"]["read"] < ANSWER_AFTER_S:
                raise httpx.ReadTimeout("", request=request)
            return httpx.Response(
                200, json={"counts": {}, "meta": {}, "narrative": "A project", "background": True}
            )
        return httpx.Response(200, json={"episode_id": "ep-1", "status": "queued"})

    result = _run(IngestProjectTool, handler, path=str(tmp_path), name="sample")

    assert "episode_id=ep-1" in text_of(result)
    # The tool's own limit is reached first, and a server that is down is still noticed as before.
    assert waits["scan_and_write_project"]["read"] > IngestProjectTool().timeout_for()
    assert waits["scan_and_write_project"]["connect"] == 30.0


def test_a_call_outside_a_tool_keeps_the_client_timeout() -> None:
    seen: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={})

    async def call() -> None:
        async with httpx.AsyncClient(
            base_url="http://menhir.test", transport=httpx.MockTransport(handler), timeout=7.0
        ) as http:
            client = BackendClient("http://menhir.test", client=http, settings=MemorySettings())
            await client._request("anything")

    asyncio.run(call())
    assert set(seen[0].values()) == {7.0}


@pytest.mark.parametrize("exc", REPLY_LOST, ids=_name)
def test_a_write_whose_reply_was_lost_is_reported_as_unknown(exc: Exception) -> None:
    result = _run(AddTodoTool, _raising(exc), text="buy milk")

    text = error_of(result, code="timeout", tool="add_todo")["message"]
    assert "outcome is unknown" in text
    assert "may already have been made" in text
    assert "unreachable" not in text


@pytest.mark.parametrize("exc", REPLY_LOST, ids=_name)
def test_a_read_whose_reply_was_lost_does_not_talk_about_a_change(exc: Exception) -> None:
    result = _run(ListTodosTool, _raising(exc))

    text = text_of(result)
    assert "unreachable" not in text
    assert "unknown" not in text and "change" not in text
    assert "did not" in text


@pytest.mark.parametrize("exc", NEVER_SENT, ids=_name)
def test_a_call_that_never_reached_the_server_is_still_unreachable(exc: Exception) -> None:
    result = _run(AddTodoTool, _raising(exc), text="buy milk")

    text = error_of(result, code="unavailable", tool="add_todo")["message"]
    assert "unreachable" in text
    assert "unknown" not in text


@pytest.mark.parametrize(
    ("tool_cls", "arguments", "unknown"),
    [(AddTodoTool, {"text": "buy milk"}, True), (ListTodosTool, {}, False)],
    ids=["write", "read"],
)
def test_the_tools_own_limit_says_unknown_only_for_a_write(tool_cls, arguments, unknown) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        return httpx.Response(200, json={})

    result = _run(tool_cls, handler, deadline=1, **arguments)

    text = text_of(result)
    assert "TIMEOUT" in text
    assert ("outcome is unknown" in text) is unknown


@pytest.mark.parametrize(
    ("exc", "writes", "code"),
    [
        (httpx.ReadTimeout("x"), True, "timeout"),
        (httpx.ReadTimeout("x"), False, "timeout"),
        (httpx.ReadError("x"), True, "timeout"),
        (httpx.ReadError("x"), False, "unavailable"),
        (httpx.ConnectTimeout("x"), True, "unavailable"),
    ],
    ids=lambda v: v if isinstance(v, str) else _name(v),
)
def test_failure_code_of_a_transport_failure(exc, writes, code) -> None:
    assert failure_code(exc, writes=writes) == code


class _SavesThenStalls:
    """The write is answered; every read after it hangs."""

    async def queue_episode(self, text: str, **_: Any) -> dict[str, Any]:
        return {"episode_id": "ep-1", "status": "queued"}

    async def get_queue_depth(self) -> int:
        await asyncio.sleep(30)
        return 0

    async def fetch_episode_processing(self, *_: Any, **__: Any) -> dict[str, Any]:
        await asyncio.sleep(30)
        return {}


@pytest.mark.parametrize(
    ("module", "tool_name", "arguments", "said"),
    [
        ("add_memory", "AddMemoryTool", {}, "queue_status: UNAVAILABLE"),
        ("add_memory_and_track", "AddMemoryAndTrackTool", {"timeout_s": 0.1}, "status: UNKNOWN"),
    ],
)
def test_a_saved_memory_keeps_its_receipt_when_the_status_reads_stall(
    monkeypatch, module, tool_name, arguments, said
) -> None:
    mod = importlib.import_module(f"menhir.mcp.tools.ingest.{module}")
    monkeypatch.setattr(mod, "get_mcp_session", lambda: SimpleNamespace(session_id="s", user_id="u"))
    monkeypatch.setattr("menhir.mcp.formatters_warnings.QUEUE_SUMMARY_TIMEOUT_S", 0.2, raising=False)
    monkeypatch.setattr(mod, "STATUS_READ_MARGIN_S", 0.2, raising=False)
    tool = getattr(mod, tool_name)()
    tool.get_backend = _SavesThenStalls  # type: ignore[method-assign]
    tool.timeout_for = lambda *a, **k: 5  # type: ignore[method-assign]

    text = text_of(asyncio.run(tool.execute(text="a memory", **arguments)))
    assert "ep-1" in text
    assert said in text


def test_a_slow_write_leaves_time_to_return_its_id(monkeypatch) -> None:
    mod = importlib.import_module("menhir.mcp.tools.ingest.add_memory_and_track")
    monkeypatch.setattr(mod, "get_mcp_session", lambda: SimpleNamespace(session_id="s", user_id="u"))
    monkeypatch.setattr(mod, "STATUS_READ_MARGIN_S", 0.5)
    monkeypatch.setattr(mod, "RECEIPT_MARGIN_S", 0.5, raising=False)

    class _SlowWrite(_SavesThenStalls):
        async def queue_episode(self, text: str, **_: Any) -> dict[str, Any]:
            await asyncio.sleep(1.5)
            return {"episode_id": "ep-1", "status": "queued"}

        async def get_queue_depth(self) -> int:
            return 0

        async def fetch_episode_processing(self, *_: Any, **__: Any) -> dict[str, Any]:
            return {"processing_state": "PENDING"}

    tool = mod.AddMemoryAndTrackTool()
    tool.get_backend = _SlowWrite  # type: ignore[method-assign]
    tool.timeout_for = lambda *a, **k: 4  # type: ignore[method-assign]
    text = text_of(asyncio.run(tool.execute(text="a memory", timeout_s=3.0, poll_interval_s=0.1)))
    assert "ep-1" in text
    assert "PENDING" in text


@pytest.mark.parametrize("namespace", ["", "other"])
def test_a_scan_tells_the_server_where_its_summary_goes(tmp_path, namespace) -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/scan_and_write_project"):
            sent.update(json.loads(request.content))
            return httpx.Response(200, json={"counts": {}, "narrative": "", "skipped": True})
        return httpx.Response(200, json={})

    _run(IngestProjectTool, handler, path=str(tmp_path), name="sample", namespace=namespace)
    assert sent["path"]
    assert sent.get("narrative_namespace") == (namespace or None)


def test_a_tools_time_limit_does_not_reach_the_next_call() -> None:
    seen: list[float | None] = []

    class _Probe(AddMemoryTool):
        def timeout_for(self, *a: Any, **k: Any) -> int:
            return 7

        async def endpoint(self, text: str) -> str:  # type: ignore[override]
            seen.append(get_call_time_limit())
            return "ok"

    async def call() -> None:
        await _Probe().execute(text="x")
        seen.append(get_call_time_limit())

    asyncio.run(call())
    assert seen == [7, None]


@pytest.mark.parametrize("tool_cls", [IngestProjectTool, IngestDocumentTool])
def test_a_connection_lost_while_queueing_the_narrative_is_unknown(tmp_path, tool_cls) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/queue_episode"):
            return httpx.Response(200, content=json.dumps({"counts": {}, "narrative": "A project"}))
        raise httpx.ReadError("", request=request)

    document = tmp_path / "notes.md"
    document.write_text("notes", encoding="utf-8")
    path = tmp_path if tool_cls is IngestProjectTool else document
    text = text_of(_run(tool_cls, handler, path=str(path)))

    assert "episode queue outcome unknown" in text
    assert "queue error" not in text
