"""What the callers of ``queue_episode`` do with a write an erase forbids (ADR 0028), offline.

``ingest_document`` and ``ingest_project`` key their episode on the content, so they re-ingest under
a derived key. ``add_memory`` and ``add_memory_and_track`` refuse with the code. The intake and the
graph behaviour are pinned in ``tests/test_erased_memory_retry*.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from menhir.api import routes_handlers
from menhir.api.routes_handlers import backend_invoke_impl
from menhir.api.routes_support import _BACKEND_METHODS, _required_tier_for_operation
from menhir.api.server_support import register_exception_handlers
from menhir.core.backend_impl import BackendClient, RuntimeProvider
from menhir.core.backend_scrub import wrap_backend
from menhir.domain.erased_write import ErasedWriteRefusedError, erased_write_refusal
from menhir.domain.ingest import IdempotencyKeyConflict
from menhir.mcp.tools.ingest.add_memory import AddMemoryTool
from menhir.mcp.tools.ingest.add_memory_and_track import AddMemoryAndTrackTool
from menhir.mcp.tools.ingest.ingest_document import IngestDocumentTool
from menhir.mcp.tools.ingest.ingest_project import IngestProjectTool
from menhir.services.reingest_after_erase import REINGEST_KEY_LIMIT, queue_under_reingest_key
from tests.mcp.error_contract import error_of, text_of

pytestmark = pytest.mark.unit

NARRATIVE = "a narrative"
HASH = hashlib.sha256(NARRATIVE.encode("utf-8")).hexdigest()


def _keys(base: str, *generations: int) -> list[str]:
    return [base if not n else f"{base}:r{n}" for n in generations]


class _Store:
    """``queue_episode`` over a set of erased keys and the episodes already stored."""

    def __init__(self) -> None:
        self.erased: set[str] = set()
        self.stored: dict[str, str] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refuse: dict[str, str] = {}

    async def queue_episode(self, text: str, **kwargs: Any) -> dict[str, Any]:
        key = kwargs.pop("idempotency_key")
        self.calls.append((key, {"text": text, **kwargs}))
        if key in self.refuse:
            raise erased_write_refusal(self.refuse[key])
        if key in self.erased:
            raise erased_write_refusal("retry_key_erased")
        if key in self.stored:
            return {"episode_id": self.stored[key], "idempotent_replay": True}
        self.stored[key] = f"ep-{len(self.stored)}"
        return {"episode_id": self.stored[key]}

    @property
    def keys(self) -> list[str]:
        return [key for key, _ in self.calls]


# --- the walk ------------------------------------------------------------------------------------


def _walk(store: _Store) -> dict[str, Any]:
    return asyncio.run(
        queue_under_reingest_key(
            lambda key: store.queue_episode("t", idempotency_key=key), "base"
        )
    )


def test_each_erase_moves_one_key_on_and_a_re_run_replays_the_live_one() -> None:
    store = _Store()
    assert _walk(store) == {"episode_id": "ep-0"}
    assert store.keys == ["base"]
    for generation in (1, 2):
        store.erased.update(store.stored)
        store.calls.clear()
        stored = _walk(store)
        assert store.keys == _keys("base", *range(generation + 1))
        store.calls.clear()
        assert _walk(store) == {**stored, "idempotent_replay": True}
        assert store.keys == _keys("base", *range(generation + 1))


@pytest.mark.parametrize("reason", ["source_marked", "erasing_ops"])
@pytest.mark.parametrize("at", [0, 1])
def test_no_other_refusal_advances(reason: str, at: int) -> None:
    store = _Store()
    if at:
        store.erased.add("base")
    store.refuse[_keys("base", at)[0]] = reason
    with pytest.raises(ErasedWriteRefusedError) as raised:
        _walk(store)
    assert raised.value.reason == reason
    assert store.keys == _keys("base", *range(at + 1))


def test_any_other_error_passes_through_at_once() -> None:
    queue = AsyncMock(side_effect=IdempotencyKeyConflict())
    with pytest.raises(IdempotencyKeyConflict):
        asyncio.run(queue_under_reingest_key(queue, "base"))
    assert queue.await_count == 1


def test_the_walk_is_capped_and_raises_the_last_refusal() -> None:
    store = _Store()
    every = _keys("base", *range(REINGEST_KEY_LIMIT + 1))
    store.erased.update(every)
    with pytest.raises(ErasedWriteRefusedError) as raised:
        _walk(store)
    assert raised.value.reason == "retry_key_erased"
    assert REINGEST_KEY_LIMIT == 20 and store.keys == every


# --- ingest_document and ingest_project -----------------------------------------------------------


@pytest.fixture(params=["ingest_document", "ingest_project"])
def ingest(request: pytest.FixtureRequest, tmp_path, monkeypatch: pytest.MonkeyPatch):
    """(run, store, base key, the message's opening, the message's retry advice)."""
    name = request.param
    monkeypatch.setattr(
        f"menhir.mcp.tools.ingest.{name}.get_mcp_session",
        lambda: SimpleNamespace(session_id="s", user_id="u"),
    )
    store = _Store()
    doc = tmp_path / "notes.md"
    doc.write_text("x", encoding="utf-8")
    backend = SimpleNamespace(
        queue_episode=store.queue_episode,
        ingest_document=AsyncMock(return_value={"narrative": NARRATIVE}),
        scan_and_write_project=AsyncMock(return_value={"narrative": NARRATIVE}),
    )
    document = name == "ingest_document"
    tool = IngestDocumentTool() if document else IngestProjectTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    path = str(doc if document else tmp_path)

    def run():
        return asyncio.run(tool.execute(path=path, namespace="ns"))

    base = f"document-ingest:{HASH}" if document else f"project-scan:{HASH}"
    opening = (
        "Ingested notes.md: the document entity was written"
        if document
        else f"Scanned {tmp_path.name}: the project structure was written"
    )
    advice = " by running the ingest again" if document else " with force=True"
    return SimpleNamespace(run=run, store=store, base=base, opening=opening, advice=advice,
                           backend=backend)


def test_ingest_after_an_erase_stores_under_the_next_key_and_replays_it(ingest) -> None:
    assert "episode_id=ep-0" in ingest.run()
    ingest.store.erased.add(ingest.base)
    assert "episode_id=ep-1" in ingest.run()
    assert "episode_id=ep-1" in ingest.run()
    ingest.store.erased.add(f"{ingest.base}:r1")
    assert "episode_id=ep-2" in ingest.run()
    assert ingest.store.keys == _keys(ingest.base, 0, 0, 1, 0, 1, 0, 1, 2)
    # Only the key differs between attempts.
    assert len({str(kwargs) for _, kwargs in ingest.store.calls}) == 1


def test_ingest_during_an_erase_is_a_refusal_that_says_how_to_try_again(ingest) -> None:
    ingest.store.refuse[ingest.base] = "erasing_ops"
    result = ingest.run()
    error_of(result, code="erase_in_progress")
    assert text_of(result) == (
        f"{ingest.opening}, but its text was not stored as a memory: an erase is in progress. "
        f"Try again later{ingest.advice}."
    )
    assert ingest.store.keys == [ingest.base]


def test_ingest_past_the_cap_is_a_permanent_refusal(ingest) -> None:
    ingest.store.erased.update(_keys(ingest.base, *range(REINGEST_KEY_LIMIT + 1)))
    result = ingest.run()
    error_of(result, code="erased")
    assert text_of(result).startswith(f"{ingest.opening}, but its text was not stored")
    assert text_of(result).endswith("Do not retry.")
    assert "idempotency_key" not in text_of(result)


def test_ingest_reports_a_failed_replay_under_a_derived_key_without_moving_on(ingest) -> None:
    async def queue(text: str, **kwargs: Any) -> dict[str, Any]:
        if not kwargs["idempotency_key"].endswith(":r1"):
            raise erased_write_refusal("retry_key_erased")
        return {"episode_id": "ep-f", "idempotent_replay": True, "processing_state": "FAILED"}

    ingest.backend.queue_episode = AsyncMock(side_effect=queue)
    assert "force_reenrich(episode_uuid=ep-f)" in ingest.run()
    assert ingest.backend.queue_episode.await_count == 2


def test_a_timeout_in_the_walk_stays_outcome_unknown_and_a_re_run_reaches_the_same_key(
    ingest, monkeypatch: pytest.MonkeyPatch
) -> None:
    ingest.store.erased.add(ingest.base)
    real_wait_for = asyncio.wait_for
    stall = [True]

    async def short_wait_for(aw, timeout=None):
        return await real_wait_for(aw, timeout=0.2 if stall[0] else timeout)

    async def queue(text: str, **kwargs: Any) -> dict[str, Any]:
        result = await ingest.store.queue_episode(text, **kwargs)
        if stall[0]:
            await asyncio.sleep(999)  # the write landed, the answer did not
        return result

    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)
    ingest.backend.queue_episode = queue
    assert "outcome unknown" in ingest.run()
    stall[0] = False
    assert "episode_id=ep-0" in ingest.run()
    assert ingest.store.keys == _keys(ingest.base, 0, 1, 0, 1)


# --- local and HTTP mode --------------------------------------------------------------------------


def _provider(queue: AsyncMock) -> RuntimeProvider:
    service = SimpleNamespace(queue_episode_for_enrichment=queue)
    return RuntimeProvider(SimpleNamespace(ingest_service=service), process_session=None)


def _app(queue: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """The real internal dispatch and exception handlers over a real runtime provider."""
    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "")
    monkeypatch.setattr(routes_handlers, "get_request_tool_allowlist", lambda: None)
    monkeypatch.setattr(routes_handlers, "get_client_tool_allowlist", lambda: frozenset())
    backend = wrap_backend(_provider(queue))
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


async def _over_http(app: FastAPI, use) -> Any:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(base_url="http://menhir.test", transport=transport) as http:
        return await use(BackendClient("http://menhir.test", client=http))


def _queue_over_http(ingest, queue: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """Send the tool's ``queue_episode`` through ``BackendClient`` to the real dispatch."""
    app = _app(queue, monkeypatch)

    async def queue_episode(text: str, **kwargs: Any) -> Any:
        return await _over_http(app, lambda client: client.queue_episode(text, **kwargs))

    ingest.backend.queue_episode = queue_episode


def test_ingest_walks_to_the_next_key_in_http_mode(ingest, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = AsyncMock(
        side_effect=[
            erased_write_refusal("retry_key_erased"),
            {"episode_id": "ep-1", "status": "queued"},
        ]
    )
    _queue_over_http(ingest, queue, monkeypatch)
    assert "episode_id=ep-1" in ingest.run()
    keys = [call.kwargs["idempotency_key"] for call in queue.await_args_list]
    assert keys == _keys(ingest.base, 0, 1)


def test_ingest_during_an_erase_answers_alike_in_http_mode(
    ingest, monkeypatch: pytest.MonkeyPatch
) -> None:
    ingest.store.refuse[ingest.base] = "erasing_ops"
    local = ingest.run()
    _queue_over_http(
        ingest, AsyncMock(side_effect=erased_write_refusal("erasing_ops")), monkeypatch
    )
    remote = ingest.run()
    for result in (local, remote):
        error_of(result, code="erase_in_progress")
    assert text_of(remote) == text_of(local)


#: admission reason -> (code, status)
REFUSALS = {
    "retry_key_erased": ("erased", 410),
    "source_marked": ("erased", 410),
    "erasing_ops": ("erase_in_progress", 503),
}
ADD_MESSAGES = {
    "erased": (
        "Cannot store memory: it was not stored, the content was erased. Do not retry this call; "
        "use a new idempotency_key only if the user wants it stored again."
    ),
    "erase_in_progress": (
        "Cannot store memory: it was not stored, an erase is in progress. "
        "Try the same call again later."
    ),
}


@pytest.mark.parametrize("reason", list(REFUSALS))
@pytest.mark.parametrize("cls", [AddMemoryTool, AddMemoryAndTrackTool])
def test_the_add_tools_refuse_alike_in_local_and_http_mode(
    cls, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = cls.__module__
    monkeypatch.setattr(
        f"{module}.get_mcp_session", lambda: SimpleNamespace(session_id="s", user_id="u")
    )
    code = REFUSALS[reason][0]

    def execute(backend):
        tool = cls()
        tool.get_backend = lambda: backend  # type: ignore[method-assign]
        return tool.execute(text="remember this", idempotency_key="k")

    local = asyncio.run(execute(_provider(AsyncMock(side_effect=erased_write_refusal(reason)))))
    app = _app(AsyncMock(side_effect=erased_write_refusal(reason)), monkeypatch)
    remote = asyncio.run(_over_http(app, execute))
    for result in (local, remote):
        error_of(result, code=code, tool=cls.name)
        assert text_of(result) == ADD_MESSAGES[code]


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_dispatch_and_client_keep_a_queue_episode_refusal(
    reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(AsyncMock(side_effect=erased_write_refusal(reason)), monkeypatch)
    code, status = REFUSALS[reason]
    body = {"text": "x", "user_id": "u", "session_id": "s", "source": "t"}
    response = TestClient(app).post("/api/internal/backend/queue_episode", json=body)
    assert (response.status_code, response.json()["code"], response.json()["reason"]) == (
        status, code, reason,
    )
    assert response.headers.get("Retry-After") == ("5" if status == 503 else None)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        asyncio.run(_over_http(app, lambda client: client.queue_episode(**body)))
    assert (raised.value.code, raised.value.reason) == (code, reason)


def test_the_walk_advances_through_the_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = AsyncMock(
        side_effect=[
            erased_write_refusal("retry_key_erased"),
            {"episode_id": "ep-1", "status": "queued"},
        ]
    )
    app = _app(queue, monkeypatch)

    def use(client: BackendClient):
        return queue_under_reingest_key(
            lambda key: client.queue_episode(
                "t", user_id="u", session_id="s", source="t", idempotency_key=key
            ),
            "base",
        )

    assert asyncio.run(_over_http(app, use))["episode_id"] == "ep-1"
    assert [call.kwargs["idempotency_key"] for call in queue.await_args_list] == ["base", "base:r1"]
