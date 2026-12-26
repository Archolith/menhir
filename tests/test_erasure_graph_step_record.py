"""Durable "graph step finished" record and its replay semantics (PR #1591 review, Unit 1).

Real journal + real subject store under ``tmp_path`` with the real :class:`ErasureCoordinator`
over a fake graph. Never touches the real telemetry database or a live graph. Fakes are reused
from ``tests.test_saga_complete_erasure``.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from unittest.mock import Mock, patch

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.domain.erasure import is_erased_marker
from menhir.infrastructure.erasure_fence import ErasureFenceRepository, ReleaseResult, SealResult
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import (
    GRAPH_STEP_REASONS,
    RECORD_INVALID_REASON,
    InvalidGraphStepRecordError,
    bounds_from_record,
    parse_graph_step_record,
)
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import (
    ERASED_INCOMPLETE,
    MembershipCaptureFailedError,
    _subjects_for_uuids,
)
from menhir.services.saga_reconcile_outcomes import DRIFTED, SKIPPED, STALE, WOULD_NEEDS_REVIEW
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from tests.test_saga_complete_erasure import (
    FakeAdapter,
    _memory_erasure_prepared,
    _namespace_erasure_prepared,
    _real_coordinator,
    _row,
    _set_graph_step,
)

pytestmark = [pytest.mark.unit]

#: The frozen purge-boundary block every record now carries: one entry per integer-key table, as the
#: capture writes it (a record that omits a table reports ``bounds_incomplete``).
BOUNDS = {
    "ids": {
        "merge_audit": 0,
        "mcp_events": 0,
        "recall_lab_runs": 0,
        "recall_query_log": 0,
        "extraction_lab_runs": 0,
    },
    "sealed_epoch": 0,
}


def _seed_revision(db, node_uuid: str, content: str = "secret") -> None:
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO memory_revisions "
            "(recorded_at, node_uuid, field, old_value, new_value, changed_by) "
            "VALUES (?,?,?,?,?,?)",
            ("t", node_uuid, "content", content, content, "test"),
        )
        conn.commit()


def _revision_values(db, node_uuid: str) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (node_uuid,),
        ).fetchall()


def _attempt_surface(fence: Mock) -> None:
    """The attempt calls a replay makes on a real fence; release still lands on ``release``."""
    fence.lists_op.return_value = False
    fence.take_attempt_for_memory_replay.return_value = 1
    fence.read_purge_receipt_nodes.return_value = []

    def release_attempt(op_id, _attempt_id):
        fence.release(op_id)
        return ReleaseResult(released=["ns-1"])

    fence.release_attempt.side_effect = release_attempt


def _fence(adapter: FakeAdapter) -> Mock:
    adapter.backend = Mock()
    fence = Mock(spec=ErasureFenceRepository)
    adapter.backend.erasure_fence.return_value = fence
    fence.sealed_closure_uuids.return_value = set()
    fence.rederive_flagged_uuids.return_value = set()
    fence.read_purge_receipt.return_value = (set(), set())
    fence.seal_namespace.return_value = SealResult(namespace_keys=["ns-1"], sealed_epoch=5)
    _attempt_surface(fence)
    return fence


def _record(journal, op_id, *, graph_deleted=1, reasons=(), owner_token=None) -> None:
    assert journal.record_graph_step_finished(
        op_id,
        owner_token=owner_token or oo.process_owner_token(),
        graph_deleted=graph_deleted,
        bounds=BOUNDS,
        incomplete_reasons=list(reasons),
    )


def _unscrubbed_audit(adapter) -> None:
    """The merge-audit scrub meets one entry it cannot parse."""
    adapter.scrub_merge_audit_for_episodes = lambda *_a, **_k: {"merge_audits_unscrubbed": 1}


def _graph_step(journal, op_id):
    parsed = parse_graph_step_record(_row(journal, op_id)["erasure_graph_step"])
    return parsed


# --------------------------------------------------------------- counterexample (finding 1/3)


def test_recorded_namespace_replay_does_not_delete_again_and_spares_new_members(tmp_path):
    """A quarantined namespace erase whose graph step is recorded must not re-delete the partition."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))

    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["unfenced_inflight"])
    # A memory written after the original erase: a new member with sidecar text.
    _seed_revision(db, "new", "NEW MEMORY")

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    # The graph delete ran once (recorded) and must not run again.
    assert adapter.deleted_namespaces == []
    # The recorded reason keeps the outcome incomplete (finding 2) even though the graph was skipped.
    assert diag["reason"] == ERASED_INCOMPLETE
    assert "unfenced_inflight" in diag["incomplete_reasons"]
    # The new member's text survives: it is not a recorded subject.
    fence.seal_namespace.assert_not_called()


# --------------------------------------------------------------- unreadable record


def test_unreadable_record_on_namespace_replay_raises_without_delete_seal_or_release(tmp_path):
    """A journal read error is "unknown", never "not recorded": no delete, no seal, no release."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))

    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["unfenced_inflight"])
    row = coord.journal.get(op_id)

    def boom(op_id):
        raise sqlite3.OperationalError("database is locked")

    coord.journal.get = boom

    with pytest.raises(sqlite3.OperationalError):
        coord.replay_prepared_row(row, owner_token=oo.process_owner_token())

    assert adapter.deleted_namespaces == []
    fence.seal_namespace.assert_not_called()
    fence.release.assert_not_called()


# --------------------------------------------------------------- crash before the record


def test_crash_before_record_captures_records_then_deletes_and_purges(tmp_path):
    """A crash after the graph delete but before the record: replay captures, records, deletes, purges."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))

    op_id = _namespace_erasure_prepared(db)
    assert _graph_step(coord.journal, op_id) is None  # nothing recorded: the crash happened before the record
    _seed_revision(db, "new", "NEW MEMORY")

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token(), include_newer=True
    )

    assert adapter.deleted_namespaces == ["ns-1"]
    assert ("NODE_UUID", "new") in {
        (r["subject_type"], r["subject_value"]) for r in coord.subjects.fetch_subjects(op_id)
    }
    assert _revision_values(db, "new") == [(None, None)]
    assert outcome in ("REPLAYED", "SKIPPED")


# --------------------------------------------------------------- capture failure


def test_capture_failure_on_replay_aborts_without_delete_or_release(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])

    def boom(group_id, *, namespace=None):
        raise RuntimeError("graph unreachable")

    adapter.capture_namespace_uuids = boom
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    with pytest.raises(MembershipCaptureFailedError):
        coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token(), include_newer=True)

    assert adapter.deleted_namespaces == []
    assert _row(coord.journal, op_id)["state"] == "PREPARED"
    fence.release.assert_not_called()


# --------------------------------------------------------------- invariant B: order


def test_record_is_durable_before_the_fence_is_released(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    seen: dict = {}

    def on_release(op):
        seen["record"] = _graph_step(coord.journal, op)

    fence.release.side_effect = on_release
    op_id = _namespace_erasure_prepared(db)

    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    assert seen["record"] is not None
    assert seen["record"]["graph_deleted"] >= 1


# --------------------------------------------------------------- invariant D: release only when recorded


def test_replay_whose_graph_delete_raises_does_not_release_then_a_later_replay_does(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    def boom(group_id, *, namespace=None, attempt=None):
        raise RuntimeError("graph exploded")

    adapter.delete_namespace = boom
    with pytest.raises(RuntimeError):
        coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())
    fence.release.assert_not_called()
    assert _graph_step(coord.journal, op_id) is None

    adapter.delete_namespace = lambda group_id, *, namespace=None, attempt=None: 1
    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())
    fence.release.assert_called_once_with(op_id)


# --------------------------------------------------------------- reasons survive replay and SKIPPED


def test_recorded_reasons_survive_a_replay_that_skips_the_graph(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["twin_missing", "unknown_provenance"])

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert outcome == "REPLAYED"
    assert set(diag["incomplete_reasons"]) >= {"twin_missing", "unknown_provenance"}
    assert diag["reason"] == ERASED_INCOMPLETE


def test_recorded_reasons_appear_on_skipped(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["merge_audits_unscrubbed"])
    coord.subjects.mark_purged(op_id)

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert outcome == "SKIPPED"
    assert diag["incomplete_reasons"] == ["merge_audits_unscrubbed"]


# --------------------------------------------------------------- owner-bound record


def test_owner_mismatch_writes_no_record_and_does_not_release_the_fence(tmp_path):
    """A writer whose token no longer matches the row records nothing and must not release the fence."""
    db = tmp_path / "t.db"
    journal = GraphOperationsJournal(db_path=db)
    op_id = uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|owned",
        op_id=op_id,
    )

    with pytest.raises(StaleTransitionError):
        journal.record_graph_step_finished(
            op_id,
            owner_token=oo.new_claim_token(),
            graph_deleted=1,
            bounds=BOUNDS,
            incomplete_reasons=[],
        )

    assert _graph_step(journal, op_id) is None


def _subjects_for_first_attempt(coord, op_id):
    """The purge subject set for a prepared row (kept tiny; no namespace membership needed)."""
    node_uuids = {
        str(r["subject_value"])
        for r in coord.subjects.fetch_subjects(op_id, unpurged_only=True)
        if r["subject_type"] == "NODE_UUID"
    }
    return _subjects_for_uuids(node_uuids)


def test_record_write_failure_on_first_attempt_leaves_the_fence_held(tmp_path):
    """A record write that raises on the FIRST attempt (owner mismatch) must not release the fence."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    with pytest.raises(StaleTransitionError):
        coord._erase_and_verify(
            op_id=op_id,
            owner_token=oo.new_claim_token(),
            purge=_subjects_for_first_attempt(coord, op_id),
            delete_graph=lambda op, closure: 1,
            seal=lambda op: None,
        )

    assert _graph_step(coord.journal, op_id) is None
    fence.release.assert_not_called()


# --------------------------------------------------------------- memory replay


def test_memory_replay_deletes_again_and_keeps_first_run_reasons(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter).lists_op.return_value = True  # still held: the delete is repeated
    subjects = ErasureSubjectStore(db_path=db)
    coord = _real_coordinator(db, adapter, subjects)
    op_id = _memory_erasure_prepared(db, subjects)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["twin_missing"])
    _seed_revision(db, "m-1", "TEXT")

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert adapter.deleted_nodes == ["m-1"]
    assert outcome == "REPLAYED"
    assert "twin_missing" in diag["incomplete_reasons"]
    assert all(v == (None, None) for v in _revision_values(db, "m-1"))


def test_memory_replay_reports_a_reason_seeded_and_derived_again_only_once(tmp_path):
    """A reason the record seeded AND this replay derived again is reported once, order kept."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter)
    subjects = ErasureSubjectStore(db_path=db)
    coord = _real_coordinator(db, adapter, subjects)
    op_id = _memory_erasure_prepared(db, subjects)
    _record(coord.journal, op_id, graph_deleted=1, reasons=["merge_audits_unscrubbed"])
    _seed_revision(db, "m-1", "TEXT")
    # The replay's own scrub meets the same unparseable audit entry again.
    _unscrubbed_audit(adapter)

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert outcome == "REPLAYED"
    assert diag["incomplete_reasons"].count("merge_audits_unscrubbed") == 1
    assert diag["incomplete_reasons"] == list(dict.fromkeys(diag["incomplete_reasons"]))


def test_replay_with_nothing_left_to_delete_still_reports_its_incomplete_reasons(
    tmp_path,
):
    """Nothing touched on the replay is not "complete" while the record says text may remain."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter)
    subjects = ErasureSubjectStore(db_path=db)
    coord = _real_coordinator(db, adapter, subjects)
    op_id = _memory_erasure_prepared(db, subjects)
    adapter.delete_memory = lambda node_uuid: False
    _unscrubbed_audit(adapter)

    _outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert _graph_step(coord.journal, op_id)["incomplete_reasons"] == ["merge_audits_unscrubbed"]
    assert diag["reason"] == ERASED_INCOMPLETE
    assert "merge_audits_unscrubbed" in diag["incomplete_reasons"]


# --------------------------------------------------------------- migration and parsing


def test_old_database_without_the_column_is_migrated_and_reads_as_not_recorded(tmp_path):
    db = tmp_path / "old.db"
    # Build the real schema, then remove the new column to emulate an older sidecar.
    GraphOperationsJournal(db_path=db).prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|old",
        op_id="old-op",
    )
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE graph_operations DROP COLUMN erasure_graph_step")
        conn.commit()

    journal = GraphOperationsJournal(db_path=db)
    row = journal.get("old-op")

    assert "erasure_graph_step" in row
    assert row["erasure_graph_step"] is None
    assert parse_graph_step_record(row["erasure_graph_step"]) is None


def test_closed_reason_set_is_enforced(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    op_id = uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|x",
        op_id=op_id,
    )

    with pytest.raises(GraphOperationError):
        journal.record_graph_step_finished(
            op_id,
            owner_token=oo.process_owner_token(),
            graph_deleted=1,
            bounds=BOUNDS,
            incomplete_reasons=["not_a_real_reason"],
        )

    assert _graph_step(journal, op_id) is None
    assert GRAPH_STEP_REASONS  # the closed set is non-empty and fixed


def test_unparseable_record_is_damaged_not_absent(tmp_path):
    db = tmp_path / "t.db"
    journal = GraphOperationsJournal(db_path=db)
    op_id = uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|y",
        op_id=op_id,
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = ?",
            ("{not json", op_id),
        )
        conn.commit()

    with pytest.raises(InvalidGraphStepRecordError):
        parse_graph_step_record(_row(journal, op_id)["erasure_graph_step"])


def test_record_merge_keeps_first_finished_at_and_unions_reasons(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    op_id = uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|z",
        op_id=op_id,
    )
    journal.record_graph_step_finished(
        op_id,
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds=BOUNDS,
        incomplete_reasons=["twin_missing"],
    )
    first = _graph_step(journal, op_id)
    journal.record_graph_step_finished(
        op_id,
        owner_token=oo.process_owner_token(),
        graph_deleted=3,
        bounds=BOUNDS,
        incomplete_reasons=["unknown_provenance", "twin_missing"],
    )
    merged = _graph_step(journal, op_id)

    assert merged["finished_at"] == first["finished_at"]
    assert merged["graph_deleted"] == 3
    assert merged["incomplete_reasons"] == ["twin_missing", "unknown_provenance"]


# --------------------------------------------------------------- read-only status method


def test_namespace_graph_step_status_reports_unrecorded_members(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    assert coord.namespace_graph_step_status(op_id) == (False, 1)

    _record(coord.journal, op_id)
    assert coord.namespace_graph_step_status(op_id) == (True, 0)

    assert coord.namespace_graph_step_status("missing") == (None, None)


def test_namespace_graph_step_status_none_when_membership_unreadable(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])

    def boom(group_id, *, namespace=None):
        raise RuntimeError("graph unreachable")

    adapter.capture_namespace_uuids = boom
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    assert coord.namespace_graph_step_status(op_id) == (False, None)


# --------------------------------------------------------------- frozen purge bounds


def _prepared_journal(tmp_path, op_id: str) -> GraphOperationsJournal:
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key=f"erase|{op_id}",
        op_id=op_id,
    )
    return journal


def test_record_without_bounds_is_damaged_not_absent(tmp_path):
    db = tmp_path / "t.db"
    journal = GraphOperationsJournal(db_path=db)
    op_id = uuid.uuid4().hex
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|nb",
        op_id=op_id,
    )
    # No released writer stores a record without a "bounds" key.
    legacy = json.dumps(
        {"finished_at": "t", "graph_deleted": 1, "incomplete_reasons": []},
        sort_keys=True,
        separators=(",", ":"),
    )
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = ?",
            (legacy, op_id),
        )
        conn.commit()

    with pytest.raises(InvalidGraphStepRecordError):
        parse_graph_step_record(_row(journal, op_id)["erasure_graph_step"])


def test_bad_bounds_rejected_on_write(tmp_path):
    journal = _prepared_journal(tmp_path, "bad-bounds")

    for bad in (
        {"ids": {}, "sealed_epoch": -1},
        {"ids": {}, "sealed_epoch": True},
        {"ids": {"merge_audit": -1}, "sealed_epoch": 0},
        {"ids": {"merge_audit": True}, "sealed_epoch": 0},
        {"ids": {"not_a_known_table": 0}, "sealed_epoch": 0},
        {"ids": {"Merge_Audit": 0}, "sealed_epoch": 0},
    ):
        with pytest.raises(GraphOperationError):
            journal.record_graph_step_finished(
                "bad-bounds",
                owner_token=oo.process_owner_token(),
                graph_deleted=1,
                bounds=bad,
                incomplete_reasons=[],
            )

    assert _graph_step(journal, "bad-bounds") is None


def test_second_write_with_different_bounds_keeps_the_first_bounds(tmp_path):
    journal = _prepared_journal(tmp_path, "frozen-bounds")
    first_bounds = {"ids": {"merge_audit": 7}, "sealed_epoch": 5}
    second_bounds = {"ids": {"merge_audit": 99}, "sealed_epoch": 42}

    journal.record_graph_step_finished(
        "frozen-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds=first_bounds,
        incomplete_reasons=[],
    )
    journal.record_graph_step_finished(
        "frozen-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=2,
        bounds=second_bounds,
        incomplete_reasons=[],
    )
    stored = _graph_step(journal, "frozen-bounds")

    assert stored["bounds"] == first_bounds  # frozen, never advanced


def test_stored_bounds_identical_after_a_merge(tmp_path):
    journal = _prepared_journal(tmp_path, "merge-bounds")
    bounds = {"ids": {"merge_audit": 3, "recall_query_log": 0}, "sealed_epoch": 11}

    journal.record_graph_step_finished(
        "merge-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds=bounds,
        incomplete_reasons=["twin_missing"],
    )
    first = _graph_step(journal, "merge-bounds")["bounds"]
    journal.record_graph_step_finished(
        "merge-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=5,
        bounds=bounds,
        incomplete_reasons=["unknown_provenance"],
    )
    merged = _graph_step(journal, "merge-bounds")["bounds"]

    assert merged == first
    assert merged == bounds


def test_bounds_contain_only_ints_and_table_names(tmp_path):
    journal = _prepared_journal(tmp_path, "shape-bounds")
    journal.record_graph_step_finished(
        "shape-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds={"ids": {"merge_audit": 2}, "sealed_epoch": 4},
        incomplete_reasons=[],
    )
    stored = _graph_step(journal, "shape-bounds")
    ids = stored["bounds"]["ids"]

    assert set(stored["bounds"]) == {"ids", "sealed_epoch"}
    assert isinstance(stored["bounds"]["sealed_epoch"], int) and not isinstance(
        stored["bounds"]["sealed_epoch"], bool
    )
    for table, bound in ids.items():
        assert isinstance(table, str)
        assert isinstance(bound, int) and not isinstance(bound, bool)


def test_bounds_from_record_round_trips_to_namespace_bounds(tmp_path):
    journal = _prepared_journal(tmp_path, "helper-bounds")
    journal.record_graph_step_finished(
        "helper-bounds",
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds={"ids": {"merge_audit": 8}, "sealed_epoch": 6},
        incomplete_reasons=[],
    )
    parsed = _graph_step(journal, "helper-bounds")
    nb = bounds_from_record(parsed)

    assert nb.id_bounds == {"merge_audit": 8}
    assert nb.sealed_epoch == 6


def test_memory_graph_step_status_is_zero_members(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter)
    subjects = ErasureSubjectStore(db_path=db)
    coord = _real_coordinator(db, adapter, subjects)
    op_id = _memory_erasure_prepared(db, subjects)

    assert coord.namespace_graph_step_status(op_id) == (False, 0)


# --------------------------------------------------------------- frozen bounds in the coordinator


def _seed_recall_lab_run(db, namespace: str, query: str = "secret query") -> int:
    """A namespace-keyed content row: recall_lab_runs.query is purged by namespace."""
    with sqlite3.connect(db) as conn:
        cur = conn.execute(
            "INSERT INTO recall_lab_runs "
            "(recorded_at, query, preset, namespace, judge_enabled, tied_ids_json, "
            " arms_json, request_json, result_json) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            ("t", query, "p", namespace, 0, "[]", "[]", "{}", "{}"),
        )
        conn.commit()
        return int(cur.lastrowid)


def _recall_lab_query(db, row_id: int):
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT query FROM recall_lab_runs WHERE id = ?", (row_id,)
        ).fetchone()
    return None if row is None else row[0]


def test_row_written_after_the_boundary_survives_and_commits(tmp_path):
    """A namespace-keyed row written after the frozen boundary is neither purged nor counted.

    The boundary is captured at the seal, before the fence releases. Traffic that lands between
    the release and the purge belongs to a namespace write the erase never sealed, so it must
    survive and the erase must still commit.
    """
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    late_row: dict = {}

    def on_release(op):
        # After capture, before the purge: a fresh post-boundary row for the same namespace.
        late_row["id"] = _seed_recall_lab_run(db, "ns-1", "LATE TRAFFIC")

    fence.release.side_effect = on_release

    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    # The post-boundary row survives and is not residue.
    assert _recall_lab_query(db, late_row["id"]) == "LATE TRAFFIC"
    assert diag["reason"] != "residual_content_after_purge"
    assert outcome in ("REPLAYED", "SKIPPED")
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"


def test_row_written_before_the_boundary_is_blanked(tmp_path):
    """A namespace-keyed row that existed at the seal is blanked by the bounded purge."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    early_id = _seed_recall_lab_run(db, "ns-1", "EARLY SECRET")

    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    blanked = _recall_lab_query(db, early_id)
    assert blanked is None or is_erased_marker(blanked)  # blanked, never the secret text
    assert blanked != "EARLY SECRET"


def test_observation_stored_above_the_seal_epoch_before_the_seal_is_blanked(tmp_path):
    """A reset graph restarts its epoch below rows the sidecar kept; they are still purged."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)  # seals at epoch 5
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    with sqlite3.connect(db) as conn:
        for digest, namespace, epoch in (("a" * 64, "ns-1", 9), ("b" * 64, "ns-2", 40)):
            conn.execute(
                "INSERT INTO graphiti_observations (observation_sha256, namespace, schema_id, "
                "gate_epoch, payload, created_at) VALUES (?, ?, 's', ?, ?, 't')",
                (digest, namespace, epoch, b"OLD SECRET"),
            )

    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    # Another namespace's higher epoch does not widen this erase's boundary.
    assert _graph_step(coord.journal, op_id)["bounds"]["sealed_epoch"] == 9
    with sqlite3.connect(db) as conn:
        left = conn.execute(
            "SELECT observation_sha256 FROM graphiti_observations WHERE payload IS NOT NULL"
        ).fetchall()
    assert left == [("b" * 64,)]


def test_stored_bounds_are_identical_before_and_after_the_purge(tmp_path):
    """The record's frozen bounds are read back, never rewritten, by the purge."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _seed_recall_lab_run(db, "ns-1")

    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    stored = _graph_step(coord.journal, op_id)["bounds"]
    assert stored["ids"]["recall_lab_runs"] == 1  # captured MAX(id) at the seal
    assert stored["sealed_epoch"] == 5  # the seal's epoch
    # A second read is identical: nothing advanced the boundary.
    assert _graph_step(coord.journal, op_id)["bounds"] == stored


def test_skipped_graph_replay_uses_the_stored_frozen_bounds(tmp_path):
    """A replay that skips the graph still purges against the record's FROZEN bounds.

    The record was written with a boundary; a row that lands after it belongs to later traffic and
    must not be reached, even though a fresh capture during the replay would have included it.
    """
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    early_id = _seed_recall_lab_run(db, "ns-1", "EARLY SECRET")
    # Freeze the boundary at the early row (id 1); the recorded bounds must stay here across replay.
    coord.journal.record_graph_step_finished(
        op_id,
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds={"ids": {"recall_lab_runs": early_id}, "sealed_epoch": 5},
        incomplete_reasons=[],
    )
    late_id = _seed_recall_lab_run(db, "ns-1", "LATE TRAFFIC")

    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    stored = _graph_step(coord.journal, op_id)["bounds"]
    assert stored["ids"]["recall_lab_runs"] == early_id  # never advanced past the frozen record
    blanked = _recall_lab_query(db, early_id)
    assert blanked is None or is_erased_marker(blanked)
    assert _recall_lab_query(db, late_id) == "LATE TRAFFIC"  # post-boundary row survives


def test_drain_timeout_leaves_no_record_and_the_fence_unreleased(tmp_path, monkeypatch):
    """A pre-record drain timeout takes the except path: no record, fence still held."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)

    from menhir.infrastructure.telemetry import async_writer as _aw

    def boom(self, timeout_s):
        raise TimeoutError("telemetry write queue did not drain")

    monkeypatch.setattr(_aw.TelemetryWriter, "drain_strict", boom)

    with pytest.raises(TimeoutError):
        coord._erase_and_verify(
            op_id=op_id,
            owner_token=oo.process_owner_token(),
            purge=_subjects_for_first_attempt(coord, op_id),
            delete_graph=lambda op, closure: 1,
            seal=lambda op: None,
        )

    assert _graph_step(coord.journal, op_id) is None
    fence.release.assert_not_called()


# --------------------------------------------------------------- damaged record


#: Stored values that are present but cannot be read as a record.
DAMAGED = {
    "bad_json": "{not json",
    "empty": "",
    "no_bounds": json.dumps({"finished_at": "t", "graph_deleted": 1, "incomplete_reasons": []}),
    "too_deep": "[" * 100_000,
    "bound_too_large": json.dumps(
        {
            "finished_at": "t",
            "graph_deleted": 1,
            "incomplete_reasons": [],
            "bounds": {"ids": {}, "sealed_epoch": 2**63},
        }
    ),
}
damaged_records = pytest.mark.parametrize("raw", list(DAMAGED.values()), ids=list(DAMAGED))


def _damaged_namespace_erase(tmp_path, raw):
    """A PREPARED namespace erase whose stored record is damaged, with a memory stored since."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1", "new"])
    fence = _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _set_graph_step(coord.journal, op_id, raw)
    return coord, adapter, fence, op_id


def _complete(coord, op_id, **kwargs):
    return ops.complete_erasure(
        coord.journal, {"EXPLICIT_ERASURE": coord}, op_id, by="alice", **kwargs
    )


@damaged_records
def test_damaged_record_quarantines_a_live_replay_without_touching_the_graph(tmp_path, raw):
    """A damaged record means "unknown": deleting again could remove memories stored since."""
    coord, adapter, fence, op_id = _damaged_namespace_erase(tmp_path, raw)

    assert coord.classify_prepared_row(coord.journal.get(op_id))[0] == WOULD_NEEDS_REVIEW
    outcome, diag = coord.replay_prepared_row(
        coord.journal.get(op_id), owner_token=oo.process_owner_token()
    )

    assert outcome == DRIFTED
    assert "damaged" in diag["observed_error"]
    assert adapter.deleted_namespaces == [] and adapter.deleted_nodes == []
    fence.seal_namespace.assert_not_called()
    fence.release.assert_not_called()
    row = _row(coord.journal, op_id)
    assert row["state"] == "NEEDS_REVIEW"
    assert row["erasure_graph_step"] == raw
    assert coord.subjects.count_unpurged(op_id) == 2


@damaged_records
def test_damaged_record_is_not_overwritten_unless_asked(tmp_path, raw):
    journal = _prepared_journal(tmp_path, "damaged")
    _set_graph_step(journal, "damaged", raw)

    with pytest.raises(InvalidGraphStepRecordError):
        _record(journal, "damaged")
    assert _row(journal, "damaged")["erasure_graph_step"] == raw

    assert journal.record_graph_step_finished(
        "damaged",
        owner_token=oo.process_owner_token(),
        graph_deleted=2,
        bounds=BOUNDS,
        incomplete_reasons=[RECORD_INVALID_REASON],
        replace_invalid=True,
    )
    assert _graph_step(journal, "damaged")["incomplete_reasons"] == [RECORD_INVALID_REASON]


def test_operator_finishes_a_damaged_namespace_erase_only_with_include_newer(tmp_path):
    coord, adapter, fence, op_id = _damaged_namespace_erase(tmp_path, DAMAGED["bad_json"])
    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    dry = _complete(coord, op_id)
    assert dry["outcome"] == WOULD_NEEDS_REVIEW and dry["graph_step_finished"] is False
    assert dry["unrecorded_members"] == 1
    assert "record is damaged" in dry["warning"] and "--include-newer" in dry["warning"]

    assert _complete(coord, op_id, apply=True)["refused"]
    assert adapter.deleted_namespaces == []
    assert _row(coord.journal, op_id)["state"] == "NEEDS_REVIEW"

    res = _complete(coord, op_id, apply=True, include_newer=True)
    assert adapter.deleted_namespaces == ["ns-1"]
    fence.release.assert_called_once_with(op_id)
    assert res["row_closed"] is True
    assert res["ok"] is False and res["complete"] is False
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"
    assert RECORD_INVALID_REASON in _graph_step(coord.journal, op_id)["incomplete_reasons"]


def test_operator_finishes_a_damaged_memory_erase_without_the_flag(tmp_path):
    """A memory erase repeats its delete by id, so nothing newer is at risk."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter()
    _fence(adapter).seal_memory.return_value = SealResult(closure_uuids=["m-1"])
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _memory_erasure_prepared(db, coord.subjects)
    _set_graph_step(coord.journal, op_id, DAMAGED["bad_json"])
    coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())
    assert _row(coord.journal, op_id)["state"] == "NEEDS_REVIEW"
    assert adapter.deleted_nodes == []

    res = _complete(coord, op_id, apply=True)

    assert adapter.deleted_nodes == ["m-1"]
    assert res["row_closed"] is True and res["complete"] is False
    assert RECORD_INVALID_REASON in _graph_step(coord.journal, op_id)["incomplete_reasons"]


# --------------------------------------------------------------- checks after the purge


_CENSUS = "menhir.services.erasure_coordinator.count_unaddressable_content"


def _killed_after_purge(tmp_path, *, by_operator=False):
    """An erase whose process dies after its subjects are marked purged, before the checks ran."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id)
    if by_operator:
        coord.journal.mark_needs_review(
            op_id, observed_error="x", owner_token=oo.process_owner_token()
        )
    with patch(_CENSUS, side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        if by_operator:
            _complete(coord, op_id, apply=True)
        else:
            coord.replay_prepared_row(
                coord.journal.get(op_id), owner_token=oo.process_owner_token()
            )
    assert coord.subjects.count_unpurged(op_id) == 0
    assert _row(coord.journal, op_id)["state"] == ("NEEDS_REVIEW" if by_operator else "PREPARED")
    return coord, op_id


def _census_result(found):
    return {"return_value": found} if isinstance(found, dict) else {"side_effect": found}


@pytest.mark.parametrize(
    ("found", "wal_ok", "reasons"),
    [
        ({}, True, []),
        ({"mcp_events.input_json": 1}, True, ["unaddressable_content"]),
        (RuntimeError("locked"), True, ["unaddressable_census_failed"]),
        ({}, False, ["wal_checkpoint_incomplete"]),
    ],
    ids=["clean", "stranded", "census_failed", "wal_busy"],
)
def test_replay_after_a_finished_purge_repeats_the_final_checks(tmp_path, found, wal_ok, reasons):
    """Subjects marked purged do not prove that the checks after the purge ran."""
    coord, op_id = _killed_after_purge(tmp_path)

    with (
        patch(_CENSUS, **_census_result(found)) as census,
        patch.object(coord, "_checkpoint_wal", return_value=wal_ok) as checkpoint,
        patch("menhir.infrastructure.graphiti_observation_store.drop_purged") as drop,
    ):
        outcome, diag = coord.replay_prepared_row(
            coord.journal.get(op_id), owner_token=oo.process_owner_token()
        )

    census.assert_called_once()
    checkpoint.assert_called_once_with(op_id)
    drop.assert_called_once()
    assert outcome == SKIPPED
    assert diag.get("incomplete_reasons", []) == reasons
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"


@pytest.mark.parametrize("stranded", [{}, {"mcp_events.input_json": 1}], ids=["clean", "stranded"])
def test_operator_retry_after_a_finished_purge_reports_what_the_checks_find(tmp_path, stranded):
    coord, op_id = _killed_after_purge(tmp_path, by_operator=True)

    with (
        patch(_CENSUS, return_value=stranded),
        patch.object(coord, "_checkpoint_wal", return_value=True),
    ):
        res = _complete(coord, op_id, apply=True)

    assert res["outcome"] == SKIPPED
    assert res["ok"] is res["complete"] is (not stranded)
    assert _row(coord.journal, op_id)["state"] == "COMMITTED"


def test_interrupt_during_the_repeated_checks_leaves_the_row_open(tmp_path):
    """The repeated checks run before the commit, so a second crash cannot skip them either."""
    coord, op_id = _killed_after_purge(tmp_path)

    with patch(_CENSUS, side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        coord.replay_prepared_row(coord.journal.get(op_id), owner_token=oo.process_owner_token())

    assert _row(coord.journal, op_id)["state"] == "PREPARED"


def test_retry_does_not_count_the_failed_attempts_own_error_text(tmp_path):
    """Real census: the error stored when the commit failed is not leftover content."""
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    op_id = _namespace_erasure_prepared(db)
    _record(coord.journal, op_id)
    coord.journal.mark_needs_review(op_id, observed_error="x", owner_token=oo.process_owner_token())
    with patch.object(
        coord.journal, "mark_committed", side_effect=sqlite3.OperationalError("database is locked")
    ):
        assert _complete(coord, op_id, apply=True)["ok"] is False
    assert coord.subjects.count_unpurged(op_id) == 0
    assert "OperationalError" in _row(coord.journal, op_id)["last_error"]

    res = _complete(coord, op_id, apply=True)

    assert res["outcome"] == SKIPPED
    assert res["ok"] is True and res["complete"] is True
    assert _row(coord.journal, op_id)["last_error"] is None


def test_replay_of_a_purged_row_another_owner_holds_or_finished(tmp_path):
    """A lost claim never commits; it is reported as stale only once the row is committed."""
    coord, op_id = _killed_after_purge(tmp_path)
    row = coord.journal.get(op_id)

    with patch(_CENSUS) as census, pytest.raises(SagaOwnershipLost):
        coord.replay_prepared_row(row, owner_token="someone-else")
    census.assert_not_called()
    assert _row(coord.journal, op_id)["state"] == "PREPARED"

    coord.journal.mark_committed(op_id, owner_token=oo.process_owner_token())
    assert coord.replay_prepared_row(row, owner_token="someone-else")[0] == STALE
