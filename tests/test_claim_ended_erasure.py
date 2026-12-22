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


# ---------------------------------------------------------------------------------------------
# Hardening (review of the retry journal): token reuse, renewal after a mark, damaged values,
# crash counting, and the races and promises the first tests did not pin.
# ---------------------------------------------------------------------------------------------

_DEAD_LOCAL2 = f"inst:{process_liveness.hostname()}:999998:deadnonce2"
_RACE_ROUNDS = 40


def _expire_lease(journal, op_id="op-1"):
    _sql(journal, "UPDATE graph_operations SET owner_lease_expires_at = ? WHERE op_id = ?",
         (_PAST, op_id))


def _race(journals, calls):
    """Run each call on its own thread, released together by a barrier; return the results."""
    barrier = threading.Barrier(len(calls))
    results: list = [None] * len(calls)

    def run(i):
        barrier.wait()
        try:
            results[i] = calls[i](journals[i])
        except Exception as exc:  # noqa: BLE001 - surfaced by the caller's assertion
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(calls))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


@pytest.mark.unit
def test_one_owner_marking_twice_at_once_counts_once(journal):
    """T1: a real race of two marks by one owner, many rounds."""
    journals = [GraphOperationsJournal(db_path=journal.db_path) for _ in range(2)]
    for n in range(_RACE_ROUNDS):
        op = _prep(journal, f"op-mark-{n}", owner=_REMOTE)
        results = _race(
            journals,
            [lambda j, op=op: j.record_erasure_attempt_ended(op, owner_token=_REMOTE)] * 2,
        )
        assert results == [True, True], (n, results)
        assert journal.get(op)["erasure_retry_count"] == 1


@pytest.mark.unit
def test_two_claimers_at_once_have_one_winner_over_many_rounds(journal):
    """T2."""
    journals = [GraphOperationsJournal(db_path=journal.db_path) for _ in range(2)]
    for n in range(_RACE_ROUNDS):
        op = _prep(journal, f"op-claim-{n}", owner=_REMOTE)
        journal.record_erasure_attempt_ended(op, owner_token=_REMOTE)
        _make_due(journal, op)
        results = _race(
            journals,
            [
                lambda j, op=op: j.claim_ended_erasure(op, owner_token=_NEW),
                lambda j, op=op: j.claim_ended_erasure(op, owner_token=_NEW2),
            ],
        )
        assert sorted(results, key=str) == [False, True], (n, results)


@pytest.mark.unit
def test_a_retry_claim_clears_the_death_attestation_and_uses_the_kinds_lease(journal):
    """T3."""
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    _sql(
        journal,
        "UPDATE graph_operations SET owner_death_attested_by = 'op', "
        "owner_death_attested_at = ?, owner_death_attested_for_token = ? WHERE op_id = 'op-1'",
        (_PAST, _REMOTE),
    )

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True

    row = journal.get("op-1")
    assert row["owner_death_attested_by"] is None
    assert row["owner_death_attested_at"] is None
    assert row["owner_death_attested_for_token"] is None
    lease = (
        datetime.fromisoformat(row["owner_lease_expires_at"])
        - datetime.fromisoformat(row["owner_heartbeat_at"])
    ).total_seconds()
    assert lease == pytest.approx(oo.lease_seconds_for_kind("EXPLICIT_ERASURE"), abs=2)
    assert lease > 5


@pytest.mark.unit
def test_a_mark_leaves_last_error_attempt_count_and_the_lease_alone(journal):
    _prep(journal, owner=_REMOTE)
    _sql(journal, "UPDATE graph_operations SET last_error = 'boom', attempt_count = 3 "
                  "WHERE op_id = 'op-1'")
    before = journal.get("op-1")

    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True

    after = journal.get("op-1")
    for column in ("last_error", "attempt_count", "owner_lease_expires_at",
                   "owner_heartbeat_at", "owner_token", "state"):
        assert after[column] == before[column], column
    assert after["last_error"] == "boom" and after["attempt_count"] == 3


@pytest.mark.unit
@pytest.mark.usefixtures("pid_namespace_verifiable")
def test_takeover_refuses_a_token_that_already_held_the_erase(journal):
    """F1: a returning token would make an old mark valid for its new attempt."""
    _prep(journal, owner=_DEAD_LOCAL)
    _expire_lease(journal)
    assert journal.claim_abandoned_operation("op-1", owner_token=_NEW) is True
    _sql(journal, "UPDATE graph_operations SET owner_token = ?, owner_lease_expires_at = ? "
                  "WHERE op_id = 'op-1'", (_DEAD_LOCAL2, _PAST))
    before = _raw(journal)

    with pytest.raises(GraphOperationError):
        journal.claim_abandoned_operation("op-1", owner_token=_NEW)  # claims row exists
    with pytest.raises(GraphOperationError):
        journal.claim_abandoned_operation("op-1", owner_token=_DEAD_LOCAL)  # recorded owner
    assert _raw(journal) == before
    assert journal.claim_abandoned_operation("op-1", owner_token=_NEW2) is True


@pytest.mark.unit
def test_reopen_refuses_a_token_that_already_held_the_erase(journal):
    _prep(journal, owner=_REMOTE)
    _sql(journal, "UPDATE graph_operations SET state = 'NEEDS_REVIEW' WHERE op_id = 'op-1'")
    before = _raw(journal)

    with pytest.raises(GraphOperationError):
        journal.reopen_quarantined_erasure("op-1", owner_token=_REMOTE, operator="op")
    assert _raw(journal) == before
    assert journal.reopen_quarantined_erasure("op-1", owner_token=_NEW, operator="op") is True


@pytest.mark.unit
def test_a_marked_token_cannot_renew_and_a_running_one_latches_lost(journal):
    from menhir.services.saga_writer_heartbeat import (
        SagaOwnershipLost,
        WriterHeartbeat,
        owned_mutation,
    )

    _prep(journal, owner=_REMOTE)
    beat = WriterHeartbeat(journal, "op-1", owner_token=_REMOTE)
    assert beat._renew_once() is True  # NULL mark still renews
    assert beat.should_continue() is True

    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    assert journal.renew_owner_heartbeat("op-1", owner_token=_REMOTE) is False
    assert beat._renew_once() is False
    assert beat.lost is True and beat.should_continue() is False

    with pytest.raises(SagaOwnershipLost):
        with owned_mutation(journal, "op-1", operation_kind="EXPLICIT_ERASURE",
                            owner_token=_REMOTE):
            raise AssertionError("a marked token must not enter")  # pragma: no cover


@pytest.mark.unit
def test_a_row_without_a_claims_row_still_refuses_the_old_owners_token(journal):
    """F3: an owner from before the claims table has no row there."""
    _prep(journal, owner=_REMOTE)
    _sql(journal, "DELETE FROM graph_operation_claims WHERE op_id = 'op-1'")
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True
    _, claims = _raw(journal)
    assert {c[1]: c[2] for c in claims} == {_REMOTE: "recorded_owner", _NEW: "retry"}
    journal.record_erasure_attempt_ended("op-1", owner_token=_NEW)
    _make_due(journal)

    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=_REMOTE)


@pytest.mark.unit
@pytest.mark.parametrize(
    "stored",
    ["'abc'", "x'ff00'", "9e999", "-5", "-9e999"],
    ids=["text", "blob", "infinity", "negative", "negative-infinity"],
)
def test_an_unreadable_retry_count_counts_as_zero_and_never_raises(journal, stored):
    _prep(journal, owner=_REMOTE)
    _sql(journal, f"UPDATE graph_operations SET erasure_retry_count = {stored} WHERE op_id = 'op-1'")

    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True

    row = journal.get("op-1")
    assert row["erasure_retry_count"] == 1
    assert row["erasure_attempt_ended_token"] == _REMOTE


@pytest.mark.unit
@pytest.mark.parametrize("stored", ["9223372036854775807", "1e300"], ids=["max-integer", "huge-real"])
def test_a_huge_retry_count_does_not_overflow_the_mark(journal, stored):
    _prep(journal, owner=_REMOTE)
    _sql(journal, f"UPDATE graph_operations SET erasure_retry_count = {stored} WHERE op_id = 'op-1'")

    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True

    assert journal.get("op-1")["erasure_retry_count"] == 1_000_001


@pytest.mark.unit
def test_a_retry_time_far_in_the_future_is_a_clock_error_and_counts_as_due(journal):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    soon = (datetime.now(timezone.utc) + timedelta(seconds=1800)).isoformat()
    far = (datetime.now(timezone.utc) + timedelta(days=365)).isoformat()

    _sql(journal, "UPDATE graph_operations SET erasure_next_retry_at = ?", (soon,))
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is False
    _sql(journal, "UPDATE graph_operations SET erasure_next_retry_at = ?", (far,))
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True


@pytest.mark.unit
@pytest.mark.usefixtures("pid_namespace_verifiable")
@pytest.mark.parametrize("marked", [False, True], ids=["crashed-unmarked", "marked"])
def test_takeover_counts_a_crashed_attempt_once_and_a_marked_one_not_twice(journal, marked):
    _prep(journal, owner=_DEAD_LOCAL)
    if marked:
        journal.record_erasure_attempt_ended("op-1", owner_token=_DEAD_LOCAL)
    _expire_lease(journal)
    assert journal.get("op-1")["erasure_retry_count"] == (1 if marked else None)

    assert journal.claim_abandoned_operation("op-1", owner_token=_NEW) is True

    assert journal.get("op-1")["erasure_retry_count"] == 1


def _drop_claims_rows(journal, op_id="op-1"):
    """As for an owner from before the claims table existed."""
    _sql(journal, "DELETE FROM graph_operation_claims WHERE op_id = ?", (op_id,))


def _set_bad_text(journal, column):
    _sql(journal, f"UPDATE graph_operations SET {column} = CAST(? AS TEXT) WHERE op_id = 'op-1'",
         (b"\xffSECRET",))


@pytest.mark.unit
@pytest.mark.usefixtures("pid_namespace_verifiable")
def test_a_takeover_records_an_owner_that_has_no_claims_row(journal):
    _prep(journal, owner=_DEAD_LOCAL)
    _drop_claims_rows(journal)
    _expire_lease(journal)

    assert journal.claim_abandoned_operation("op-1", owner_token=_NEW) is True

    _, claims = _raw(journal)
    assert {c[1]: c[2] for c in claims} == {_DEAD_LOCAL: "recorded_owner", _NEW: "takeover"}


@pytest.mark.unit
def test_the_current_owner_without_a_claims_row_cannot_claim_its_own_erase_again(journal):
    _prep(journal, owner=_REMOTE)
    _drop_claims_rows(journal)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    _make_due(journal)
    before = _raw(journal)

    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=_REMOTE)
    assert _raw(journal) == before


@pytest.mark.unit
def test_the_token_that_quarantined_the_erase_cannot_own_it_again(journal):
    """Quarantine clears owner_token; an owner without a claims row is named only by
    resolved_by_token."""
    _prep(journal, owner=_REMOTE)
    _drop_claims_rows(journal)
    journal.mark_needs_review("op-1", observed_error="x", owner_token=_REMOTE)
    assert journal.get("op-1")["owner_token"] is None

    with pytest.raises(GraphOperationError):
        journal.reopen_quarantined_erasure("op-1", owner_token=_REMOTE, operator="op")
    assert journal.reopen_quarantined_erasure("op-1", owner_token=_NEW, operator="op") is True
    journal.record_erasure_attempt_ended("op-1", owner_token=_NEW)
    _make_due(journal)
    with pytest.raises(GraphOperationError):
        journal.claim_ended_erasure("op-1", owner_token=_REMOTE)


@pytest.mark.unit
def test_a_refused_reopen_keeps_no_lock_rows(journal):
    journal.prepare(
        operation_kind="EXPLICIT_ERASURE",
        request_json=json.dumps({"targets": ["a", "b"]}),
        target_uuid="a",
        op_id="op-1",
        owner_token=_REMOTE,
    )
    journal.mark_needs_review("op-1", observed_error="x", owner_token=_REMOTE)
    _sql(journal, "DELETE FROM graph_operation_locks WHERE op_id = 'op-1'")

    with pytest.raises(GraphOperationError):
        journal.reopen_quarantined_erasure("op-1", owner_token=_REMOTE, operator="op")

    def locks():
        with sqlite3.connect(journal.db_path) as conn:
            return conn.execute("SELECT COUNT(*) FROM graph_operation_locks").fetchone()[0]

    assert locks() == 0
    assert journal.reopen_quarantined_erasure("op-1", owner_token=_NEW, operator="op") is True
    assert locks() > 0, "the reopen re-takes them, so the refusal had rows to roll back"


@pytest.mark.unit
@pytest.mark.parametrize("method", ["record_erasure_attempt_ended", "claim_ended_erasure"])
def test_the_time_is_read_after_the_write_lock_is_held(journal, monkeypatch, method):
    """A claim that waited for the lock must not judge a newer mark by an older time."""
    from menhir.infrastructure import graph_operations_ownership as own

    _prep(journal, owner=_REMOTE)
    token = _REMOTE
    if method == "claim_ended_erasure":
        journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
        _make_due(journal)
        token = _NEW
    released = threading.Event()
    reads: list[bool] = []
    real_now = own._utc_now_iso
    monkeypatch.setattr(own, "_utc_now_iso", lambda: (reads.append(released.is_set()), real_now())[1])

    holder = sqlite3.connect(journal.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    result: list = []
    thread = threading.Thread(
        target=lambda: result.append(getattr(journal, method)("op-1", owner_token=token))
    )
    try:
        thread.start()
        thread.join(0.3)
        assert thread.is_alive(), "the call must be waiting for the lock"
        released.set()
        holder.execute("COMMIT")
    finally:
        holder.close()
        thread.join()

    assert result == [True]
    assert reads and all(reads)


@pytest.mark.unit
def test_a_full_delay_seen_by_a_slightly_slow_clock_is_not_due(journal):
    _prep(journal, owner=_REMOTE)
    journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE)
    ahead = (datetime.now(timezone.utc) + timedelta(seconds=3600 + 120)).isoformat()
    _sql(journal, "UPDATE graph_operations SET erasure_next_retry_at = ?", (ahead,))

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is False


@pytest.mark.unit
def test_a_retry_count_or_time_that_is_not_utf8_reads_as_missing(journal):
    _prep(journal, owner=_REMOTE)
    _set_bad_text(journal, "erasure_retry_count")
    assert journal.get("op-1")["erasure_retry_count"] is None
    assert journal.record_erasure_attempt_ended("op-1", owner_token=_REMOTE) is True
    assert journal.get("op-1")["erasure_retry_count"] == 1

    _set_bad_text(journal, "erasure_next_retry_at")
    assert journal.get("op-1")["erasure_next_retry_at"] is None
    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is True


@pytest.mark.unit
@pytest.mark.usefixtures("pid_namespace_verifiable")
def test_an_ended_token_that_is_not_utf8_is_no_mark(journal):
    _prep(journal, owner=_DEAD_LOCAL)
    _set_bad_text(journal, "erasure_attempt_ended_token")
    assert journal.get("op-1")["erasure_attempt_ended_token"] is None

    assert journal.claim_ended_erasure("op-1", owner_token=_NEW) is False
    _expire_lease(journal)
    assert journal.claim_abandoned_operation("op-1", owner_token=_NEW) is True
    assert journal.get("op-1")["erasure_retry_count"] == 1, "counted as a crashed attempt"
