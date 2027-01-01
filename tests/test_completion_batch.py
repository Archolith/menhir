"""Completion batch contracts on real, disposable SQLite databases."""

import asyncio
import sqlite3
import threading
from contextlib import closing

import pytest

from menhir.infrastructure.telemetry import async_writer as writer
from menhir.infrastructure.telemetry.store import McpTelemetryStore

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("real_sqlite_connect")]


def fields(i: int) -> dict:
    return {
        "kind": "tool",
        "operation": "query_structure",
        "started_at": "2026-12-31",
        "completed_at": "2026-12-31",
        "duration_ms": 5,
        "success": True,
        "error": None,
        "input_size": i,
        "result_size": 100,
        "payload_preview": "test-preview",
        "namespace": None,
        "node_uuid": None,
        "client_name": "synthetic",
        "client_id": "client",
        "session_id": "session",
        "tier": "readonly",
        "stage": "completed",
    }


def ids(store: McpTelemetryStore) -> list[int]:
    with closing(sqlite3.connect(store.db_path)) as db:
        return [
            r[0] for r in db.execute("SELECT input_size FROM mcp_events ORDER BY id")
        ]


@pytest.fixture(autouse=True)
def enable_group_commit(monkeypatch):
    monkeypatch.setenv("MENHIR_MCP_GROUP_COMMIT", "1")


@pytest.fixture
def store(tmp_path):
    store = McpTelemetryStore(db_path=tmp_path / "events.db")
    store._ensure_ready()
    yield store
    writer.TELEMETRY_WRITER.drain_strict(10)


@pytest.mark.parametrize("setting", [None, "0", "", "invalid"])
def test_individual_worker_is_the_default(setting, store, monkeypatch) -> None:
    if setting is None:
        monkeypatch.delenv("MENHIR_MCP_GROUP_COMMIT")
    else:
        monkeypatch.setenv("MENHIR_MCP_GROUP_COMMIT", setting)
    batches = []
    monkeypatch.setattr(store, "_record_batch", batches.append)
    asyncio.run(writer.record_completion(store, **fields(1)))
    assert not batches
    assert ids(store) == [1]


def test_acknowledged_batch_uses_full_sync_at_insert(store, monkeypatch) -> None:
    seen = []
    connect = store._connect

    def observe():
        db = connect()
        insert = db.executemany

        def measure(sql, rows):
            seen.append(db.execute("PRAGMA synchronous").fetchone()[0])
            return insert(sql, rows)

        db.executemany = measure
        return db

    monkeypatch.setattr(store, "_connect", observe)
    asyncio.run(writer.record_completion(store, **fields(1)))
    assert seen == [2]


def test_commit_visible_ordered_bounded_and_redacted(store, monkeypatch) -> None:
    groups = []
    original = store._record_batch

    def measure(batch):
        original(batch)
        groups.append(len(batch))

    monkeypatch.setattr(store, "_record_batch", measure)

    async def run():
        release = threading.Event()
        assert writer.TELEMETRY_WRITER.submit("park", lambda: release.wait(10))
        try:
            jobs = [
                asyncio.create_task(writer.record_completion(store, **fields(i)))
                for i in range(160)
            ]
            await asyncio.sleep(0)
        finally:
            release.set()
        await asyncio.gather(*jobs)
        assert ids(store) == list(range(160))

    asyncio.run(run())
    assert groups == [64, 64, 32]
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute(
            "SELECT DISTINCT namespace,payload_preview,client_id,session_id,tier,stage FROM mcp_events"
        ).fetchall() == [
            ("default", "[redacted]", "client", "session", "readonly", "completed")
        ]


def test_separate_stores_and_fifo_barrier(store, tmp_path) -> None:
    other = McpTelemetryStore(db_path=tmp_path / "other.db")
    observed = []

    async def run():
        first = asyncio.create_task(writer.record_completion(store, **fields(1)))
        await asyncio.sleep(0)
        assert writer.TELEMETRY_WRITER.submit(
            "observe", lambda: observed.append(ids(store))
        )
        await asyncio.gather(
            first,
            writer.record_completion(other, **fields(2)),
            writer.record_completion(store, **fields(3)),
        )

    asyncio.run(run())
    assert observed == [[1]]
    assert ids(store) == [1, 3]
    assert ids(other) == [2]


def test_rolled_back_bad_row_does_not_duplicate_or_lose_peers(store) -> None:
    async def run():
        rows = [fields(i) for i in range(10)]
        rows[4]["operation"] = None
        return await asyncio.gather(
            *(writer.record_completion(store, **r) for r in rows),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    assert isinstance(results[4], sqlite3.IntegrityError)
    assert results[:4] + results[5:] == [None] * 9
    assert ids(store) == [i for i in range(10) if i != 4]


def test_cancelled_waiter_does_not_cancel_submitted_event(store) -> None:
    gate = threading.Event()
    assert writer.TELEMETRY_WRITER.submit("park", lambda: gate.wait(10))

    async def run():
        task = asyncio.create_task(writer.record_completion(store, **fields(1)))
        try:
            await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ids(store) == []
        finally:
            gate.set()
        await writer.record_completion(store, **fields(2))

    asyncio.run(run())
    assert ids(store) == [1, 2]


def test_strict_barrier_waits_for_commit_before_purge(store, monkeypatch) -> None:
    started, release = threading.Event(), threading.Event()
    original = store._record_batch

    def paused(batch):
        started.set()
        if not release.wait(10):
            raise TimeoutError("blocked test write")
        original(batch)

    monkeypatch.setattr(store, "_record_batch", paused)

    async def run():
        tasks = [
            asyncio.create_task(writer.record_completion(store, **fields(i)))
            for i in range(8)
        ]
        try:
            assert await asyncio.to_thread(started.wait, 5)
            with pytest.raises(writer.TelemetryDrainTimeout):
                await asyncio.to_thread(writer.TELEMETRY_WRITER.drain_strict, 0.02)
            assert all(not task.done() for task in tasks)
        finally:
            release.set()
        await asyncio.to_thread(writer.TELEMETRY_WRITER.drain_strict, 10)
        assert ids(store) == list(range(8))
        with closing(sqlite3.connect(store.db_path)) as db:
            db.execute("DELETE FROM mcp_events")
            db.commit()
        await asyncio.gather(*tasks)
        await writer.record_completion(store, **fields(9))

    asyncio.run(run())
    assert ids(store) == [9]


def test_saturation_falls_back_to_worker(store, monkeypatch) -> None:
    release, started = threading.Event(), threading.Event()
    bounded = writer.TelemetryWriter(maxsize=1)
    monkeypatch.setattr(writer, "TELEMETRY_WRITER", bounded)

    def park():
        started.set()
        release.wait(10)

    try:
        assert bounded.submit("park", park) and started.wait(5)
        assert bounded.submit("fill", lambda: None)
        asyncio.run(writer.record_completion(store, **fields(1)))
    finally:
        release.set()
        bounded.drain_strict(10)
    assert ids(store) == [1]


def test_exit_barrier_flushes_detached_completion(store) -> None:
    release = threading.Event()
    assert writer.TELEMETRY_WRITER.submit("park", lambda: release.wait(10))

    async def detach():
        task = asyncio.create_task(writer.record_completion(store, **fields(7)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(detach())
    finally:
        release.set()
    writer._drain_at_exit()
    assert ids(store) == [7]


def test_custom_store_keeps_record_override(tmp_path) -> None:
    observed = []

    class CustomStore(McpTelemetryStore):
        def record(self, **kwargs) -> None:
            observed.append(kwargs)

    store = CustomStore(db_path=tmp_path / "custom.db")
    asyncio.run(writer.record_completion(store, **fields(1)))
    assert observed == [fields(1)]
    assert not store.db_path.exists()


def test_lock_failure_reaches_every_waiter_and_next_write_works(
    store, monkeypatch
) -> None:
    original = store._connect

    def short_timeout():
        db = original()
        db.execute("PRAGMA busy_timeout=10")
        return db

    monkeypatch.setattr(store, "_connect", short_timeout)

    async def run():
        return await asyncio.gather(
            *(writer.record_completion(store, **fields(i)) for i in range(8)),
            return_exceptions=True,
        )

    with closing(sqlite3.connect(store.db_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        results = asyncio.run(run())
        db.rollback()
    assert all(isinstance(r, sqlite3.OperationalError) for r in results)
    asyncio.run(writer.record_completion(store, **fields(9)))
    assert ids(store) == [9]
