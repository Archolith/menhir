"""The usage callback writes to the graph, so an async provider call must not run it on the loop."""

import asyncio
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.config import MemorySettings
from menhir.infrastructure import observability as obs
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MigrationBudget,
    ReplayContext,
    bound_replay_context,
)
from menhir.infrastructure.openai_calls import acreate_chat_completion
from menhir.infrastructure.providers import ProviderRuntimeDependencies, build_chat_backend
from menhir.infrastructure.send_guard import SendRefused, bind_send_guard
from menhir.infrastructure.telemetry import McpTelemetryStore, record_llm_usage_event
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.services.ingest_worker import IngestWorkerMixin, LlmBudgetExceeded

pytestmark = pytest.mark.asyncio

_RESPONSE = SimpleNamespace(
    choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))], usage=None, service_tier=None
)


class _Provider:
    """Stands in for the provider's ``completions`` object."""

    def __init__(self, error: BaseException | None = None, hang: bool = False) -> None:
        self.calls = 0
        self.error = error
        self.hang = hang
        self.entered = asyncio.Event()

    async def create(self, **_kwargs):
        self.calls += 1
        self.entered.set()
        if self.hang:
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return _RESPONSE


def _call(seam: str, provider: _Provider):
    if seam == "endpoint":
        endpoint = obs._InstrumentedEndpoint(provider, event_type="chat", endpoint="chat.completions.create")
        return endpoint.create(model="m")
    client = SimpleNamespace(chat=SimpleNamespace(completions=provider))
    backend = build_chat_backend(
        MemorySettings(),
        dependencies=ProviderRuntimeDependencies(openai_client_factory=lambda **_: client),
    )
    return backend.create_chat_completion(
        system_prompt="", user_prompt="", operation="fixture", max_tokens=1, temperature=0
    )


class _Callback:
    """Records each phase and blocks in ``block_on`` until released."""

    def __init__(self, block_on: str | None = None) -> None:
        self.block_on = block_on
        self.phases: list[str] = []
        self.threads: set[int] = set()
        self.blocked, self.release = Event(), Event()

    def __call__(self, event: obs.LLMUsageEvent) -> None:
        self.threads.add(get_ident())
        if event.phase == self.block_on:
            self.blocked.set()
            assert self.release.wait(5), "the event loop did not run while the callback was writing"
        self.phases.append(event.phase)


@pytest.fixture
def bind(monkeypatch):
    # A fresh client cache: these fakes must not be reused by, or come from, another test.
    monkeypatch.setattr("menhir.infrastructure.providers._openai_client_cache", {})
    return lambda callback: monkeypatch.setattr(obs, "_default_llm_usage_callback", callback)


seams = pytest.mark.parametrize("seam", ["endpoint", "backend"])


@seams
@pytest.mark.parametrize("phase", ["started", "completed", "failed"])
async def test_the_loop_runs_while_the_callback_writes(bind, seam: str, phase: str) -> None:
    callback = _Callback(block_on=phase)
    bind(callback)
    provider = _Provider(error=ValueError("bad request") if phase == "failed" else None)
    task = asyncio.create_task(_call(seam, provider))
    assert await asyncio.to_thread(callback.blocked.wait, 5)
    callback.release.set()  # reached only if the callback is not holding the loop
    if phase == "failed":
        with pytest.raises(ValueError, match="bad request"):
            await task
    else:
        await task
    assert callback.phases == ["started", "failed" if phase == "failed" else "completed"]
    assert get_ident() not in callback.threads


@seams
async def test_a_refused_send_is_not_announced(bind, seam: str) -> None:
    """An announced call counts against the budget, so a send an erase refuses must not be one."""
    callback = _Callback()
    bind(callback)
    provider = _Provider()

    def refuse() -> None:
        raise SendRefused("erase_in_progress")

    with bind_send_guard(refuse), pytest.raises(SendRefused):
        await _call(seam, provider)
    assert provider.calls == 0 and callback.phases == []


@seams
async def test_cancel_during_the_started_write_sends_nothing_and_closes_the_call(bind, seam: str) -> None:
    callback = _Callback(block_on="started")
    bind(callback)
    provider = _Provider()
    task = asyncio.create_task(_call(seam, provider))
    assert await asyncio.to_thread(callback.blocked.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    callback.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert provider.calls == 0
    assert callback.phases == ["started", "failed"]


@seams
async def test_cancel_in_flight_records_one_failure(bind, seam: str) -> None:
    callback = _Callback()
    bind(callback)
    provider = _Provider(hang=True)
    task = asyncio.create_task(_call(seam, provider))
    await asyncio.wait_for(provider.entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert callback.phases == ["started", "failed"]


@seams
async def test_cancel_during_the_completed_write_keeps_the_usage_row(bind, seam: str) -> None:
    callback = _Callback(block_on="completed")
    bind(callback)
    task = asyncio.create_task(_call(seam, _Provider()))
    assert await asyncio.to_thread(callback.blocked.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    callback.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert callback.phases == ["started", "completed"]


async def test_cancel_during_the_completed_write_keeps_a_paid_answer(bind) -> None:
    callback = _Callback(block_on="completed")
    bind(callback)
    response = SimpleNamespace(
        model="gpt-6-luna",
        usage={"prompt_tokens": 1_000_000, "completion_tokens": 0},
        service_tier=None,
        model_dump=lambda **_k: {"model": "gpt-6-luna"},
    )
    provider = SimpleNamespace(create=AsyncMock(return_value=response))
    kept: list[float] = []
    context = ReplayContext(
        mode=MODE_MIGRATE,
        budget=MigrationBudget(100.0),
        paid_sink=lambda _digest, _ordinal, _body, cost: kept.append(cost),
        spend_sink=lambda *_a: None,
    )
    endpoint = obs._InstrumentedEndpoint(provider, event_type="chat", endpoint="chat.completions.create")

    timeout = asyncio.timeout(None)

    async def call() -> None:
        async with timeout:
            await acreate_chat_completion(
                endpoint.create,
                {"model": "gpt-6-luna", "messages": [], "max_tokens": 10},
                base_url=None,
                label="fixture",
            )

    with bound_replay_context(context):
        task = asyncio.create_task(call())
        assert await asyncio.to_thread(callback.blocked.wait, 5)
        timeout.reschedule(asyncio.get_running_loop().time())  # expire during the write
        await asyncio.sleep(0.05)
        assert timeout.expired()
        callback.release.set()
        with pytest.raises(TimeoutError):
            await task
    assert provider.create.await_count == 1
    assert kept == [pytest.approx(0.10)]
    assert context.paid_failure is None


async def test_telemetry_from_a_usage_callback_does_not_delay_the_call(bind, tmp_path) -> None:
    """The callback runs on a worker thread, and its SQLite write must still be queued."""
    store = McpTelemetryStore(tmp_path / "telemetry.db")
    release = Event()
    TELEMETRY_WRITER.drain(5)
    assert TELEMETRY_WRITER.submit("blocker", lambda: release.wait(5))
    blocked = TELEMETRY_WRITER.pending()
    try:
        bind(lambda event: record_llm_usage_event(event=event, store=store))
        await asyncio.wait_for(_call("endpoint", _Provider()), 2)
        assert TELEMETRY_WRITER.pending() == blocked + 1  # the usage row waits its turn
    finally:
        release.set()
        TELEMETRY_WRITER.drain(5)


@seams
async def test_a_budget_refusal_still_stops_the_call(bind, seam: str) -> None:
    def refuse(_event) -> None:
        raise LlmBudgetExceeded("over budget")

    bind(refuse)
    provider = _Provider()
    with pytest.raises(LlmBudgetExceeded):
        await _call(seam, provider)
    assert provider.calls == 0


async def test_concurrent_calls_get_exactly_the_budgeted_number(bind) -> None:
    """The per-job counter is now incremented from several threads at once."""

    class SlowCounts(dict):
        """Widens the gap between the read and the write of one increment."""

        def get(self, key, default=None):
            value = super().get(key, default)
            Event().wait(0.002)
            return value

    worker = SimpleNamespace(
        _budget_settings_max_per_job=10,
        _job_llm_call_counts=SlowCounts(),
        graph_adapter=SimpleNamespace(increment_episode_llm_usage=lambda *_a, **_k: None),
    )
    record = IngestWorkerMixin._record_episode_llm_usage.__get__(worker)
    bind(lambda event: record("ep", event))
    provider = _Provider()
    results = await asyncio.gather(
        *(_call("endpoint", provider) for _ in range(30)), return_exceptions=True
    )
    assert provider.calls == 10
    assert sum(isinstance(r, LlmBudgetExceeded) for r in results) == 20
    assert worker._job_llm_call_counts["ep"] == 30
