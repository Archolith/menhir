"""An EXPLICIT_ERASURE row whose request_json is not valid UTF-8 is a damaged request.

Real SQLite journals under ``tmp_path``; one automatic-retry case reuses the existing retry rig.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import UNDECODABLE_RECORD_TEXT
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_transitions import ESCALATED
from menhir.services import erasure_ended_mark, saga_operator as ops
from tests.test_erasure_retry_job import REMOTE, _Rig

pytestmark = [pytest.mark.unit]

_OWNER = "remote-owner"
_NEW = "new-owner-token"


@pytest.fixture(autouse=True)
def _clear_pending_marks():
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()
    yield
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _prepare_erasure(
    journal,
    *,
    op_id="op-1",
    request_json='{"targets": ["m-1"]}',
    target_uuid="m-1",
    target_key=None,
):
    return journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=request_json,
        target_uuid=target_uuid,
        target_key=target_key,
        op_id=op_id,
        owner_token=_OWNER,
    )


def _sql(journal, statement, *params):
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(statement, params)
        conn.commit()


def _set_request(journal, op_id, raw):
    if isinstance(raw, bytes):
        _sql(journal, "UPDATE graph_operations SET request_json = CAST(? AS TEXT) "
             "WHERE op_id = ?", raw, op_id)
    else:
        _sql(journal, "UPDATE graph_operations SET request_json = ? WHERE op_id = ?", raw, op_id)


def _quarantine(journal, op_id):
    journal.mark_needs_review(op_id, owner_token=_OWNER, observed_error="damaged request")


def _locks(journal, op_id):
    with sqlite3.connect(journal.db_path) as conn:
        rows = conn.execute(
            "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
        ).fetchall()
    return {row[0] for row in rows}


def _add_lock(journal, entity_uuid, op_id):
    _sql(
        journal,
        "INSERT INTO graph_operation_locks "
        "(entity_uuid, op_id, operation_kind, created_at) VALUES (?, ?, ?, ?)",
        entity_uuid,
        op_id,
        "EXPLICIT_ERASURE",
        "2026-01-01T00:00:00+00:00",
    )


def test_journal_get_returns_the_sentinel_for_an_undecodable_erasure_request(journal):
    op_id = _prepare_erasure(journal)
    raw = b"\xffSECRET"
    _set_request(journal, op_id, raw)

    row = journal.get(op_id)

    assert row is not None
    assert row["request_json"] == UNDECODABLE_RECORD_TEXT
    assert raw not in str(row).encode()
    assert "SECRET" not in str(row)


def test_journal_get_still_raises_for_an_undecodable_non_erasure_request(journal):
    op_id = journal.prepare(
        operation_kind="ENTITY_DELETE",
        request_json=json.dumps({"targets": ["m-1"]}),
        target_uuid="m-1",
        target_key="delete|m-1",
        owner_token=_OWNER,
        erasure_watermark=journal.read_erasure_watermark(),
    )
    _set_request(journal, op_id, b"\xff")

    with pytest.raises(GraphOperationError):
        journal.get(op_id)


@pytest.mark.parametrize("abandoned", [False, True], ids=["marked-ended", "abandoned"])
def test_automatic_retry_moves_a_damaged_erasure_to_needs_review(tmp_path, abandoned):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    if abandoned:
        rig.unmark(REMOTE, abandoned=True)
    else:
        rig.due()
    rig.sql("UPDATE graph_operations SET request_json = CAST(X'FF' AS TEXT)")

    out = rig.job()

    assert out["needs_review"] == [op_id]
    assert out["unclaimed"] == 0
    assert rig.rows() == [(op_id, "NEEDS_REVIEW")]


_DAMAGE_REQUESTS = [
    b"\xff",
    "{not json",
    "[1, 2]",
    '{"targets": []}',
    '{"targets": ["other"]}',
    '{"targets": ["m-1", 3]}',
    '{"targets": ""}',
]


@pytest.mark.parametrize(
    "damaged",
    _DAMAGE_REQUESTS,
    ids=["undecodable", "bad_json", "not_object", "empty_targets", "target_missing",
         "non_string_target", "targets_not_list"],
)
def test_reopen_damaged_memory_uses_subjects_and_held_locks(tmp_path, damaged):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal, request_json='{"targets": ["m-1", "m-old"]}')
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    subjects.record_subjects(op_id, [("NODE_UUID", "m-1"), ("NODE_UUID", "m-3")])
    _sql(journal, "DELETE FROM graph_operation_locks WHERE op_id = ?", op_id)
    _add_lock(journal, "entity-extra", op_id)
    _quarantine(journal, op_id)
    _set_request(journal, op_id, damaged)

    assert journal.reopen_quarantined_erasure(
        op_id, owner_token=_NEW, operator="alice"
    ) is True

    assert journal.get(op_id)["state"] == "PREPARED"
    assert _locks(journal, op_id) == {"m-1", "m-3", "entity-extra"}


def test_reopen_damaged_memory_refused_when_another_op_holds_a_participant(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal)
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    subjects.record_subjects(op_id, [("NODE_UUID", "m-1"), ("NODE_UUID", "m-3")])
    _sql(journal, "DELETE FROM graph_operation_locks WHERE op_id = ?", op_id)
    _add_lock(journal, "m-3", "other-op")
    _quarantine(journal, op_id)
    _set_request(journal, op_id, b"\xff")

    assert journal.reopen_quarantined_erasure(
        op_id, owner_token=_NEW, operator="alice"
    ) is False

    assert journal.get(op_id)["state"] == "NEEDS_REVIEW"
    assert _locks(journal, op_id) == set()
    assert _locks(journal, "other-op") == {"m-3"}


def test_reopen_damaged_namespace_takes_no_participants(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(
        journal,
        request_json='{"targets": [], "namespace": "team"}',
        target_uuid=None,
        target_key="erasure:namespace:team",
    )
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    subjects.record_subjects(op_id, [("NAMESPACE", "team"), ("NODE_UUID", "m-9")])
    _add_lock(journal, "m-9", "other-op")
    _quarantine(journal, op_id)
    _set_request(journal, op_id, b"\xff")

    assert journal.reopen_quarantined_erasure(
        op_id, owner_token=_NEW, operator="alice"
    ) is True

    assert journal.get(op_id)["state"] == "PREPARED"
    assert _locks(journal, op_id) == set()
    assert _locks(journal, "other-op") == {"m-9"}


@pytest.mark.parametrize("to_state", ["FAILED", "REVERSED", "PREPARED"])
def test_clear_needs_review_still_refuses_undecodable_erasure_terminal_targets(tmp_path, to_state):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal)
    _quarantine(journal, op_id)
    _set_request(journal, op_id, b"\xff")

    with pytest.raises(GraphOperationError):
        journal.clear_needs_review(op_id, to_state=to_state, operator="alice")

    assert journal.get(op_id)["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "{not json",
        json.dumps({"finished_at": "2026-01-01T00:00:00+00:00"}),
    ],
    ids=["no_record", "bad_json", "no_bounds"],
)
def test_clear_needs_review_still_refuses_committed_without_valid_graph_step(
    tmp_path, raw
):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal)
    _quarantine(journal, op_id)
    _set_request(journal, op_id, b"\xff")
    if raw is not None:
        _sql(journal, "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = ?",
             raw, op_id)

    with pytest.raises(GraphOperationError) as caught:
        journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")

    assert "menhir saga complete-erasure" in str(caught.value)
    assert journal.get(op_id)["state"] == "NEEDS_REVIEW"


def test_clear_needs_review_allows_committed_with_valid_graph_step_on_damaged_row(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal)
    _quarantine(journal, op_id)
    _set_request(journal, op_id, b"\xff")
    record = json.dumps(
        {
            "finished_at": "2026-01-01T00:00:00+00:00",
            "graph_deleted": 1,
            "incomplete_reasons": [],
            "bounds": {"ids": {"merge_audit": 1}, "sealed_epoch": 1},
        }
    )
    _sql(journal, "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = ?",
         record, op_id)

    journal.clear_needs_review(op_id, to_state="COMMITTED", operator="alice")

    assert journal.get(op_id)["state"] == "COMMITTED"


def test_second_journal_opens_and_the_retry_job_quarantines_a_damaged_erasure(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("memory")
    rig.due()
    first = rig.coord.journal
    held = _locks(first, op_id)
    assert held
    rig.sql(
        "UPDATE graph_operations SET request_json = CAST(? AS TEXT) WHERE op_id = ?",
        b"\xffSECRET",
        op_id,
    )

    second = GraphOperationsJournal(db_path=rig.db)
    assert second.get(op_id)["state"] == "PREPARED"
    other = second.prepare(
        operation_kind="ENTITY_DELETE",
        request_json=json.dumps({"targets": ["other"]}),
        target_key=None,
        owner_token=_OWNER,
        erasure_watermark=second.read_erasure_watermark(),
    )
    assert second.get(other)["state"] == "PREPARED"

    rig.coord.journal = second
    out = rig.job()

    assert out["needs_review"] == [op_id]
    assert second.get(op_id)["state"] == "NEEDS_REVIEW"
    assert _locks(second, op_id) == held


def test_escalation_of_a_damaged_memory_erasure_keeps_its_locks(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal, request_json='{"targets": ["m-1", "m-old"]}')
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    subjects.record_subjects(op_id, [("NODE_UUID", "m-1"), ("NODE_UUID", "m-3")])
    journal.mark_failed(op_id, owner_token=_OWNER, reason="abstained")
    assert _locks(journal, op_id) == set()
    _add_lock(journal, "entity-extra", op_id)
    _set_request(journal, op_id, b"\xffSECRET")

    second = GraphOperationsJournal(db_path=journal.db_path)
    assert second.get(op_id)["state"] == "FAILED"

    assert second.escalate_after_refused_commit(
        op_id, owner_token=_OWNER, observed_error="landed after FAILED"
    ) == ESCALATED

    assert second.get(op_id)["state"] == "NEEDS_REVIEW"
    assert _locks(second, op_id) == {"m-1", "m-3", "entity-extra"}


def test_escalation_of_a_damaged_namespace_erasure_takes_no_participants(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(
        journal,
        request_json='{"targets": [], "namespace": "team"}',
        target_uuid=None,
        target_key="erasure:namespace:team",
    )
    journal.mark_failed(op_id, owner_token=_OWNER, reason="abstained")
    _set_request(journal, op_id, b"\xffSECRET")

    second = GraphOperationsJournal(db_path=journal.db_path)

    assert second.escalate_after_refused_commit(
        op_id, owner_token=_OWNER, observed_error="landed after FAILED"
    ) == ESCALATED

    assert second.get(op_id)["state"] == "NEEDS_REVIEW"
    assert _locks(second, op_id) == set()


def test_escalation_still_refuses_an_undecodable_non_erasure_request(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = journal.prepare(
        operation_kind="ENTITY_DELETE",
        request_json=json.dumps({"targets": ["m-1"]}),
        target_key="delete|m-1",
        owner_token=_OWNER,
        erasure_watermark=journal.read_erasure_watermark(),
    )
    journal.mark_failed(op_id, owner_token=_OWNER, reason="abstained")
    _set_request(journal, op_id, b"\xffSECRET")
    second = GraphOperationsJournal(db_path=journal.db_path)

    with pytest.raises(GraphOperationError) as caught:
        second.escalate_after_refused_commit(
            op_id, owner_token=_OWNER, observed_error="landed"
        )

    assert "column 'request_json'" in str(caught.value)
    assert "SECRET" not in str(caught.value)
    with sqlite3.connect(journal.db_path) as conn:
        state = conn.execute(
            "SELECT state FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()[0]
    assert state == "FAILED"


def _lock_rows(journal):
    with sqlite3.connect(journal.db_path) as conn:
        rows = conn.execute("SELECT entity_uuid, op_id FROM graph_operation_locks").fetchall()
    return {(entity_uuid, op_id) for entity_uuid, op_id in rows}


# The crashed memory erase of ``_Rig``: one node, no twins, so its only participant is the node.
_MEMORY = "root"
_DEEP_NESTED = "[" * 100000 + "]" * 100000
_SURROGATE = "\\ud800"  # the JSON escape for a lone surrogate, in the stored text

_DAMAGED_SHAPES = [
    '{"targets": 5}',
    '{"targets": true}',
    '{"targets": "m-1"}',
    '{"targets": {"a": 1}}',
    '{"targets": ["root"], "fence_uuids": 5}',
    '{"targets": ["root"], "fence_uuids": true}',
    _DEEP_NESTED,
    '{"targets": ' + _DEEP_NESTED + "}",
    '{"targets": ["' + _SURROGATE + '"]}',
    '{"targets": ["root"], "fence_uuids": ["' + _SURROGATE + '"]}',
    '{"targets": ["root"], "caller_namespace": "' + _SURROGATE + '"}',
]
_SHAPE_IDS = [
    "targets-int",
    "targets-bool",
    "targets-string",
    "targets-object",
    "fence-uuids-int",
    "fence-uuids-bool",
    "deep-nested-array",
    "deep-nested-in-object",
    "surrogate-in-target",
    "surrogate-in-fence-uuid",
    "surrogate-in-caller-namespace",
]


@pytest.mark.parametrize("state", ["PREPARED", "NEEDS_REVIEW"])
@pytest.mark.parametrize("damaged", _DAMAGED_SHAPES, ids=_SHAPE_IDS)
def test_a_new_journal_opens_for_every_damaged_shape_and_an_operator_finishes_it(
    tmp_path, damaged, state
):
    rig = _Rig(tmp_path)
    op_id = rig.crash("memory")
    first = rig.coord.journal
    held = _locks(first, op_id)
    assert held == {_MEMORY}
    _set_request(first, op_id, damaged)
    if state == "NEEDS_REVIEW":
        owner = first.get(op_id)["owner_token"]
        first.mark_needs_review(op_id, owner_token=owner, observed_error="damaged request")

    second = GraphOperationsJournal(db_path=rig.db)
    assert second.get(op_id)["state"] == state
    other = second.prepare(
        operation_kind="ENTITY_DELETE",
        request_json=json.dumps({"targets": ["other"]}),
        target_key=None,
        owner_token=_OWNER,
        erasure_watermark=second.read_erasure_watermark(),
    )
    assert second.get(other)["state"] == "PREPARED"
    # The reopen backfills locks from the damaged request: no junk lock may come from iterating a
    # string or object, or from a number.
    assert _lock_rows(second) == {(_MEMORY, op_id), ("other", other)}

    rig.coord.journal = second
    rig.due()
    out = rig.job()

    assert second.get(op_id)["state"] == "NEEDS_REVIEW"
    assert out["needs_review"] == ([op_id] if state == "PREPARED" else [])

    res = ops.complete_erasure(
        second,
        {"EXPLICIT_ERASURE": rig.coord},
        op_id,
        by="alice",
        apply=True,
        memory=_MEMORY,
    )

    assert res["row_closed"] is True
    assert res["incomplete_reasons"] == ["stored_request_damaged"]
    assert second.get(op_id)["state"] == "COMMITTED"
    assert _locks(second, op_id) == set()  # a terminal row releases its locks


def test_a_committed_erasure_with_deeply_nested_request_does_not_stop_the_subject_backfill(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    op_id = _prepare_erasure(journal)
    journal.mark_committed(op_id, owner_token=_OWNER, after_graph_work=False)
    _set_request(journal, op_id, _DEEP_NESTED)
    _sql(journal, "DELETE FROM graph_operation_subjects")
    _sql(journal, "DROP TABLE graph_operation_subjects_backfill")

    second = GraphOperationsJournal(db_path=journal.db_path)

    assert second.get(op_id)["state"] == "COMMITTED"
    with sqlite3.connect(journal.db_path) as conn:
        subjects = conn.execute("SELECT subject_uuid FROM graph_operation_subjects").fetchall()
    assert ("m-1",) in subjects
