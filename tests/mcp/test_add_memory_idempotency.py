"""MCP add_memory / add_memory_and_track idempotency keys (issue #1186).

Keys are stripped, length-limited, forwarded to queue_episode, and conflicts become
refusals with code idempotency_conflict.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.domain.ingest import IDEMPOTENCY_CONFLICT_MESSAGE, IdempotencyKeyConflict
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.add_memory import AddMemoryTool
from menhir.mcp.tools.ingest.add_memory_and_track import AddMemoryAndTrackTool

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TOOLS = [AddMemoryTool, AddMemoryAndTrackTool]


def _fake_backend() -> SimpleNamespace:
    return SimpleNamespace(
        queue_episode=AsyncMock(return_value={"status": "failed"}),
        create_temporal=AsyncMock(return_value={"uuid": "t", "target_date": "2027-02-16"}),
    )


@pytest.fixture
def mcp_session(monkeypatch):
    session = SimpleNamespace(user_id="mcp-user", session_id="mcp-session")
    monkeypatch.setattr("menhir.mcp.tools.ingest.add_memory.get_mcp_session", lambda: session)
    monkeypatch.setattr(
        "menhir.mcp.tools.ingest.add_memory_and_track.get_mcp_session", lambda: session
    )
    return session


@pytest.mark.parametrize("tool_class", TOOLS)
async def test_idempotency_key_is_stripped_and_forwarded(monkeypatch, mcp_session, tool_class) -> None:
    """Catches regression where idempotency keys are not stripped before forwarding."""
    backend = _fake_backend()
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    with pytest.raises(McpToolRefusal, match="^Failed to (store|queue) memory"):
        await tool_class().endpoint(text="I said hi", idempotency_key="  k-1  ")
    assert backend.queue_episode.await_args.kwargs["idempotency_key"] == "k-1"


@pytest.mark.parametrize("tool_class", TOOLS)
@pytest.mark.parametrize("key", [None, "", "   "])
async def test_blank_idempotency_key_is_omitted(monkeypatch, mcp_session, tool_class, key) -> None:
    """Catches regression where blank idempotency keys are still forwarded."""
    backend = _fake_backend()
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    with pytest.raises(McpToolRefusal, match="^Failed to (store|queue) memory"):
        await tool_class().endpoint(text="no key here", idempotency_key=key)
    assert "idempotency_key" not in backend.queue_episode.await_args.kwargs


@pytest.mark.parametrize("tool_class", TOOLS)
@pytest.mark.parametrize("length", [257, 256])
async def test_idempotency_key_length_limit(monkeypatch, mcp_session, tool_class, length) -> None:
    """Catches regression where over-long idempotency keys are not refused before the write."""
    backend = _fake_backend()
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    key = "k" * length
    if length > 256:
        with pytest.raises(McpToolRefusal) as exc_info:
            await tool_class().endpoint(text="x", idempotency_key=key)
        msg = str(exc_info.value)
        assert msg.startswith("Cannot store memory: idempotency_key must be at most 256 characters")
        backend.queue_episode.assert_not_awaited()
    else:
        with pytest.raises(McpToolRefusal, match="^Failed to (store|queue) memory"):
            await tool_class().endpoint(text="x", idempotency_key=key)
        assert backend.queue_episode.await_args.kwargs["idempotency_key"] == key


@pytest.mark.parametrize("tool_class", TOOLS)
@pytest.mark.parametrize(
    "conflict",
    [
        IdempotencyKeyConflict(IDEMPOTENCY_CONFLICT_MESSAGE),
        ValueError(IDEMPOTENCY_CONFLICT_MESSAGE),
    ],
)
async def test_idempotency_conflict_refusal_code(monkeypatch, mcp_session, tool_class, conflict) -> None:
    """Catches regression where idempotency conflicts are not refused with code idempotency_conflict."""
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(side_effect=conflict)
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    with pytest.raises(
        McpToolRefusal,
        match="^Cannot store memory: idempotency_key was already used",
    ) as exc_info:
        await tool_class().endpoint(text="x", idempotency_key="k-1")
    assert exc_info.value.code == "idempotency_conflict"


@pytest.mark.parametrize("tool_class", TOOLS)
async def test_unrelated_value_error_propagates(monkeypatch, mcp_session, tool_class) -> None:
    """Catches regression where non-conflict ValueErrors are swallowed or mis-coded."""
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(side_effect=ValueError("boom"))
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    with pytest.raises(ValueError, match="^boom$") as exc_info:
        await tool_class().endpoint(text="x", idempotency_key="k-1")
    assert not isinstance(exc_info.value, McpToolRefusal)


async def test_temporal_path_ignores_idempotency_key(monkeypatch) -> None:
    """Catches regression where TEMPORAL writes forward idempotency_key to create_temporal."""
    backend = _fake_backend()
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    await AddMemoryTool().endpoint(
        text="dentist", type="TEMPORAL", valid_at="2027-02-16", idempotency_key="k-1"
    )
    backend.create_temporal.assert_awaited_once()
    assert "idempotency_key" not in backend.create_temporal.await_args.kwargs


async def test_idempotent_replay_receipt_is_returned(monkeypatch, mcp_session) -> None:
    """Catches regression where idempotent replays are reported as new queues."""
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(
        return_value={
            "status": "queued",
            "episode_id": "ep-1",
            "idempotent_replay": True,
            "processing_state": "READY",
        }
    )
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    monkeypatch.setattr(
        "menhir.mcp.tools.ingest.add_memory._queue_summary",
        AsyncMock(return_value="queue_depth=0"),
    )
    text = await AddMemoryTool().endpoint(text="x", idempotency_key="k-1")
    assert "Already stored (same idempotency_key); nothing new was queued." in text
    assert "state=READY" in text
    assert "Queued." not in text


async def test_track_replay_note_survives_terminal_state(monkeypatch, mcp_session) -> None:
    """Fails if a READY row clears the replay note, so a retry reads as a fresh write."""
    module = "menhir.mcp.tools.ingest.add_memory_and_track"
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(return_value={
        "status": "queued", "episode_id": "ep-1", "idempotent_replay": True,
        "processing_state": "READY", "warning": "scheduling delayed"})
    monkeypatch.setattr(AddMemoryAndTrackTool, "get_backend", lambda self: backend)
    monkeypatch.setattr(f"{module}._collect_episode_status",
                        AsyncMock(return_value=({"processing_state": "READY"}, [], False)))
    monkeypatch.setattr(f"{module}._format_episode_status", lambda **kw: "status: READY")
    monkeypatch.setattr(f"{module}._queue_summary", AsyncMock(return_value="queue_depth=0"))
    text = await AddMemoryAndTrackTool().endpoint(text="x", idempotency_key="k-1")
    assert text.startswith("Already stored (same idempotency_key); nothing new was queued.\n")
    assert "scheduling delayed" not in text


@pytest.mark.parametrize("tool_class", TOOLS)
async def test_fresh_write_forwards_key_and_reports_queued(monkeypatch, mcp_session, tool_class) -> None:
    """Fails if a successful first write with a key is reported as a replay or drops the key."""
    module = tool_class.__module__
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(return_value={"status": "queued", "episode_id": "ep-1"})
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    monkeypatch.setattr(f"{module}._queue_summary", AsyncMock(return_value="queue_depth=0"))
    if tool_class is AddMemoryAndTrackTool:
        monkeypatch.setattr(f"{module}._collect_episode_status",
                            AsyncMock(return_value=({"processing_state": "PENDING"}, [], False)))
        monkeypatch.setattr(f"{module}._format_episode_status", lambda **kw: "status: PENDING")
    text = await tool_class().endpoint(text="x", idempotency_key="k-1")
    assert backend.queue_episode.await_args.kwargs["idempotency_key"] == "k-1"
    assert "Already stored" not in text
    assert "ep-1" in text or "status: PENDING" in text


@pytest.mark.parametrize("tool_class", TOOLS)
async def test_blank_optional_fields_fingerprint_like_absent(monkeypatch, mcp_session, tool_class) -> None:
    """Fails if diff="" or turn_evidence_uuid="" reach the write, so a retry omitting them conflicts."""
    backend = _fake_backend()
    monkeypatch.setattr(tool_class, "get_backend", lambda self: backend)
    with pytest.raises(McpToolRefusal, match="^Failed to (store|queue) memory"):
        await tool_class().endpoint(text="x", diff="", turn_evidence_uuid="", idempotency_key="k-1")
    kwargs = backend.queue_episode.await_args.kwargs
    assert kwargs["diff"] is None and kwargs["turn_evidence_uuid"] is None


async def test_failed_replay_says_to_repair_the_episode(monkeypatch, mcp_session) -> None:
    """Fails if a retry that matches a FAILED write reads as a plain success."""
    backend = _fake_backend()
    backend.queue_episode = AsyncMock(return_value={
        "status": "queued", "episode_id": "ep-1", "idempotent_replay": True,
        "processing_state": "FAILED"})
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    monkeypatch.setattr("menhir.mcp.tools.ingest.add_memory._queue_summary",
                        AsyncMock(return_value="queue_depth=0"))
    text = await AddMemoryTool().endpoint(text="x", idempotency_key="k-1")
    assert "That write failed: inspect or repair its episode" in text
    assert "state=FAILED" in text


async def test_temporal_does_not_validate_unused_key(monkeypatch) -> None:
    """Fails if a key that TEMPORAL ignores can still refuse the TEMPORAL write."""
    backend = _fake_backend()
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    await AddMemoryTool().endpoint(text="dentist", type="TEMPORAL", valid_at="2027-02-16",
                                   idempotency_key="k" * 300)
    backend.create_temporal.assert_awaited_once()


async def test_blank_whitespace_valid_at_is_refused_like_absent(monkeypatch) -> None:
    """Catches regression where whitespace-only valid_at reaches the direct TEMPORAL write."""
    backend = _fake_backend()
    monkeypatch.setattr(AddMemoryTool, "get_backend", lambda self: backend)
    with pytest.raises(
        McpToolRefusal, match="^Cannot store memory: type=TEMPORAL requires valid_at"
    ):
        await AddMemoryTool().endpoint(text="dentist", type="TEMPORAL", valid_at="   ")
    backend.create_temporal.assert_not_awaited()
