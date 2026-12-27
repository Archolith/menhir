"""An operator accepts unreachable leftover text one named column at a time (#931)."""

from __future__ import annotations

import runpy
import sqlite3
import sys
from pathlib import Path

import pytest

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
from menhir.infrastructure.telemetry.erasure_purge import (
    _integer_pk,
    count_unaddressable_content,
    record_residue_waiver,
    waived_ceilings,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "accept_erasure_residue.py"
_PREVIEW = "mcp_events.payload_preview"
_ERROR = "mcp_events.error"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    """A sidecar with two unreachable previews and one unreachable error."""
    path = tmp_path / "t.db"
    McpTelemetryStore(db_path=path)._ensure_ready()
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TRIGGER IF EXISTS trg_cf165_mcp_missing_lineage")
        _strand(conn, preview="one", error="failed on one")
        _strand(conn, preview="two")
    return path


def _strand(conn: sqlite3.Connection, *, preview: str | None = None, error: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO mcp_events (started_at, completed_at, operation, kind, duration_ms, success, "
        "payload_preview, error) VALUES ('t', 't', 'recall', 'tool', 1, 1, ?, ?)",
        (preview, error),
    )
    return int(cur.lastrowid or 0)


def _run(monkeypatch: pytest.MonkeyPatch, db: Path, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", [str(_SCRIPT), "--db", str(db), *args])
    with pytest.raises(SystemExit) as stop:
        runpy.run_path(str(_SCRIPT), run_name="__main__")
    return int(stop.value.code or 0)


def test_only_the_named_column_is_accepted(db: Path) -> None:
    with sqlite3.connect(db) as conn:
        assert count_unaddressable_content(conn) == {_PREVIEW: 2, _ERROR: 1}
        recorded = record_residue_waiver(conn, note="n", columns=[_PREVIEW])

        assert {k: v["row_count"] for k, v in recorded.items()} == {_PREVIEW: 2}
        assert count_unaddressable_content(conn) == {_ERROR: 1}


def test_the_ceiling_is_the_highest_accepted_row(db: Path) -> None:
    """A later row that is reachable, or empty, must not raise the ceiling."""
    with sqlite3.connect(db) as conn:
        last = conn.execute("SELECT MAX(id) FROM mcp_events").fetchone()[0]
        _strand(conn, error="only an error")
        reachable = _strand(conn, preview="has a namespace")
        conn.execute("UPDATE mcp_events SET namespace = 'ns' WHERE id = ?", (reachable,))

        record_residue_waiver(conn, note="n", columns=[_PREVIEW])

        assert waived_ceilings(conn) == {_PREVIEW: last}


def test_an_unknown_name_records_nothing(db: Path) -> None:
    with sqlite3.connect(db) as conn:
        # Sorts after the valid name, so a check made while writing would be too late.
        with pytest.raises(ValueError, match="mcp_events.zzz"):
            record_residue_waiver(conn, note="n", columns=[_PREVIEW, "mcp_events.zzz"])
        assert waived_ceilings(conn) == {}


def test_a_table_without_an_integer_key_is_refused(db: Path) -> None:
    with sqlite3.connect(db) as conn:
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        unbounded = next(
            f"{e.table}.{e.column}"
            for e in CONTENT_COLUMNS
            if e.table in present and _integer_pk(conn, e.table) is None
        )
        with pytest.raises(ValueError, match="no integer primary key"):
            record_residue_waiver(conn, note="n", columns=[_PREVIEW, unbounded])
        assert waived_ceilings(conn) == {}


def test_an_earlier_waiver_on_another_column_is_kept(db: Path) -> None:
    with sqlite3.connect(db) as conn:
        record_residue_waiver(conn, note="first", columns=[_ERROR])
        before = waived_ceilings(conn)
        record_residue_waiver(conn, note="second", columns=[_PREVIEW])

        assert waived_ceilings(conn)[_ERROR] == before[_ERROR]
        assert count_unaddressable_content(conn) == {}


def test_the_script_needs_a_column_and_lists_the_choices(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, db, "--note", "n") == 2

    err = capsys.readouterr().err
    assert f"--column {_PREVIEW}  (2 rows)" in err
    assert f"--column {_ERROR}  (1 rows)" in err
    with sqlite3.connect(db) as conn:
        assert waived_ceilings(conn) == {}


@pytest.mark.parametrize("with_choices", [True, False])
def test_the_script_never_offers_a_column_it_would_refuse(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    with_choices: bool,
) -> None:
    key = "graph_operations.last_error"
    GraphOperationsJournal(db_path=db)._ensure_ready()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind, request_json, state, last_error, "
            "created_at, updated_at) VALUES ('op', 'merge', '{}', 'FAILED', 'some text', 't', 't')"
        )
        if not with_choices:
            conn.execute("DELETE FROM mcp_events")
        assert key in count_unaddressable_content(conn)

    assert _run(monkeypatch, db, "--note", "n") == 2

    shown = capsys.readouterr()
    assert f"always reported:   {key}" in shown.out
    assert f"--column {key}" not in shown.err
    assert (f"--column {_PREVIEW}" in shown.err) is with_choices


def test_a_dry_run_writes_nothing(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, db, "--dry-run", "--note", "n", "--column", _PREVIEW) == 0

    assert f"would accept {_PREVIEW}: 2 rows" in capsys.readouterr().out
    with sqlite3.connect(db) as conn:
        assert waived_ceilings(conn) == {}


def test_the_script_accepts_only_what_it_was_given(
    db: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, db, "--note", "n", "--column", _PREVIEW) == 0

    assert f"{_PREVIEW}: 2 rows" in capsys.readouterr().out
    with sqlite3.connect(db) as conn:
        assert count_unaddressable_content(conn) == {_ERROR: 1}


@pytest.mark.parametrize("extra", [("--note", "n"), ("--dry-run",)])
def test_the_script_refuses_an_unknown_column(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
) -> None:
    assert _run(monkeypatch, db, *extra, "--column", "mcp_events.nope") == 2

    assert "mcp_events.nope" in capsys.readouterr().err
    with sqlite3.connect(db) as conn:
        assert waived_ceilings(conn) == {}
