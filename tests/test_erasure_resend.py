"""Sending the same namespace erase again continues the unfinished one (ADR 0028 decision 6).

Rows of the rig of ``test_erasure_attempt_replay``: a real SQLite journal, the real checked-delete
guard and an in-memory fence. S7, S8, S9, S12, S13 and C7 name the plan's counterexamples.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.erasure_fence import ErasureAttemptLostError
from menhir.infrastructure.graph_operations_ownership import erasure_retry_delay_seconds
from menhir.infrastructure.graph_operations_model import (
    RECONCILIATION_LEASE_NAME,
    GraphOperationError,
    SagaWritesPausedError,
    UnresolvedOperationError,
)
from menhir.services import erasure_ended_mark
from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS
from menhir.services.erasure_ended_mark import EraseRefusedError
from menhir.services.erasure_resend import (
    ERASE_IN_PROGRESS,
    ERASE_NEEDS_OPERATOR,
    OTHER_ERASE_UNFINISHED,
)
from tests.test_erasure_attempt_replay import _ReplayRig
from tests.test_erasure_attempt_wiring import KEY, _fail

pytestmark = [pytest.mark.unit]

REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"
PURGE = "menhir.services.erasure_coordinator.purge_content"
REFUSALS = {ERASE_IN_PROGRESS, ERASE_NEEDS_OPERATOR, OTHER_ERASE_UNFINISHED}


@pytest.fixture(autouse=True)
def _no_pending_marks():
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()
    yield
    erasure_ended_mark._PENDING.clear()
    erasure_ended_mark._UNCOUNTED.clear()


class _Rig(_ReplayRig):
    def send(self, scope: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return self.coord.erase_namespace(KEY, namespace=scope, **kwargs)

    def rows(self) -> list[tuple[str, str]]:
        return self.sql("SELECT op_id, state FROM graph_operations ORDER BY rowid")

    def mark(self) -> tuple[str, str | None, int | None]:
        [found] = self.sql(
            "SELECT owner_token, erasure_attempt_ended_token, erasure_retry_count "
            "FROM graph_operations"
        )
        return found

    def failed_after_record(self, monkeypatch) -> str:
        """A first erase whose graph step is recorded and whose purge then fails."""
        with monkeypatch.context() as patched:
            patched.setattr(PURGE, lambda *a, **k: _fail())
            with pytest.raises(RuntimeError, match="injected"):
                self.send()
        self.graph.events.clear()
        return self.row()["op_id"]

    def unmark(self, owner: str | None = None, *, abandoned: bool = False) -> None:
        """An unfinished row whose owner never said its attempt ended."""
        self.sql(
            "UPDATE graph_operations SET erasure_attempt_ended_token = NULL, "
            "owner_token = ?, owner_lease_expires_at = '2000-01-01T00:00:00+00:00', "
            "erasure_next_retry_at = '2000-01-01T00:00:00+00:00'",
            owner or oo.new_claim_token(),
        )
        if abandoned:
            assert self.coord.journal.attest_owner_death(
                self.row()["op_id"], attested_by="test", expected_owner_token=owner
            )

    def hold_gate(self) -> None:
        self.sql(
            "CREATE TABLE IF NOT EXISTS scheduler_leases "
            "(lease_name TEXT PRIMARY KEY, owner_id TEXT, lease_expires_at REAL)"
        )
        self.sql(
            "INSERT OR REPLACE INTO scheduler_leases VALUES (?, 'recovery', 9999999999)",
            RECONCILIATION_LEASE_NAME,
        )

    def assert_refused(self, out: dict[str, Any], reason: str, op_id: str) -> None:
        assert (out["reason"], out["op_id"]) == (reason, op_id)
        assert reason not in DELETION_SUCCEEDED_REASONS
        assert op_id in out["diagnostics"]["message"]
        assert "injected" not in str(out)
        assert self.graph.events == []


def test_the_conflict_names_the_unfinished_operation_and_keeps_its_text(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    with pytest.raises(UnresolvedOperationError) as caught:
        rig.coord.journal.prepare(
            operation_kind="EXPLICIT_ERASURE",
            request_json="{}",
            target_key=f"erasure:namespace:{KEY}",
        )

    assert (caught.value.op_id, caught.value.state) == (op_id, "PREPARED")
    assert isinstance(caught.value, GraphOperationError)
    assert str(caught.value) == (
        "an unresolved (PREPARED) EXPLICIT_ERASURE already fences target_key "
        "'erasure:namespace:team'; reconcile it (or clear the review) before writing a "
        "competing version"
    )


@pytest.mark.parametrize("scope", [None, KEY, f"  {KEY}  "])
def test_s7_the_same_erase_again_finishes_the_first_one(tmp_path, scope):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    out = rig.send(scope)

    assert (out["reason"], out["op_id"], out["graph_deleted"]) == ("erased", op_id, 2)
    assert rig.rows() == [(op_id, "COMMITTED")]
    assert rig.graph.events == ["delete", "turns"]
    assert rig.fences.entry() == ([], [])


def test_a_replayed_reply_has_the_shape_of_a_first_reply(tmp_path):
    first = _Rig(tmp_path / "a")
    again = _Rig(tmp_path / "b")
    again.crash("namespace")

    assert set(again.send()) == set(first.send())


def test_s8_ten_failing_re_sends_change_neither_state_nor_count(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.hooks["before_delete"] = _fail
    tokens = {rig.mark()[0]}

    for _ in range(10):
        with pytest.raises(RuntimeError) as caught:
            rig.send()
        assert op_id in caught.value.erasure_notice
        assert "injected" not in caught.value.erasure_notice
        owner, ended, count = rig.mark()
        assert ended == owner and count == 1
        tokens.add(owner)

    assert len(tokens) == 11  # every re-send claimed it afresh
    assert rig.rows() == [(op_id, "PREPARED")]
    assert rig.graph.events == []


def test_a_failed_re_send_keeps_the_delay_of_the_unchanged_count(tmp_path):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    rig.graph.hooks["before_delete"] = _fail

    with pytest.raises(RuntimeError):
        rig.send()

    [(marked_at, next_retry)] = rig.sql(
        "SELECT updated_at, erasure_next_retry_at FROM graph_operations"
    )
    waited = datetime.fromisoformat(next_retry) - datetime.fromisoformat(marked_at)
    assert waited.total_seconds() == erasure_retry_delay_seconds(1)


@pytest.mark.parametrize("outcome", ["STALE", "SKIPPED"])
@pytest.mark.parametrize("state", ["PREPARED", "REVERSED"])
def test_a_finished_replay_that_did_not_commit_starts_nothing(
    tmp_path, monkeypatch, outcome, state
):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    def uncommitted(row, **kwargs):
        rig.sql("UPDATE graph_operations SET state = ?", state)
        return outcome, {}

    monkeypatch.setattr(rig.coord, "replay_prepared_row", uncommitted)

    out = rig.send()

    rig.assert_refused(out, ERASE_IN_PROGRESS, op_id)
    assert rig.rows() == [(op_id, state)]


def test_a_replaced_attempt_does_no_graph_work_and_writes_no_mark(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    def take_over() -> None:
        rig.steal()
        rig.fences.replace(op_id)

    rig.graph.hooks["before_delete"] = take_over

    out = rig.send()

    rig.assert_refused(out, ERASE_IN_PROGRESS, op_id)
    assert rig.mark()[:2] == ("someone-else", None)
    assert rig.fences.entry()[0] == [op_id]


def test_residual_content_after_a_re_send_needs_an_operator(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    monkeypatch.setattr(
        "menhir.services.erasure_coordinator.count_residual_content",
        lambda *a, **k: {"mcp_events.error": 1},
    )

    out = rig.send()

    assert (out["reason"], out["op_id"]) == (ERASE_NEEDS_OPERATOR, op_id)
    assert rig.rows() == [(op_id, "NEEDS_REVIEW")]


@pytest.mark.parametrize("failing", ["get", "claim_ended_erasure"])
def test_a_database_error_before_the_claim_is_in_progress(tmp_path, monkeypatch, failing):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    before = rig.mark()
    monkeypatch.setattr(rig.coord.journal, failing, lambda *a, **k: _fail())

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
    assert rig.mark() == before


def test_a_database_error_after_the_replay_starts_nothing(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    real_replay, real_get = rig.coord.replay_prepared_row, rig.coord.journal.get

    def then_unreadable(row, **kwargs):
        done = real_replay(row, **kwargs)
        monkeypatch.setattr(rig.coord.journal, "get", lambda wanted: _fail())
        return done

    monkeypatch.setattr(rig.coord, "replay_prepared_row", then_unreadable)

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
    monkeypatch.setattr(rig.coord.journal, "get", real_get)
    assert rig.rows() == [(op_id, "COMMITTED")]


def test_a_failed_re_send_whose_mark_cannot_be_written_is_marked_later_uncounted(
    tmp_path, monkeypatch
):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.hooks["before_delete"] = _fail
    with monkeypatch.context() as patched:
        patched.setattr(
            rig.coord.journal, "record_erasure_attempt_ended", lambda *a, **k: _fail()
        )
        with pytest.raises(RuntimeError):
            rig.send()
    assert rig.mark()[1] is None
    rig.graph.hooks.clear()

    out = rig.send()  # flushes the kept mark first, so the row is claimable

    assert (out["reason"], out["op_id"]) == ("erased", op_id)
    assert rig.rows() == [(op_id, "COMMITTED")]
    [(count,)] = rig.sql("SELECT erasure_retry_count FROM graph_operations")
    assert count == 1
    assert not erasure_ended_mark._PENDING and not erasure_ended_mark._UNCOUNTED


def test_s9_after_the_record_a_new_erase_removes_what_was_stored_since(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    rig.graph.member_lists = [["n-2"]]

    out = rig.send()

    assert out["reason"] == "erased"
    assert out["op_id"] != op_id
    assert rig.rows() == [(op_id, "COMMITTED"), (out["op_id"], "COMMITTED")]
    assert rig.graph.events == ["delete", "turns"]  # the new erase's; the replay deleted nothing
    assert "n-2" in rig.subjects("NODE_UUID")
    assert rig.unpurged() == 0


def test_s9_when_the_first_fails_again_nothing_new_starts(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    rig.graph.member_lists = [["n-2"]]
    monkeypatch.setattr(PURGE, lambda *a, **k: _fail())

    with pytest.raises(RuntimeError) as caught:
        rig.send()

    assert op_id in caught.value.erasure_notice
    assert rig.rows() == [(op_id, "PREPARED")]
    assert rig.graph.events == []
    owner, ended, count = rig.mark()
    assert ended == owner and count == 1


def test_what_the_finished_erase_left_incomplete_stays_in_the_reply(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.failed_after_record(monkeypatch)
    real = rig.coord.replay_prepared_row

    def incomplete(row, **kwargs):
        outcome, diagnostics = real(row, **kwargs)
        return outcome, {**diagnostics, "incomplete_reasons": ["from_the_first"]}

    monkeypatch.setattr(rig.coord, "replay_prepared_row", incomplete)

    out = rig.send()

    assert out["reason"] == "erased_incomplete"
    assert out["incomplete_reasons"] == ["from_the_first"]


def test_a_row_with_every_subject_purged_is_committed_then_erased_anew(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    rig.sql("UPDATE erasure_subjects SET purged_at = '2000-01-01T00:00:00+00:00'")

    out = rig.send()

    assert out["op_id"] != op_id
    assert [state for _, state in rig.rows()] == ["COMMITTED", "COMMITTED"]


def test_the_new_erase_meeting_another_conflict_only_reports_it(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.failed_after_record(monkeypatch)
    real = rig.coord.replay_prepared_row
    other: list[str] = []

    def then_another(row, **kwargs):
        done = real(row, **kwargs)
        other.append(
            rig.coord.journal.prepare(
                operation_kind="EXPLICIT_ERASURE",
                request_json="{}",
                target_key=f"erasure:namespace:{KEY}",
                owner_token=oo.new_claim_token(),
            )
        )
        return done

    monkeypatch.setattr(rig.coord, "replay_prepared_row", then_another)

    out = rig.send()

    rig.assert_refused(out, ERASE_IN_PROGRESS, other[0])
    assert rig.rows() == [(op_id, "COMMITTED"), (other[0], "PREPARED")]


@pytest.mark.parametrize("state", ["COMMITTED", "REVERSED"])
def test_a_row_finished_since_the_conflict_gets_one_new_erase(tmp_path, monkeypatch, state):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    real = rig.coord.journal.get

    def finished_meanwhile(wanted):
        rig.sql("UPDATE graph_operations SET state = ?, last_error = NULL WHERE op_id = ?", state, op_id)
        monkeypatch.setattr(rig.coord.journal, "get", real)
        return real(wanted)

    monkeypatch.setattr(rig.coord.journal, "get", finished_meanwhile)

    out = rig.send()

    assert out["reason"] == "erased" and out["op_id"] != op_id
    assert len(rig.rows()) == 2


def test_s12_a_second_re_send_during_the_replay_is_in_progress(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    second: list[dict[str, Any]] = []

    def resend_now() -> None:
        rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
        second.append({})

    rig.graph.hooks["before_delete"] = resend_now

    assert rig.send()["reason"] == "erased"
    assert len(second) == 1
    assert rig.rows() == [(op_id, "COMMITTED")]
    assert rig.graph.events == ["delete", "turns"]


def test_s12_two_re_sends_racing_for_the_claim_give_one_replay(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    both_read = threading.Barrier(2, timeout=10)
    real = rig.coord.journal.claim_ended_erasure

    def claim(*args: Any, **kwargs: Any) -> bool:
        both_read.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(rig.coord.journal, "claim_ended_erasure", claim)
    results: list[dict[str, Any]] = []
    threads = [threading.Thread(target=lambda: results.append(rig.send())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert sorted(r["reason"] for r in results) == [ERASE_IN_PROGRESS, "erased"]
    assert rig.graph.events == ["delete", "turns"]
    assert rig.rows() == [(op_id, "COMMITTED")]


@pytest.mark.parametrize("first,second", [(None, "sub"), ("sub", None), ("sub", "other")])
def test_another_scope_is_refused_and_deletes_nothing(tmp_path, first, second):
    rig = _Rig(tmp_path)
    rig.graph.hooks["before_delete"] = _fail
    with pytest.raises(RuntimeError):
        rig.send(first)
    rig.graph.hooks.clear()
    before = rig.mark()

    out = rig.send(second)

    rig.assert_refused(out, OTHER_ERASE_UNFINISHED, rig.row()["op_id"])
    assert rig.mark() == before


@pytest.mark.parametrize(
    "stored",
    [
        "not json",
        "[]",
        "{}",
        '{"namespace": "team"}',
        '{"namespace": "", "scoped_namespace": null}',
        '{"namespace": "other", "scoped_namespace": null}',
        '{"namespace": "team", "scoped_namespace": 3}',
    ],
)
def test_an_unreadable_stored_request_needs_an_operator(tmp_path, stored):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql("UPDATE graph_operations SET request_json = ?", stored)
    before = rig.mark()

    out = rig.send()

    rig.assert_refused(out, ERASE_NEEDS_OPERATOR, op_id)
    assert "menhir saga complete-erasure" in out["diagnostics"]["message"]
    assert rig.mark() == before


def test_a_row_under_review_needs_an_operator(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql("UPDATE graph_operations SET state = 'NEEDS_REVIEW'")

    rig.assert_refused(rig.send(), ERASE_NEEDS_OPERATOR, op_id)


def test_a_replay_that_drifts_needs_an_operator(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.member_lists = [["n-1", "n-new"]]

    out = rig.send()

    rig.assert_refused(out, ERASE_NEEDS_OPERATOR, op_id)
    assert rig.rows() == [(op_id, "NEEDS_REVIEW")]


def test_c7_a_live_attempt_is_never_claimed_after_its_retry_time_and_lease(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark()
    before = rig.mark()

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
    assert rig.mark() == before


def test_an_owner_on_another_host_with_no_proof_of_death_is_in_progress(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark(REMOTE)

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)


def test_an_abandoned_row_is_taken_over(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark(REMOTE, abandoned=True)

    out = rig.send()

    assert (out["reason"], out["op_id"]) == ("erased", op_id)


@pytest.mark.parametrize("claimant", ["marked", "abandoned"])
def test_s13_a_gate_taken_before_the_claim_claims_nothing(tmp_path, monkeypatch, claimant):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    if claimant == "abandoned":
        rig.unmark(REMOTE, abandoned=True)
    before = rig.mark()
    real = rig.coord.journal.get

    def gate_taken(wanted):
        rig.hold_gate()
        return real(wanted)

    monkeypatch.setattr(rig.coord.journal, "get", gate_taken)

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
    assert rig.mark() == before


def test_s13_a_gate_already_held_fails_prepare_as_before(tmp_path):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    rig.hold_gate()
    before = rig.mark()

    out = rig.send()

    assert out == {"reason": "prepare_failed", "diagnostics": {"error": "SagaWritesPausedError"}}
    assert rig.mark() == before and rig.graph.events == []


def test_s13_both_claims_check_the_gate_and_recovery_is_not_blocked(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.hold_gate()
    journal = rig.coord.journal

    with pytest.raises(SagaWritesPausedError):
        journal.claim_ended_erasure(op_id, owner_token=oo.new_claim_token(), ignore_delay=True)
    rig.unmark(REMOTE, abandoned=True)
    with pytest.raises(SagaWritesPausedError):
        journal.claim_abandoned_operation(
            op_id, owner_token=oo.new_claim_token(), check_writes_allowed=True
        )
    assert journal.claim_abandoned_operation(op_id, owner_token=oo.new_claim_token())


def test_only_the_due_time_is_skipped_by_ignore_delay(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    journal = rig.coord.journal

    assert not journal.claim_ended_erasure(op_id, owner_token=oo.new_claim_token())
    rig.sql("UPDATE graph_operations SET erasure_attempt_ended_token = 'earlier-owner'")
    assert not journal.claim_ended_erasure(
        op_id, owner_token=oo.new_claim_token(), ignore_delay=True
    )


@pytest.mark.parametrize("scope", [None, "sub"])
def test_a_dry_run_claims_nothing(tmp_path, scope):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    before = rig.mark()

    assert rig.send(scope, dry_run=True)["dry_run"] is True
    assert rig.mark() == before and rig.graph.events == []


def test_a_lost_row_during_the_replay_is_in_progress_and_unmarked(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.hooks["before_delete"] = rig.steal

    out = rig.send()

    assert (out["reason"], out["op_id"]) == (ERASE_IN_PROGRESS, op_id)
    assert rig.mark()[:2] == ("someone-else", None)


def test_a_lost_fence_entry_on_an_owned_row_is_a_marked_failure(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.graph.hooks["before_delete"] = lambda: rig.fences.replace(op_id)

    with pytest.raises(ErasureAttemptLostError) as caught:
        rig.send()

    assert op_id in caught.value.erasure_notice
    owner, ended, count = rig.mark()
    assert ended == owner and count == 1
    assert rig.graph.events == []


def test_a_lost_fence_entry_with_an_unreadable_row_is_in_progress_and_unmarked(
    tmp_path, monkeypatch
):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    def lose_both() -> None:
        rig.fences.replace(op_id)
        monkeypatch.setattr(rig.coord.journal, "get", lambda wanted: _fail())

    rig.graph.hooks["before_delete"] = lose_both

    rig.assert_refused(rig.send(), ERASE_IN_PROGRESS, op_id)
    assert rig.mark()[1] is None


def test_a_read_failure_after_the_claim_leaves_the_row_marked(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    real = rig.coord.journal.get
    reads: list[str] = []

    def second_read_fails(wanted):
        reads.append(wanted)
        if len(reads) == 2:
            raise RuntimeError("injected")
        return real(wanted)

    monkeypatch.setattr(rig.coord.journal, "get", second_read_fails)

    with pytest.raises(RuntimeError) as caught:
        rig.send()

    assert op_id in caught.value.erasure_notice
    owner, ended, count = rig.mark()
    assert ended == owner and count == 1
    assert rig.graph.events == []


class _Backend(NamespaceDeleteMixin):
    def __init__(self, rig: _Rig) -> None:
        rig.graph.count_namespace = lambda group_id, *, namespace=None: 1
        self.built = SimpleNamespace(graph_adapter=rig.graph)
        self.rig = rig

    def _erasure(self):
        return self.rig.coord

    async def _off_loop(self, call, *args: Any, **kwargs: Any):
        return await asyncio.to_thread(call, *args, **kwargs)


def test_delete_namespace_reports_the_finished_erase(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    reply = asyncio.run(_Backend(rig).delete_namespace(KEY))

    assert (reply["reason"], reply["deleted"], reply["complete"]) == ("erased", 2, True)
    assert reply["op_id"] == op_id and "message" not in reply


def test_delete_namespace_reply_to_a_refusal_carries_the_op_and_the_command(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.sql("UPDATE graph_operations SET state = 'NEEDS_REVIEW'")

    with pytest.raises(EraseRefusedError) as caught:
        asyncio.run(_Backend(rig).delete_namespace(KEY))

    assert (caught.value.reason, caught.value.op_id) == (ERASE_NEEDS_OPERATOR, op_id)
    assert f"menhir saga complete-erasure {op_id}" in str(caught.value)
    assert REFUSALS.isdisjoint(DELETION_SUCCEEDED_REASONS)
