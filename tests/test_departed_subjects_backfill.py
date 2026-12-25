"""Backfill ``departed_subjects`` from older journal and merge-audit rows."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from menhir.domain import merge_snapshot as ms
from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure import departed_subjects_backfill
from menhir.infrastructure.departed_subjects import KIND_NODE, KIND_TWIN, Departure
from menhir.infrastructure.departed_subjects_backfill import (
    DECAY_DELETE,
    ENTITY_DELETE,
    ENTITY_MERGE,
    ENTITY_SPLIT,
    ENTITY_SPLIT_UNDO,
    SESSION_TTL_DELETE,
    backfill_departures,
    read_all_departures,
    read_departure_batches,
)
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import OPERATION_KINDS
from menhir.services import split_coordinator

pytestmark = pytest.mark.unit

_GRAPH_OPERATIONS_DDL = """
CREATE TABLE graph_operations (
    op_id TEXT PRIMARY KEY,
    operation_kind TEXT NOT NULL,
    request_json TEXT NOT NULL,
    before_snapshot_json TEXT,
    state TEXT NOT NULL
)
"""

_MERGE_AUDIT_DDL = """
CREATE TABLE merge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    survivor_uuid TEXT NOT NULL,
    absorbed_uuid TEXT NOT NULL,
    similarity REAL,
    snapshot_json TEXT NOT NULL,
    survivor_namespace TEXT,
    absorbed_namespace TEXT
)
"""

_MERGE_AUDIT_WITHOUT_ABSORBED_NAMESPACE_DDL = """
CREATE TABLE merge_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    survivor_uuid TEXT NOT NULL,
    absorbed_uuid TEXT NOT NULL,
    similarity REAL,
    snapshot_json TEXT NOT NULL,
    survivor_namespace TEXT
)
"""


@contextlib.contextmanager
def _open(db: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _create_db(
    tmp_path: Path,
    *,
    graph_operations: bool = True,
    merge_audit: str = "full",
) -> Path:
    db = tmp_path / "telemetry.db"
    with _open(db) as conn:
        if graph_operations:
            conn.execute(_GRAPH_OPERATIONS_DDL)
        if merge_audit == "full":
            conn.execute(_MERGE_AUDIT_DDL)
        elif merge_audit == "old":
            conn.execute(_MERGE_AUDIT_WITHOUT_ABSORBED_NAMESPACE_DDL)
    return db


def _insert_operation(
    conn: sqlite3.Connection,
    op_id: str,
    kind: str,
    *,
    request: object | None = None,
    snapshot: str | None = None,
    state: str = "COMMITTED",
) -> None:
    conn.execute(
        "INSERT INTO graph_operations "
        "(op_id, operation_kind, request_json, before_snapshot_json, state) "
        "VALUES (?, ?, ?, ?, ?)",
        (op_id, kind, json.dumps(request or {}), snapshot, state),
    )


def _insert_merge(
    conn: sqlite3.Connection,
    absorbed_uuid: str,
    snapshot_json: str,
    *,
    absorbed_namespace: str | None = None,
    survivor_namespace: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO merge_audit "
        "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json, "
        "survivor_namespace, absorbed_namespace) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "2026-01-01T00:00:00Z",
            "surv-1",
            absorbed_uuid,
            0.9,
            snapshot_json,
            survivor_namespace,
            absorbed_namespace,
        ),
    )


def _node(
    uuid: str,
    *,
    labels: tuple[str, ...] = ("Entity",),
    **properties: object,
) -> dict[str, object]:
    return ms.encode_node(
        uuid=uuid,
        labels=list(labels),
        properties=properties,
        relationships=[],
    )


def _delete_snapshot(*nodes: dict[str, object]) -> str:
    return json.dumps({"nodes": {str(node["uuid"]): node for node in nodes}})


def _merge_snapshot(
    survivor: dict[str, object], absorbed: dict[str, object]
) -> str:
    return ms.dumps(
        ms.build_snapshot(survivor=survivor, absorbed=absorbed, similarity=0.9)
    )


def _audit_entry(
    properties: dict[str, object], *, labels: list[str] | None = None
) -> str:
    entry: dict[str, object] = {
        "absorbed_uuid": "abs-1",
        "survivor_uuid": "surv-1",
        "properties": properties,
    }
    if labels is not None:
        entry["labels"] = labels
    return json.dumps(entry)


def _departures(db: Path) -> list[tuple[str, str, str]]:
    with _open(db) as conn:
        return sorted(
            (item.subject_uuid, item.namespace, item.kind)
            for batch in read_departure_batches(conn)
            for item in batch
        )


def _stored_rows(db: Path) -> list[tuple[str, str, str]]:
    with _open(db) as conn:
        return conn.execute(
            "SELECT subject_uuid, namespace, kind FROM departed_subjects "
            "ORDER BY subject_uuid, namespace"
        ).fetchall()


def _tables(db: Path) -> set[str]:
    with _open(db) as conn:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }


# 1 --------------------------------------------------------------------------- graph_operations


@pytest.mark.parametrize("kind", [ENTITY_DELETE, SESSION_TTL_DELETE, DECAY_DELETE])
@pytest.mark.parametrize("state", ["PREPARED", "COMMITTED"])
def test_delete_kinds_record_every_snapshot_node(
    tmp_path: Path, kind: str, state: str
) -> None:
    db = _create_db(tmp_path)
    snapshot = _delete_snapshot(
        _node("u1", namespace="ns-a"),
        _node("u2", namespace="ns-a", group_id="tenant-g"),
    )
    with _open(db) as conn:
        _insert_operation(conn, "op-1", kind, snapshot=snapshot, state=state)

    assert _departures(db) == [
        ("u1", "ns-a", KIND_NODE),
        ("u2", "ns-a", KIND_NODE),
        ("u2", "tenant-g", KIND_NODE),
    ]


def test_entity_merge_records_survivor_and_absorbed_from_their_own_properties(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    snapshot = _merge_snapshot(
        _node("surv-1", namespace="ns-survivor"),
        _node("abs-1", namespace="ns-absorbed", group_id="tenant-g"),
    )
    with _open(db) as conn:
        _insert_operation(conn, "op-merge", ENTITY_MERGE, snapshot=snapshot)

    assert _departures(db) == [
        ("abs-1", "ns-absorbed", KIND_NODE),
        ("abs-1", "tenant-g", KIND_NODE),
        ("surv-1", "ns-survivor", KIND_NODE),
    ]


@pytest.mark.parametrize("kind", [ENTITY_SPLIT, ENTITY_SPLIT_UNDO])
def test_split_kinds_record_original_and_new_under_request_namespace(
    tmp_path: Path, kind: str
) -> None:
    db = _create_db(tmp_path)
    request = {
        "original_uuid": "orig-1",
        "new_uuid": "new-1",
        "namespace": "ns-split",
    }
    # The undo row's snapshot is NULL; a split snapshot is not the evidence either.
    snapshot = None if kind == ENTITY_SPLIT_UNDO else _delete_snapshot(
        _node("wrong", namespace="ns-wrong")
    )
    with _open(db) as conn:
        _insert_operation(conn, "op-split", kind, request=request, snapshot=snapshot)

    assert _departures(db) == [
        ("new-1", "ns-split", KIND_NODE),
        ("orig-1", "ns-split", KIND_NODE),
    ]


def test_split_keeps_a_stated_default_namespace(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-default",
            ENTITY_SPLIT,
            request={
                "original_uuid": "orig-1",
                "new_uuid": "new-1",
                "namespace": "default",
            },
        )

    assert _departures(db) == [
        ("new-1", "default", KIND_NODE),
        ("orig-1", "default", KIND_NODE),
    ]


def test_split_without_a_nonblank_namespace_records_nothing(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        for index, request in enumerate(
            (
                {"original_uuid": "u1", "new_uuid": "u2"},
                {"original_uuid": "u3", "new_uuid": "u4", "namespace": "   "},
                {"original_uuid": "u5", "new_uuid": "u6", "namespace": None},
                {"original_uuid": "u7", "new_uuid": "u8", "namespace": 42},
            )
        ):
            _insert_operation(
                conn, f"op-skip-{index}", ENTITY_SPLIT, request=request
            )

    assert _departures(db) == []


def test_other_operation_kinds_record_nothing(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-metric",
            "METRIC_WRITE",
            snapshot=_delete_snapshot(_node("u1", namespace="ns-a")),
        )

    assert _departures(db) == []


def test_a_present_blank_namespace_is_the_default_silo(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-blank",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", namespace="")),
        )

    assert _departures(db) == [("u1", "default", KIND_NODE)]


def test_a_node_without_namespace_or_group_id_is_skipped(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-delete",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", name="no namespace")),
        )
        _insert_operation(
            conn,
            "op-merge",
            ENTITY_MERGE,
            snapshot=_merge_snapshot(
                _node("surv-1", name="no namespace"),
                _node("abs-1", namespace=None),
            ),
        )

    assert _departures(db) == []


def test_tombstoned_and_bad_delete_snapshots_are_skipped(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(conn, "op-tomb", ENTITY_DELETE, snapshot=ERASED_MARKER)
        _insert_operation(conn, "op-bad-json", ENTITY_DELETE, snapshot="{not json")
        _insert_operation(conn, "op-not-object", ENTITY_DELETE, snapshot="[1, 2]")
        conn.execute(
            "INSERT INTO graph_operations "
            "(op_id, operation_kind, request_json, before_snapshot_json, state) "
            "VALUES (?, ?, '{}', CAST(X'FF' AS TEXT), 'COMMITTED')",
            ("op-undecodable", ENTITY_DELETE),
        )
        _insert_operation(conn, "op-null", ENTITY_DELETE, snapshot=None)

    assert _departures(db) == []


def test_undecodable_split_request_is_skipped(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        conn.execute(
            "INSERT INTO graph_operations "
            "(op_id, operation_kind, request_json, before_snapshot_json, state) "
            "VALUES (?, ?, CAST(X'FF' AS TEXT), NULL, 'COMMITTED')",
            ("op-split-bytes", ENTITY_SPLIT),
        )

    assert _departures(db) == []


def test_a_checksum_failing_merge_snapshot_is_skipped(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    snapshot = json.loads(
        _merge_snapshot(
            _node("surv-1", namespace="ns-a"),
            _node("abs-1", namespace="ns-a"),
        )
    )
    snapshot["checksum"] = "0" * 64
    with _open(db) as conn:
        _insert_operation(
            conn, "op-merge", ENTITY_MERGE, snapshot=json.dumps(snapshot)
        )

    assert _departures(db) == []


def test_a_lone_surrogate_uuid_is_skipped_without_raising(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-delete-surrogate",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("\ud800", namespace="ns-a")),
        )
        _insert_operation(
            conn,
            "op-split-surrogate",
            ENTITY_SPLIT,
            request={
                "original_uuid": "\ud800",
                "new_uuid": "new-ok",
                "namespace": "ns-a",
            },
        )
        _insert_operation(
            conn,
            "op-split-lone-only",
            ENTITY_SPLIT,
            request={"original_uuid": "\ud800", "namespace": "ns-a"},
        )

    assert _departures(db) == [("new-ok", "ns-a", KIND_NODE)]

def test_one_bad_node_does_not_stop_its_good_sibling(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    snapshot = json.dumps(
        {
            "nodes": {
                "bad-not-object": "not a node",
                "bad-tag": {
                    "uuid": "bad",
                    "labels": ["Entity"],
                    "properties": {"namespace": {"$type": "bogus"}},
                    "relationships": [],
                },
                "unknown": _node("unknown", name="no namespace"),
                "good": _node("good", namespace="ns-g"),
            }
        }
    )
    with _open(db) as conn:
        _insert_operation(conn, "op-mixed", ENTITY_DELETE, snapshot=snapshot)

    assert _departures(db) == [("good", "ns-g", KIND_NODE)]


# 2 --------------------------------------------------------------------------- merge_audit


def test_merge_audit_reads_namespace_and_group_id_from_the_snapshot(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry(
                {
                    "uuid": "abs-1",
                    "namespace": "ns-a",
                    "group_id": "tenant-g",
                }
            ),
            absorbed_namespace="ns-a",
        )

    assert _departures(db) == [
        ("abs-1", "ns-a", KIND_NODE),
        ("abs-1", "tenant-g", KIND_NODE),
    ]


def test_merge_audit_reads_labels_from_the_entry(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry(
                {
                    "uuid": "abs-1",
                    "namespace": "ns-a",
                    "reserved_twin_uuids": ["twin-1"],
                },
                labels=["Episodic"],
            ),
        )

    assert _departures(db) == [
        ("abs-1", "ns-a", KIND_NODE),
        ("twin-1", "ns-a", KIND_TWIN),
    ]


def test_merge_audit_falls_back_to_a_nondefault_absorbed_namespace(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry({"uuid": "abs-1", "name": "no namespace"}),
            absorbed_namespace="ns-column",
        )

    assert _departures(db) == [("abs-1", "ns-column", KIND_NODE)]


def test_merge_audit_decodes_tagged_property_values(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    tagged = {"$type": "map", "value": {"k": "v"}}
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry(
                {"uuid": "abs-1", "namespace": "ns-a", "details": tagged}
            ),
        )

    assert _departures(db) == [("abs-1", "ns-a", KIND_NODE)]


def test_merge_audit_malformed_tagged_value_skips_the_row(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry(
                {"uuid": "abs-1", "namespace": {"$type": "bogus"}}
            ),
            absorbed_namespace="ns-column",
        )

    assert _departures(db) == []


def test_merge_audit_ignores_survivor_namespace(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry({"uuid": "abs-1", "name": "no namespace"}),
            survivor_namespace="ns-survivor",
        )
        _insert_merge(
            conn,
            "abs-2",
            _audit_entry({"uuid": "abs-2", "namespace": "ns-absorbed"}),
            survivor_namespace="ns-survivor",
        )

    assert _departures(db) == [("abs-2", "ns-absorbed", KIND_NODE)]


def test_merge_audit_snapshot_vs_column_conflict_skips_the_row(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry({"uuid": "abs-1", "namespace": "ns-snapshot"}),
            absorbed_namespace="ns-column",
        )

    assert _departures(db) == []


def test_merge_audit_column_alone_must_be_nonblank_and_not_default(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        for index, column in enumerate(("default", "", "   ", None)):
            _insert_merge(
                conn,
                f"abs-{index}",
                _audit_entry({"uuid": f"abs-{index}", "name": "no namespace"}),
                absorbed_namespace=column,
            )

    assert _departures(db) == []


def test_tombstoned_bad_and_undecodable_merge_snapshots_skip_the_whole_row(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn, "abs-tomb", ERASED_MARKER, absorbed_namespace="ns-column"
        )
        _insert_merge(
            conn, "abs-bad", "{not json", absorbed_namespace="ns-column"
        )
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json, "
            "survivor_namespace, absorbed_namespace) VALUES (?, ?, ?, ?, "
            "CAST(X'FF' AS TEXT), ?, ?)",
            (
                "2026-01-01T00:00:00Z",
                "surv-1",
                "abs-bytes",
                0.9,
                "ns-surv",
                "ns-column",
            ),
        )
        _insert_merge(
            conn,
            "abs-null",
            json.dumps({"properties": "not an object"}),
            absorbed_namespace="ns-column",
        )

    assert _departures(db) == []


def test_merge_audit_without_absorbed_namespace_column_still_records(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path, merge_audit="old")
    with _open(db) as conn:
        conn.execute(
            "INSERT INTO merge_audit "
            "(recorded_at, survivor_uuid, absorbed_uuid, similarity, snapshot_json, "
            "survivor_namespace) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "2026-01-01T00:00:00Z",
                "surv-1",
                "abs-old",
                0.9,
                _audit_entry({"uuid": "abs-old", "namespace": "ns-old"}),
                "ns-surv",
            ),
        )

    assert _departures(db) == [("abs-old", "ns-old", KIND_NODE)]


def test_merge_audit_blank_snapshot_namespace_is_the_default_silo(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry({"uuid": "abs-1", "namespace": ""}),
        )

    assert _departures(db) == [("abs-1", "default", KIND_NODE)]


# 3 --------------------------------------------------------------------------- paging and missing tables


def test_paging_continues_past_undecodable_and_blob_op_ids(tmp_path: Path) -> None:
    db = _create_db(tmp_path)
    snapshots = {
        "a": _delete_snapshot(_node("u1", namespace="ns-a")),
        "fe": _delete_snapshot(_node("u2", namespace="ns-a")),
        "ff": _delete_snapshot(_node("u3", namespace="ns-a")),
        "blob1": _delete_snapshot(_node("u4", namespace="ns-a")),
        "blob2": _delete_snapshot(_node("u5", namespace="ns-a")),
    }
    with _open(db) as conn:
        conn.execute(
            "INSERT INTO graph_operations "
            "(op_id, operation_kind, request_json, before_snapshot_json, state) "
            "VALUES ('a', ?, '{}', ?, 'COMMITTED')",
            (ENTITY_DELETE, snapshots["a"]),
        )
        for raw_hex, key in (("FE", "fe"), ("FF", "ff")):
            conn.execute(
                "INSERT INTO graph_operations "
                "(op_id, operation_kind, request_json, before_snapshot_json, state) "
                f"VALUES (CAST(X'{raw_hex}' AS TEXT), ?, '{{}}', ?, 'COMMITTED')",
                (ENTITY_DELETE, snapshots[key]),
            )
        for raw, key in ((b"\x01", "blob1"), (b"\x02", "blob2")):
            conn.execute(
                "INSERT INTO graph_operations "
                "(op_id, operation_kind, request_json, before_snapshot_json, state) "
                "VALUES (?, ?, '{}', ?, 'COMMITTED')",
                (raw, ENTITY_DELETE, snapshots[key]),
            )

    with _open(db) as conn:
        batches = list(read_departure_batches(conn, batch_size=1))

    assert [len(batch) for batch in batches] == [1, 1, 1, 1, 1]
    assert sorted(
        item.subject_uuid for batch in batches for item in batch
    ) == ["u1", "u2", "u3", "u4", "u5"]


def test_reading_missing_tables_is_empty_not_an_error(tmp_path: Path) -> None:
    db = _create_db(tmp_path, graph_operations=False, merge_audit=None)

    with _open(db) as conn:
        assert list(read_departure_batches(conn)) == []

    assert backfill_departures(db) == 0


# 4 --------------------------------------------------------------------------- writer and dry run


def test_backfill_records_both_sources_and_repeating_it_adds_nothing(
    tmp_path: Path,
) -> None:
    db = _create_db(tmp_path)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-1",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", namespace="ns-a")),
        )
        _insert_merge(
            conn,
            "abs-1",
            _audit_entry({"uuid": "abs-1", "namespace": "ns-b"}),
        )

    assert backfill_departures(db) == 2
    rows = _stored_rows(db)
    assert rows == [
        ("abs-1", "ns-b", KIND_NODE),
        ("u1", "ns-a", KIND_NODE),
    ]
    assert backfill_departures(db) == 0
    assert _stored_rows(db) == rows


def test_batch_hook_can_write_between_batches(tmp_path: Path) -> None:
    db = _create_db(tmp_path, merge_audit=None)
    with _open(db) as conn:
        conn.execute("CREATE TABLE hook_log (n INTEGER NOT NULL)")
        for index in range(7):
            _insert_operation(
                conn,
                f"op-{index}",
                ENTITY_DELETE,
                snapshot=_delete_snapshot(
                    _node(f"u{index}", namespace="ns-a")
                ),
            )

    hook_calls: list[int] = []

    def _hook() -> None:
        hook_calls.append(1)
        other = sqlite3.connect(db, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("INSERT INTO hook_log (n) VALUES (1)")
            other.commit()
        finally:
            other.close()

    assert backfill_departures(db, batch_size=2, batch_hook=_hook) == 7
    assert len(hook_calls) == 4
    with _open(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM hook_log").fetchone()[0] == 4
    assert len(_stored_rows(db)) == 7


def test_read_all_departures_missing_file_creates_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"

    assert list(read_all_departures(missing)) == []
    assert not missing.exists()


def test_read_all_departures_creates_no_table(tmp_path: Path) -> None:
    db = _create_db(tmp_path, merge_audit=None)
    with _open(db) as conn:
        _insert_operation(
            conn,
            "op-1",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", namespace="ns-a")),
        )

    batches = list(read_all_departures(db))

    assert [item for batch in batches for item in batch] == [
        Departure("u1", "ns-a", KIND_NODE)
    ]
    assert "departed_subjects" not in _tables(db)


def _ready_journal_db(tmp_path: Path) -> Path:
    db = tmp_path / "journal.db"
    GraphOperationsJournal(db_path=db)._ensure_ready()
    with _open(db) as conn:
        conn.execute("DROP TABLE departed_subjects_backfill")
        conn.execute("DELETE FROM departed_subjects")
    return db


def _insert_journal_operation(
    conn: sqlite3.Connection,
    op_id: str,
    kind: str,
    *,
    snapshot: str | None = None,
    state: str = "COMMITTED",
) -> None:
    conn.execute(
        "INSERT INTO graph_operations "
        "(op_id, operation_kind, request_json, before_snapshot_json, state, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (op_id, kind, "{}", snapshot, state, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )


def _marker_count(db: Path) -> int:
    with _open(db) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM departed_subjects_backfill").fetchone()[0])


def test_journal_open_records_departures_and_sets_marker(tmp_path: Path) -> None:
    db = _ready_journal_db(tmp_path)
    with _open(db) as conn:
        _insert_journal_operation(
            conn,
            "op-old",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", namespace="ns-a")),
        )

    GraphOperationsJournal(db_path=db)._ensure_ready()

    assert _stored_rows(db) == [("u1", "ns-a", KIND_NODE)]
    assert _marker_count(db) == 1


def test_second_open_does_not_rescan(tmp_path: Path) -> None:
    db = _ready_journal_db(tmp_path)
    with _open(db) as conn:
        _insert_journal_operation(
            conn,
            "op-old",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u1", namespace="ns-a")),
        )
    GraphOperationsJournal(db_path=db)._ensure_ready()
    with _open(db) as conn:
        _insert_journal_operation(
            conn,
            "op-late",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(_node("u2", namespace="ns-b")),
        )

    GraphOperationsJournal(db_path=db)._ensure_ready()

    assert _stored_rows(db) == [("u1", "ns-a", KIND_NODE)]
    assert _marker_count(db) == 1


def test_journal_open_backfill_never_blocks_another_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _ready_journal_db(tmp_path)
    with _open(db) as conn:
        conn.execute("CREATE TABLE other_writer (n INTEGER NOT NULL)")
        for index in range(5):
            _insert_journal_operation(
                conn,
                f"op-{index}",
                ENTITY_DELETE,
                snapshot=_delete_snapshot(_node(f"u{index}", namespace="ns-a")),
            )
    real_reader = departed_subjects_backfill.read_departure_batches
    pages: list[int] = []

    def reader_with_other_writer(conn: sqlite3.Connection):
        # Runs while the next page is being read, where the whole scan once held the lock.
        for batch in real_reader(conn, batch_size=2):
            other = sqlite3.connect(db, timeout=0)
            try:
                other.execute("INSERT INTO other_writer (n) VALUES (1)")
                other.commit()
            finally:
                other.close()
            pages.append(len(batch))
            yield batch

    monkeypatch.setattr(
        departed_subjects_backfill, "read_departure_batches", reader_with_other_writer
    )
    GraphOperationsJournal(db_path=db)._ensure_ready()

    assert pages == [2, 2, 1]
    assert len(_stored_rows(db)) == 5
    assert _marker_count(db) == 1


def test_backfill_sqlite_error_sets_no_marker_logs_type_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db = _ready_journal_db(tmp_path)
    with _open(db) as conn:
        _insert_journal_operation(
            conn,
            "op-old",
            ENTITY_DELETE,
            snapshot=_delete_snapshot(
                _node("u1", namespace="ns-a"),
                _node("u2", namespace="ns-a"),
            ),
        )
    real_reader = departed_subjects_backfill.read_departure_batches
    secret = "secret-sqlite-detail"

    def failing_reader(conn: sqlite3.Connection):
        yield [Departure("u1", "ns-a", KIND_NODE)]
        raise sqlite3.OperationalError(secret)

    monkeypatch.setattr(
        departed_subjects_backfill, "read_departure_batches", failing_reader
    )
    caplog.set_level(logging.WARNING)
    journal = GraphOperationsJournal(db_path=db)
    journal._ensure_ready()

    # The page finished before the error stays; without the marker the scan is repeated.
    assert _stored_rows(db) == [("u1", "ns-a", KIND_NODE)]
    assert _marker_count(db) == 0
    messages = [record.getMessage() for record in caplog.records]
    assert any("OperationalError" in message for message in messages)
    assert all(secret not in message for message in messages)
    assert all(record.exc_info is None for record in caplog.records)

    op_id = journal.prepare(
        operation_kind=ENTITY_MERGE,
        request_json=json.dumps({"absorbed_uuid": "abs", "survivor_uuid": "sur"}),
        target_key="abs|sur",
        erasure_watermark=journal.read_erasure_watermark(),
    )
    assert journal.get(op_id)["state"] == "PREPARED"

    monkeypatch.setattr(departed_subjects_backfill, "read_departure_batches", real_reader)
    GraphOperationsJournal(db_path=db)._ensure_ready()

    assert _stored_rows(db) == [("u1", "ns-a", KIND_NODE), ("u2", "ns-a", KIND_NODE)]
    assert _marker_count(db) == 1


def test_kind_constants_match_journal_and_split_coordinator() -> None:
    assert departed_subjects_backfill.ENTITY_SPLIT == split_coordinator.SPLIT_KIND
    assert departed_subjects_backfill.ENTITY_SPLIT_UNDO == split_coordinator.UNDO_KIND
    kinds = {
        departed_subjects_backfill.ENTITY_DELETE,
        departed_subjects_backfill.SESSION_TTL_DELETE,
        departed_subjects_backfill.DECAY_DELETE,
        departed_subjects_backfill.ENTITY_MERGE,
        departed_subjects_backfill.ENTITY_SPLIT,
        departed_subjects_backfill.ENTITY_SPLIT_UNDO,
    }
    assert kinds <= OPERATION_KINDS
