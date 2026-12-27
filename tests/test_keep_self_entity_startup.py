"""Local tests for GitHub #883 step G: the startup self-release repair pass."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import threading
from pathlib import Path

import pytest

from menhir.domain.self_identity import self_uuids_for_namespace
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_self_release
from menhir.services.erasure_self_release import (
    run_self_release_pass,
    run_self_release_pass_async,
)

pytestmark = [pytest.mark.unit]

_EPOCH = 5
_TABLES = ("erasure_subjects", "erased_subject_denylist", "erased_subject_release")


class _FakeGraph:
    """A graph adapter returning fixed (namespace_key, epoch) pairs or raising on read."""

    def __init__(
        self,
        pairs: list[tuple[str, int]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self._pairs = list(pairs or [])
        self._error = error
        self.reads = 0

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        self.reads += 1
        if self._error is not None:
            raise self._error
        return list(self._pairs)


class _BlockingGraph:
    """A graph adapter that parks inside its one read until the test releases it."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        self.entered.set()
        self.release.wait(timeout=5.0)
        return [("", 2)]


def _journal_erasure(db: Path, op_id: str) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS graph_operations (op_id TEXT, operation_kind TEXT)"
        )
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind) "
            "VALUES (?, 'EXPLICIT_ERASURE')",
            (op_id,),
        )


def _seed_old_build(db: Path, namespace: str, *extra: str) -> tuple[str, str]:
    """Denylist both self ids with purged inventory rows, as an old build left them."""
    store = ErasureSubjectStore(db_path=db)
    store.ensure_ready()
    op_id = f"op-old-{namespace}"
    _journal_erasure(db, op_id)
    self_id, inferred = self_uuids_for_namespace(namespace)
    subjects = [("DERIVED_UUID", self_id), ("DERIVED_UUID", inferred)]
    subjects.extend(("DERIVED_UUID", value) for value in extra)
    store.record_subjects(op_id, subjects)
    store.mark_purged(op_id)
    return self_id, inferred


def _add_unpurged_row(db: Path, subject: str) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO erasure_subjects "
            "(op_id, subject_type, subject_value, recorded_at, purged_at) "
            "VALUES (?, 'DERIVED_UUID', ?, ?, NULL)",
            ("op-unpurged", subject, "2025-01-01T00:00:00+00:00"),
        )


def _denied(db: Path, subject: str) -> bool:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ?", (subject,)
        ).fetchone()
    return row is not None


def _release_epoch(db: Path, subject: str) -> int | None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT epoch FROM erased_subject_release WHERE subject_value = ?", (subject,)
        ).fetchone()
    return None if row is None else int(row[0])


def _snapshot(db: Path) -> dict[str, list[tuple[object, ...]]]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in _TABLES
        }


def _revision(db: Path, subject: str, read_epoch: int) -> bool:
    return McpTelemetryStore(db_path=db).record_memory_revision_unless_erased(
        node_uuid=subject,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
        read_epoch=read_epoch,
    )


@pytest.mark.parametrize("namespace", ["default", "team-one"])
def test_startup_pass_heals_old_build_and_is_idempotent(tmp_path: Path, namespace: str) -> None:
    """Counterexample 9: an old build's denylisted self ids are released on startup."""
    db = tmp_path / "telemetry.db"
    self_id, inferred = _seed_old_build(db, namespace)
    assert _denied(db, self_id) and _denied(db, inferred)
    graph = _FakeGraph([(namespace, _EPOCH)])

    assert run_self_release_pass(graph, db) == 2

    assert graph.reads == 1
    assert not _denied(db, self_id)
    assert not _denied(db, inferred)
    assert _release_epoch(db, self_id) == _EPOCH
    assert _release_epoch(db, inferred) == _EPOCH
    before = _snapshot(db)

    assert run_self_release_pass(graph, db) == 2

    assert _snapshot(db) == before
    assert not _revision(db, self_id, _EPOCH - 1)
    assert _revision(db, self_id, _EPOCH)
    assert _revision(db, inferred, _EPOCH)


def test_self_id_with_an_unpurged_row_stays_denied(tmp_path: Path) -> None:
    db = tmp_path / "telemetry.db"
    self_id, inferred = _seed_old_build(db, "team-one")
    _add_unpurged_row(db, self_id)

    assert run_self_release_pass(_FakeGraph([("team-one", _EPOCH)]), db) == 1

    assert _denied(db, self_id)
    assert not _denied(db, inferred)
    assert _release_epoch(db, self_id) == _EPOCH
    assert not _revision(db, self_id, _EPOCH)


def test_epoch_zero_writes_nothing_and_keeps_the_self_ids_blocked(tmp_path: Path) -> None:
    db = tmp_path / "telemetry.db"
    self_id, inferred = _seed_old_build(db, "default")
    before = _snapshot(db)

    assert run_self_release_pass(_FakeGraph([("default", 0)]), db) == 0

    assert _snapshot(db) == before
    assert _denied(db, self_id)
    assert _denied(db, inferred)
    assert _release_epoch(db, self_id) is None
    assert not _revision(db, self_id, 0)


def test_non_self_denied_uuid_stays_denied(tmp_path: Path) -> None:
    """Counterexample 6, startup part: releasing self ids never releases another subject."""
    db = tmp_path / "telemetry.db"
    stranger = "ordinary-entity-uuid"
    self_id, inferred = _seed_old_build(db, "default", stranger)
    assert _denied(db, stranger)

    assert run_self_release_pass(_FakeGraph([("default", _EPOCH)]), db) == 2

    assert _denied(db, stranger)
    assert _release_epoch(db, stranger) is None
    assert not _denied(db, self_id)
    assert not _denied(db, inferred)


def test_graph_read_failure_returns_without_raising_or_logging_ids(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db = tmp_path / "telemetry.db"
    namespace = "secret-team-name"
    self_id, inferred = _seed_old_build(db, namespace)
    graph = _FakeGraph(
        error=RuntimeError(f"cannot read {namespace} {self_id} {inferred}")
    )
    before = _snapshot(db)

    with caplog.at_level(logging.DEBUG):
        assert run_self_release_pass(graph, db) == 0

    assert graph.reads == 1
    assert _snapshot(db) == before
    assert _denied(db, self_id)
    assert _denied(db, inferred)
    assert "RuntimeError" in caplog.text
    assert namespace not in caplog.text
    assert self_id not in caplog.text
    assert inferred not in caplog.text


def test_one_namespace_failure_is_a_warning_without_ids_or_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db = tmp_path / "telemetry.db"
    broken_ns = "broken-team-name"
    healthy_ns = "default"
    broken_self, broken_inferred = _seed_old_build(db, broken_ns)
    healthy_self, healthy_inferred = _seed_old_build(db, healthy_ns)
    real_release = erasure_self_release.release_self_subjects

    def _fail_broken(conn, *, namespaces, epoch):
        namespaces = list(namespaces)
        released = real_release(conn, namespaces=namespaces, epoch=epoch)
        if broken_ns in namespaces:
            raise RuntimeError(f"failed {broken_ns} {broken_self}")
        return released

    monkeypatch.setattr(erasure_self_release, "release_self_subjects", _fail_broken)
    graph = _FakeGraph([(broken_ns, _EPOCH), (healthy_ns, _EPOCH)])

    with caplog.at_level(logging.DEBUG):
        released = run_self_release_pass(graph, db)

    assert released == 2
    assert _denied(db, broken_self)
    assert _denied(db, broken_inferred)
    assert _release_epoch(db, broken_self) is None
    assert not _denied(db, healthy_self)
    assert not _denied(db, healthy_inferred)
    assert "RuntimeError" in caplog.text
    for secret in (broken_ns, broken_self, broken_inferred):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_async_pass_releases_and_returns_the_count(tmp_path: Path) -> None:
    db = tmp_path / "telemetry.db"
    self_id, inferred = _seed_old_build(db, "default")

    assert await run_self_release_pass_async(_FakeGraph([("default", _EPOCH)]), db) == 2

    assert not _denied(db, self_id)
    assert not _denied(db, inferred)


def test_cancelling_while_the_graph_read_is_blocked_stops_before_the_first_namespace(
    tmp_path: Path,
) -> None:
    """Cancelling sets the stop flag, waits for the worker, then re-raises CancelledError."""
    db = tmp_path / "telemetry.db"
    self_id, inferred = _seed_old_build(db, "")
    graph = _BlockingGraph()

    async def _cancel_while_blocked() -> None:
        task = asyncio.create_task(run_self_release_pass_async(graph, db))
        assert await asyncio.to_thread(graph.entered.wait, 5.0)
        task.cancel()
        asyncio.get_running_loop().call_later(0.05, graph.release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        # Only the wait for the released worker lets the cancellation reach here.
        assert graph.release.is_set()

    asyncio.run(_cancel_while_blocked())

    assert _snapshot(db)["erased_subject_release"] == []
    assert _denied(db, self_id)
    assert _denied(db, inferred)
