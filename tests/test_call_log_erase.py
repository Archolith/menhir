"""The MCP call log and erasure: old text no erase can reach (#894), and the erase's own row (#892)."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.telemetry import McpTelemetryStore
from menhir.infrastructure.telemetry.erasure_denylist import (
    TRIGGER_PREFIX,
    ensure_erasure_denylist,
)
from menhir.infrastructure.telemetry.erasure_purge import (
    count_unaddressable_content,
    record_residue_waiver,
)
from menhir.mcp.contracts import track_mcp_call
from menhir.services.erasure_coordinator import ERASED, ERASED_INCOMPLETE
from tests.test_erasure_coordinator import FakeAdapter, _coordinator

pytestmark = pytest.mark.unit

_CANARY = "private call words"
_KEPT = "reachable call words"
_MARKER_TABLE = "unreachable_call_text_cleared"
_INSERT_TRIGGER = f"{TRIGGER_PREFIX}ins_mcp_events"

# What versions before #892 created, copied from sqlite_master.
_OLD_INSERT_TRIGGER = (
    "CREATE TRIGGER trg_erased_deny_ins_mcp_events BEFORE INSERT ON mcp_events "
    "WHEN (NEW.node_uuid IN (SELECT subject_value FROM erased_subject_denylist)) "
    "BEGIN SELECT RAISE(IGNORE); END"
)


def _open(path: Path) -> None:
    McpTelemetryStore(path)._ensure_ready()


def _run(path: Path, *statements: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        for statement in statements:
            conn.execute(statement)
        conn.commit()


def _one(path: Path, sql: str) -> Any:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchone()[0]


def _insert(conn: sqlite3.Connection, **values: str | None) -> None:
    row: dict[str, Any] = {
        "started_at": "t", "completed_at": "t", "duration_ms": 7, "operation": "add_memory",
        "kind": "tool", "success": 1, **values,
    }
    marks = ",".join("?" for _ in row)
    conn.execute(f"INSERT INTO mcp_events ({','.join(row)}) VALUES ({marks})", tuple(row.values()))


def _texts(path: Path) -> list[tuple[str | None, str | None]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT payload_preview, error FROM mcp_events ORDER BY id").fetchall()


def _older_sidecar(path: Path, *, unreachable: int = 1) -> None:
    """A sidecar from before the clear: keyless call rows with text, then one row per key."""
    _open(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER trg_cf165_mcp_missing_lineage")
        conn.execute(f"DROP TABLE IF EXISTS {_MARKER_TABLE}")
        for _ in range(unreachable):
            _insert(conn, payload_preview=_CANARY, error=_CANARY)
        _insert(conn, payload_preview=_KEPT, namespace="team")
        _insert(conn, payload_preview=_KEPT, node_uuid="n-9")
        _insert(conn, payload_preview=_KEPT, session_id="s-1")
        conn.commit()


def _refuse_updates(path: Path) -> None:
    _run(
        path,
        "CREATE TRIGGER refuse BEFORE UPDATE OF payload_preview ON mcp_events "
        f"BEGIN SELECT RAISE(ABORT, '{_CANARY}'); END",
    )


def _deny(path: Path, uuid: str) -> None:
    _run(path, f"INSERT INTO erased_subject_denylist (subject_value) VALUES ('{uuid}')")


# --------------------------------------------------------------- #894: text no erase can reach


def test_the_stamped_session_id_does_not_make_a_row_reachable(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path)
    _run(path, "UPDATE mcp_events SET session_id = 'pre-cf29' WHERE session_id IS NULL")
    with closing(sqlite3.connect(path)) as conn:
        counts = count_unaddressable_content(conn)
    assert counts == {"mcp_events.payload_preview": 1, "mcp_events.error": 1}


def test_the_first_open_clears_only_the_unreachable_text(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path)

    _open(path)

    assert _texts(path) == [(None, None), (_KEPT, None), (_KEPT, None), (_KEPT, None)]
    assert _one(path, "SELECT duration_ms FROM mcp_events WHERE id = 1") == 7
    assert _one(path, f"SELECT count(*) FROM {_MARKER_TABLE}") == 1
    with closing(sqlite3.connect(path)) as conn:
        assert count_unaddressable_content(conn) == {}
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for blob in (path, path.with_name(path.name + "-wal")):
        if blob.exists():
            assert _CANARY.encode() not in blob.read_bytes(), blob.name


def test_the_clear_covers_more_rows_than_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path, unreachable=7)
    monkeypatch.setattr(
        "menhir.infrastructure.telemetry.schema_migrations._CLEAR_BATCH", 3, raising=False
    )

    _open(path)

    assert _texts(path)[:7] == [(None, None)] * 7


def test_the_clear_runs_once(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path)
    _open(path)
    # Only raw SQL with the guard lifted can still write such a row; the finished clear is not rerun.
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER trg_cf165_mcp_missing_lineage")
        _insert(conn, payload_preview=_CANARY)
        conn.commit()

    _open(path)

    assert _texts(path)[-1] == (_CANARY, None)


def test_text_an_operator_accepted_with_a_waiver_is_cleared_too(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path)
    with closing(sqlite3.connect(path)) as conn:
        record_residue_waiver(
            conn, note="accepted", columns=["mcp_events.payload_preview", "mcp_events.error"]
        )
        conn.commit()

    _open(path)

    assert _texts(path)[0] == (None, None)


def test_a_failed_clear_makes_the_next_erase_incomplete_until_a_start_finishes_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "t.db"
    _older_sidecar(path)
    _refuse_updates(path)

    out = _coordinator(tmp_path, FakeAdapter(present=True)).erase_memory("n-1")

    assert out["reason"] == ERASED_INCOMPLETE
    assert out["unaddressable_rows"]["mcp_events.payload_preview"] == 1
    assert _texts(path)[0] == (_CANARY, _CANARY)
    assert _CANARY not in caplog.text

    _run(path, "DROP TRIGGER refuse")
    out = _coordinator(tmp_path, FakeAdapter(present=True)).erase_memory("n-2")

    assert out["reason"] == ERASED
    assert _texts(path)[0] == (None, None)


def test_a_fresh_sidecar_gets_the_marker(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _open(path)
    assert _one(path, f"SELECT count(*) FROM {_MARKER_TABLE}") == 1


# --------------------------------------------------------------- #892: the erase's own row


def test_the_erase_call_stays_in_the_log(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    coordinator = _coordinator(tmp_path, FakeAdapter(present=True))

    async def _erase() -> dict[str, Any]:
        return coordinator.erase_memory("n-1")

    out = asyncio.run(
        track_mcp_call(
            kind="tool", operation="delete_memory", payload={"node_uuid": "n-1"},
            runner=_erase, store=McpTelemetryStore(path),
        )
    )

    assert out["reason"] == ERASED
    assert _one(path, "SELECT count(*) FROM erased_subject_denylist WHERE subject_value = 'n-1'") == 1
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT operation, success, node_uuid, payload_preview, error FROM mcp_events"
        ).fetchall()
    assert rows == [("delete_memory", 1, "n-1", None, None)]


@pytest.mark.parametrize("namespace, stored", [("team", "team"), (None, "default"), ("  ", "default")])
def test_a_late_row_for_an_erased_id_keeps_no_text(
    tmp_path: Path, namespace: str | None, stored: str
) -> None:
    path = tmp_path / "t.db"
    _open(path)
    _deny(path, "n-1")
    with closing(sqlite3.connect(path)) as conn:
        _insert(conn, payload_preview=_CANARY, error=_CANARY, node_uuid="n-1", namespace=namespace)
        _insert(conn, payload_preview=_KEPT, node_uuid="n-2", namespace="team")
        conn.commit()
        rows = conn.execute("SELECT node_uuid, namespace, duration_ms FROM mcp_events").fetchall()
        # A later write of text to the same row is refused as before.
        conn.execute("UPDATE mcp_events SET error = ? WHERE node_uuid = 'n-1'", (_CANARY,))
        conn.commit()

    assert rows == [("n-1", stored, 7), ("n-2", "team", 7)]
    (preview, error), other = _texts(path)
    assert preview != _CANARY and error != _CANARY
    assert other == (_KEPT, None)


def test_an_upgrade_replaces_the_row_dropping_trigger_once(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _open(path)
    _run(path, f"DROP TRIGGER {_INSERT_TRIGGER}", _OLD_INSERT_TRIGGER)
    _deny(path, "n-1")

    _open(path)
    version = _one(path, "PRAGMA schema_version")
    _open(path)

    assert _one(path, "PRAGMA schema_version") == version
    with closing(sqlite3.connect(path)) as conn:
        _insert(conn, payload_preview=_CANARY, node_uuid="n-1", namespace="team")
        conn.commit()
    assert _texts(path) == [(None, None)]


def test_the_trigger_swap_joins_a_callers_transaction(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    _open(path)
    _run(path, f"DROP TRIGGER {_INSERT_TRIGGER}", _OLD_INSERT_TRIGGER)
    sql = f"SELECT sql FROM sqlite_master WHERE name = '{_INSERT_TRIGGER}'"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_erasure_denylist(conn)
        assert conn.in_transaction
        conn.rollback()
    assert "RAISE(IGNORE)" in _one(path, sql)

    with closing(sqlite3.connect(path)) as conn:
        ensure_erasure_denylist(conn)
    assert "RAISE(IGNORE)" not in _one(path, sql)
