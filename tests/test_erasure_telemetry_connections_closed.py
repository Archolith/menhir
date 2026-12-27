"""Invariant 182: erasure telemetry connections are closed deterministically.

``with sqlite3_connection as conn:`` only commits/rolls back -- it does not close.
The spy below therefore returns plain ``sqlite3.Connection`` subclasses (stdlib
``__exit__`` semantics, recording ``close()``) from the ``connect_telemetry_db``
seam used by ``ErasureCoordinator`` and ``ErasureSubjectStore``: if those modules
rely on the connection's ``__exit__`` to close, the spy connections leak and this
test fails. ``contextlib.closing(...)`` around each use makes the close explicit.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from menhir.infrastructure import erasure_subjects as subjects_module
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore, suppressed_node_uuids
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import erasure_coordinator as coordinator_module
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator

pytestmark = [pytest.mark.unit]

class _RecordingConnection(sqlite3.Connection):
    """Plain sqlite3 connection recording ``close()``; ``__exit__`` does not close."""

    closed = False

    def close(self) -> None:
        self.closed = True
        super().close()


class _ConnectSpy:
    """Replacement ``connect_telemetry_db`` recording every connection it creates."""

    def __init__(self) -> None:
        self.created: list[_RecordingConnection] = []

    def __call__(self, db_path: Path) -> _RecordingConnection:
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path, timeout=5, factory=_RecordingConnection)
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        self.created.append(conn)
        return conn

    def assert_all_closed(self) -> None:
        assert self.created, "spy saw no telemetry connections; operation did not run"
        leaked = [conn for conn in self.created if not conn.closed]
        assert not leaked, (
            f"{len(leaked)}/{len(self.created)} telemetry connections opened by "
            "erasure_coordinator/erasure_subjects were never closed"
        )


class _FakeAdapter:
    """Minimal graph stand-in, mirroring tests/test_erasure_coordinator.py."""

    def __init__(self, *, present: bool = True) -> None:
        self.present = present
        self.deleted_nodes: list[str] = []

    def delete_memory(self, node_uuid: str) -> bool:
        self.deleted_nodes.append(node_uuid)
        return self.present

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        return []

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id: str, *, namespace: str | None = None):
        return []

    def delete_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        return 0


def _seed_revision(db: Path, node_uuid: str) -> None:
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", "secret", "secret", "test"),
        )


def _revision_values(db: Path, node_uuid: str) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchall()


def test_erasure_connections_are_closed(tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()

    spy = _ConnectSpy()
    monkeypatch.setattr(coordinator_module, "connect_telemetry_db", spy)
    monkeypatch.setattr(subjects_module, "connect_telemetry_db", spy)

    # Construction readies the subject store through the spied seam.
    coord = ErasureCoordinator(
        graph_adapter=_FakeAdapter(present=True),
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    _seed_revision(db, "n-1")
    _seed_revision(db, "n-dry")

    # Dry-run path (coordinator ``_run`` preview connection).
    coord.erase_memory("n-dry", dry_run=True)

    # Representative full erase: PREPARE, purge, WAL checkpoint, census connections.
    out = coord.erase_memory("n-1")
    assert out["reason"] == ERASED
    assert _revision_values(db, "n-1") == [(None, None)]

    # Erasure-subjects public entry points on the same spied seam.
    store = coord.subjects
    rows = store.fetch_subjects(out["op_id"])
    assert [(r["subject_type"], r["subject_value"]) for r in rows] == [("NODE_UUID", "n-1")]
    assert store.count_unpurged(out["op_id"]) == 0
    assert store.suppressed_subjects([("NODE_UUID", "n-1")]) == {("NODE_UUID", "n-1")}
    assert store.has_live_erasure(subject_type="NODE_UUID", subject_value="n-1")
    assert suppressed_node_uuids(db, ["n-1", "other"]) == frozenset({"n-1"})
    assert store.record_subjects("op-spy", [("NODE_UUID", "n-spy")]) == 1
    assert store.mark_purged("op-spy") == 1

    spy.assert_all_closed()
