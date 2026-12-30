"""Recall leaves out memories still being processed, never waits, and reports a count."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.core.backend_runtime_data_ops import RuntimeProviderDataOpsMixin
from menhir.domain.recall import QueryPreset, RecallResult
from menhir.mcp.resources import MemoriesBySearchResource
from menhir.services.recall_pipeline import run_recall
from menhir.services.recall_support_pending import pending_memories_note

pytestmark = pytest.mark.unit

ONE = "1 memory is still being processed and may be missing from these results."
THREE = "3 memories are still being processed and may be missing from these results."


def _adapter(count: int | Exception = 0) -> SimpleNamespace:
    def count_waiting_episodes(**_kwargs: object) -> int:
        if isinstance(count, Exception):
            raise count
        return count

    return SimpleNamespace(count_waiting_episodes=MagicMock(side_effect=count_waiting_episodes))


def _ops(recall: AsyncMock, adapter: SimpleNamespace, session_id: str | None = None):
    ops = object.__new__(RuntimeProviderDataOpsMixin)
    ops.built = SimpleNamespace(
        settings=SimpleNamespace(),
        recall_service=SimpleNamespace(recall=recall, graph_adapter=adapter),
    )
    ops._effective_session_id = lambda: session_id
    return ops


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "expected"), [(0, None), (1, ONE), (3, THREE)])
async def test_note_wording(count: int, expected: str | None) -> None:
    note = await pending_memories_note(
        _adapter(count), namespace=None, include_session=True, session_id=None)
    assert note == expected


@pytest.mark.asyncio
async def test_note_passes_scope_to_the_count() -> None:
    adapter = _adapter(2)
    await pending_memories_note(adapter, namespace="tenant-a", include_session=False, session_id="s1")
    adapter.count_waiting_episodes.assert_called_once_with(
        namespace="tenant-a", include_session=False, session_id="s1")


@pytest.mark.asyncio
async def test_backend_recall_adds_note_when_results_are_empty() -> None:
    recall = AsyncMock(return_value={"query": "q", "results": []})
    payload = await _ops(recall, _adapter(3)).recall("q")
    assert payload["results"] == []
    assert payload["note"] == THREE


@pytest.mark.asyncio
async def test_backend_recall_joins_note_after_existing_note() -> None:
    recall = AsyncMock(return_value={"query": "q", "results": [], "note": "No matches."})
    payload = await _ops(recall, _adapter(1)).recall("q")
    assert payload["note"] == f"No matches. | {ONE}"


@pytest.mark.asyncio
async def test_backend_recall_without_waiting_memories_leaves_note_alone() -> None:
    recall = AsyncMock(return_value={"query": "q", "results": [], "note": "No matches."})
    payload = await _ops(recall, _adapter(0)).recall("q")
    assert payload["note"] == "No matches."
    recall = AsyncMock(return_value={"query": "q", "results": []})
    assert "note" not in await _ops(recall, _adapter(0)).recall("q")


@pytest.mark.asyncio
async def test_backend_recall_counts_with_the_recall_scope() -> None:
    adapter = _adapter(0)
    recall = AsyncMock(return_value={"query": "q", "results": []})
    await _ops(recall, adapter, session_id="sess-1").recall(
        "q", namespace="tenant-a", include_session=True)
    adapter.count_waiting_episodes.assert_called_once_with(
        namespace="tenant-a", include_session=True, session_id="sess-1")
    assert recall.call_args.kwargs["session_id"] == "sess-1"
    assert not [key for key in recall.call_args.kwargs if "pending" in key]


@pytest.mark.asyncio
async def test_backend_recall_has_no_pending_parameter() -> None:
    import inspect

    recall = AsyncMock(return_value={"query": "q", "results": []})
    params = inspect.signature(_ops(recall, _adapter(0)).recall).parameters
    assert not [name for name in params if "pending" in name]


@pytest.mark.asyncio
async def test_count_failure_keeps_results_and_adds_no_note(caplog) -> None:
    recall = AsyncMock(return_value={"query": "q", "results": [{"uuid": "a"}]})
    with caplog.at_level(logging.ERROR):
        payload = await _ops(recall, _adapter(RuntimeError("secret query text"))).recall("q")
    assert payload["results"] == [{"uuid": "a"}]
    assert "note" not in payload
    assert "secret query text" not in caplog.text


@pytest.mark.asyncio
async def test_count_programming_error_raises() -> None:
    recall = AsyncMock(return_value={"query": "q", "results": []})
    with pytest.raises(TypeError, match="stale signature"):
        await _ops(recall, _adapter(TypeError("stale signature"))).recall("q")


@pytest.mark.asyncio
async def test_recall_failure_leaves_no_running_count_task() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_note(*_args: object, **_kwargs: object) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def failing_recall(*_args: object, **_kwargs: object) -> None:
        await started.wait()
        raise RuntimeError("recall failed")

    import menhir.core.backend_runtime_data_ops_recall as module

    original = module.pending_memories_note
    module.pending_memories_note = slow_note
    try:
        with pytest.raises(RuntimeError, match="recall failed"):
            await _ops(AsyncMock(side_effect=failing_recall), _adapter(0)).recall("q")
    finally:
        module.pending_memories_note = original
    assert cancelled.is_set()
    leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    assert leftovers == []


@pytest.mark.asyncio
async def test_slow_count_is_dropped_after_the_recall_finishes(monkeypatch, caplog) -> None:
    import menhir.core.backend_runtime_data_ops_recall as module

    cancelled = asyncio.Event()

    async def slow_note(*_args: object, **_kwargs: object) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return THREE

    monkeypatch.setattr(module, "pending_memories_note", slow_note)
    monkeypatch.setattr(module, "_PENDING_NOTE_GRACE_S", 0.01)
    recall = AsyncMock(return_value={"query": "q", "results": [{"uuid": "a"}], "note": "Kept."})
    with caplog.at_level(logging.WARNING):
        payload = await asyncio.wait_for(_ops(recall, _adapter(0)).recall("q"), timeout=10)
    assert payload["results"] == [{"uuid": "a"}]
    assert payload["note"] == "Kept."
    assert cancelled.is_set()
    assert "too slow" in caplog.text


@pytest.mark.asyncio
async def test_run_recall_never_waits_for_episode_processing() -> None:
    class _Client:
        async def search_scored(self, query, num_results, group_ids):
            return []

    ingest = SimpleNamespace(wait_for_episode_processing=AsyncMock())
    service = SimpleNamespace(
        graphiti_client=_Client(),
        graph_adapter=SimpleNamespace(fetch_candidate_metadata=lambda uuids: []),
        ingest_service=ingest,
        scalar_view_authority_enabled=False,
        scalar_history_enabled=False,
    )
    result = await run_recall(service, "pending words", include_session=True)
    assert isinstance(result, RecallResult)
    assert result.results == []
    ingest.wait_for_episode_processing.assert_not_called()


@pytest.mark.asyncio
async def test_empty_recall_reports_the_count_without_reading_episode_status() -> None:
    """The real pipeline finds nothing: the note carries the count and no status row is read."""

    class _Client:
        async def search_scored(self, query, num_results, group_ids):
            return []

    adapter = SimpleNamespace(
        fetch_candidate_metadata=lambda uuids: [],
        count_waiting_episodes=MagicMock(return_value=1),
        fetch_episode_processing=MagicMock(),
    )
    recall_service = SimpleNamespace(
        graphiti_client=_Client(), graph_adapter=adapter, ingest_service=None,
        scalar_view_authority_enabled=False, scalar_history_enabled=False,
    )

    async def recall(query, **kwargs):
        return await run_recall(recall_service, query, **kwargs)

    ops = object.__new__(RuntimeProviderDataOpsMixin)
    ops.built = SimpleNamespace(
        settings=SimpleNamespace(),
        recall_service=SimpleNamespace(recall=recall, graph_adapter=adapter),
    )
    ops._effective_session_id = lambda: None
    payload = await ops.recall("pending words", preset=QueryPreset.KNOWLEDGE.value, include_session=True)
    assert payload["results"] == []
    assert ONE in payload["note"]
    adapter.fetch_episode_processing.assert_not_called()


@pytest.mark.asyncio
async def test_search_resource_shows_the_note(monkeypatch) -> None:
    backend = SimpleNamespace(recall=AsyncMock(return_value={
        "results": [], "candidates_evaluated": 0, "note": THREE,
    }))
    resource = MemoriesBySearchResource()
    monkeypatch.setattr(resource, "get_backend", lambda: backend)
    monkeypatch.setattr(resource, "pinned_namespace", lambda: None)
    payload = await resource.build_payload("term")
    assert payload["note"] == THREE
    assert not [key for key in backend.recall.call_args.kwargs if "pending" in key]


@pytest.mark.asyncio
async def test_search_resource_has_no_note_key_without_a_note(monkeypatch) -> None:
    backend = SimpleNamespace(recall=AsyncMock(return_value={"results": [], "candidates_evaluated": 0}))
    resource = MemoriesBySearchResource()
    monkeypatch.setattr(resource, "get_backend", lambda: backend)
    monkeypatch.setattr(resource, "pinned_namespace", lambda: None)
    assert "note" not in await resource.build_payload("term")
