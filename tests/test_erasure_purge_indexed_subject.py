"""INDEXED_SUBJECT purge shape: bucket selection and the retained-observation entries (#469 P3)."""

from __future__ import annotations

from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS, ErasureShape
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    _where_clause_for,
    count_unaddressable_content,
    purge_content,
)
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.store import McpTelemetryStore


def _entry(table: str, column: str):
    return next(e for e in CONTENT_COLUMNS if (e.table, e.column) == (table, column))


def _clause(entry, subjects: ErasureSubjects):
    return _where_clause_for(entry.shape, entry.key_columns, subjects, entry, None)


def test_observation_entries_are_indexed_subject_with_both_buckets() -> None:
    for table, column in (
        ("graphiti_observations", "payload"),
        ("graphiti_replay_vectors", "vector"),
    ):
        entry = _entry(table, column)
        assert entry.shape is ErasureShape.INDEXED_SUBJECT
        assert entry.via_bucket == ("node_uuid", "episode_uuid")
        assert entry.extra_key_columns == ("namespace",)


def test_buckets_select_node_and_episode_uuids() -> None:
    entry = _entry("graphiti_observations", "payload")
    sql, params = _clause(entry, ErasureSubjects(node_uuids=frozenset({"n"})))
    assert params == ['["n"]']
    sql, params = _clause(entry, ErasureSubjects(episode_uuids=frozenset({"e"})))
    assert params == ['["e"]']
    sql, params = _clause(
        entry, ErasureSubjects(node_uuids=frozenset({"x"}), episode_uuids=frozenset({"x"}))
    )
    assert " OR " in sql and params == ['["x"]', '["x"]']


def test_namespace_erase_matches_by_column_or_via() -> None:
    entry = _entry("graphiti_observations", "payload")
    sql, params = _clause(entry, ErasureSubjects(namespaces=frozenset({"ns"})))
    assert "namespace IN" in sql and params == ['["ns"]']
    sql, params = _clause(
        entry, ErasureSubjects(node_uuids=frozenset({"n"}), namespaces=frozenset({"ns"}))
    )
    assert "graphiti_replay_subjects" in sql and "namespace IN" in sql
    assert params == ['["n"]', '["ns"]']
    assert _clause(entry, ErasureSubjects()) is None


def test_graph_operations_sql_is_unchanged() -> None:
    entry = _entry("graph_operations", "before_snapshot_json")
    sql, params = _clause(entry, ErasureSubjects(node_uuids=frozenset({"n"})))
    assert sql == (
        "op_id IN (SELECT op_id FROM graph_operation_subjects "
        "WHERE subject_uuid IN (SELECT value FROM json_each(?)))"
    )
    assert params == ['["n"]']
    # An episode-only erase never reaches the journal index.
    assert _clause(entry, ErasureSubjects(episode_uuids=frozenset({"e"}))) is None


def test_dry_run_reports_the_columns_and_skips_nothing(tmp_path) -> None:
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    conn = connect_telemetry_db(db)
    try:
        result = purge_content(conn, ErasureSubjects(namespaces=frozenset({"ns"})), dry_run=True)
        assert "graphiti_observations.payload" in result.rows_affected
        assert "graphiti_replay_vectors.vector" in result.rows_affected
        assert not any(
            k.startswith("graphiti_") for k in getattr(result, "skipped_no_subjects", [])
        )
        assert count_unaddressable_content(conn) == {}
    finally:
        conn.close()
