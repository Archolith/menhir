"""Scheduler failure text names the exception class, never the exception message.

A job's exception message can quote memory content, and both `status_snapshot()` and the recorded
failure/MCP events are read far from the run that produced them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

CANARY = "KESTREL"


def _chained_failure() -> Exception:
    """A RuntimeError raised from another error, both messages carrying the canary."""
    try:
        raise ValueError(f"inner {CANARY} memory text")
    except ValueError as inner:
        raise RuntimeError(f"outer {CANARY} memory text") from inner


async def _run_failing_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from menhir.services import maintenance_scheduler as ms
    from menhir.services import maintenance_scheduler_runloop as ms_runloop
    from menhir.services.scheduler_lease import SchedulerLeaseStore

    failures: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(ms_runloop, "record_failure_event", lambda **kw: failures.append(kw))
    monkeypatch.setattr(ms_runloop, "record_mcp_event", lambda **kw: events.append(kw))

    class _Ingest:
        def get_queue_depth(self) -> int:
            return 0

    sched = ms.MaintenanceScheduler(
        ingest_service=_Ingest(),
        graph_adapter=object(),
        lease_store=SchedulerLeaseStore(db_path=tmp_path / "scheduler-lease.db"),
    )

    async def passthrough(coro, operation):
        return await coro

    monkeypatch.setattr(sched, "_await_job_under_lease", passthrough)

    async def job() -> dict[str, object]:
        raise _chained_failure()

    state = sched._jobs["retry_failed_enrichments"]
    await sched._run_job(state, "scheduler_retry_failed_enrichments", job())
    return sched, state, failures, events


async def test_failure_text_carries_no_exception_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sched, state, failures, events = await _run_failing_job(monkeypatch, tmp_path)

    assert CANARY not in str(sched.status_snapshot())
    assert CANARY not in str(state.last_result)
    assert failures and events
    for recorded in [*failures, *events]:
        assert CANARY not in str(recorded)

    [failure] = failures
    assert failure["error_type"] == "RuntimeError"
    assert failure["error"] == "RuntimeError"
    assert failure["classification"] == "scheduler_error"
    assert "Traceback (most recent call last):" in failure["traceback_text"]
    assert "ValueError" in failure["traceback_text"]
    assert "RuntimeError" in failure["traceback_text"]
    assert CANARY not in failure["traceback_text"]

    [event] = events
    assert event["error"] == "RuntimeError"
