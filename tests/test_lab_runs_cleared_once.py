"""#895: an upgrade deletes the lab runs older versions saved, once per sidecar."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from menhir.infrastructure.telemetry import McpTelemetryStore

pytestmark = pytest.mark.unit

_LAB_TABLES = ("recall_lab_runs", "extraction_lab_runs")


def _save_runs(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO recall_lab_runs (recorded_at, query, preset, namespace, judge_enabled, "
            "tied_ids_json, arms_json, request_json, result_json) "
            "VALUES ('t', 'private words', 'p', 'team', 0, '[]', '[]', '{}', '{}')"
        )
        conn.execute(
            "INSERT INTO extraction_lab_runs (recorded_at, current_message, arms_json, "
            "request_json, result_json, namespace) "
            "VALUES ('t', 'private words', '[]', '{}', '{}', 'team')"
        )
        conn.commit()


def _counts(path: Path) -> list[int]:
    with closing(sqlite3.connect(path)) as conn:
        return [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in _LAB_TABLES]


def _older_sidecar(path: Path) -> None:
    McpTelemetryStore(path).fetch_recall_lab_runs()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE lab_runs_cleared")
        conn.commit()
    _save_runs(path)


def test_the_first_open_deletes_saved_runs_and_the_bytes(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    assert _counts(path) == [1, 1]

    store = McpTelemetryStore(path)

    assert store.fetch_recall_lab_runs() == []
    assert store.fetch_extraction_lab_runs() == []
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert b"private words" not in path.read_bytes()


def test_later_opens_delete_nothing(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    McpTelemetryStore(path).fetch_recall_lab_runs()
    _save_runs(path)

    McpTelemetryStore(path).fetch_recall_lab_runs()

    assert _counts(path) == [1, 1]


def test_a_failed_clear_opens_the_store_and_stays_due(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE DELETE ON extraction_lab_runs "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        conn.commit()

    assert len(McpTelemetryStore(path).fetch_recall_lab_runs()) == 1
    assert _counts(path) == [1, 1]
    assert "Could not delete saved lab runs" in caplog.text
    assert "private words" not in caplog.text

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER refuse")
        conn.commit()
    McpTelemetryStore(path).fetch_recall_lab_runs()
    assert _counts(path) == [0, 0]
