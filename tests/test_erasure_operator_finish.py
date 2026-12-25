"""What an operator and a caller are told when an erase cannot simply run again (ADR 0028).

A first attempt the fence refused is closed; a dry run counts the members an earlier
``--include-newer`` run added; closing, waiting and re-opening say what they do.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from menhir.infrastructure import graph_operations_ownership as ownership
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services import erasure_coordinator, erasure_resend
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ERASURE_KIND
from menhir.services.erasure_retry import MAX_FAILURES
from tests.test_erasure_attempt_wiring import KEY, SHAPES, _Rig
from tests.test_erasure_ended_mark import _Backend
from tests.test_saga_complete_erasure import (
    _REMOTE,
    BareHandler,
    _claims,
    _quarantined_erasure,
    _row,
)

pytestmark = [pytest.mark.unit]

SECRET = "SECRET-CONTENT-IN-EXCEPTION"
OLD = "2000-01-01T00:00:00+00:00"


@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _raiser(error: BaseException):
    def fail(*_a: Any, **_k: Any) -> Any:
        raise error

    return fail


# ------------------------------------------------------------------ a refused seal


def _refuse_seal(rig: _Rig, *, listed: bool = False) -> PermissionError:
    refusal = PermissionError(SECRET)

    def seal(op_id: str) -> None:
        if listed:
            rig.fences._store.fence(KEY).erasing_ops.append(op_id)
        raise refusal

    rig.fences.on_seal = seal
    return refusal


@pytest.mark.parametrize("shape", SHAPES)
def test_a_refused_seal_closes_the_row_and_the_same_key_can_be_erased_again(tmp_path, shape):
    rig = _Rig(tmp_path)
    refusal = _refuse_seal(rig)

    with pytest.raises(PermissionError) as caught:
        rig.erase(shape)

    assert caught.value is refusal
    row = rig.row()
    assert row["state"] == "FAILED"
    assert row["last_error"] is None
    assert SECRET not in str(row)
    assert rig.graph.events == []

    rig.fences.on_seal = None
    assert rig.erase(shape)["reason"] == "erased"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_permission_error_after_the_seal_leaves_the_row_prepared(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.fences.list_on_seal = False
    rig.graph.hooks["before_delete"] = _raiser(PermissionError(SECRET))

    with pytest.raises(PermissionError):
        rig.erase(shape)

    assert rig.row()["state"] == "PREPARED"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_refusal_with_the_op_listed_leaves_the_row_prepared(tmp_path, shape):
    rig = _Rig(tmp_path)
    _refuse_seal(rig, listed=True)

    with pytest.raises(PermissionError):
        rig.erase(shape)

    assert rig.row()["state"] == "PREPARED"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_refusal_the_fence_cannot_confirm_leaves_the_row_prepared(tmp_path, shape, caplog):
    rig = _Rig(tmp_path)
    refusal = _refuse_seal(rig)
    object.__setattr__(rig.fences, "lists_op", _raiser(RuntimeError(SECRET)))

    with caplog.at_level(logging.WARNING), pytest.raises(PermissionError) as caught:
        rig.erase(shape)

    assert caught.value is refusal
    assert rig.row()["state"] == "PREPARED"
    assert "refused erase not closed: RuntimeError" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.parametrize("shape", SHAPES)
def test_a_refusal_without_a_real_fence_leaves_the_row_prepared(tmp_path, shape):
    rig = _Rig(tmp_path)
    refuse = _raiser(PermissionError(SECRET))
    fake = SimpleNamespace(seal_memory=refuse, seal_namespace=refuse)
    rig.graph.backend = SimpleNamespace(erasure_fence=lambda: fake)

    with pytest.raises(PermissionError):
        rig.erase(shape)

    assert rig.row()["state"] == "PREPARED"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_refused_replay_leaves_the_row_prepared(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.graph.hooks["before_delete"] = _raiser(RuntimeError("injected"))
    with pytest.raises(RuntimeError):
        rig.erase(shape)
    rig.graph.hooks.clear()
    _refuse_seal(rig)

    with contextlib.suppress(PermissionError):
        rig.replay()

    assert rig.row()["state"] == "PREPARED"


# ------------------------------------------------------------------ members an operator run added


def _quarantine(rig: _Rig) -> str:
    row = rig.row()
    rig.coord.journal.mark_needs_review(
        row["op_id"], owner_token=row["owner_token"], observed_error="test"
    )
    return row["op_id"]


def _complete(rig: _Rig, op_id: str, **kwargs: Any) -> dict[str, Any]:
    return ops.complete_erasure(
        rig.coord.journal, {ERASURE_KIND: rig.coord}, op_id, by="me", **kwargs
    )


def _age_records(rig: _Rig) -> None:
    """Set clear times: the machine clock is too coarse to order two writes made back to back."""
    rig.sql("UPDATE graph_operations SET created_at = '1999-01-01T00:00:00+00:00'")
    rig.sql("UPDATE erasure_subjects SET recorded_at = ?", OLD)


def _failed_first_attempt(rig: _Rig, *member_lists: list[str]) -> str:
    rig.graph.member_lists = [list(m) for m in member_lists]
    rig.graph.hooks["before_delete"] = _raiser(RuntimeError("injected"))
    with pytest.raises(RuntimeError):
        rig.erase("namespace")
    _age_records(rig)
    return _quarantine(rig)


def _failed_newer_run(rig: _Rig, op_id: str, members: list[str]) -> None:
    rig.graph.member_lists = [list(members)]
    out = _complete(rig, op_id, apply=True, include_newer=True)
    assert out["ok"] is False
    assert rig.row()["state"] == "NEEDS_REVIEW"


def test_the_dry_run_counts_only_the_members_an_operator_run_added(tmp_path):
    rig = _Rig(tmp_path)
    # "n-relisted" is recorded by the first attempt's own second listing, after its seal.
    op_id = _failed_first_attempt(rig, ["n-1"], ["n-1", "n-relisted"])
    before = _complete(rig, op_id)
    assert before["newer_members"] == 0 and "--include-newer run" not in before.get("warning", "")

    _failed_newer_run(rig, op_id, ["n-1", "n-relisted", "n-late"])
    plan = _complete(rig, op_id)

    assert plan["newer_members"] == 1
    assert plan["unrecorded_members"] == 0
    assert (
        "1 memory stored after the erase was added to it by an earlier --include-newer run "
        "and will be deleted too"
    ) in plan["warning"]


def test_unrecorded_and_newer_members_are_counted_apart(tmp_path):
    rig = _Rig(tmp_path)
    op_id = _failed_first_attempt(rig, ["n-1"])
    _failed_newer_run(rig, op_id, ["n-1", "n-late", "n-later"])
    rig.graph.member_lists = [["n-1", "n-late", "n-later", "n-new"]]

    plan = _complete(rig, op_id)

    assert (plan["newer_members"], plan["unrecorded_members"]) == (2, 1)
    assert "2 memories stored after the erase were added" in plan["warning"]


def test_a_row_without_identity_hashes_still_counts_by_uuid(tmp_path):
    rig = _Rig(tmp_path)
    op_id = _failed_first_attempt(rig, ["n-1"])
    rig.sql("DELETE FROM erasure_subjects WHERE subject_type = 'GRAPH_MEMBER'")
    _failed_newer_run(rig, op_id, ["n-1", "n-late"])

    assert _complete(rig, op_id)["newer_members"] == 1


def test_no_newer_members_are_reported_once_the_graph_step_is_recorded(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = _failed_first_attempt(rig, ["n-1"])
    rig.graph.hooks.clear()
    monkeypatch.setattr(
        erasure_coordinator, "purge_content", _raiser(RuntimeError("injected"))
    )
    _failed_newer_run(rig, op_id, ["n-1", "n-late"])

    plan = _complete(rig, op_id)

    assert plan["graph_step_finished"] is True
    assert plan["newer_members"] == 0


def test_newer_members_is_none_when_membership_cannot_be_read(tmp_path):
    rig = _Rig(tmp_path)
    op_id = _failed_first_attempt(rig, ["n-1"])
    _failed_newer_run(rig, op_id, ["n-1", "n-late"])
    rig.graph.capture_namespace_uuids = _raiser(RuntimeError(SECRET))

    plan = _complete(rig, op_id)

    assert plan["newer_members"] is None
    assert SECRET not in str(plan)


def test_a_memory_erase_has_no_newer_members(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.hooks["before_delete"] = _raiser(RuntimeError("injected"))
    with pytest.raises(RuntimeError):
        rig.erase("memory")
    op_id = _quarantine(rig)

    assert _complete(rig, op_id)["newer_members"] == 0


def test_a_handler_without_the_count_reports_none(journal, tmp_path):
    op_id = _quarantined_erasure(journal)
    subjects = ownership_subjects(tmp_path)
    subjects.record_subjects(op_id, [("NODE_UUID", "a")])

    plan = ops.complete_erasure(journal, {ERASURE_KIND: BareHandler(subjects)}, op_id, by="me")

    assert plan["ok"] and plan["newer_members"] is None and "warning" not in plan


def ownership_subjects(tmp_path):
    from menhir.infrastructure.erasure_subjects import ErasureSubjectStore

    return ErasureSubjectStore(db_path=tmp_path / "ops.db")


# ------------------------------------------------------------------ what the texts say


@pytest.mark.parametrize(
    "kind,to_state,warned",
    [(ERASURE_KIND, "COMMITTED", True), ("MEMORY_DELETE", "COMMITTED", False),
     ("MEMORY_DELETE", "FAILED", False)],
)
def test_closing_an_erase_by_hand_warns_that_text_may_remain(kind, to_state, warned):
    journal = Mock()
    journal.get.return_value = {"operation_kind": kind}

    result = ops.clear_review(journal, "op", to_state=to_state, by="me")

    assert result["ok"]
    assert ("warning" in result) is warned
    if warned:
        assert "some text may remain" in result["warning"]
        assert "writes are open again" in result["warning"]


def test_complete_erasure_on_a_waiting_row_names_the_automatic_retry(journal):
    op_id = _quarantined_erasure(journal)
    assert journal.reopen_quarantined_erasure(op_id, owner_token="t-1", operator="me")

    reason = ops.complete_erasure(journal, {}, op_id, by="me")["reason"]

    assert "retries it automatically" in reason and "menhir saga attest" in reason
    assert "no restart is needed" in reason


def test_resolve_on_an_erase_names_the_automatic_retry(journal):
    op_id = _quarantined_erasure(journal)
    assert journal.reopen_quarantined_erasure(op_id, owner_token="t-1", operator="me")

    result = ops.resolve(journal, {}, Mock(), op_id, by="me")

    assert result["refused"]
    assert "retries it automatically" in result["reason"]


def test_the_messages_state_the_real_retry_schedule(journal):
    op_id = _quarantined_erasure(journal)
    assert journal.reopen_quarantined_erasure(op_id, owner_token="t-1", operator="me")

    for reason in (
        ops.resolve(journal, {}, Mock(), op_id, by="me")["reason"],
        ops.complete_erasure(journal, {}, op_id, by="me")["reason"],
    ):
        assert "first after about a minute" in reason and "once an hour" in reason
        assert f"after {MAX_FAILURES} failures the row moves to NEEDS_REVIEW" in reason


@pytest.mark.parametrize("column", ["last_error", "request_json"])
def test_clear_review_refuses_a_row_it_cannot_read(journal, column):
    stored = b"\xffA"
    op_id = _quarantined_erasure(journal)
    with contextlib.closing(sqlite3.connect(journal.db_path)) as conn, conn:
        conn.execute(
            f"UPDATE graph_operations SET {column} = CAST(X'FF41' AS TEXT) WHERE op_id = ?",
            (op_id,),
        )

    result = ops.clear_review(journal, op_id, to_state="COMMITTED", by="me")

    assert result["refused"] and not result["ok"]
    if column == "last_error":
        assert column in result["reason"]
    else:
        assert "request_json" not in result["reason"]
        assert stored.decode("utf-8", "replace") not in result["reason"]
        assert repr(stored) not in result["reason"]
    with contextlib.closing(sqlite3.connect(journal.db_path)) as conn:
        state = conn.execute("SELECT state FROM graph_operations WHERE op_id = ?", (op_id,))
        assert state.fetchone() == ("NEEDS_REVIEW",)


def test_an_erase_that_needs_an_operator_says_writes_may_stay_blocked():
    message = erasure_resend.unfinished_reply(erasure_resend.ERASE_NEEDS_OPERATOR, "op-1")[
        "diagnostics"
    ]["message"]

    assert "Writes in the namespace may stay blocked until then." in message
    assert "`--apply` may need `--include-newer`" in message


@pytest.mark.asyncio
async def test_an_abstained_namespace_erase_does_not_claim_nothing_was_deleted(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.hooks["list"] = _raiser(RuntimeError(SECRET))

    with pytest.raises(RuntimeError, match="membership could not be enumerated") as caught:
        await _Backend(rig).delete_namespace("team")

    assert "nothing was deleted" not in str(caught.value)
    assert SECRET not in str(caught.value)


# ------------------------------------------------------------------ two operators, one row


def test_two_operators_re_opening_one_row_let_only_one_win(journal, monkeypatch):
    """The write lock is taken before the read, so the second never reads the old state."""
    op_id = _quarantined_erasure(journal)
    real = ownership._read_reopen_columns
    first_read, release, second_read = threading.Event(), threading.Event(), threading.Event()
    results: dict[str, Any] = {}

    def paused(conn, op):
        values = real(conn, op)
        if threading.current_thread().name == "first":
            first_read.set()
            release.wait(10)
        else:
            second_read.set()
        return values

    monkeypatch.setattr(ownership, "_read_reopen_columns", paused)

    def reopen(name: str) -> None:
        try:
            results[name] = journal.reopen_quarantined_erasure(
                op_id, owner_token=f"token-{name}", operator=name
            )
        except sqlite3.Error as exc:
            results[name] = type(exc).__name__

    first = threading.Thread(target=reopen, args=("first",), name="first")
    second = threading.Thread(target=reopen, args=("second",), name="second")
    first.start()
    assert first_read.wait(10)
    second.start()
    second.join(1)
    waited = second.is_alive() and not second_read.is_set()
    release.set()
    first.join(20)
    second.join(20)

    assert waited, "the second operator read the row while the first was still deciding"
    assert results == {"first": True, "second": False}
    assert _row(journal, op_id)["owner_token"] == "token-first"
    claims = {(c["claim_token"], c["claim_kind"]) for c in _claims(journal, op_id)}
    assert ("token-first", "operator:first") in claims
    assert not any(token == "token-second" for token, _ in claims)
    assert ("token-second", "operator:second") not in claims
    assert _REMOTE in {token for token, _ in claims}
