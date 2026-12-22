"""Journal support for retrying an ended erase (ADR 0028 decision 6).

``record_erasure_attempt_ended`` is the owner's own statement that its attempt is over;
``claim_ended_erasure`` lets another claim take the row only on that statement (J1), never on a
mark about someone else (J2), counting one ended attempt once (J3), with one winner (J4).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure import process_liveness
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.graph_operations_ownership import erasure_retry_delay_seconds

_PAST = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
_DEAD_LOCAL = f"inst:{process_liveness.hostname()}:999999:deadnonce"
_REMOTE = "inst:other-host:4242:remotenonce"
_NEW = "inst:claimer-host:1:newnonce"
_NEW2 = "inst:claimer-host:2:newnonce2"


@pytest.fixture()
def journal(tmp_path):
    j = GraphOperationsJournal(db_path=tmp_path / "ops.db")
    j._ensure_ready()
    return j


def _prep(journal, op_id="op-1", *, owner):
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key=f"erase|{op_id}",
        op_id=op_id,
        owner_token=owner,
    )
    return op_id


def _sql(journal, sql, params=()):
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(sql, params)
        conn.commit()


def _make_due(journal, op_id="op-1"):
    _sql(journal, "UPDATE graph_operations SET erasure_next_retry_at = ? WHERE op_id = ?",
         (_PAST, op_id))


def _raw(journal, op_id="op-1"):
    with sqlite3.connect(journal.db_path) as conn:
        ops = conn.execute("SELECT * FROM graph_operations WHERE op_id = ?", (op_id,)).fetchall()
        claims = conn.execute(
            "SELECT * FROM graph_operation_claims WHERE op_id = ? ORDER BY claim_token", (op_id,)
        ).fetchall()
    return ops, claims


def _insert_raw(journal, op_id, *, kind="EXPLICIT_ERASURE", state="PREPARED", owner=_REMOTE,
                ended=_REMOTE):
    _sql(
        journal,
        "INSERT INTO graph_operations (op_id, operation_kind, request_json, state, created_at, "
        "updated_at, owner_token, erasure_attempt_ended_token, erasure_retry_count) "
        "VALUES (?, ?, '{}', ?, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', ?, ?, 1)",
        (op_id, kind, state, owner, ended),
    )


@pytest.mark.unit
@pytest.mark.parametrize("owner", [oo.process_owner_token(), _REMOTE], ids=["this-process", "remote"])
def test_mark_then_claim_after_due_takes_the_row(journal, owner):
    _prep(journal, owner=owner)
    assert journal.record_erasure_attempt_ended("op-1", owner_token=owner) is True
    _make_due(journal)

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True

    row = journal.get("op-1")
    assert row["owner_token"] == _NEW
    assert row["state"] == "PREPARED"
    assert row["erasure_attempt_ended_token"] is None
    assert row["erasure_next_retry_at"] is None
    assert row["erasure_retry_count"] == 1
    assert oo.classify_ownership(row) == oo.LIVE_OWNER
    _, claims = _raw(journal)
    assert (_NEW, "retry") in [(c[1], c[2]) for c in claims]


@pytest.mark.unit
def test_unmarked_row_is_never_claimable(journal):
    """J1: an expired lease and a past retry time are not the owner's statement."""
    _prep(journal, owner=_REMOTE)
    _sql(journal, "UPDATE graph_operations SET owner_lease_expires_at = ?, "
         "erasure_next_retry_at = ? WHERE op_id = 'op-1'", (_PAST, _PAST))
    before = _raw(journal)

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is False
    assert _raw(journal) == before


@pytest.mark.unit
def test_marked_but_not_due_is_refused_until_due(journal):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    before = _raw(journal)

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is False
    assert _raw(journal) == before
    _make_due(journal)
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True


@pytest.mark.unit
@pytest.mark.parametrize("retry_at", [None, "not-a-time"])
def test_null_or_garbage_retry_time_is_due(journal, retry_at):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _sql(journal, "UPDATE graph_operations SET erasure_next_retry_at = ? WHERE op_id = 'op-1'",
         (retry_at,))

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True


@pytest.mark.unit
def test_a_mark_about_a_has_no_force_against_b(journal):
    """J2: A marks, B claims; A's late mark fails and B's row is not claimable."""
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True

    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is False
    _make_due(journal)
    before = _raw(journal)
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW2) is False
    assert _raw(journal) == before


@pytest.mark.unit
def test_an_old_ended_token_left_on_a_row_owned_by_b_is_refused(journal):
    _insert_raw(journal, "op-old", owner=_NEW, ended=_REMOTE)
    before = _raw(journal, "op-old")

    assert journal.claim_ended_erasure("op-old", owner_token=_NEW2) is False
    assert _raw(journal, "op-old") == before


@pytest.mark.unit
def test_a_token_that_held_the_op_or_holds_it_now_raises(journal):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True
    journal.record_erasure_attempt_ended("op-1", owner_token=_NEW)
    _make_due(journal)
    before = _raw(journal)

    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=_REMOTE)  # held it before
    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=_NEW)  # holds it now
    assert _raw(journal) == before


@pytest.mark.unit
def test_marking_twice_counts_once(journal):
    """J3."""
    _prep(journal, owner=_REMOTE)
    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True
    first = journal.get("op-1")
    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True
    second = journal.get("op-1")

    assert first["erasure_retry_count"] == second["erasure_retry_count"] == 1
    assert first["erasure_next_retry_at"] == second["erasure_next_retry_at"]


@pytest.mark.unit
def test_retry_delay_schedule(journal):
    expected = [60, 120, 240, 480, 960, 1920, 3600, 3600]
    owner = _REMOTE
    _prep(journal, owner=owner)
    for i, delay in enumerate(expected, start=1):
        before = datetime.now(timezone.utc)
        assert journal.record_erasure_attempt_ended("op-1", owner_token=owner) is True
        after = datetime.now(timezone.utc)
        row = journal.get("op-1")
        assert row["erasure_retry_count"] == i
        due = datetime.fromisoformat(row["erasure_next_retry_at"])
        assert before + timedelta(seconds=delay) <= due <= after + timedelta(seconds=delay)
        _make_due(journal)
        owner = f"inst:h:{i}:nonce"
        assert journal.claim_ended_erasure("op-1", owner_token=owner) is True
    assert erasure_retry_delay_seconds(10_000) == 3600
    assert erasure_retry_delay_seconds(1) == 60


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "ENTITY_MERGE"},
        {"state": "COMMITTED"},
        {"state": "NEEDS_REVIEW"},
        {"state": "FAILED"},
        {"state": "REVERSED"},
    ],
)
def test_wrong_kind_or_state_changes_nothing(journal, kwargs):
    _insert_raw(journal, "op-x", **kwargs)
    before = _raw(journal, "op-x")

    assert journal.record_erasure_attempt_ended("op-x", owner_token=_REMOTE) is False
    assert journal.claim_ended_erasure("op-x", owner_token=_NEW) is False
    assert _raw(journal, "op-x") == before


@pytest.mark.unit
def test_missing_op_and_foreign_token_change_nothing(journal):
    assert journal.record_erasure_attempt_ended("nope", owner_token=_REMOTE) is False
    assert journal.claim_ended_erasure("nope", owner_token=_NEW) is False
    _prep(journal, owner=_REMOTE)
    before = _raw(journal)
    assert journal.record_erasure_attempt_ended("op-1", owner_token=_NEW) is False
    assert _raw(journal) == before


@pytest.mark.unit
@pytest.mark.parametrize("token", [None, "", "   "])
def test_blank_token_raises(journal, token):
    _prep(journal, owner=_REMOTE)
    with pytest.raises(GraphOperationError):
        journal.record_erasure_attempt_ended("op-1", owner_token=token)
    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=token)


@pytest.mark.unit
def test_two_concurrent_claims_have_one_winner(journal):
    """J4."""
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    journals = [GraphOperationsJournal(db_path=journal.db_path) for _ in range(2)]
    barrier = threading.Barrier(2)
    results: list = [None, None]

    def run(i, token):
        barrier.wait()
        try:
            results[i] = journals[i].claim_ended_erasure("op-1", owner_token=token)
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i, t)) for i, t in enumerate((_NEW, _NEW2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results, key=str) == [False, True]
    assert journal.get("op-1")["owner_token"] in (_NEW, _NEW2)


@pytest.mark.unit
@pytest.mark.usefixtures("pid_namespace_verifiable")
def test_claim_abandoned_clears_the_mark_and_keeps_the_count(journal):
    _prep(journal, owner=_DEAD_LOCAL)
    journal.record_erasure_attempt_ended("op-1", owner_token=_DEAD_LOCAL)
    _sql(journal, "UPDATE graph_operations SET owner_lease_expires_at = ? WHERE op_id = 'op-1'",
         (_PAST,))

    assert journal.claim_abandoned_operation("op-1") is True

    row = journal.get("op-1")
    assert row["erasure_attempt_ended_token"] is None
    assert row["erasure_next_retry_at"] is None
    assert row["erasure_retry_count"] == 1


@pytest.mark.unit
def test_reopen_quarantined_clears_mark_time_and_count(journal):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _sql(journal, "UPDATE graph_operations SET state = 'NEEDS_REVIEW' WHERE op_id = 'op-1'")

    assert journal.reopen_quarantined_erasure("op-1", owner_token=_NEW, operator="op") is True

    row = journal.get("op-1")
    assert row["state"] == "PREPARED"
    assert row["erasure_attempt_ended_token"] is None
    assert row["erasure_next_retry_at"] is None
    assert row["erasure_retry_count"] is None


@pytest.mark.unit
def test_old_database_without_the_columns_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    GraphOperationsJournal(db_path=db).prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": []}),
        target_key="erase|old",
        op_id="old-op",
        owner_token=_REMOTE,
    )
    with sqlite3.connect(db) as conn:
        for column in ("erasure_attempt_ended_token", "erasure_retry_count",
                       "erasure_next_retry_at"):
            conn.execute(f"ALTER TABLE graph_operations DROP COLUMN {column}")
        conn.commit()

    journal = GraphOperationsJournal(db_path=db)
    row = journal.get("old-op")
    assert row["erasure_attempt_ended_token"] is None
    assert row["erasure_retry_count"] is None
    assert row["erasure_next_retry_at"] is None
    assert journal.claim_ended_erasure("old-op", owner_token=_NEW) is False

    assert journal.record_erasure_attempt_ended("old-op", owner_token=_REMOTE) is True
    _make_due(journal, "old-op")
    assert journal.claim_ended_erasure("old-op", owner_token=_NEW) is True
