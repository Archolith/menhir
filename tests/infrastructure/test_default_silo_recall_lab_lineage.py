"""Stage 2 Recall Lab fixture evidence; it neither installs nor proposes a production trigger."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from menhir.explorer.recall_lab import RecallLabRequest
from menhir.infrastructure.telemetry import McpTelemetryStore

pytestmark = pytest.mark.unit

_TRIGGER = "trg_recall_lab_namespace_lineage"
_REQUEST: dict[str, Any] = {"query": "fixture query", "arms": [{"id": "fixture", "label": "Fixture"}]}
_RESULT_SCOPES: tuple[dict[str, str | None], ...] = (
    {}, {"namespace": None}, {"namespace": ""}, {"namespace": "default"},
    {"namespace": "FixtureTeam"}, {"namespace": "fixtureteam"},
)
_CURRENT_STAMPS = ["default", "default", "default", "default", "FixtureTeam", "fixtureteam"]


def _rows(path: Path) -> list[tuple[int, str | None, str, str]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT id, namespace, request_json, result_json FROM recall_lab_runs ORDER BY id"
        ).fetchall()


def _trigger_sql(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'trigger' AND name = ?", (_TRIGGER,)
        ).fetchall()
    assert len(rows) == 1
    sql = rows[0][0]
    assert "AFTER INSERT ON recall_lab_runs" in sql
    return sql


def test_public_recall_lab_request_is_not_a_storage_lineage_record() -> None:
    missing, null, blank, alias, named, lowercase = [
        RecallLabRequest.model_validate({**_REQUEST, **scope}) for scope in _RESULT_SCOPES
    ]
    whitespace = RecallLabRequest.model_validate({**_REQUEST, "namespace": "  "})
    assert missing.namespace is null.namespace is blank.namespace is whitespace.namespace is None
    assert "namespace" not in missing.model_fields_set
    assert "namespace" in null.model_fields_set and "namespace" in blank.model_fields_set
    assert alias.namespace == "default" and named.namespace == "FixtureTeam"
    assert lowercase.namespace == "fixtureteam"


def _seed_legacy_rows(conn: sqlite3.Connection) -> None:
    # Model SQL-era historical rows without going through the current no-save boundary.
    conn.executemany(
        "INSERT INTO recall_lab_runs "
        "(recorded_at, query, preset, namespace, judge_enabled, tied_ids_json, "
        "arms_json, request_json, result_json) "
        "VALUES ('fixture timestamp', 'fixture query', 'fixture preset', ?, 0, '[]', '[]', ?, ?)",
        [(scope.get("namespace"), json.dumps(_REQUEST), json.dumps(scope)) for scope in _RESULT_SCOPES],
    )
    conn.commit()


def test_fresh_legacy_insert_trigger_preserves_json_but_collapses_stamps(tmp_path: Path) -> None:
    path = tmp_path / "fresh-telemetry.sqlite"
    store = McpTelemetryStore(path)
    assert store.fetch_recall_lab_runs() == []
    with closing(sqlite3.connect(path)) as conn:
        _seed_legacy_rows(conn)
    initial = _rows(path)
    assert [run_id for run_id, _, _, _ in initial] == [1, 2, 3, 4, 5, 6]
    assert [namespace for _, namespace, _, _ in initial] == _CURRENT_STAMPS
    assert [json.loads(request) for _, _, request, _ in initial] == [_REQUEST] * len(_RESULT_SCOPES)
    assert [json.loads(result) for _, _, _, result in initial] == list(_RESULT_SCOPES)
    trigger_before = _trigger_sql(path)
    for _ in range(2):
        # A new instance runs startup SQL again; the row identities, payloads and installed trigger remain.
        McpTelemetryStore(path).fetch_recall_lab_runs()
        assert _rows(path) == initial
        assert _trigger_sql(path) == trigger_before


def test_legacy_reopen_rewrites_null_and_empty_even_with_trigger_already_installed(tmp_path: Path) -> None:
    schema_source = tmp_path / "empty-schema.sqlite"
    assert McpTelemetryStore(schema_source).fetch_recall_lab_runs() == []
    with closing(sqlite3.connect(schema_source)) as conn:
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = 'recall_lab_runs'"
        ).fetchone()[0]

    path = tmp_path / "pre-lineage-telemetry.sqlite"
    with closing(sqlite3.connect(path)) as conn:
        # Use the actual table shape, but deliberately seed an older fixture with no schema trigger.
        conn.execute(table_sql)
        # The one-time clear already ran here (#895); these rows came from an older version since.
        conn.execute("CREATE TABLE lab_runs_cleared (done_at TEXT NOT NULL)")
        conn.execute("INSERT INTO lab_runs_cleared (done_at) VALUES ('t')")
        _seed_legacy_rows(conn)
    before = _rows(path)
    assert [namespace for _, namespace, _, _ in before] == [None, None, "", "default", "FixtureTeam", "fixtureteam"]

    McpTelemetryStore(path).fetch_recall_lab_runs()
    after = [
        (run_id, stamp, request, result)
        for (run_id, _, request, result), stamp in zip(before, _CURRENT_STAMPS, strict=True)
    ]
    assert _rows(path) == after
    installed = _trigger_sql(path)

    with closing(sqlite3.connect(path)) as conn:
        # An existing INSERT trigger does not affect UPDATE. The current startup backfill still does.
        conn.execute("UPDATE recall_lab_runs SET namespace = NULL WHERE id = 1")
        conn.execute("UPDATE recall_lab_runs SET namespace = '' WHERE id = 3")
        conn.commit()
    assert [namespace for _, namespace, _, _ in _rows(path)] == [
        None, "default", "", "default", "FixtureTeam", "fixtureteam",
    ]
    for _ in range(2):
        McpTelemetryStore(path).fetch_recall_lab_runs()
        assert _rows(path) == after
        assert _trigger_sql(path) == installed


def test_installed_insert_trigger_only_rewrites_null_and_exact_empty(tmp_path: Path) -> None:
    path = tmp_path / "trigger-telemetry.sqlite"
    assert McpTelemetryStore(path).fetch_recall_lab_runs() == []
    _trigger_sql(path)
    # Bypass the writer and do not reopen the store, isolating the SQL trigger from startup.
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO recall_lab_runs "
            "(recorded_at, query, preset, namespace, judge_enabled, tied_ids_json, "
            "arms_json, request_json, result_json) VALUES ('t', 'label', 'p', ?, 0, '[]', '[]', '{}', '{}')",
            [(None,), ("",), ("  ",), ("default",), ("FixtureTeam",), ("fixtureteam",)],
        )
        conn.commit()
    assert [stamp for _, stamp, _, _ in _rows(path)] == [
        "default", "default", "  ", "default", "FixtureTeam", "fixtureteam",
    ]


def test_illustrative_lineage_projection_only_uses_checked_fixture_scope() -> None:
    # The status and scope are assertions supplied by this test, not proof or production inputs.
    # This query does not verify provenance; it only demonstrates distinct outcomes once given it.
    legacy = [
        ("absent", None, None), ("unknown_owner", None, None),
        ("unknown_owner", "", None), ("unknown_owner", "default", None),
        ("unknown_owner", "FixtureTeam", "FixtureTeam"),  # an unchecked hint, not ownership
        ("checked_fixture", "", ""), ("checked_fixture", "default", "default"),
        ("checked_fixture", "FixtureTeam", "FixtureTeam"), ("checked_fixture", "fixtureteam", "fixtureteam"),
    ]
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE source_fixture (kind TEXT, raw_namespace TEXT, fixture_scope TEXT)")
        conn.executemany("INSERT INTO source_fixture VALUES (?, ?, ?)", legacy)
        conn.commit()
        conn.execute("PRAGMA query_only=ON")
        assert conn.execute("PRAGMA query_only").fetchone() == (1,)
        assert conn.execute(
            """
            WITH fixture_projection AS (
                SELECT rowid, kind,
                    CASE
                        WHEN kind = 'checked_fixture' AND fixture_scope IN ('', 'default') THEN ''
                        WHEN kind = 'checked_fixture' THEN fixture_scope
                    END AS namespace
                FROM source_fixture
            )
            SELECT kind, namespace FROM fixture_projection ORDER BY rowid
            """
        ).fetchall() == [
            ("absent", None), ("unknown_owner", None), ("unknown_owner", None),
            ("unknown_owner", None), ("unknown_owner", None), ("checked_fixture", ""), ("checked_fixture", ""),
            ("checked_fixture", "FixtureTeam"), ("checked_fixture", "fixtureteam"),
        ]
        assert conn.execute("SELECT * FROM source_fixture ORDER BY rowid").fetchall() == legacy
        assert conn.execute("SELECT name FROM sqlite_schema WHERE type = 'trigger'").fetchall() == []
