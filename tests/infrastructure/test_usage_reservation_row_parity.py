"""Every reserved LLM call reaches a terminal event (Phase 0 item 4).

The per-job budget counter increments on the ``started`` event -- a RESERVATION, taken before
the call is allowed to proceed. Rows persist only on ``completed``/``failed``
(`telemetry/recorders.py:37`). So any call that starts and never reaches a terminal phase
leaves the counter one ahead of the table, which is the measured 22-calls-vs-19-rows gap that
Phase 0 item 4 said must be explained before any cap is calibrated.

The escape was `except Exception` in `_InstrumentedEndpoint.create`: `asyncio.CancelledError`
is a BaseException, and cancellation is the normal way an in-flight provider call ends when an
episode aborts -- which is exactly when a budget overrun happens.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from menhir.infrastructure import observability as obs

pytestmark = pytest.mark.unit


class _Recorder:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def __call__(self, event: Any) -> None:
        self.events.append(event)

    def phases(self, call_id: str | None = None) -> list[str]:
        return [
            e.phase for e in self.events
            if call_id is None or getattr(e, "call_id", None) == call_id
        ]


@pytest.fixture
def recorder():
    rec = _Recorder()
    token = obs.set_llm_usage_callback(rec)
    try:
        yield rec
    finally:
        obs.reset_llm_usage_callback(token)


class _Endpoint:
    """Stands in for an OpenAI endpoint whose create() ends in a given way."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc

    async def create(self, **kwargs: Any) -> Any:
        if self._exc is not None:
            raise self._exc
        return object()


def _wrap(endpoint: _Endpoint) -> obs._InstrumentedEndpoint:
    return obs._InstrumentedEndpoint(endpoint, event_type="chat", endpoint="chat.completions.create")


@pytest.mark.asyncio
async def test_success_reserves_and_terminates(recorder: _Recorder) -> None:
    await _wrap(_Endpoint()).create(model="m")
    assert recorder.phases() == ["started", "completed"]


@pytest.mark.asyncio
async def test_ordinary_failure_reserves_and_terminates(recorder: _Recorder) -> None:
    with pytest.raises(RuntimeError):
        await _wrap(_Endpoint(RuntimeError("boom"))).create(model="m")
    assert recorder.phases() == ["started", "failed"]


@pytest.mark.asyncio
async def test_cancellation_still_terminates(recorder: _Recorder) -> None:
    """The regression: CancelledError is a BaseException and escaped `except Exception`."""
    with pytest.raises(asyncio.CancelledError):
        await _wrap(_Endpoint(asyncio.CancelledError())).create(model="m")
    assert recorder.phases() == ["started", "failed"], (
        "a cancelled call was reserved but left no terminal event, so the budget counter "
        "would sit one ahead of llm_usage_events"
    )


@pytest.mark.asyncio
async def test_cancellation_still_propagates(recorder: _Recorder) -> None:
    """Recording must not swallow the cancellation -- that would break task teardown."""
    with pytest.raises(asyncio.CancelledError):
        await _wrap(_Endpoint(asyncio.CancelledError())).create(model="m")


@pytest.mark.asyncio
async def test_a_real_task_cancellation_is_recorded(recorder: _Recorder) -> None:
    """The lifelike shape: cancellation arriving from outside while the call is in flight."""

    class _Hanging(_Endpoint):
        async def create(self, **kwargs: Any) -> Any:
            await asyncio.Event().wait()

    task = asyncio.create_task(_wrap(_Hanging()).create(model="m"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert recorder.phases() == ["started", "failed"]


@pytest.mark.asyncio
async def test_every_reservation_is_matched(recorder: _Recorder) -> None:
    """The invariant itself: reservations and terminal events must balance."""
    await _wrap(_Endpoint()).create(model="m")
    with pytest.raises(RuntimeError):
        await _wrap(_Endpoint(RuntimeError())).create(model="m")
    with pytest.raises(asyncio.CancelledError):
        await _wrap(_Endpoint(asyncio.CancelledError())).create(model="m")

    started = [e for e in recorder.events if e.phase == "started"]
    terminal = [e for e in recorder.events if e.phase in {"completed", "failed"}]
    assert len(started) == len(terminal) == 3
    assert {e.call_id for e in started} == {e.call_id for e in terminal}
