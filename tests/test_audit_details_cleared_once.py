"""One-time clear of the audit details older versions saved in lifecycle_events."""

from __future__ import annotations

import runpy
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from menhir.infrastructure.telemetry import McpTelemetryStore
from menhir.infrastructure.telemetry.schema_migrations import clear_saved_audit_details_once

pytestmark = pytest.mark.unit

_CLEARED_PHASES = ("consolidation_audit", "recall_audit")
_OTHER_PHASE = "recall"
_AUDIT_CANARY = "private audit words"
_KEPT_CANARY = "private kept words"


def _details_json(canary: str) -> str:
    return f'{{"note": "{canary}"}}'


def _insert_audit_rows(path: Path) -> None:
    rows = [(phase, _AUDIT_CANARY) for phase in _CLEARED_PHASES]
    rows.append((_OTHER_PHASE, _KEPT_CANARY))
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO lifecycle_events "
            "(recorded_at, phase, event, status, episode_uuid, details_json) "
            "VALUES ('t', ?, 'event', 'outcome', ?, ?)",
            [
                (phase, f"unit-{index}", _details_json(canary))
                for index, (phase, canary) in enumerate(rows)
            ],
        )
        conn.commit()


def _older_sidecar(path: Path) -> None:
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE audit_details_cleared")
        conn.commit()
    _insert_audit_rows(path)


def _details(path: Path) -> list[tuple[str, str | None]]:
    with closing(sqlite3.connect(path)) as conn:
        return [
            (phase, details)
            for phase, details in conn.execute(
                "SELECT phase, details_json FROM lifecycle_events ORDER BY id"
            )
        ]


def _markers(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT count(*) FROM audit_details_cleared").fetchone()[0]


def _audit_canary_gone(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    blobs = (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-journal"))
    for blob in blobs:
        if blob.exists():
            assert _AUDIT_CANARY.encode() not in blob.read_bytes(), f"canary survived in {blob.name}"


def test_the_first_open_clears_both_audit_phases_and_their_bytes(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    assert _details(path)[:2] == [
        ("consolidation_audit", _details_json(_AUDIT_CANARY)),
        ("recall_audit", _details_json(_AUDIT_CANARY)),
    ]

    McpTelemetryStore(path).fetch_recent_lifecycle_events()

    assert _details(path)[:2] == [("consolidation_audit", None), ("recall_audit", None)]
    assert _markers(path) == 1
    _audit_canary_gone(path)


def test_the_clear_itself_removes_the_bytes_while_the_file_is_open_elsewhere(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    # An idle second connection keeps closing the store from checkpointing the log.
    with closing(sqlite3.connect(path)) as other:
        other.execute("SELECT count(*) FROM lifecycle_events").fetchone()
        McpTelemetryStore(path).fetch_recent_lifecycle_events()
        for blob in (path, path.with_name(path.name + "-wal")):
            if blob.exists():
                assert _AUDIT_CANARY.encode() not in blob.read_bytes(), blob.name


def test_a_reader_during_the_clear_does_not_fail_it(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    with closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM lifecycle_events").fetchone()
        McpTelemetryStore(path).fetch_recent_lifecycle_events()
        assert _markers(path) == 1
    assert _details(path)[:2] == [("consolidation_audit", None), ("recall_audit", None)]


def test_a_finished_clear_does_not_wait_for_the_write_lock(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path, timeout=0)) as conn:
        writer.execute("BEGIN IMMEDIATE")
        clear_saved_audit_details_once(conn)


@pytest.mark.parametrize("script, component, id_flag", [
    ("inspect_consolidation_audit", "consolidation_audit", "--pass"),
    ("inspect_audit_trail", "recall_audit", "--id"),
])
def test_inspect_scripts_print_old_details_and_do_not_clear_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    script: str, component: str, id_flag: str,
) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    before = _details(path)
    unit = f"unit-{_CLEARED_PHASES.index(component)}"
    argv = [script, "--db", str(path), id_flag, unit]
    if script == "inspect_audit_trail":
        argv += ["--component", component]
    monkeypatch.setattr("sys.argv", argv)

    source = Path(__file__).resolve().parents[1] / "scripts" / f"{script}.py"
    runpy.run_path(str(source), run_name="__main__")

    assert _AUDIT_CANARY in capsys.readouterr().out
    assert _details(path) == before


def test_other_phases_are_untouched(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)

    McpTelemetryStore(path).fetch_recent_lifecycle_events()

    assert _details(path) == [
        ("consolidation_audit", None),
        ("recall_audit", None),
        (_OTHER_PHASE, _details_json(_KEPT_CANARY)),
    ]


def test_a_row_written_after_the_clear_survives_a_reopen(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO lifecycle_events "
            "(recorded_at, phase, event, status, episode_uuid, details_json) "
            "VALUES ('t', 'consolidation_audit', 'event', 'outcome', 'later', ?)",
            (_details_json(_AUDIT_CANARY),),
        )
        conn.commit()

    McpTelemetryStore(path).fetch_recent_lifecycle_events()

    assert _details(path) == [
        ("consolidation_audit", None),
        ("recall_audit", None),
        (_OTHER_PHASE, _details_json(_KEPT_CANARY)),
        ("consolidation_audit", _details_json(_AUDIT_CANARY)),
    ]


def test_a_failed_clear_leaves_the_store_open_and_stays_due(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "telemetry.sqlite"
    _older_sidecar(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE UPDATE ON lifecycle_events "
            f"BEGIN SELECT RAISE(ABORT, '{_AUDIT_CANARY}'); END"
        )
        conn.commit()

    store = McpTelemetryStore(path)

    assert len(store.fetch_recent_lifecycle_events()) == 3
    assert _markers(path) == 0
    assert _details(path)[:2] == [
        ("consolidation_audit", _details_json(_AUDIT_CANARY)),
        ("recall_audit", _details_json(_AUDIT_CANARY)),
    ]
    assert "Could not clear saved audit details" in caplog.text
    assert _AUDIT_CANARY not in caplog.text

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER refuse")
        conn.commit()
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    assert _details(path)[:2] == [("consolidation_audit", None), ("recall_audit", None)]
    assert _markers(path) == 1


def test_a_failed_lab_run_clear_does_not_block_the_audit_clear(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "telemetry.sqlite"
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TABLE audit_details_cleared")
        conn.execute("DROP TABLE lab_runs_cleared")
        conn.execute(
            "INSERT INTO recall_lab_runs (recorded_at, query, preset, namespace, "
            "judge_enabled, tied_ids_json, arms_json, request_json, result_json) "
            "VALUES ('t', 'lab words', 'p', 'team', 0, '[]', '[]', '{}', '{}')"
        )
        conn.commit()
    _insert_audit_rows(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TRIGGER refuse BEFORE DELETE ON recall_lab_runs "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        conn.commit()

    McpTelemetryStore(path).fetch_recent_lifecycle_events()

    assert _details(path)[:2] == [("consolidation_audit", None), ("recall_audit", None)]
    assert _markers(path) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM recall_lab_runs").fetchone()[0] == 1
    assert "Could not delete saved lab runs" in caplog.text

    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DROP TRIGGER refuse")
        conn.commit()
    McpTelemetryStore(path).fetch_recent_lifecycle_events()
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT count(*) FROM recall_lab_runs").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM lab_runs_cleared").fetchone()[0] == 1


def test_a_fresh_database_gets_the_marker(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.sqlite"

    McpTelemetryStore(path).fetch_recent_lifecycle_events()

    assert _markers(path) == 1
