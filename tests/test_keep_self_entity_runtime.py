"""Runtime startup/shutdown wiring for the background self-release pass (#883)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from menhir.config import MemorySettings
from menhir.core import runtime as runtime_mod
from menhir.core import runtime_init, runtime_scheduler, runtime_shutdown
from menhir.core.runtime_preflight import RuntimeCapabilities


def _caps(**overrides: Any) -> RuntimeCapabilities:
    defaults = dict(
        venv_ready=True,
        graphiti_dependency_ready=True,
        neo4j_ready=True,
        graphiti_llm_ready=True,
        embedder_ready=True,
        reranker_ready=True,
        failures=(),
    )
    defaults.update(overrides)
    return RuntimeCapabilities(**defaults)


def _built(settings: MemorySettings) -> SimpleNamespace:
    return SimpleNamespace(
        settings=settings,
        graph_adapter=SimpleNamespace(),
        ingest_service=SimpleNamespace(
            resume_pending_episodes=AsyncMock(), shutdown=AsyncMock()
        ),
        lifecycle_service=SimpleNamespace(
            recover_orphans=AsyncMock(return_value=SimpleNamespace(promoted=0, deleted=0))
        ),
    )


async def _run_init(
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: MemorySettings,
    built: object,
) -> tuple[object, object]:
    session = SimpleNamespace(session_id="session-self-release")

    async def _fake_prepare(_built: object) -> dict[str, object]:
        return {"graphiti": "ok"}

    monkeypatch.setattr(runtime_mod.MemorySettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setattr("menhir.core.runtime_init.collect_runtime_capabilities", lambda *a, **k: _caps())
    monkeypatch.setattr("menhir.core.runtime_init.build_memory_services", lambda *a, **k: built)
    monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", _fake_prepare)
    monkeypatch.setattr("menhir.core.runtime_init.new_session", lambda user_id: session)
    monkeypatch.setattr("menhir.core.runtime_init._start_scheduler", AsyncMock())
    monkeypatch.setattr("menhir.core.runtime_init._run_startup_saga_observe", AsyncMock())
    monkeypatch.setattr("menhir.core.runtime_saga._saga_admission_refusal", None)
    monkeypatch.setattr(
        "menhir.core.runtime_init.build_graph_adapter",
        lambda *a, **k: SimpleNamespace(phase_one_schema_ready=lambda: True),
    )
    monkeypatch.setattr(
        "menhir.services.cross_encoder_rerank.start_model_fetch", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "menhir.services.cross_encoder_rerank.preload_for_settings", lambda *a, **k: None
    )
    return await runtime_mod._initialize_services(candidate_readonly=False)


async def _drain_tasks() -> None:
    for name in ("self_release_task", "unmatched_history_clear_task", "orphan_recovery_task"):
        task = getattr(runtime_mod._state, name)
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@pytest.mark.unit
@pytest.mark.asyncio
async def test_writable_runtime_starts_the_self_release_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[object] = []

    async def _fake_runner(_built: object) -> None:
        calls.append(_built)
        started.set()
        await release.wait()

    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await asyncio.wait_for(
            _run_init(monkeypatch, settings=settings, built=built), timeout=2.0
        )

        task = runtime_mod._state.self_release_task
        assert isinstance(task, asyncio.Task)
        assert task.get_name() == "menhir-self-release"
        assert not task.done()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert calls == [built]
    finally:
        release.set()
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failing_self_release_pass_is_a_warning_not_a_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)

    async def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("self release exploded")

    monkeypatch.setattr(runtime_scheduler, "run_self_release_pass_async", _boom)
    try:
        runtime_mod._state.clear_all()
        with caplog.at_level(logging.WARNING):
            resolved_built, resolved_session = await _run_init(
                monkeypatch, settings=settings, built=built
            )
            task = runtime_mod._state.self_release_task
            assert isinstance(task, asyncio.Task)
            await asyncio.wait_for(task, timeout=2.0)

        assert resolved_built is built
        assert resolved_session.session_id == "session-self-release"
        assert task.done() and not task.cancelled()
        assert runtime_mod._state.self_release_task is None
        assert any("self release pass failed" in record.message for record in caplog.records)
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shutdown_cancels_the_self_release_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)
    cancelled = asyncio.Event()

    async def _fake_runner(_built: object) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", _fake_runner)
    monkeypatch.setattr(runtime_shutdown, "_stop_scheduler", AsyncMock())
    try:
        runtime_mod._state.clear_all()
        await _run_init(monkeypatch, settings=settings, built=built)
        assert isinstance(runtime_mod._state.self_release_task, asyncio.Task)

        await asyncio.wait_for(runtime_mod._shutdown_runtime(), timeout=5.0)

        assert cancelled.is_set()
        assert runtime_mod._state.self_release_task is None
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()
