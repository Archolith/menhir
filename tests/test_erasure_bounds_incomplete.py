"""A graph-step record whose purge bounds omit a table cannot report a complete erase.

``capture_namespace_bounds`` writes an explicit 0 for a missing rule-"id" table;
``namespace_bounds_missing_tables`` reports the existing integer-key tables a record has no bound
for; the coordinator adds the fixed reason ``bounds_incomplete`` (never stored) and the purge never
deletes beyond a bound it does not have.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    NamespaceBounds,
    capture_namespace_bounds,
    count_residual_content,
    namespace_bounds_missing_tables,
    purge_content,
)
from menhir.infrastructure.telemetry.helpers import connect_telemetry_db
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import BOUNDS_INCOMPLETE, ERASED, ERASED_INCOMPLETE, _bounds_to_dict
from menhir.services.saga_reconcile_outcomes import SKIPPED
from tests.test_erasure_graph_step_record import _fence, _graph_step
from tests.test_erasure_namespace_bounds import (
    NS,
    SEALED_EPOCH,
    _db,
    _insert_before,
    _scalar,
)
from tests.test_saga_complete_erasure import (
    FakeAdapter,
    _memory_erasure_prepared,
    _namespace_erasure_prepared,
    _real_coordinator,
)

pytestmark = [pytest.mark.unit]

_ID_TABLES = ("merge_audit", "mcp_events", "recall_lab_runs", "recall_query_log",
              "extraction_lab_runs")


def test_capture_writes_an_explicit_zero_for_a_rule_id_table_that_does_not_exist(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        conn.execute("DROP TABLE recall_query_log")
        bounds = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)

    assert bounds.id_bounds["recall_query_log"] == 0
    assert set(bounds.id_bounds) == set(_ID_TABLES)
    with connect_telemetry_db(db) as conn:
        assert namespace_bounds_missing_tables(conn, bounds) == []


def test_missing_tables_reports_existing_integer_key_tables_absent_from_the_bounds(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        full = capture_namespace_bounds(conn, sealed_epoch=SEALED_EPOCH)
        assert namespace_bounds_missing_tables(conn, full) == []

        partial = NamespaceBounds(
            id_bounds={k: v for k, v in full.id_bounds.items() if k not in ("mcp_events",
                                                                            "merge_audit")},
            sealed_epoch=SEALED_EPOCH,
        )
        assert namespace_bounds_missing_tables(conn, partial) == ["mcp_events", "merge_audit"]
        conn.execute("DROP TABLE mcp_events")
        # A table that does not exist now has nothing to bound.
        assert namespace_bounds_missing_tables(conn, partial) == ["merge_audit"]
        assert namespace_bounds_missing_tables(conn, NamespaceBounds({}, SEALED_EPOCH)) == sorted(
            t for t in _ID_TABLES if t != "mcp_events"
        )


def test_the_purge_deletes_nothing_beyond_a_bound_it_does_not_have(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        old = _insert_before(conn, "mcp_events")
        conn.commit()
    bounds = NamespaceBounds(id_bounds={}, sealed_epoch=SEALED_EPOCH)  # no entry for mcp_events
    subjects = ErasureSubjects(namespaces=frozenset({NS}))

    with connect_telemetry_db(db) as conn:
        purge_content(conn, subjects, bounds=bounds)
        conn.commit()

    assert _scalar(db, "SELECT payload_preview FROM mcp_events WHERE id = ?", (old,)) == (
        "secret-before"
    )
    with connect_telemetry_db(db) as conn:
        assert "mcp_events" in namespace_bounds_missing_tables(conn, bounds)  # what is reported
        # The row the bound could not reach is not counted as residue either: the coordinator's
        # reason is what tells the operator it remains.
        assert "mcp_events.payload_preview" not in count_residual_content(
            conn, subjects, bounds=bounds
        )


def _replay(tmp_path, bounds_ids, *, memory=False, purged=False):
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    adapter = FakeAdapter()
    _fence(adapter)
    subjects = ErasureSubjectStore(db_path=db)
    coord = _real_coordinator(db, adapter, subjects)
    op_id = (
        _memory_erasure_prepared(db, subjects) if memory else _namespace_erasure_prepared(db)
    )
    assert coord.journal.record_graph_step_finished(
        op_id,
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds={"ids": bounds_ids, "sealed_epoch": 0},
        incomplete_reasons=[],
    )
    if purged:  # a crash after the purge committed and before the row did
        subjects.mark_purged(op_id)
        assert subjects.count_unpurged(op_id) == 0
    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )
    return coord, op_id, outcome, diag


def test_a_record_that_omits_an_existing_table_reports_the_erase_incomplete(tmp_path):
    coord, op_id, _outcome, diag = _replay(tmp_path, {"merge_audit": 0})

    assert diag["reason"] == ERASED_INCOMPLETE
    assert BOUNDS_INCOMPLETE in diag["incomplete_reasons"]
    # Recomputed every replay, never stored in the record.
    assert _graph_step(coord.journal, op_id)["incomplete_reasons"] == []


def test_a_record_with_every_bound_reports_the_erase_complete(tmp_path):
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    with connect_telemetry_db(db) as conn:
        full = _bounds_to_dict(capture_namespace_bounds(conn, sealed_epoch=0))["ids"]

    _coord, _op_id, _outcome, diag = _replay(tmp_path, full)

    assert diag["reason"] == ERASED
    assert "incomplete_reasons" not in diag


def test_a_replay_that_skips_a_finished_purge_still_reports_the_missing_bound(tmp_path):
    coord, op_id, outcome, diag = _replay(tmp_path, {"merge_audit": 0}, purged=True)

    assert outcome == SKIPPED
    assert coord.journal.get(op_id)["state"] == "COMMITTED"
    assert BOUNDS_INCOMPLETE in diag["incomplete_reasons"]


@pytest.mark.parametrize("purged", [False, True], ids=["purges", "skips-the-purge"])
def test_a_memory_erase_has_no_bounded_matches_and_never_gets_the_reason(tmp_path, purged):
    _coord, _op_id, _outcome, diag = _replay(
        tmp_path, {"merge_audit": 0}, memory=True, purged=purged
    )

    assert "incomplete_reasons" not in diag


def test_a_table_without_an_integer_key_is_not_reported(tmp_path):
    db = _db(tmp_path)
    with connect_telemetry_db(db) as conn:
        conn.execute("DROP TABLE mcp_events")
        conn.execute("CREATE TABLE mcp_events (id TEXT PRIMARY KEY)")
        missing = namespace_bounds_missing_tables(conn, NamespaceBounds({}, SEALED_EPOCH))

    assert "mcp_events" not in missing and "merge_audit" in missing
