"""Stage 0 evidence for two independent synthetic SQLite restore points."""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from menhir.infrastructure.graphiti_migrate_paid_store import PaidAnswerStore
from menhir.infrastructure.graphiti_observation_store import upsert_namespace_floor
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import McpTelemetryStore

pytestmark = pytest.mark.unit

_RUN = "fixture-run"
_REQUEST_HASH = hashlib.sha256(b"fixture request").hexdigest()
_STAMP = "2026-01-01T00:00:00+00:00"
_FLOORS = {"": 3, "default": 7, "FixtureTeam": 2}
_TELEMETRY_QUERIES = (
    "SELECT * FROM pending_actions ORDER BY node_uuid, action",
    "SELECT * FROM recall_receipts ORDER BY id",
    "SELECT * FROM erasure_namespace_floor ORDER BY namespace",
    "SELECT * FROM erased_subject_denylist ORDER BY subject_value",
)
_PAID_QUERIES = (
    "SELECT * FROM graphiti_migrate_paid ORDER BY run_id, namespace, queue_uuid, request_sha256, ordinal",
    "SELECT * FROM graphiti_migrate_spend ORDER BY rowid",
    "SELECT * FROM graphiti_migrate_state ORDER BY run_id, namespace",
    "SELECT * FROM graphiti_rebuild_plan ORDER BY run_id, namespace, position",
    "SELECT * FROM graphiti_rebuild_state ORDER BY run_id, namespace",
)


@pytest.fixture
def fixture_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    def no_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("SQLite restore rehearsal must not use the network", pytrace=False)

    for name in ("connect", "connect_ex", "bind", "listen", "sendto"):
        monkeypatch.setattr(socket.socket, name, no_network)
    for name in ("create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, no_network)

    def no_workers(*_args: object, **_kwargs: object) -> None:
        pytest.fail("SQLite restore rehearsal must not start a worker", pytrace=False)

    monkeypatch.setattr(threading.Thread, "start", no_workers)

    connect = sqlite3.connect
    root: Path

    def connect_fixture(database: str | Path, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        raw = str(database)
        if kwargs.get("uri"):
            pytest.fail("fixture must use explicit local path objects, not DB URIs", pytrace=False)
        if not Path(raw).resolve().is_relative_to(root):
            pytest.fail("SQLite restore rehearsal attempted to use a non-fixture DB", pytrace=False)
        return connect(database, *args, **kwargs)

    with TemporaryDirectory(dir=tmp_path, prefix="db-") as directory:
        root = Path(directory).resolve()
        monkeypatch.setattr(sqlite3, "connect", connect_fixture)
        monkeypatch.setattr(PendingActionStore, "_initialized_paths", set())
        yield root
    assert not root.exists()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def _reading(path: Path) -> Iterator[sqlite3.Connection]:
    assert path.is_file(), "fixture database is missing"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        yield conn


def _logical_digest(conn: sqlite3.Connection, queries: tuple[str, ...]) -> str:
    # Include table, index and active trigger SQL, plus row values in stable key order.
    schema = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    ).fetchall()
    version = conn.execute("PRAGMA user_version").fetchone()
    rows = [conn.execute(query).fetchall() for query in queries]
    data = json.dumps((sqlite3.sqlite_version, version, schema, rows), separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class _FrozenFixture:
    artifact: Path
    file_sha256: str
    logical_sha256: str


@contextmanager
def _pin_before_writes(path: Path, check_query: str) -> Iterator[None]:
    """Hold a pre-write snapshot so newer committed pages stay in the WAL."""
    with _reading(path) as anchor:
        assert anchor.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        anchor.execute("BEGIN")
        assert anchor.execute(check_query).fetchall() == []
        primary_before_writes = _sha256(path)
        yield
        assert _sha256(path) == primary_before_writes
        # This reader never saw the later committed rows; its snapshot was not used as source.
        assert anchor.execute(check_query).fetchall() == []


def _backup(source: Path, destination: Path) -> None:
    assert not destination.exists(), "fixture destination already exists"
    with _reading(source) as reader, closing(sqlite3.connect(destination)) as target:
        reader.backup(target)


def _freeze(source: Path, artifact: Path, queries: tuple[str, ...]) -> _FrozenFixture:
    wal = Path(f"{source}-wal")
    assert wal.stat().st_size > 32
    source_files = (source, wal)
    before = tuple(map(_sha256, source_files))
    with _reading(source) as reader:
        digest = _logical_digest(reader, queries)
    _backup(source, artifact)
    # The old reader still pins the source; backup must not alter or checkpoint either data file.
    assert tuple(map(_sha256, source_files)) == before
    assert not Path(f"{artifact}-wal").exists()
    return _FrozenFixture(artifact, _sha256(artifact), digest)


def _check_read_only(path: Path, frozen: _FrozenFixture, queries: tuple[str, ...]) -> None:
    with _reading(path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == [], "SQLite foreign-key check failed"
        assert _logical_digest(conn, queries) == frozen.logical_sha256, "fixture logical checksum mismatch"


def _restore(frozen: _FrozenFixture, destination: Path, queries: tuple[str, ...]) -> None:
    assert not destination.exists(), "fixture destination already exists"
    assert all(
        len(digest) == 64 and set(digest) <= set("0123456789abcdef")
        for digest in (frozen.file_sha256, frozen.logical_sha256)
    ), "incomplete or malformed fixture receipt"
    assert frozen.artifact.is_file(), "frozen fixture artifact is missing"
    assert _sha256(frozen.artifact) == frozen.file_sha256, "fixture file checksum mismatch"
    _check_read_only(frozen.artifact, frozen, queries)
    assert _sha256(frozen.artifact) == frozen.file_sha256
    _backup(frozen.artifact, destination)
    _check_read_only(destination, frozen, queries)
    assert _sha256(frozen.artifact) == frozen.file_sha256


def test_telemetry_and_pending_actions_restore_from_wal(fixture_dir: Path) -> None:
    source = fixture_dir / "telemetry-source.sqlite"
    pending = PendingActionStore(source)
    telemetry = McpTelemetryStore(source)
    assert pending.fetch_pending() == []
    telemetry._ensure_ready()
    with closing(sqlite3.connect(source)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM recall_receipts").fetchone() == (0,)

    with _pin_before_writes(source, _TELEMETRY_QUERIES[0]):
        pending.upsert("fixture-node", "compress", context="fixture note", source_uuid="fixture-origin")
        pending.upsert("fixture-node", "compress", failure_reason="fixture retry")
        pending.record_proposals("rehydrate", [("fixture-node", "fixture-origin", "fixture proposal")])
        with closing(sqlite3.connect(source)) as conn:
            conn.execute(
                "INSERT INTO recall_receipts (token, operation, client_id, session_id, created_at) "
                "VALUES ('fixture-receipt', 'recall', '', 'fixture-session', ?)",
                (_STAMP,),
            )
            conn.commit()
        with closing(sqlite3.connect(source)) as committed:
            for namespace, epoch in _FLOORS.items():
                upsert_namespace_floor(committed, namespace, epoch)
            committed.execute(
                "INSERT INTO erased_subject_denylist (subject_value, op_id) VALUES (?, ?)",
                ("fixture-other-subject", "fixture-op"),
            )
            committed.execute("PRAGMA user_version = 11")  # Test marker, not a Menhir schema version.
            committed.commit()
        with closing(sqlite3.connect(source)) as unfinished:
            unfinished.execute("UPDATE pending_actions SET attempts = 99 WHERE action = 'compress'")
            assert unfinished.in_transaction
            frozen = _freeze(source, fixture_dir / "telemetry-frozen.sqlite", _TELEMETRY_QUERIES)
            unfinished.rollback()

    for attempt in (1, 2):
        recovered = fixture_dir / f"telemetry-restore-{attempt}.sqlite"
        _restore(frozen, recovered, _TELEMETRY_QUERIES)
        with _reading(recovered) as rows:
            assert rows.execute("PRAGMA user_version").fetchone() == (11,)
            assert dict(rows.execute(_TELEMETRY_QUERIES[2])) == _FLOORS
            assert rows.execute(_TELEMETRY_QUERIES[3]).fetchall() == [
                ("fixture-other-subject", "fixture-op"),
            ]
            assert rows.execute(
                "SELECT node_uuid, action, context, source_uuid, attempts, "
                "failed_at IS NOT NULL, failure_reason FROM pending_actions ORDER BY action"
            ).fetchall() == [
                ("fixture-node", "compress", "fixture note", "fixture-origin", 2, 1, "fixture retry"),
                ("fixture-node", "rehydrate", "fixture proposal", "fixture-origin", 0, 0, None),
            ]
            assert rows.execute(
                "SELECT token, operation, client_id, session_id, created_at, rated_at FROM recall_receipts"
            ).fetchall() == [("fixture-receipt", "recall", "", "fixture-session", _STAMP, None)]
            assert rows.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'trigger' AND name = 'trg_erased_deny_ins_pending_actions'"
            ).fetchone() == (1,)
    assert _sha256(frozen.artifact) == frozen.file_sha256


def _plan(namespace: str) -> list[dict[str, Any]]:
    return [
        {
            "queue_uuid": f"fixture-{position}",
            "twin_uuid": f"fixture-twin-{position}",
            "seq": position,
            "observation_sha256": None,
            "twin_row": {"namespace": namespace, "marker": f"fixture-{position}"},
        }
        # Position, rather than sequence sorting, must survive restore.
        for position in (8, 3)
    ]


def test_paid_run_recovery_state_restores_from_its_own_wal(fixture_dir: Path) -> None:
    source = fixture_dir / "paid-source.sqlite"
    plan_digests: dict[str, str] = {}
    # Close the only initial connection so the empty schema, but no plan rows, reaches the main file.
    with closing(PaidAnswerStore(source)) as paid:
        assert paid.left_source_identical(_RUN) == {}
    with closing(PaidAnswerStore(source)) as paid, _pin_before_writes(source, _PAID_QUERIES[0]):
        for namespace in _FLOORS:
            paid.put(_RUN, namespace, "fixture-8", _REQUEST_HASH, 1, {"fixture": namespace}, 0.125)
            paid.spend_sink(_RUN, namespace, "fixture-8")("chat", 0.125)
            paid.note_left_source_identical(_RUN, namespace, "fixture checkpoint")
            plan = _plan(namespace)
            plan_digests[namespace] = paid.save_rebuild_plan(
                _RUN, namespace, plan, entity_scope="persistent",
            )
            assert plan_digests[namespace] == hashlib.sha256(
                json.dumps(plan, sort_keys=True, separators=(",", ":")).encode(),
            ).hexdigest()
        paid.mark_namespace_erased(_RUN, "default")  # Recorded fixture marker; no graph erase.
        with closing(sqlite3.connect(source)) as committed:
            committed.execute("PRAGMA user_version = 17")  # Independent test marker.
        with closing(sqlite3.connect(source)) as unfinished:
            unfinished.execute("UPDATE graphiti_migrate_spend SET usd = 25.0")
            assert unfinished.in_transaction
            frozen = _freeze(source, fixture_dir / "paid-frozen.sqlite", _PAID_QUERIES)
            unfinished.rollback()

    for attempt in (1, 2):
        recovered = fixture_dir / f"paid-restore-{attempt}.sqlite"
        _restore(frozen, recovered, _PAID_QUERIES)
        with _reading(recovered) as rows:
            assert rows.execute("PRAGMA user_version").fetchone() == (17,)
            namespaces = sorted(_FLOORS)
            assert rows.execute(
                "SELECT run_id, namespace, queue_uuid, request_sha256, ordinal, response, cost_usd "
                "FROM graphiti_migrate_paid ORDER BY namespace"
            ).fetchall() == [
                (_RUN, ns, "fixture-8", _REQUEST_HASH, 1, json.dumps({"fixture": ns}, separators=(",", ":")), 0.125)
                for ns in namespaces
            ]
            assert rows.execute(
                "SELECT run_id, namespace, queue_uuid, kind, usd FROM graphiti_migrate_spend ORDER BY namespace"
            ).fetchall() == [(_RUN, ns, "fixture-8", "chat", 0.125) for ns in namespaces]
            assert rows.execute(
                "SELECT run_id, namespace, left_reason FROM graphiti_migrate_state ORDER BY namespace"
            ).fetchall() == [(_RUN, ns, "fixture checkpoint") for ns in namespaces]
            assert rows.execute(
                "SELECT run_id, namespace, plan_sha256, entity_scope, erased_at IS NOT NULL "
                "FROM graphiti_rebuild_state ORDER BY namespace"
            ).fetchall() == [
                (_RUN, ns, plan_digests[ns], "persistent", ns == "default") for ns in namespaces
            ]
            assert rows.execute(
                "SELECT run_id, namespace, position, queue_uuid, twin_uuid, seq, observation_sha256, twin_row "
                "FROM graphiti_rebuild_plan ORDER BY namespace, position"
            ).fetchall() == [
                (_RUN, ns, position, row["queue_uuid"], row["twin_uuid"], row["seq"], row["observation_sha256"],
                 json.dumps(row["twin_row"], sort_keys=True))
                for ns in namespaces
                for position, row in enumerate(_plan(ns))
            ]
    assert _sha256(frozen.artifact) == frozen.file_sha256


@pytest.mark.parametrize(
    ("case", "error", "diagnostic"),
    [
        ("existing", AssertionError, "fixture destination already exists"),
        ("incomplete", AssertionError, "incomplete or malformed fixture receipt"),
        ("missing", AssertionError, "frozen fixture artifact is missing"),
        ("tampered", AssertionError, "fixture file checksum mismatch"),
        ("wrong-state", AssertionError, "fixture logical checksum mismatch"),
        ("not-sqlite", sqlite3.DatabaseError, "file is not a database"),
    ],
)
def test_fixture_restore_refuses_before_creating_target(
    fixture_dir: Path, case: str, error: type[Exception], diagnostic: str,
) -> None:
    artifact = fixture_dir / "frozen.sqlite"
    destination = fixture_dir / "recovered.sqlite"
    queries = ("SELECT value FROM fixture",)
    with closing(sqlite3.connect(artifact)) as conn:
        conn.execute("CREATE TABLE fixture (value TEXT NOT NULL)")
        conn.execute("INSERT INTO fixture VALUES ('fixture')")
        conn.commit()
        logical_sha = _logical_digest(conn, queries)
    frozen = _FrozenFixture(artifact, _sha256(artifact), logical_sha)
    if case == "existing":
        destination.write_bytes(b"previous recovery")
    elif case == "incomplete":
        frozen = replace(frozen, logical_sha256="")
    elif case == "missing":
        artifact.unlink()
    elif case == "tampered":
        artifact.write_bytes(artifact.read_bytes() + b"appended bytes")
    elif case == "wrong-state":
        frozen = replace(frozen, logical_sha256="0" * 64)
    elif case == "not-sqlite":
        artifact.write_bytes(b"not a SQLite database")
        frozen = replace(frozen, file_sha256=_sha256(artifact))

    files_before = {path.name: _sha256(path) for path in fixture_dir.iterdir()}
    with pytest.raises(error, match=diagnostic):
        _restore(frozen, destination, queries)
    assert {path.name: _sha256(path) for path in fixture_dir.iterdir()} == files_before
