"""Runtime startup/shutdown wiring for the one-time unmatched-history clear.

The clear runs as a background task on a worker thread: neither candidate-readonly nor benchmark
mode starts it, normal startup never waits for it or fails because of it, and shutdown gives the
worker a bounded time to finish before closing graph or SQLite connections.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
import uuid as uuidlib
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from menhir.config import MemorySettings
from menhir.core import runtime as runtime_mod
from menhir.core import runtime_init, runtime_scheduler, runtime_shutdown
from menhir.core.runtime_preflight import RuntimeCapabilities
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import (
    McpTelemetryStore,
    default_telemetry_db_path,
)
from menhir.infrastructure.unmatched_history import ensure_schema, insert_state
from menhir.services import unmatched_history_clear as clear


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


def _built(settings: MemorySettings, *, graph_adapter: Any = None) -> SimpleNamespace:
    return SimpleNamespace(
        settings=settings,
        graph_adapter=graph_adapter if graph_adapter is not None else SimpleNamespace(),
        ingest_service=SimpleNamespace(resume_pending_episodes=AsyncMock()),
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
    session = SimpleNamespace(session_id="session-unmatched-clear")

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


async def _drain_tasks() -> None:
    for name in ("unmatched_history_clear_task", "orphan_recovery_task"):
        task = getattr(runtime_mod._state, name)
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def _wait_threading_event(event: threading.Event, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not event.is_set():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the worker thread")
        await asyncio.sleep(0.01)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("candidate_readonly", "benchmark_mode"),
    [(True, False), (False, True)],
)
async def test_non_serving_modes_never_start_the_clear(
    monkeypatch: pytest.MonkeyPatch,
    candidate_readonly: bool,
    benchmark_mode: bool,
) -> None:
    settings = MemorySettings(benchmark_mode=benchmark_mode)
    graph_adapter = SimpleNamespace(backend=object()) if candidate_readonly else None
    built = _built(settings, graph_adapter=graph_adapter)
    started: list[object] = []

    async def _fake_runner(_built: object) -> None:
        started.append(_built)

    monkeypatch.setattr(runtime_init, "_run_unmatched_history_clear_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await _run_init(
            monkeypatch,
            settings=settings,
            built=built,
            candidate_readonly=candidate_readonly,
        )
        await asyncio.sleep(0)

        assert runtime_mod._state.unmatched_history_clear_task is None
        assert started == []
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_normal_startup_creates_the_task_and_does_not_wait_for_it(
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

    monkeypatch.setattr(runtime_init, "_run_unmatched_history_clear_in_background", _fake_runner)
    try:
        runtime_mod._state.clear_all()
        await asyncio.wait_for(
            _run_init(monkeypatch, settings=settings, built=built), timeout=2.0
        )

        task = runtime_mod._state.unmatched_history_clear_task
        assert isinstance(task, asyncio.Task)
        assert task.get_name() == "menhir-unmatched-history-clear"
        assert not task.done()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert calls == [built]
        assert not task.done()
    finally:
        release.set()
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_exception_in_the_clear_is_a_warning_and_does_not_fail_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = MemorySettings(benchmark_mode=False)
    built = _built(settings)

    async def _boom(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("clear exploded")

    monkeypatch.setattr(runtime_scheduler, "run_unmatched_history_clear_async", _boom)
    try:
        runtime_mod._state.clear_all()
        with caplog.at_level(logging.WARNING):
            resolved_built, resolved_session = await _run_init(
                monkeypatch, settings=settings, built=built
            )
            task = runtime_mod._state.unmatched_history_clear_task
            assert isinstance(task, asyncio.Task)
            await asyncio.wait_for(task, timeout=2.0)

        assert resolved_built is built
        assert resolved_session.session_id == "session-unmatched-clear"
        assert task.done() and not task.cancelled()
        assert runtime_mod._state.unmatched_history_clear_task is None
        assert any("unmatched history clear failed" in record.message for record in caplog.records)
    finally:
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
def test_task_creation_failure_is_a_warning_not_an_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("no running loop")

    monkeypatch.setattr(runtime_init, "asyncio", SimpleNamespace(create_task=_boom))
    runtime_mod._state.clear_all()

    with caplog.at_level(logging.WARNING):
        runtime_init._start_unmatched_history_clear(object())

    assert runtime_mod._state.unmatched_history_clear_task is None
    assert any("unmatched history clear did not start" in record.message for record in caplog.records)


#: A live item the prepared history names, so the clear accepts the graph as the right one.
_ANCHOR = str(uuidlib.uuid4())


class _BlockingGraph:
    """A graph that blocks on the first page it is asked about until the test releases it."""

    def __init__(self) -> None:
        self.asked = 0
        self.entered = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def snapshot_store_identity(self) -> tuple[str, str | None]:
        return ("neo4j", "store-unmatched-clear-test")

    def oldest_item_created_at(self) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        self.asked += 1
        if self.asked == 1:  # the check that this is the right graph
            return {_ANCHOR}
        self.entered.set()
        assert self.release.wait(timeout=30.0), "test did not release the worker"
        self.finished.set()
        return set()

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        return set()

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        return set()


def _prepare_sidecar_row() -> tuple[Path, str]:
    db_path = Path(default_telemetry_db_path())
    GraphOperationsJournal(db_path=db_path)._ensure_ready()
    McpTelemetryStore(db_path=db_path)._ensure_ready()
    PendingActionStore(db_path=db_path)._ensure_ready()
    ErasureSubjectStore(db_path=db_path).ensure_ready()
    dead = str(uuidlib.uuid4())
    moment = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        for key in (_ANCHOR, dead):
            conn.execute(
                "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, "
                "new_value, changed_by) VALUES (?, ?, 'content', ?, ?, 'ingest')",
                (moment, key, "CANARY-unmatched-startup", "CANARY-unmatched-startup"),
            )
        ensure_schema(conn)
        claimed = datetime.now(timezone.utc) - timedelta(hours=25)
        insert_state(
            conn,
            started_at=claimed.isoformat(),
            cutoff=(claimed - timedelta(hours=1)).isoformat(),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path, dead


def _row_state(db_path: Path, dead: str) -> tuple[object, object]:
    conn = sqlite3.connect(db_path)
    try:
        content = conn.execute(
            "SELECT old_value FROM memory_revisions WHERE node_uuid = ?", (dead,)
        ).fetchone()
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'unmatched_history_clear'"
        ).fetchone()
        done_at = (
            conn.execute("SELECT done_at FROM unmatched_history_clear WHERE id = 1").fetchone()
            if table is not None
            else None
        )
    finally:
        conn.close()
    return (content[0] if content else None, done_at[0] if done_at else None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shutdown_waits_for_the_worker_before_cleanup_and_leaves_no_done_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path, dead = _prepare_sidecar_row()
    graph = _BlockingGraph()
    settings = MemorySettings(benchmark_mode=False)
    cleanup_events: list[str] = []

    async def _ingest_shutdown() -> int:
        cleanup_events.append("thread-finished" if graph.finished.is_set() else "thread-running")
        return 0

    built = _built(settings, graph_adapter=graph)
    built.ingest_service.shutdown = _ingest_shutdown
    shutdown_task: asyncio.Task[None] | None = None
    try:
        runtime_mod._state.clear_all()
        await _run_init(monkeypatch, settings=settings, built=built)
        assert runtime_mod._state.unmatched_history_clear_task is not None
        await _wait_threading_event(graph.entered)

        shutdown_task = asyncio.create_task(runtime_mod._shutdown_runtime())
        await asyncio.sleep(0.05)

        assert not shutdown_task.done()
        assert cleanup_events == []
        assert not graph.finished.is_set()

        graph.release.set()
        await asyncio.wait_for(shutdown_task, timeout=5.0)

        assert graph.finished.is_set()
        assert cleanup_events == ["thread-finished"]
        assert runtime_mod._state.unmatched_history_clear_task is None
        content, done_at = _row_state(db_path, dead)
        assert content == "CANARY-unmatched-startup"
        assert done_at is None
    finally:
        graph.release.set()
        if shutdown_task is not None and not shutdown_task.done():
            shutdown_task.cancel()
            with suppress(asyncio.CancelledError):
                await shutdown_task
        await _drain_tasks()
        runtime_mod._state.clear_all()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_shutdown_goes_on_when_the_worker_is_stuck_in_a_graph_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler stop and the graph close still run, and the late answer writes nothing."""
    db_path, dead = _prepare_sidecar_row()
    graph = _BlockingGraph()
    events: list[str] = []

    async def _ingest_shutdown() -> int:
        events.append("cleanup")
        return 0

    async def _stop_scheduler() -> None:
        events.append("scheduler")

    monkeypatch.setattr(clear, "STOP_WAIT_S", 0.1)
    monkeypatch.setattr(runtime_shutdown, "STOP_WAIT_S", 0.1)
    monkeypatch.setattr(runtime_shutdown, "_stop_scheduler", _stop_scheduler)
    built = _built(MemorySettings(benchmark_mode=False), graph_adapter=graph)
    built.ingest_service.shutdown = _ingest_shutdown
    worker: threading.Thread | None = None
    try:
        runtime_mod._state.clear_all()
        await _run_init(monkeypatch, settings=built.settings, built=built)
        await _wait_threading_event(graph.entered)
        worker = next(t for t in threading.enumerate() if t.name == "menhir-unmatched-history")

        await asyncio.wait_for(runtime_mod._shutdown_runtime(), timeout=10.0)

        assert events == ["scheduler", "cleanup"]
        assert worker.is_alive() and worker.daemon
        assert not graph.finished.is_set()
        assert runtime_mod._state.unmatched_history_clear_task is None
    finally:
        graph.release.set()
        if worker is not None:
            await asyncio.to_thread(worker.join, 10.0)
        await _drain_tasks()
        runtime_mod._state.clear_all()

    assert worker is not None and not worker.is_alive()
    assert _row_state(db_path, dead) == ("CANARY-unmatched-startup", None)


@pytest.mark.unit
def test_a_stuck_worker_does_not_hold_up_the_event_loop_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``asyncio.run`` waits for executor threads on exit, so the worker must not be one."""
    db_path, dead = _prepare_sidecar_row()
    graph = _BlockingGraph()
    monkeypatch.setattr(clear, "STOP_WAIT_S", 0.1)

    async def _main() -> None:
        task = asyncio.create_task(clear.run_unmatched_history_clear_async(graph, db_path))
        await _wait_threading_event(graph.entered)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    try:
        started = time.monotonic()
        asyncio.run(_main())
        assert time.monotonic() - started < 10.0
        assert not graph.finished.is_set()
    finally:
        graph.release.set()
        for thread in threading.enumerate():
            if thread.name == "menhir-unmatched-history":
                thread.join(10.0)

    assert _row_state(db_path, dead) == ("CANARY-unmatched-startup", None)
