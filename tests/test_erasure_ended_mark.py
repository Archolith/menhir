"""The ended mark of an erase attempt and the text a caller gets (ADR 0028 decision 6).

On the rig of ``test_erasure_attempt_wiring``: a real SQLite journal and in-memory fences.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.server_support import register_exception_handlers
from menhir.core.backend_client import _raise_backend_refusal
from menhir.core.backend_runtime_data_ops_admin import NamespaceMemoryAdminMixin
from menhir.core.backend_runtime_data_ops_delete import NamespaceDeleteMixin
from menhir.infrastructure.erasure_fence_attempts import ErasureAttemptLostError
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_transitions import StaleTransitionError
from menhir.services import erasure_coordinator, erasure_ended_mark
from menhir.services import saga_operator as ops
from menhir.services.erasure_coordinator import ERASURE_KIND
from menhir.services.erasure_ended_mark import (
    ErasureUnfinishedError,
    flush_pending_ended_marks,
    reporting_unfinished,
    write_ended_mark,
)
from menhir.services.saga_reconcile_dispatcher import SagaReconcileDispatcher
from menhir.services.saga_reconcile_outcomes import DRIFTED, FAILED, LIVE_OWNER, REPLAYED
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from tests.test_erasure_attempt_replay import _ReplayRig
from tests.test_erasure_attempt_wiring import SHAPES

pytestmark = [pytest.mark.unit]

SECRET = "SECRET-CONTENT-IN-EXCEPTION"
REMOTE = "instance-unset:otherhost:4242:0123456789abcdef0123456789abcdef"
BLOCKED = "Writes in that namespace stay blocked until it does."


@pytest.fixture(autouse=True)
def _no_pending_marks():
    erasure_ended_mark._PENDING.clear()
    yield
    erasure_ended_mark._PENDING.clear()


class _Rig(_ReplayRig):
    def fail_at(self, hook: str, error: BaseException | None = None) -> None:
        raised = error if error is not None else RuntimeError(f"boom {SECRET}")

        def fail() -> None:
            self.graph.events.append(f"raise:{hook}")
            raise raised

        self.graph.hooks[hook] = fail

    def failed_erase(self, shape: str, error: BaseException | None = None) -> BaseException:
        self.fail_at("before_delete", error)
        with pytest.raises(BaseException) as caught:
            self.erase(shape)
        self.graph.hooks.clear()
        return caught.value

    def ended(self) -> tuple[bool, int | None]:
        """Whether the row's current owner marked it, and the retry count."""
        [(token, ended, count)] = self.sql(
            "SELECT owner_token, erasure_attempt_ended_token, erasure_retry_count "
            "FROM graph_operations"
        )
        return ended is not None and ended == token, count

    def abandon(self) -> dict[str, Any]:
        """Hand the row to a dead remote owner, as after a restart."""
        row = self.row()
        self.sql(
            "UPDATE graph_operations SET owner_token = ?, "
            "owner_lease_expires_at = '2000-01-01T00:00:00+00:00'",
            REMOTE,
        )
        assert self.coord.journal.attest_owner_death(
            row["op_id"], attested_by="test", expected_owner_token=REMOTE
        )
        return self.row()

    def dispatch(self, handler: Any = None) -> str:
        row = self.abandon()
        dispatcher = SagaReconcileDispatcher(
            journal=self.coord.journal, handlers={ERASURE_KIND: handler or self.coord}
        )
        return dispatcher._replay_one(row, op_id=row["op_id"], kind=ERASURE_KIND)[0]


def _record_order(rig: _Rig, monkeypatch) -> list[str]:
    order = rig.graph.events
    real_owned = erasure_coordinator.owned_mutation
    real_mark = GraphOperationsJournal.record_erasure_attempt_ended
    real_lists = rig.fences.lists_op
    real_sweep = rig.coord.release_orphaned_erasing_ops

    class _Owned:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.inner = real_owned(*args, **kwargs)

        def __enter__(self) -> Any:
            return self.inner.__enter__()

        def __exit__(self, *exc_info: object) -> Any:
            order.append("exit_owned_mutation")
            return self.inner.__exit__(*exc_info)

    def mark(journal: Any, op_id: str, *, owner_token: str) -> bool:
        order.append("mark")
        return real_mark(journal, op_id, owner_token=owner_token)

    def lists_op(op_id: str) -> bool:
        order.append("lists_op")
        return real_lists(op_id)

    def sweep() -> list[str]:
        order.append("sweep")
        return real_sweep()

    monkeypatch.setattr(erasure_coordinator, "owned_mutation", _Owned)
    monkeypatch.setattr(GraphOperationsJournal, "record_erasure_attempt_ended", mark)
    object.__setattr__(rig.fences, "lists_op", lists_op)
    rig.coord.release_orphaned_erasing_ops = sweep
    return order


# ------------------------------------------------------------------ when the mark is written


@pytest.mark.parametrize("shape", SHAPES)
def test_a_failed_first_attempt_is_marked_after_the_heartbeat_and_the_last_graph_call(
    tmp_path, monkeypatch, shape
):
    rig = _Rig(tmp_path)
    order = _record_order(rig, monkeypatch)

    rig.failed_erase(shape)

    assert order[-4:] == ["raise:before_delete", "exit_owned_mutation", "lists_op", "mark"]
    assert rig.ended() == (True, 1) and rig.row()["state"] == "PREPARED"


def test_a_failed_dispatcher_replay_is_marked_after_the_heartbeat(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.failed_erase("namespace")
    order = _record_order(rig, monkeypatch)
    order.clear()
    rig.fail_at("before_delete")

    assert rig.dispatch() == FAILED

    assert order[-3:] == ["raise:before_delete", "exit_owned_mutation", "mark"]
    # 3: the first mark, the takeover of the unmarked remote owner made by abandon(), this mark.
    assert order.count("mark") == 1 and rig.ended() == (True, 3)


def test_a_dispatcher_replay_that_finishes_sweeps_and_writes_no_mark(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.failed_erase("namespace")
    order = _record_order(rig, monkeypatch)
    order.clear()

    assert rig.dispatch() == REPLAYED

    assert "mark" not in order and order[-1] == "sweep"


@pytest.mark.parametrize(("outcome", "marked"), [(FAILED, True), (DRIFTED, False)])
def test_the_dispatcher_marks_by_the_returned_outcome(tmp_path, outcome, marked):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")
    handler = SimpleNamespace(replay_prepared_row=lambda row, *, owner_token: (outcome, {}))

    assert rig.dispatch(handler) == outcome

    assert rig.ended()[0] is marked


def test_the_dispatcher_marks_no_other_kind(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    marks: list[str] = []
    monkeypatch.setattr(
        GraphOperationsJournal,
        "record_erasure_attempt_ended",
        lambda _self, op_id, **_kwargs: marks.append(op_id),
    )
    dispatcher = SagaReconcileDispatcher(journal=rig.coord.journal, handlers={})

    dispatcher._mark_erase_ended("ENTITY_DELETE", "op", "token")

    assert marks == []


#: The row is another writer's. A lost fence entry on an owned row is an ordinary failure.
LOST = [SagaOwnershipLost("lost"), StaleTransitionError("moved")]


@pytest.mark.parametrize("error", [*LOST, KeyboardInterrupt()], ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("shape", SHAPES)
def test_a_lost_or_interrupted_first_attempt_writes_no_mark(tmp_path, shape, error):
    rig = _Rig(tmp_path)

    raised = rig.failed_erase(shape, error)

    assert raised is error and not hasattr(raised, "erasure_notice")
    assert rig.ended() == (False, None)


@pytest.mark.parametrize("error", LOST, ids=lambda e: type(e).__name__)
def test_a_lost_dispatcher_replay_writes_no_mark(tmp_path, error):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")

    def replay(row: Any, *, owner_token: str) -> Any:
        raise error

    rig.dispatch(SimpleNamespace(replay_prepared_row=replay))

    assert rig.ended()[0] is False


def test_a_failing_operator_finish_never_exposes_a_marked_prepared_row(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")
    op_id = rig.row()["op_id"]
    assert rig.coord.journal.mark_needs_review(op_id, owner_token=rig.row()["owner_token"]) is None

    seen: list[tuple[str, bool]] = []
    marks: list[str] = []

    def observe(name: str) -> None:
        real = getattr(GraphOperationsJournal, name)

        def wrapper(journal: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append((rig.row()["state"], rig.ended()[0]))
            result = real(journal, *args, **kwargs)
            seen.append((rig.row()["state"], rig.ended()[0]))
            return result

        monkeypatch.setattr(GraphOperationsJournal, name, wrapper)

    for name in ("reopen_quarantined_erasure", "record_attempt", "mark_needs_review"):
        observe(name)
    monkeypatch.setattr(
        GraphOperationsJournal,
        "record_erasure_attempt_ended",
        lambda _self, op, **_kwargs: marks.append(op),
    )
    rig.fail_at("during_delete")

    result = ops.complete_erasure(
        rig.coord.journal, {ERASURE_KIND: rig.coord}, op_id, by="me", apply=True
    )

    assert result["ok"] is False and rig.row()["state"] == "NEEDS_REVIEW"
    assert marks == [] and seen and ("PREPARED", True) not in seen


# ------------------------------------------------------------------ a mark that cannot be written


def _broken_mark(monkeypatch) -> None:
    def fail(_self: Any, _op_id: str, **_kwargs: Any) -> bool:
        raise OSError(f"disk {SECRET}")

    monkeypatch.setattr(GraphOperationsJournal, "record_erasure_attempt_ended", fail)


def test_an_unwritten_mark_keeps_the_original_error_and_is_flushed_later(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    error = RuntimeError("original")
    with monkeypatch.context() as broken:
        _broken_mark(broken)
        assert rig.failed_erase("namespace", error) is error
        assert rig.ended() == (False, None) and len(erasure_ended_mark._PENDING) == 1

        # Still failing: kept.
        assert flush_pending_ended_marks(rig.coord.journal) == 0
        assert len(erasure_ended_mark._PENDING) == 1

    # Writes work again, but another database's flush must not take this mark.
    other = GraphOperationsJournal(db_path=tmp_path / "other.db")
    assert flush_pending_ended_marks(other) == 0 and len(erasure_ended_mark._PENDING) == 1

    # A second journal object on the same database finds the mark.
    again = GraphOperationsJournal(db_path=rig.db)
    assert flush_pending_ended_marks(again) == 1

    assert rig.ended() == (True, 1) and not erasure_ended_mark._PENDING
    # C9: once flushed, a retry in this same process can claim the row.
    assert again.claim_ended_erasure(rig.row()["op_id"], owner_token="retry-token") is False
    rig.sql("UPDATE graph_operations SET erasure_next_retry_at = NULL")
    assert again.claim_ended_erasure(rig.row()["op_id"], owner_token="retry-token") is True


def test_a_mark_for_a_row_that_moved_on_is_dropped_silently(tmp_path, caplog):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory", KeyboardInterrupt())
    op_id = rig.row()["op_id"]
    caplog.set_level(logging.DEBUG, logger=erasure_ended_mark.__name__)

    write_ended_mark(rig.coord.journal, op_id, owner_token=REMOTE)

    assert not erasure_ended_mark._PENDING
    assert [r for r in caplog.records if r.name == erasure_ended_mark.__name__] == []

    erasure_ended_mark._PENDING.add((erasure_ended_mark._db_key(rig.coord.journal), op_id, REMOTE))
    assert flush_pending_ended_marks(rig.coord.journal) == 0
    assert not erasure_ended_mark._PENDING


def test_an_unwritten_dispatcher_mark_is_kept(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")
    _broken_mark(monkeypatch)
    rig.fail_at("before_delete")

    assert rig.dispatch() == FAILED

    assert len(erasure_ended_mark._PENDING) == 1


# ------------------------------------------------------------------ what the caller is told


def _notice(rig: _Rig, shape: str) -> str:
    with pytest.raises(ErasureUnfinishedError) as caught, reporting_unfinished():
        rig.erase(shape)
    text = str(caught.value)
    assert rig.row()["op_id"] in text and SECRET not in text
    assert "retries it automatically" in text
    assert caught.value.__suppress_context__
    return text


@pytest.mark.parametrize("shape", SHAPES)
def test_a_closed_fence_says_writes_stay_blocked(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.fail_at("before_delete")

    assert BLOCKED in _notice(rig, shape)


def test_a_seal_that_never_landed_claims_no_block_and_the_retry_quarantines(tmp_path):
    rig = _Rig(tmp_path)
    rig.fences.seal_error = "before"

    assert "blocked" not in _notice(rig, "namespace")

    # S1: the namespace is open, a new write lands, and the retry refuses to delete it.
    rig.fences.seal_error = None
    rig.graph.member_lists = [["n-1", "n-new"]]
    assert rig.dispatch() == DRIFTED
    assert rig.row()["state"] == "NEEDS_REVIEW" and "delete" not in rig.graph.events


@pytest.mark.parametrize("shape", SHAPES)
def test_a_failed_purge_claims_no_block_and_the_retry_deletes_nothing(tmp_path, monkeypatch, shape):
    rig = _Rig(tmp_path)

    def locked(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(f"purge {SECRET}")

    with monkeypatch.context() as broken:
        broken.setattr(erasure_coordinator, "purge_content", locked)
        assert "blocked" not in _notice(rig, shape)
    assert rig.fences.entry() == ([], [])

    # C10: the record stands, so a namespace retry purges without deleting from the graph again.
    # A memory retry repeats its delete by id, which removes nothing else.
    rig.graph.events.clear()
    assert rig.dispatch() == REPLAYED
    assert shape == "memory" or "delete" not in rig.graph.events


@pytest.mark.parametrize("shape", SHAPES)
def test_a_tenancy_refusal_at_the_seal_stays_a_permission_error(tmp_path, shape):
    rig = _Rig(tmp_path)
    refusal = PermissionError("seal targets resolve to fence keys ['other']; refusing")

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise refusal

    object.__setattr__(rig.fences, "seal_memory", refuse)
    object.__setattr__(rig.fences, "seal_namespace", refuse)

    with pytest.raises(PermissionError) as caught, reporting_unfinished():
        rig.erase(shape)

    assert caught.value is refusal and rig.row()["state"] == "FAILED"


def test_a_permission_error_under_a_closed_fence_gets_the_notice(tmp_path):
    rig = _Rig(tmp_path)
    rig.fail_at("before_delete", PermissionError(SECRET))

    assert BLOCKED in _notice(rig, "namespace")


def test_a_lost_fence_entry_on_an_owned_row_is_marked(tmp_path):
    rig = _Rig(tmp_path)
    rig.graph.hooks["before_delete"] = lambda: rig.fences.replace(rig.row()["op_id"])

    with pytest.raises(ErasureAttemptLostError):
        rig.erase("namespace")

    assert rig.ended() == (True, 1) and rig.fences.released == []


def test_an_unreadable_fence_claims_no_block(tmp_path):
    rig = _Rig(tmp_path)

    def unreadable(_op_id: str) -> bool:
        raise ConnectionError(SECRET)

    object.__setattr__(rig.fences, "lists_op", unreadable)
    error = RuntimeError("original")

    assert rig.failed_erase("namespace", error) is error
    assert "blocked" not in error.erasure_notice  # type: ignore[attr-defined]
    assert rig.ended() == (True, 1)


def test_the_failed_graph_step_stores_the_type_only(tmp_path):
    rig = _Rig(tmp_path)

    rig.failed_erase("namespace")

    assert rig.row()["last_error"] == "RuntimeError"


def test_an_error_without_a_notice_passes_through():
    error = ValueError("refused")
    with pytest.raises(ValueError) as caught, reporting_unfinished():
        raise error
    assert caught.value is error


class _Backend(NamespaceMemoryAdminMixin, NamespaceDeleteMixin):
    def __init__(self, rig: _Rig) -> None:
        self.rig = rig
        self.built = SimpleNamespace(
            graph_adapter=SimpleNamespace(count_namespace=lambda *_a, **_k: 1)
        )

    def _erasure(self) -> Any:
        return self.rig.coord

    async def _require_own_memory(self, node_uuid: str) -> None:
        return None

    async def _off_loop(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        return fn(*args, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", SHAPES)
async def test_the_backend_callers_get_the_notice(tmp_path, shape):
    rig = _Rig(tmp_path)
    rig.fail_at("before_delete")
    backend = _Backend(rig)

    with pytest.raises(ErasureUnfinishedError, match=BLOCKED) as caught:
        if shape == "memory":
            await backend.erase_memory("0f0f0f0f-0000-4000-8000-000000000001")
        else:
            await backend.delete_namespace("team")

    assert SECRET not in str(caught.value)


def test_the_http_reply_carries_the_notice():
    app = FastAPI()
    register_exception_handlers(app)

    @app.delete("/thing")
    def thing() -> None:
        raise ErasureUnfinishedError("Erase abc did not finish.")

    response = TestClient(app, raise_server_exceptions=False).delete("/thing")

    assert response.status_code == 500
    assert response.json()["detail"] == "Erase abc did not finish."


def test_the_flush_of_a_fresh_process_has_nothing_to_do(tmp_path):
    journal = GraphOperationsJournal(db_path=tmp_path / "t.db")

    assert flush_pending_ended_marks(journal) == 0


# ------------------------------------------------------------------ a lost fence entry


def _take_row(rig: _Rig) -> None:
    rig.sql("UPDATE graph_operations SET owner_token = ?", REMOTE)


def _unreadable_row(monkeypatch) -> None:
    def get(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError(SECRET)

    monkeypatch.setattr(GraphOperationsJournal, "get", get)


@pytest.mark.parametrize("row", ["owned", "taken", "unreadable"])
def test_a_lost_fence_entry_counts_as_a_failure_only_on_an_owned_row(tmp_path, monkeypatch, row):
    rig = _Rig(tmp_path)

    def lose() -> None:
        rig.fences.replace(rig.row()["op_id"])
        if row == "taken":
            _take_row(rig)
        elif row == "unreadable":
            _unreadable_row(monkeypatch)

    rig.graph.hooks["before_delete"] = lose

    with pytest.raises(ErasureAttemptLostError) as caught:
        rig.erase("namespace")
    monkeypatch.undo()

    owned = row == "owned"
    assert hasattr(caught.value, "erasure_notice") is owned
    assert rig.ended()[0] is owned


@pytest.mark.parametrize(
    ("row", "outcome", "marked"),
    [("owned", FAILED, True), ("taken", LIVE_OWNER, False), ("unreadable", FAILED, False)],
)
def test_the_dispatcher_treats_a_lost_fence_entry_by_who_has_the_row(
    tmp_path, monkeypatch, row, outcome, marked
):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")

    def replay(_row: Any, *, owner_token: str) -> Any:
        if row == "taken":
            _take_row(rig)
        elif row == "unreadable":
            _unreadable_row(monkeypatch)
        raise ErasureAttemptLostError("lost")

    assert rig.dispatch(SimpleNamespace(replay_prepared_row=replay)) == outcome
    monkeypatch.undo()

    assert rig.ended()[0] is marked


@pytest.mark.parametrize("read", ["sealed_closure_uuids", "rederive_flagged_uuids"])
def test_a_stale_replay_adds_no_subject_and_reads_as_a_lost_claim(tmp_path, read):
    rig = _Rig(tmp_path)
    rig.failed_erase("memory")

    def take_then_find(*_args: Any) -> set[str]:
        _take_row(rig)
        return {"found-late"}

    object.__setattr__(rig.fences, read, take_then_find)

    assert rig.dispatch() == LIVE_OWNER

    assert rig.sql(
        "SELECT COUNT(*) FROM erasure_subjects WHERE subject_value = 'found-late'"
    ) == [(0,)]


# ------------------------------------------------------------------ the HTTP client


def test_the_http_client_raises_an_unfinished_erase_as_its_own_type():
    app = FastAPI()
    register_exception_handlers(app)

    @app.delete("/thing")
    def thing() -> None:
        raise ErasureUnfinishedError("Erase abc did not finish.")

    response = TestClient(app, raise_server_exceptions=False).delete("/thing")

    with pytest.raises(ErasureUnfinishedError, match="Erase abc did not finish."):
        _raise_backend_refusal(response)


@pytest.mark.parametrize(
    "body",
    [{"detail": "boom", "code": "internal_error"}, {"detail": "boom"}, ["boom"]],
    ids=["other-code", "no-code", "not-an-object"],
)
def test_the_http_client_leaves_other_server_errors_alone(body):
    assert _raise_backend_refusal(httpx.Response(500, json=body)) is None
