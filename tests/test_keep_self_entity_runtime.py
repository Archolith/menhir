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
    candidate_readonly: bool = False,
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
    return await runtime_mod._initialize_services(candidate_readonly=candidate_readonly)


def _built_with_search_ops(
    settings: MemorySettings, search_ops: object, *, close: object | None = None
) -> SimpleNamespace:
    built = _built(settings)
    graphiti_client = SimpleNamespace(
        client=SimpleNamespace(driver=SimpleNamespace(search_ops=search_ops))
    )
    if close is not None:
        graphiti_client.close = close
    built.graphiti_client = graphiti_client
    return built


async def _drain_tasks() -> None:
    for name in (
        "self_release_task",
        "unmatched_history_clear_task",
        "orphan_recovery_task",
        "keyword_warm_task",
    ):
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


@pytest.mark.unit
@pytest.mark.asyncio
async def test_writable_runtime_starts_the_keyword_warm_task(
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

    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", AsyncMock())
    monkeypatch.setattr(runtime_init, "_run_keyword_warm_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await asyncio.wait_for(
            _run_init(monkeypatch, settings=settings, built=built), timeout=2.0
        )

        task = runtime_mod._state.keyword_warm_task
        assert isinstance(task, asyncio.Task)
        assert task.get_name() == "menhir-keyword-statistics-warm"
        assert not task.done()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert calls == [built]
    finally:
        release.set()
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_normal_mode_starts_the_keyword_warm_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)
    calls: list[object] = []

    async def _fake_runner(_built: object) -> None:
        calls.append(_built)

    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", AsyncMock())
    monkeypatch.setattr(runtime_init, "_run_keyword_warm_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await asyncio.wait_for(
            _run_init(monkeypatch, settings=settings, built=built), timeout=2.0
        )

        task = runtime_mod._state.keyword_warm_task
        assert isinstance(task, asyncio.Task)
        await asyncio.wait_for(task, timeout=2.0)
        assert calls == [built]
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_readonly", "benchmark_mode"),
    [(True, False), (False, True)],
)
async def test_non_serving_modes_still_start_the_keyword_warm(
    monkeypatch: pytest.MonkeyPatch,
    candidate_readonly: bool,
    benchmark_mode: bool,
) -> None:
    settings = MemorySettings(benchmark_mode=benchmark_mode)
    built = _built(settings)
    if candidate_readonly:
        built.graph_adapter = SimpleNamespace(backend=object())
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[object] = []

    async def _fake_runner(_built: object) -> None:
        calls.append(_built)
        started.set()
        await release.wait()

    monkeypatch.setattr(runtime_init, "_run_keyword_warm_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await _run_init(
            monkeypatch,
            settings=settings,
            built=built,
            candidate_readonly=candidate_readonly,
        )

        task = runtime_mod._state.keyword_warm_task
        assert isinstance(task, asyncio.Task)
        assert task.get_name() == "menhir-keyword-statistics-warm"
        assert not task.done()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert calls == [built]
    finally:
        release.set()
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failing_keyword_warm_is_a_warning_not_a_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = MemorySettings(benchmark_mode=False)

    async def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("keyword warm exploded")

    built = _built_with_search_ops(
        settings, SimpleNamespace(warm_keyword_statistics=_boom)
    )
    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", AsyncMock())
    try:
        runtime_mod._state.clear_all()
        with caplog.at_level(logging.WARNING):
            resolved_built, resolved_session = await _run_init(
                monkeypatch, settings=settings, built=built
            )
            task = runtime_mod._state.keyword_warm_task
            assert isinstance(task, asyncio.Task)
            await asyncio.wait_for(task, timeout=2.0)

        assert resolved_built is built
        assert resolved_session.session_id == "session-self-release"
        assert task.done() and not task.cancelled()
        assert runtime_mod._state.keyword_warm_task is None
        failures = [
            record
            for record in caplog.records
            if "keyword statistics warm-up failed" in record.getMessage()
        ]
        assert len(failures) == 1
        record = failures[0]
        assert record.exc_info is None
        assert "RuntimeError" in record.getMessage()
        assert "keyword warm exploded" not in record.getMessage()
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_keyword_warm_returns_when_the_graphiti_client_has_no_driver(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)
    built.graphiti_client = SimpleNamespace(client=SimpleNamespace())
    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", AsyncMock())
    try:
        runtime_mod._state.clear_all()
        with caplog.at_level(logging.WARNING):
            resolved_built, _resolved_session = await _run_init(
                monkeypatch, settings=settings, built=built
            )
            task = runtime_mod._state.keyword_warm_task
            assert isinstance(task, asyncio.Task)
            await asyncio.wait_for(task, timeout=2.0)
        assert resolved_built is built
        assert task.done() and not task.cancelled()
        assert runtime_mod._state.keyword_warm_task is None
        assert not any(
            "keyword statistics warm-up failed" in record.message for record in caplog.records
        )
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shutdown_cancels_the_keyword_warm_and_closes_statistics_before_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    cancelled = asyncio.Event()
    calls: list[str] = []

    async def _fake_warm(_built: object) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def _close_keyword_statistics() -> None:
        calls.append("close_keyword_statistics")

    async def _close_client() -> None:
        calls.append("graphiti_client.close")

    search_ops = SimpleNamespace(close_keyword_statistics=_close_keyword_statistics)
    built = _built_with_search_ops(settings, search_ops, close=_close_client)
    monkeypatch.setattr(runtime_init, "_run_self_release_in_background", AsyncMock())
    monkeypatch.setattr(runtime_init, "_run_keyword_warm_in_background", _fake_warm)
    monkeypatch.setattr(runtime_shutdown, "_stop_scheduler", AsyncMock())
    try:
        runtime_mod._state.clear_all()
        await _run_init(monkeypatch, settings=settings, built=built)
        assert isinstance(runtime_mod._state.keyword_warm_task, asyncio.Task)

        await asyncio.wait_for(runtime_mod._shutdown_runtime(), timeout=5.0)

        assert cancelled.is_set()
        assert runtime_mod._state.keyword_warm_task is None
        assert calls == ["close_keyword_statistics", "graphiti_client.close"]
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stopping_the_keyword_warm_task_cancels_and_clears_the_state() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _runner() -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    runtime_mod._state.clear_all()
    task = asyncio.create_task(_runner())
    runtime_mod._state.keyword_warm_task = task
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await asyncio.wait_for(runtime_shutdown._stop_keyword_warm_task(), timeout=5.0)

        assert cancelled.is_set()
        assert task.cancelled()
        assert runtime_mod._state.keyword_warm_task is None
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_readonly", "benchmark_mode"),
    [(True, False), (False, True)],
)
async def test_shutdown_stops_the_keyword_warm_of_a_non_serving_mode(
    monkeypatch: pytest.MonkeyPatch,
    candidate_readonly: bool,
    benchmark_mode: bool,
) -> None:
    settings = MemorySettings(benchmark_mode=benchmark_mode)
    built = _built(settings)
    built.graph_adapter = SimpleNamespace(backend=SimpleNamespace(close=lambda: None))
    cancelled = asyncio.Event()

    async def _fake_warm(_built: object) -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(runtime_init, "_run_keyword_warm_in_background", _fake_warm)
    monkeypatch.setattr(runtime_shutdown, "_stop_scheduler", AsyncMock())
    try:
        runtime_mod._state.clear_all()
        await _run_init(
            monkeypatch,
            settings=settings,
            built=built,
            candidate_readonly=candidate_readonly,
        )
        task = runtime_mod._state.keyword_warm_task
        assert isinstance(task, asyncio.Task)

        await asyncio.wait_for(runtime_mod._shutdown_runtime(), timeout=5.0)

        assert cancelled.is_set()
        assert task.cancelled()
        assert runtime_mod._state.keyword_warm_task is None
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()
