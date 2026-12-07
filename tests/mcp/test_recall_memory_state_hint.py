"""#1109: an empty ranked recall says what state the namespace's memories are in."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool
from tests.mcp.error_contract import text_of

pytestmark = [pytest.mark.unit]

_ITEM = {
    "name": "n", "uuid": "u", "scope": "SESSION", "score": 0.9, "relevance": 0.9,
    "summary": "s", "type": "Entity", "breakdown": {},
}


def _backend(results, overview=None, overview_error=None, source_memories=None):
    result = {"results": results, "preset": "knowledge", "candidates_evaluated": 0}
    if source_memories:
        result["source_memories"] = source_memories
    fetch = AsyncMock(return_value=overview, side_effect=overview_error)
    return MagicMock(recall=AsyncMock(return_value=result), fetch_memory_overview=fetch)


async def _recall(backend, namespace="pfcc"):
    tool = RecallMemoriesTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return json.loads(text_of(await tool.endpoint("q", namespace=namespace)))


@pytest.mark.asyncio
async def test_empty_recall_reports_enriching_pending_and_session_counts() -> None:
    backend = _backend([], {"enriching_count": 3, "pending_count": 1, "session_count": 5})
    payload = await _recall(backend)
    hint = payload["memory_state_hint"]
    assert "3 memories are still enriching" in hint
    assert "1 pending" in hint
    assert "5 session-scope memories are not yet consolidated" in hint
    assert "included in recall" not in hint  # false across sessions (session-scope is caller-relative)
    assert "Source memories" not in hint
    backend.fetch_memory_overview.assert_awaited_once_with(namespace="pfcc")


@pytest.mark.asyncio
async def test_hint_points_at_source_memories_when_the_response_has_them() -> None:
    backend = _backend(
        [], {"enriching_count": 1}, source_memories=[{"content": "raw", "uuid": "e"}]
    )
    hint = (await _recall(backend))["memory_state_hint"]
    assert "1 memory is still enriching" in hint
    assert "Source memories below may already answer." in hint


@pytest.mark.asyncio
async def test_empty_namespace_argument_asks_for_the_default_silo_not_every_silo() -> None:
    backend = _backend([], {"pending_count": 2})
    await _recall(backend, namespace="")
    assert backend.fetch_memory_overview.await_args.kwargs["namespace"] == "default"


@pytest.mark.asyncio
async def test_non_empty_recall_gets_no_hint_and_no_count_query() -> None:
    backend = _backend([_ITEM], {"enriching_count": 3})
    payload = await _recall(backend)
    assert "memory_state_hint" not in payload
    backend.fetch_memory_overview.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_only_counts_get_no_hint() -> None:
    backend = _backend([], {"enriching_count": 0, "pending_count": 0, "session_count": 4})
    assert "memory_state_hint" not in await _recall(backend)


@pytest.mark.asyncio
async def test_all_zero_counts_get_no_hint() -> None:
    backend = _backend([], {"enriching_count": 0, "pending_count": 0, "session_count": 0})
    assert "memory_state_hint" not in await _recall(backend)


@pytest.mark.asyncio
async def test_recall_succeeds_when_the_count_query_raises() -> None:
    backend = _backend([], overview_error=RuntimeError("graph down"))
    payload = await _recall(backend)
    assert payload["items"] == []
    assert "memory_state_hint" not in payload


@pytest.mark.asyncio
async def test_recall_succeeds_when_the_count_query_times_out(monkeypatch) -> None:
    from menhir.mcp import memory_state_hint as module

    monkeypatch.setattr(module, "_TIMEOUT_SECONDS", 0.01)
    backend = _backend([], {"enriching_count": 1})

    async def slow(**_kw):
        await asyncio.sleep(1)

    backend.fetch_memory_overview = slow
    payload = await _recall(backend)
    assert payload["items"] == []
    assert "memory_state_hint" not in payload
