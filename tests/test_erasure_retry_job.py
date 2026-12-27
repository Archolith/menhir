"""The scheduled job ``erasure_retry`` (ADR 0028 decision 6).

A real SQLite journal, the real checked-delete guard and an in-memory fence, on the rig of
``test_erasure_resend``.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

import pytest

from menhir.services import erasure_ended_mark
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.erasure_retry import (
    MAX_FAILURES,
    RETRIES_EXHAUSTED,
    run_erasure_retries,
)
from menhir.services.maintenance_scheduler import MaintenanceScheduler
from menhir.services.saga_reconcile_outcomes import REPLAYED, SKIPPED
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from menhir.services.scheduler_lease import SchedulerLeaseStore
from menhir.services.scheduler_protocols import JOB_FAILED_KEY
from menhir.services.scheduler_tasks import erasure_retry
from tests.test_erasure_attempt_wiring import KEY, _fail
from tests.test_erasure_resend import REMOTE, _no_pending_marks  # noqa: F401 - autouse fixture
from tests.test_erasure_resend import _Rig as _ResendRig

pytestmark = [pytest.mark.unit]

PAST = "2000-01-01T00:00:00+00:00"
FUTURE = "2999-01-01T00:00:00+00:00"
CANARY = "CANARY-erased-content"
LOGGER = "menhir.services.erasure_retry"


def _canary() -> None:
    raise RuntimeError(CANARY)


class _Rig(_ResendRig):
    def job(self, **kwargs: Any) -> dict[str, Any]:
        return run_erasure_retries(self.graph, journal=self.coord.journal, **kwargs)

    def stored(self, op_id: str) -> dict[str, Any]:
        row = self.coord.journal.get(op_id)
        assert row is not None
        return row

    def marked(self, op_id: str) -> bool:
        row = self.stored(op_id)
        return bool(row["owner_token"]) and row["erasure_attempt_ended_token"] == row["owner_token"]

    def due(self) -> None:
        self.sql("UPDATE graph_operations SET erasure_next_retry_at = ?", PAST)

    def count(self, value: int) -> None:
        self.sql("UPDATE graph_operations SET erasure_retry_count = ?", value)

    def failing(self, shape: str) -> str:
        """A first erase that fails before its delete, on a journal that may already hold rows."""
        before = {op for (op, _) in self.rows()}
        self.graph.hooks["before_delete"] = _fail
        with pytest.raises(RuntimeError, match="injected"):
            self.erase(shape)
        self.graph.hooks.clear()
        self.graph.events.clear()
        self.graph.attempts.clear()
        [op_id] = {op for (op, _) in self.rows()} - before
        return op_id


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == LOGGER and r.levelno == logging.WARNING
    ]


def test_an_ended_row_waits_for_its_retry_time_and_is_then_finished(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")

    early = rig.job()

    assert (early["active"], early["finished"]) == (1, [])
    assert rig.graph.events == [] and rig.marked(op_id)
    assert rig.stored(op_id)["erasure_retry_count"] == 1

    rig.due()
    out = rig.job()

    assert out["finished"] == [op_id]
    assert rig.rows() == [(op_id, "COMMITTED")]
    assert rig.stored(op_id)["erasure_retry_count"] == 1
    assert rig.graph.events == ["delete", "turns"]
    assert rig.fences.entry() == ([], [])


@pytest.mark.parametrize("outcome", [REPLAYED, SKIPPED])
def test_an_erase_that_finished_incomplete_is_listed_apart(tmp_path, monkeypatch, outcome):
    """#882: such an erase left something behind, so ``finished`` must not name it."""
    rig = _Rig(tmp_path)
    memory, namespace = rig.failing("memory"), rig.failing("namespace")
    rig.due()
    replay = ErasureCoordinator.replay_prepared_row

    def left_something(self, row, **kwargs):
        _, diagnostics = replay(self, row, **kwargs)
        assert not diagnostics.get("incomplete_reasons")
        if row["op_id"] == memory:
            diagnostics = {**diagnostics, "incomplete_reasons": ["twin_missing"]}
        return outcome, diagnostics

    monkeypatch.setattr(ErasureCoordinator, "replay_prepared_row", left_something)

    out = rig.job()

    assert (out["finished"], out["finished_incomplete"]) == ([namespace], [memory])


@pytest.mark.parametrize("lease", [FUTURE, PAST], ids=["fresh", "expired"])
def test_a_slow_live_owner_is_never_claimed(tmp_path, lease):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark()
    rig.sql("UPDATE graph_operations SET owner_lease_expires_at = ?", lease)
    before = rig.mark()

    out = rig.job()

    assert out["active"] + out["owner_unknown"] == 1 and out["finished"] == []
    assert rig.mark() == before and rig.graph.events == []
    assert rig.stored(op_id)["state"] == "PREPARED"


def test_an_abandoned_row_is_claimed_and_finished(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark(REMOTE, abandoned=True)

    out = rig.job()

    assert out["finished"] == [op_id]
    assert rig.rows() == [(op_id, "COMMITTED")]
    assert rig.stored(op_id)["erasure_retry_count"] == 2  # the takeover counted the crash


def test_an_abandoned_row_at_the_limit_goes_to_review_without_a_replay(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.unmark(REMOTE, abandoned=True)
    rig.count(MAX_FAILURES - 1)

    out = rig.job()

    assert out["needs_review"] == [op_id]
    assert rig.rows() == [(op_id, "NEEDS_REVIEW")] and rig.graph.events == []


@pytest.mark.parametrize("other", ["job", "resend"])
def test_two_claimants_of_one_listed_row_give_exactly_one_replay(tmp_path, monkeypatch, other):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()
    both_read = threading.Barrier(2, timeout=10)
    real = rig.coord.journal.claim_ended_erasure

    def claim(*args: Any, **kwargs: Any) -> bool:
        both_read.wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(rig.coord.journal, "claim_ended_erasure", claim)
    second = rig.job if other == "job" else rig.send
    results: list[dict[str, Any]] = []
    threads = [
        threading.Thread(target=lambda run=run: results.append(run())) for run in (rig.job, second)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert len(results) == 2
    assert rig.graph.events == ["delete", "turns"]
    assert rig.rows() == [(op_id, "COMMITTED")]


def test_a_failing_row_is_counted_and_marked_and_the_next_row_still_runs(tmp_path, caplog):
    rig = _Rig(tmp_path)
    memory = rig.failing("memory")
    namespace = rig.failing("namespace")
    rig.due()

    def fail_once() -> None:
        rig.graph.hooks.clear()
        _canary()

    rig.graph.hooks["before_delete"] = fail_once
    caplog.set_level(logging.DEBUG)

    out = rig.job()

    # The failed row's own last_error has no memory id, so the memory erase counts it as unreachable.
    assert (out["failed"], out["finished_incomplete"]) == (1, [memory])
    assert rig.marked(namespace)
    row = rig.stored(namespace)
    assert row["erasure_retry_count"] == 2 and row["erasure_next_retry_at"] > row["updated_at"]
    assert row["last_error"] == "RuntimeError"
    assert CANARY not in caplog.text and CANARY not in str(out)
    [warning] = _warnings(caplog)
    assert namespace in warning and "RuntimeError" in warning


def test_the_eighth_failure_leads_to_review_at_the_next_run(tmp_path, caplog):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.count(MAX_FAILURES - 1)
    rig.due()
    rig.graph.hooks["before_delete"] = _fail

    assert rig.job()["failed"] == 1
    assert rig.stored(op_id)["erasure_retry_count"] == MAX_FAILURES
    rig.graph.hooks.clear()
    attempts = list(rig.fences.attempts)
    caplog.clear()

    out = rig.job()  # its retry time is an hour away

    assert out["needs_review"] == [op_id]
    assert rig.fences.attempts == attempts and rig.graph.events == []
    row = rig.stored(op_id)
    assert (row["state"], row["last_error"]) == (
        "NEEDS_REVIEW",
        f"{RETRIES_EXHAUSTED} (last: RuntimeError)",
    )
    assert rig.fences.entry()[0] == [op_id] and rig.fences.released == []
    [warning] = _warnings(caplog)
    assert op_id in warning and "menhir saga complete-erasure" in warning


def test_review_never_repeats_an_older_rows_exception_text(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.count(MAX_FAILURES)
    rig.sql("UPDATE graph_operations SET last_error = ?", f"RuntimeError: {CANARY}")

    assert rig.job()["needs_review"] == [op_id]

    assert rig.stored(op_id)["last_error"] == RETRIES_EXHAUSTED


def test_a_replay_that_drifts_is_reported_for_review_once(tmp_path, caplog):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()
    rig.graph.member_lists = [["n-1", "n-new"]]

    out = rig.job()

    assert out["needs_review"] == [op_id]
    rig.assert_quarantined_and_closed(op_id)
    [warning] = _warnings(caplog)
    assert op_id in warning and "menhir saga complete-erasure" in warning


def test_lost_ownership_with_the_row_still_ours_is_marked_and_counted(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()

    def lost(*args: Any, **kwargs: Any) -> None:
        raise SagaOwnershipLost(CANARY)

    monkeypatch.setattr(ErasureCoordinator, "replay_prepared_row", lost)

    out = rig.job()

    assert (out["failed"], out["lost"]) == (1, 0)
    assert rig.marked(op_id) and rig.stored(op_id)["erasure_retry_count"] == 2


def test_a_row_taken_during_the_replay_is_left_to_its_new_owner(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    rig.due()

    def taken(*args: Any, **kwargs: Any) -> None:
        rig.steal()
        raise SagaOwnershipLost(CANARY)

    monkeypatch.setattr(ErasureCoordinator, "replay_prepared_row", taken)

    out = rig.job()

    assert (out["failed"], out["lost"]) == (0, 1)
    assert rig.mark() == ("someone-else", None, 1)


def test_an_interrupted_replay_still_marks_the_row(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()

    def interrupted(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(ErasureCoordinator, "replay_prepared_row", interrupted)

    with pytest.raises(KeyboardInterrupt):
        rig.job()

    assert rig.marked(op_id)


def _waiting_pair(rig: _Rig) -> tuple[str, str]:
    """An unfinished memory erase and, prepared after it, an erase of its namespace."""
    rig.graph.erase_target_namespace_keys = lambda _uuid: [KEY]
    memory = rig.failing("memory")
    namespace = rig.failing("namespace")
    rig.due()
    return memory, namespace


def test_a_waiting_memory_erase_finishes_in_the_run_that_finishes_the_namespace(tmp_path):
    rig = _Rig(tmp_path)
    memory, namespace = _waiting_pair(rig)

    out = rig.job()

    assert out["finished"] == [namespace, memory] and out["waiting"] == 0
    assert rig.rows() == [(memory, "COMMITTED"), (namespace, "COMMITTED")]


def test_a_memory_erase_behind_a_quarantined_namespace_erase_keeps_waiting(tmp_path):
    rig = _Rig(tmp_path)
    memory, namespace = _waiting_pair(rig)
    owner = rig.stored(namespace)["owner_token"]
    rig.coord.journal.mark_needs_review(namespace, owner_token=owner)
    before = rig.stored(memory)

    out = rig.job()

    assert (out["waiting"], out["finished"], out["failed"]) == (1, [], 0)
    assert rig.stored(memory) == before and rig.graph.events == []


@pytest.mark.parametrize("claimant", ["marked", "abandoned"])
def test_a_held_recovery_gate_pauses_the_run(tmp_path, claimant):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    if claimant == "abandoned":
        rig.unmark(REMOTE, abandoned=True)
    rig.due()
    rig.hold_gate()
    before = rig.mark()

    out = rig.job()

    assert out["paused"] is True and out["finished"] == []
    assert rig.mark() == before and rig.graph.events == []


def test_a_mark_that_could_not_be_written_is_flushed_and_the_row_retried(tmp_path, monkeypatch):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()
    rig.graph.hooks["before_delete"] = _fail
    with monkeypatch.context() as patched:
        patched.setattr(
            rig.coord.journal, "record_erasure_attempt_ended", lambda *a, **k: _fail()
        )
        assert rig.job()["failed"] == 1
    assert not rig.marked(op_id) and erasure_ended_mark._PENDING
    rig.graph.hooks.clear()

    flushed = rig.job()  # writes the mark, which sets a new delay

    assert flushed["active"] == 1 and rig.marked(op_id)
    assert not erasure_ended_mark._PENDING
    rig.due()
    assert rig.job()["finished"] == [op_id]


def test_stopping_starts_no_further_row(tmp_path):
    rig = _Rig(tmp_path)
    memory = rig.failing("memory")
    namespace = rig.failing("namespace")
    rig.due()
    answers = iter([False, True])

    out = rig.job(should_stop=lambda: next(answers))

    assert out["stopped"] is True and out["finished"] == [namespace]
    assert rig.stored(memory)["state"] == "PREPARED" and rig.marked(memory)


def test_a_used_up_budget_claims_nothing(tmp_path):
    rig = _Rig(tmp_path)
    rig.crash("namespace")
    rig.due()
    before = rig.mark()

    out = rig.job(budget_s=0.0)

    assert out["stopped"] is True and rig.mark() == before


def test_a_listing_failure_fails_the_job_without_its_text(tmp_path, monkeypatch, caplog):
    rig = _Rig(tmp_path)
    monkeypatch.setattr(rig.coord.journal, "prepared_erasure_ids", _canary)
    caplog.set_level(logging.DEBUG)

    out = rig.job()

    assert out == {JOB_FAILED_KEY: True, "error_type": "RuntimeError"}
    assert CANARY not in caplog.text


@pytest.mark.parametrize("damaged_kind", ["ENTITY_DELETE", "EXPLICIT_ERASURE"])
def test_an_unreadable_row_does_not_stop_the_other_erases(tmp_path, caplog, damaged_kind):
    rig = _Rig(tmp_path)
    damaged = rig.failing("memory")
    healthy = rig.failing("namespace")
    rig.due()
    rig.sql(
        "UPDATE graph_operations SET operation_kind = ?, last_error = CAST(X'FF41' AS TEXT), "
        "created_at = ? WHERE op_id = ?",
        damaged_kind,
        PAST,
        damaged,
    )

    out = rig.job()

    assert out["finished"] == [healthy]
    is_erase = damaged_kind == "EXPLICIT_ERASURE"
    assert out["unclaimed"] == int(is_erase)
    warnings = _warnings(caplog)
    assert [damaged in w and "GraphOperationError" in w for w in warnings] == [True] * is_erase


def test_a_due_row_of_another_kind_is_never_claimed(tmp_path):
    rig = _Rig(tmp_path)
    op_id = rig.crash("namespace")
    rig.due()
    rig.sql("UPDATE graph_operations SET operation_kind = 'ENTITY_DELETE'")
    before = rig.stored(op_id)

    out = rig.job()

    assert not any(out.values())
    assert rig.stored(op_id) == before and rig.graph.events == []


def test_a_failing_namespace_key_lookup_claims_and_counts_nothing(tmp_path, caplog):
    rig = _Rig(tmp_path)
    op_id = rig.crash("memory")
    request = json.loads(rig.stored(op_id)["request_json"])
    del request["namespace_keys"]  # a row from before the keys were stored
    rig.sql("UPDATE graph_operations SET request_json = ?", json.dumps(request))
    rig.graph.erase_target_namespace_keys = lambda _uuid: _canary()
    rig.due()
    before = rig.stored(op_id)
    caplog.set_level(logging.DEBUG)

    out = rig.job()

    assert (out["unclaimed"], out["failed"]) == (1, 0)
    assert rig.stored(op_id) == before and rig.graph.events == []
    assert CANARY not in caplog.text
    [warning] = _warnings(caplog)
    assert op_id in warning and "RuntimeError" in warning


class _Ingest:
    async def recover_stale_enrichment_leases(self, limit: int = 100) -> tuple[int, int]:
        return 0, 0


@pytest.mark.parametrize("mode", ["live", "observe", "off"])
async def test_the_scheduler_registers_and_dispatches_the_job(monkeypatch, tmp_path, mode):
    monkeypatch.setenv("MENHIR_SAGA_RECONCILE_STARTUP_MODE", mode)
    graph = object()
    sched = MaintenanceScheduler(
        ingest_service=_Ingest(),
        graph_adapter=graph,
        lease_store=SchedulerLeaseStore(db_path=tmp_path / "lease.db"),
        structure_watcher_enabled=False,
        experience_counter_enabled=False,
    )
    only = sched._jobs["erasure_retry"]
    assert only.interval_s == 60.0
    calls: list[tuple[object, bool]] = []

    async def fake_job(adapter: object, *, should_stop: Any) -> dict[str, object]:
        calls.append((adapter, should_stop()))
        return {"finished": []}

    monkeypatch.setattr("menhir.services.maintenance_scheduler_runloop.erasure_retry", fake_job)
    sched._jobs.clear()
    sched._jobs["erasure_retry"] = only
    await sched._run_due_jobs()

    assert calls == [(graph, False)]
    assert only.runs == 1 and only.last_success is True, only


async def test_the_job_runs_off_the_event_loop(monkeypatch):
    seen: list[int] = []

    def run(adapter: object, *, should_stop: Any) -> dict[str, object]:
        seen.append(threading.get_ident())
        return {}

    monkeypatch.setattr("menhir.services.erasure_retry.run_erasure_retries", run)

    await erasure_retry(object(), should_stop=lambda: False)

    assert seen and seen[0] != threading.get_ident()
