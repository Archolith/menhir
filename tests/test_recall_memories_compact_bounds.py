"""Compact recall mode also bounds the source_memories section (issue #434, option B)."""

from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.mcp.tools.recall import recall_memories as rm
from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool

_VOLATILE = ("retrieved_at", "recall_id")


def _sources(count: int, length: int) -> list[dict]:
    return [
        {
            "content": f"{i}" * length,
            "cosine": 0.9 - i * 0.01,
            "reference_time": "2026-07-22T00:00:00Z",
            "source": "claude-code",
            "uuid": f"src-{i}",
        }
        for i in range(count)
    ]


def _tool(sources: list[dict]) -> tuple[RecallMemoriesTool, MagicMock]:
    backend = MagicMock()
    backend.recall = AsyncMock(return_value={
        "preset": "knowledge", "results": [], "candidates_evaluated": 0,
        "source_memories": sources,
    })
    tool = RecallMemoriesTool()
    tool.get_backend = MagicMock(return_value=backend)
    return tool, backend


async def _recall(sources: list[dict], **kwargs) -> tuple[dict, MagicMock]:
    tool, backend = _tool(sources)
    return json.loads(await tool.endpoint(query="q", **kwargs)), backend


def _limit(backend: MagicMock):
    return backend.recall.await_args.kwargs["source_memory_limit"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"limit": 5}, {"limit": 20}])
async def test_registered_recall_passes_explicit_limit_and_returns_note(params):
    tool, backend = _tool([])
    note = "Reranking capped the default result limit at 3."
    if not params:
        backend.recall.return_value["note"] = note

    payload = json.loads(await tool.execute(query="q", **params))

    kwargs = backend.recall.await_args.kwargs
    assert kwargs["limit"] == params.get("limit", 5)
    if params:
        assert kwargs["limit_is_explicit"] is True
        assert "note" not in payload
    else:
        assert "limit_is_explicit" not in kwargs
        assert payload["note"] == note


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("compact", [False, None])
async def test_non_compact_output_is_unchanged(monkeypatch, compact) -> None:
    monkeypatch.delenv("MENHIR_RECALL_COMPACT", raising=False)
    sources = _sources(10, 2500)
    payload, backend = await _recall(copy.deepcopy(sources), compact=compact)
    assert _limit(backend) is None
    assert payload["source_memories"] == sources
    assert all("truncated" not in e for e in payload["source_memories"])
    assert "source_memories_note" not in payload
    expected = {
        "query": "q", "preset": "knowledge", "count": 0, "items": [],
        "candidates_evaluated": 0, "source_memories": sources,
    }
    assert {k: v for k, v in payload.items() if k not in _VOLATILE} == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_bounds_real_count_and_length() -> None:
    payload, backend = await _recall(_sources(8, 2500), compact=True)
    assert _limit(backend) is None
    got = payload["source_memories"]
    assert len(got) == 5
    assert all(len(e["content"]) == 1000 and e["truncated"] is True for e in got)
    note = payload["source_memories_note"]
    assert "at most 5 source memories" in note
    assert "each cut to 1000 chars" in note
    assert "compact=false" in note


@pytest.mark.unit
@pytest.mark.asyncio
async def test_smaller_backend_default_is_not_overridden() -> None:
    payload, backend = await _recall(_sources(3, 100), compact=True)
    assert _limit(backend) is None
    assert len(payload["source_memories"]) == 3
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_no_runtime_sends_no_limit_and_ignores_local_env(monkeypatch) -> None:
    # The stdio bridge builds no runtime; its env is not the server's setting (audit F2).
    monkeypatch.setenv("MENHIR_FRONTIER_SOURCE_MEMORY_LIMIT", "50")
    payload, backend = await _recall(_sources(3, 100), compact=True)
    assert _limit(backend) is None
    assert len(payload["source_memories"]) == 3
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_trims_to_five_after_the_server_default() -> None:
    sources = _sources(8, 100)
    payload, backend = await _recall(copy.deepcopy(sources), compact=True)
    assert _limit(backend) is None
    assert payload["source_memories"] == sources[:5]
    assert "at most 5 source memories" in payload["source_memories_note"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_trim_keeps_the_closest_five_in_server_order() -> None:
    # The server sends source memories oldest-first, not by match; the oldest here match worst.
    sources = _sources(10, 100)
    for i, entry in enumerate(sources):
        entry["reference_time"] = f"2026-07-{10 + i:02d}T00:00:00Z"
        entry["cosine"] = 0.5 + i * 0.01
    payload, _ = await _recall(copy.deepcopy(sources), compact=True)
    assert [m["uuid"] for m in payload["source_memories"]] == [f"src-{i}" for i in range(5, 10)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_explicit_limit_passes_through_and_cuts_length() -> None:
    sources = _sources(8, 2500)
    payload, backend = await _recall(sources, compact=True, source_memory_limit=8)
    got = payload["source_memories"]
    assert _limit(backend) == 8
    assert len(got) == 8
    assert all(len(e["content"]) == 1000 and e["truncated"] is True for e in got)
    note = payload["source_memories_note"]
    assert "5" not in note
    assert "cut to 1000 chars" in note


@pytest.mark.unit
@pytest.mark.asyncio
async def test_explicit_zero_passes_through() -> None:
    _, backend = await _recall([], compact=True, source_memory_limit=0)
    assert _limit(backend) == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_explicit_limit_with_short_entries_has_no_note() -> None:
    sources = _sources(8, 100)
    payload, backend = await _recall(copy.deepcopy(sources), compact=True, source_memory_limit=8)
    assert _limit(backend) == 8
    assert payload["source_memories"] == sources
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cut_marks_with_ellipsis_at_exactly_1000_chars() -> None:
    payload, _ = await _recall(_sources(1, 2500), compact=True, source_memory_limit=1)
    entry = payload["source_memories"][0]
    assert len(entry["content"]) == 1000
    assert entry["content"].endswith("…")
    assert entry["content"][:-1] == "0" * 999
    assert entry["truncated"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_short_and_already_ellipsized_entries_unchanged() -> None:
    sources = _sources(3, 500)
    sources[1]["content"] = "x" * 999 + "…"  # exactly 1000 chars, already clipped by backend
    payload, _ = await _recall(copy.deepcopy(sources), compact=True, source_memory_limit=3)
    assert payload["source_memories"] == sources
    assert all("truncated" not in e for e in payload["source_memories"])
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_note_on_count_reduction_only() -> None:
    payload, _ = await _recall(_sources(8, 100), compact=True)
    note = payload["source_memories_note"]
    assert "at most 5 source memories" in note
    assert "cut" not in note
    assert "more entries" in note


@pytest.mark.unit
@pytest.mark.asyncio
async def test_env_driven_compact(monkeypatch) -> None:
    monkeypatch.setenv("MENHIR_RECALL_COMPACT", "1")
    payload, backend = await _recall(_sources(5, 2500), compact=None)
    assert _limit(backend) is None
    got = payload["source_memories"]
    assert len(got) == 5
    assert all(len(e["content"]) == 1000 and e["truncated"] is True for e in got)
    assert "source_memories_note" in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_backend_dicts_are_not_mutated() -> None:
    sources = _sources(5, 2500)
    snapshot = copy.deepcopy(sources)
    await _recall(sources, compact=True)
    assert sources == snapshot


@pytest.mark.unit
@pytest.mark.asyncio
async def test_exactly_five_has_no_count_note() -> None:
    payload, backend = await _recall(_sources(5, 100), compact=True)
    assert _limit(backend) is None
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [-1, 51])
async def test_source_limit_matches_rest_bounds(limit) -> None:
    from menhir.mcp.telemetry.tracker import McpToolRefusal

    tool, backend = _tool([])
    with pytest.raises(McpToolRefusal, match="between 0 and 50"):
        await tool.endpoint(query="q", source_memory_limit=limit)
    backend.recall.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_module_helper_passes_compact_and_trace_through_wrapper(monkeypatch) -> None:
    tool, backend = _tool(_sources(6, 100))
    monkeypatch.setattr(RecallMemoriesTool, "get_backend", tool.get_backend)
    backend.recall.return_value["trace"] = {"total_ms": 10}
    payload = json.loads(await rm.recall_memories("q", compact=True, trace=True))
    assert len(payload["source_memories"]) == 5
    assert payload["trace"] == {"total_ms": 10}
    assert backend.recall.await_args.kwargs["trace"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compact_omitted_limit_preserves_disabled_source_lane() -> None:
    tool, backend = _tool([])

    async def recall(*_args, source_memory_limit, **_kwargs):
        assert source_memory_limit is None
        return {"results": []}

    backend.recall.side_effect = recall
    payload = json.loads(await tool.endpoint("q", compact=True))
    assert "source_memories" not in payload and "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_session_telemetry_reads_off_loop_and_accepts_naive_utc(monkeypatch) -> None:
    from datetime import datetime, timezone
    from threading import get_ident
    from types import SimpleNamespace

    from menhir.mcp.telemetry import telemetry_store

    loop_thread = get_ident()

    def read(session_id):
        assert session_id == "session-1"
        assert get_ident() != loop_thread
        return "2026-01-01T11:30:00"

    monkeypatch.setattr(rm, "get_request_session", lambda: SimpleNamespace(session_id="session-1"))
    monkeypatch.setattr(telemetry_store, "get_session_last_accessed", read)
    assert await rm._elapsed_since_last_access(datetime(2026, 1, 1, 12, tzinfo=timezone.utc)) == "30m"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"source_memory_limit": 3}])
async def test_session_window_neighbors_stay_additive_in_compact_mode(params) -> None:
    direct = _sources(params.get("source_memory_limit", 5) + 2, 100)
    neighbors = [
        {"content": "n" * 1500, "cosine": 0.0, "reference_time": "2026-07-22T00:00:00Z",
         "source": "claude-code", "uuid": f"nb-{i}", "is_session_neighbor": True}
        for i in range(2)
    ]
    payload, _ = await _recall(direct + neighbors, compact=True, **params)
    got = [m["uuid"] for m in payload["source_memories"]]
    cap = params.get("source_memory_limit", 5)
    assert got == [f"src-{i}" for i in range(cap)] + ["nb-0", "nb-1"]
    assert all(m["truncated"] is True for m in payload["source_memories"] if m["uuid"].startswith("nb-"))
    assert f"at most {cap} source memories" in payload["source_memories_note"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_neighbors_alone_never_count_as_a_count_cut() -> None:
    sources = _sources(5, 100) + [
        {"content": "n", "cosine": 0.0, "reference_time": "2026-07-22T00:00:00Z",
         "source": "claude-code", "uuid": "nb-0", "is_session_neighbor": True},
    ]
    payload, _ = await _recall(sources, compact=True)
    assert len(payload["source_memories"]) == 6
    assert "source_memories_note" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_zero_cosine_direct_hits_count_toward_compact_limit(legacy) -> None:
    direct = _sources(3, 100)
    direct[1]["cosine"] = direct[2]["cosine"] = 0.0
    if not legacy:
        for entry in direct:
            entry["is_session_neighbor"] = False
    neighbor = {
        "uuid": "nb", "content": "neighbor", "cosine": 0.0,
        "is_session_neighbor": True,
    }
    payload, _ = await _recall(direct + [neighbor], compact=True, source_memory_limit=2)
    assert [m["uuid"] for m in payload["source_memories"]] == ["src-0", "src-1", "nb"]
    assert "at most 2 source memories" in payload["source_memories_note"]
