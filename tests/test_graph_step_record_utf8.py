"""A graph-step record that is not valid UTF-8 reads as damaged instead of stopping the pass.

The driver raised while it read such a row, so ``journal.get`` and ``iter_by_state`` failed for
every row of the pass, and the exception message carried the stored bytes. Decoding stays strict:
the bytes are never turned into characters that could parse as a record.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_graph_step import (
    RECORD_INVALID_REASON,
    InvalidGraphStepRecordError,
    UNDECODABLE_RECORD_TEXT,
    graph_step_record_is_invalid,
    parse_graph_step_record,
)
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.services.saga_reconcile_outcomes import DRIFTED, WOULD_NEEDS_REVIEW
from tests.test_erasure_graph_step_record import BOUNDS, _fence
from tests.test_saga_complete_erasure import (
    FakeAdapter,
    _namespace_erasure_prepared,
    _real_coordinator,
)

pytestmark = [pytest.mark.unit]

#: A record that parses as valid once the 0xff byte is replaced by a character (what a lenient
#: decoder would do). It must stay damaged.
_VALID_WITH_BAD_BYTE = (
    b'{"finished_at": "2026-01-01T00:00:00+00:00\xff", "graph_deleted": 1, '
    b'"incomplete_reasons": [], "bounds": {"ids": {}, "sealed_epoch": 0}}'
)
_SECRET_MARKER = b"SECRET-SUBJECT-TEXT"


def _prep(journal, op_id):
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key=f"erase|{op_id}",
        op_id=op_id,
        owner_token=oo.process_owner_token(),
    )


def _set_text_bytes(journal, op_id, payload: bytes) -> None:
    """Store ``payload`` with the TEXT storage class (CAST of a blob), invalid UTF-8 included."""
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_graph_step = CAST(? AS TEXT) WHERE op_id = ?",
            (payload, op_id),
        )
        assert conn.execute(
            "SELECT typeof(erasure_graph_step) FROM graph_operations WHERE op_id = ?", (op_id,)
        ).fetchone()[0] == "text"
        conn.commit()


@pytest.fixture()
def journal(tmp_path):
    j = GraphOperationsJournal(db_path=tmp_path / "t.db")
    j._ensure_ready()
    return j


def _record(journal, op_id):
    return journal.record_graph_step_finished(
        op_id,
        owner_token=oo.process_owner_token(),
        graph_deleted=1,
        bounds=BOUNDS,
        incomplete_reasons=[],
    )


@pytest.mark.parametrize(
    "payload",
    [b"\xff\xfe\x00{", _VALID_WITH_BAD_BYTE, b"{" + _SECRET_MARKER + b"\xc3\x28}"],
    ids=["garbage", "valid-json-with-one-bad-byte", "text-with-bad-sequence"],
)
def test_every_read_returns_the_row_and_marks_the_record_damaged(journal, payload):
    _prep(journal, "bad")
    _prep(journal, "good")
    assert _record(journal, "good") is True
    _set_text_bytes(journal, "bad", payload)

    got = journal.get("bad")
    assert got is not None and got["state"] == "PREPARED"
    assert graph_step_record_is_invalid(got["erasure_graph_step"]) is True
    with pytest.raises(InvalidGraphStepRecordError):
        parse_graph_step_record(got["erasure_graph_step"])
    # The marker carries none of the stored bytes.
    assert got["erasure_graph_step"] == UNDECODABLE_RECORD_TEXT

    by_iter = {r["op_id"]: r for r in journal.iter_by_state("PREPARED")}
    by_list = {r["op_id"]: r for r in journal.list_by_state("PREPARED")}
    assert set(by_iter) == set(by_list) == {"bad", "good"}
    assert graph_step_record_is_invalid(by_iter["bad"]["erasure_graph_step"]) is True
    assert graph_step_record_is_invalid(by_list["good"]["erasure_graph_step"]) is False
    assert parse_graph_step_record(by_iter["good"]["erasure_graph_step"])["graph_deleted"] == 1


def test_null_stays_null_and_a_valid_record_reads_as_before(journal):
    _prep(journal, "none")
    _prep(journal, "valid")
    _record(journal, "valid")

    assert journal.get("none")["erasure_graph_step"] is None
    raw = journal.get("valid")["erasure_graph_step"]
    assert isinstance(raw, str) and json.loads(raw)["graph_deleted"] == 1


def test_a_blob_value_stays_damaged(journal):
    _prep(journal, "blob")
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET erasure_graph_step = ? WHERE op_id = 'blob'",
            (_VALID_WITH_BAD_BYTE.replace(b"\xff", b""),),  # valid JSON bytes, BLOB class
        )
        conn.commit()

    raw = journal.get("blob")["erasure_graph_step"]
    assert isinstance(raw, bytes) and graph_step_record_is_invalid(raw) is True


def test_a_bad_byte_in_another_column_still_fails_without_the_value(journal):
    _prep(journal, "other")
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "UPDATE graph_operations SET last_error = CAST(? AS TEXT) WHERE op_id = 'other'",
            (b"\xff" + _SECRET_MARKER,),
        )
        conn.commit()

    with pytest.raises(GraphOperationError) as err:
        journal.get("other")
    assert "last_error" in str(err.value) and "SECRET" not in str(err.value)


def test_the_write_path_refuses_a_bad_record_unless_asked_and_never_shows_it(journal):
    _prep(journal, "bad")
    _set_text_bytes(journal, "bad", b"{" + _SECRET_MARKER + b"\xff")

    with pytest.raises(InvalidGraphStepRecordError) as err:
        _record(journal, "bad")
    assert "SECRET" not in str(err.value)
    with connect_telemetry_db(journal.db_path) as conn:
        conn.text_factory = bytes
        stored = conn.execute(
            "SELECT erasure_graph_step FROM graph_operations WHERE op_id = 'bad'"
        ).fetchone()[0]
    assert _SECRET_MARKER in stored  # left exactly as it was

    assert journal.record_graph_step_finished(
        "bad",
        owner_token=oo.process_owner_token(),
        graph_deleted=2,
        bounds=BOUNDS,
        incomplete_reasons=[RECORD_INVALID_REASON],
        replace_invalid=True,
    )
    assert not graph_step_record_is_invalid(journal.get("bad")["erasure_graph_step"])


def test_commit_of_an_erasure_with_a_bad_record_is_refused_with_the_usual_message(journal):
    _prep(journal, "bad")
    _set_text_bytes(journal, "bad", b"\xff\xff")
    with connect_telemetry_db(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row  # the transition's connection uses it
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(GraphOperationError, match="no valid graph-step record"):
            journal._refuse_commit_without_erasure_record(conn, "bad")


def test_replay_pass_quarantines_the_damaged_row_and_handles_the_other(tmp_path):
    db = tmp_path / "t.db"
    adapter = FakeAdapter(members=["m-1"])
    _fence(adapter)
    coord = _real_coordinator(db, adapter, ErasureSubjectStore(db_path=db))
    bad_op = _namespace_erasure_prepared(db)
    _set_text_bytes(coord.journal, bad_op, _VALID_WITH_BAD_BYTE)

    other = "op-other"
    _prep(coord.journal, other)

    rows = {r["op_id"]: r for r in coord.journal.iter_by_state("PREPARED")}
    assert {bad_op, other} <= set(rows)
    assert coord.classify_prepared_row(rows[bad_op])[0] == WOULD_NEEDS_REVIEW
    outcome, diag = coord.replay_prepared_row(rows[bad_op], owner_token=oo.process_owner_token())

    assert outcome == DRIFTED and "damaged" in diag["observed_error"]
    assert adapter.deleted_namespaces == [] and adapter.deleted_nodes == []
    assert coord.journal.get(bad_op)["state"] == "NEEDS_REVIEW"
    # The pass goes on: the other row is still readable and PREPARED.
    assert coord.journal.get(other)["state"] == "PREPARED"
    assert other in {r["op_id"] for r in coord.journal.iter_by_state("PREPARED")}


def test_list_by_batch_marks_the_record_damaged_too(journal):
    _prep(journal, "bad")
    _set_text_bytes(journal, "bad", _VALID_WITH_BAD_BYTE)
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute("UPDATE graph_operations SET batch_id = 'b-1' WHERE op_id = 'bad'")
        conn.commit()

    (row,) = journal.list_by_batch("b-1")
    assert row["erasure_graph_step"] == "undecodable-utf8"
