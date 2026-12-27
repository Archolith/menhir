"""``hard_erasures``: one malformed erasure row must not hide the others.

A committed ``EXPLICIT_ERASURE`` row whose ``request_json`` is not a JSON object cannot be
attributed to another namespace, so it counts as a possible erase of the namespace asked about.
The guard lives in SQL, so no statement over the stored request fails.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from menhir.cli.ingest_replay import hard_erasures

_COLUMNS = "op_id TEXT, operation_kind TEXT, state TEXT, request_json TEXT"


def _sidecar(path: Path, rows: list[tuple[str, str]]) -> Path:
    """A sidecar journal holding ``(op_id, request_json)`` committed erasures."""
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE graph_operations ({_COLUMNS})")
        conn.executemany(
            "INSERT INTO graph_operations VALUES (?, 'EXPLICIT_ERASURE', 'COMMITTED', ?)", rows,
        )
    return path


def _sidecar_with_raw_request(path: Path) -> Path:
    """Same, plus a row whose ``request_json`` text holds invalid UTF-8 bytes."""
    _sidecar(path, [("valid-a", '{"caller_namespace": "team-a"}')])
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO graph_operations VALUES "
            "('bad-bytes', 'EXPLICIT_ERASURE', 'COMMITTED', CAST(X'7BFF7D' AS TEXT))"
        )
    return path


def test_malformed_requests_count_as_possible_erases_without_raising(tmp_path: Path) -> None:
    side = _sidecar_with_raw_request(tmp_path / "side.db")
    with sqlite3.connect(side) as conn:
        conn.executemany(
            "INSERT INTO graph_operations VALUES (?, 'EXPLICIT_ERASURE', 'COMMITTED', ?)",
            [
                ("not-json", "erase everything for team-a"),
                ("json-array", '["team-a"]'),
                ("valid-other", '{"caller_namespace": "team-b"}'),
            ],
        )
    # valid-a, bad-bytes, not-json and json-array may all be team-a erases; valid-other is not.
    assert hard_erasures(side, "team-a") == 4


def test_a_sidecar_without_the_journal_table_counts_nothing(tmp_path: Path) -> None:
    side = tmp_path / "side.db"
    assert hard_erasures(side, "team-a") == 0
    with sqlite3.connect(side) as conn:
        conn.execute("CREATE TABLE episodes (uuid TEXT)")
    assert hard_erasures(side, "team-a") == 0
