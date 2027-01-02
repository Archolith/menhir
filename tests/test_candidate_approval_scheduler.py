"""Offline tests for the ``advance_candidate_approvals`` scheduler job.

The job resumes structured candidate approvals that are waiting on an evidence episode: it lists
the stuck rows off the event loop, then re-drives each one through the candidate service. The
properties tested here:

- the job is registered only when a candidate service is wired, on a 60s interval;
- the runloop branch hands the job the candidate service and the graph adapter;
- the listing cutoff is an ISO instant in the same format the claim stores, and the batch is
  bounded;
- one row that raises does not stop the rest, and the counts separate advanced, in-progress and
  failed rows;
- a resume never passes an evidence tier, and always passes the row's namespace;
- review_candidate names the phase a candidate is stuck in, and list_candidates renders the
  approval state of a structured row.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.list_candidates import ListCandidatesTool
from menhir.mcp.tools.ingest.review_candidate import ReviewCandidateTool
from menhir.services.maintenance_scheduler import MaintenanceScheduler
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals

pytestmark = pytest.mark.unit

JOB = "advance_candidate_approvals"


# ---------------------------------------------------------------------------
# Registration: only when a candidate service is wired
# ---------------------------------------------------------------------------


class _Ingest:
    def get_queue_depth(self) -> int:
        return 0


def _scheduler(**kwargs: Any) -> MaintenanceScheduler:
    return MaintenanceScheduler(ingest_service=_Ingest(), graph_adapter=object(), **kwargs)


def test_job_is_registered_only_with_a_candidate_service() -> None:
    assert JOB not in _scheduler()._jobs
    assert JOB not in _scheduler(candidate_service=None)._jobs

    scheduler = _scheduler(candidate_service=object())
    assert JOB in scheduler._jobs
    assert scheduler._jobs[JOB].interval_s == 60.0


# ---------------------------------------------------------------------------
# Runloop: the branch hands the job the service and the graph adapter
# ---------------------------------------------------------------------------


def test_runloop_branch_calls_the_task_with_the_service_and_the_adapter(monkeypatch) -> None:
    from menhir.services import maintenance_scheduler_runloop as ms_runloop

    calls: list[tuple[Any, Any]] = []

    async def _recording_task(candidate_service: Any, graph_adapter: Any) -> dict[str, int]:
        calls.append((candidate_service, graph_adapter))
        return {"listed": 0, "advanced": 0, "in_progress": 0, "failed": 0, "errors": 0}

    monkeypatch.setattr(ms_runloop, "advance_candidate_approvals", _recording_task)
    monkeypatch.setattr(ms_runloop, "record_mcp_event", lambda **kw: None)
    monkeypatch.setattr(ms_runloop, "record_failure_event", lambda **kw: None)

    service = object()
    adapter = object()
    scheduler = MaintenanceScheduler(
        ingest_service=_Ingest(), graph_adapter=adapter, candidate_service=service
    )
    for key, job in scheduler._jobs.items():
        if key != JOB:
            job.last_started_at = "2999-01-01T00:00:00+00:00"

    asyncio.run(scheduler._run_due_jobs())

    assert calls == [(service, adapter)]
    state = scheduler._jobs[JOB]
    assert state.runs == 1
    assert state.last_success is True


# ---------------------------------------------------------------------------
# The task: the listing, the counts and the per-row call
# ---------------------------------------------------------------------------


class _RecordingAdapter:
    """Records the listing kwargs; returns the rows it was built with."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    def list_stuck_candidate_approvals(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append(kwargs)
        return self.rows


class _RecordingService:
    """Returns a status per uuid; a uuid mapped to an exception raises instead."""

    def __init__(self, statuses: dict[str, Any], *, embedded: int = 0) -> None:
        self.statuses = statuses
        self.embedded = embedded
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fill_calls: list[dict[str, Any]] = []

    async def approve(self, uuid: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((uuid, kwargs))
        outcome = self.statuses.get(uuid, {"status": "approved", "uuid": uuid})
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def fill_missing_vectors(self, **kwargs: Any) -> int:
        self.fill_calls.append(kwargs)
        return self.embedded


def _rows(*uuids: str) -> list[dict[str, Any]]:
    return [
        {"uuid": uuid, "namespace": "tenant-a", "approval_state": "ingesting"}
        for uuid in uuids
    ]


def test_listing_cutoff_is_an_iso_instant_300s_before_now() -> None:
    adapter = _RecordingAdapter([])
    service = _RecordingService({})

    before = datetime.now().astimezone()
    asyncio.run(advance_candidate_approvals(service, adapter))
    after = datetime.now().astimezone()

    [call] = adapter.calls
    assert set(call) == {"binding_older_than", "limit"}
    assert call["limit"] == 20
    cutoff_text = call["binding_older_than"]
    assert cutoff_text.endswith("+00:00")
    cutoff = datetime.fromisoformat(cutoff_text)
    assert cutoff.utcoffset() == timedelta(0)
    # ~300s before now: the window is the default binding_stale_s.
    assert before - timedelta(seconds=305) <= cutoff <= after - timedelta(seconds=295)


def test_custom_limit_and_binding_stale_s_are_honoured() -> None:
    adapter = _RecordingAdapter([])
    service = _RecordingService({})

    before = datetime.now().astimezone()
    asyncio.run(
        advance_candidate_approvals(service, adapter, limit=7, binding_stale_s=45.0)
    )
    after = datetime.now().astimezone()

    [call] = adapter.calls
    assert call["limit"] == 7
    cutoff = datetime.fromisoformat(call["binding_older_than"])
    assert before - timedelta(seconds=50) <= cutoff <= after - timedelta(seconds=40)


def test_a_raising_row_does_not_stop_the_others() -> None:
    adapter = _RecordingAdapter(_rows("c-1", "c-2", "c-3"))
    service = _RecordingService({"c-2": RuntimeError("graph down")})

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result == {
        "listed": 3, "advanced": 2, "in_progress": 0, "failed": 0, "skipped": 0,
        "errors": 1, "embedded": 0,
    }
    assert [uuid for uuid, _ in service.calls] == ["c-1", "c-2", "c-3"]


def test_counts_separate_advanced_in_progress_and_failed() -> None:
    adapter = _RecordingAdapter(_rows("a", "b", "c", "d", "e", "f"))
    service = _RecordingService({
        "a": {"status": "approved", "uuid": "a"},
        "b": {"status": "already_approved", "uuid": "b"},
        "c": {"status": "approval_in_progress", "phase": "binding"},
        "d": {"status": "failed", "reason": "fenced:epoch_moved"},
        "e": {"status": "not_found"},
        "f": {"status": "unsupported", "reason": "ingest_unavailable"},
    })

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result == {
        "listed": 6, "advanced": 2, "in_progress": 1, "failed": 3, "skipped": 0,
        "errors": 0, "embedded": 0,
    }


def test_approve_gets_the_namespace_and_never_an_evidence_tier() -> None:
    adapter = _RecordingAdapter(_rows("c-1"))
    service = _RecordingService({})

    asyncio.run(advance_candidate_approvals(service, adapter))

    [(_uuid, kwargs)] = service.calls
    assert kwargs == {"namespace": "tenant-a", "resume_only": True}
    assert "evidence_tier" not in kwargs


def test_a_skipped_candidate_is_counted_and_not_failed() -> None:
    # B3 / F3: listed as ingesting, failed before the call: the service answers skipped.
    adapter = _RecordingAdapter(_rows("c-1"))
    service = _RecordingService({"c-1": {"status": "skipped", "uuid": "c-1"}})

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result["skipped"] == 1 and result["failed"] == 0 and result["advanced"] == 0


def test_a_stale_rejecting_row_is_resumed_through_reject() -> None:
    rows = [{"uuid": "c-9", "namespace": "tenant-a", "approval_state": "rejecting"}]
    adapter = _RecordingAdapter(rows)

    class _Service(_RecordingService):
        async def reject(self, uuid: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append((uuid, {"reject": True, **kwargs}))
            return {"status": "rejected", "uuid": uuid}

    service = _Service({})
    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert service.calls == [("c-9", {"reject": True, "namespace": "tenant-a"})]
    assert result["advanced"] == 1


def test_the_listing_runs_off_the_event_loop_thread() -> None:
    loop_thread = asyncio.run(_listing_thread_id())

    class _ThreadRecordingAdapter(_RecordingAdapter):
        threads: list[int]

        def list_stuck_candidate_approvals(self, **kwargs: Any) -> list[dict[str, Any]]:
            self.threads.append(threading.get_ident())
            return super().list_stuck_candidate_approvals(**kwargs)

    recording = _ThreadRecordingAdapter([])
    recording.threads = []
    asyncio.run(advance_candidate_approvals(_RecordingService({}), recording))

    assert recording.threads and recording.threads[0] != loop_thread


async def _listing_thread_id() -> int:
    return threading.get_ident()


def test_embedded_count_is_reported_and_fill_runs_with_limit_20() -> None:
    adapter = _RecordingAdapter(_rows("c-1"))
    service = _RecordingService({}, embedded=3)

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result["embedded"] == 3
    assert service.fill_calls == [{"limit": 20}]


def test_fill_runs_even_when_no_candidate_is_listed() -> None:
    adapter = _RecordingAdapter([])
    service = _RecordingService({}, embedded=2)

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result["listed"] == 0
    assert result["embedded"] == 2
    assert service.fill_calls == [{"limit": 20}]


def test_a_raising_fill_only_counts_as_an_error() -> None:
    class _FailingFill(_RecordingService):
        async def fill_missing_vectors(self, **kwargs: Any) -> int:
            self.fill_calls.append(kwargs)
            raise RuntimeError("embed down")

    adapter = _RecordingAdapter(_rows("c-1"))
    service = _FailingFill({})

    result = asyncio.run(advance_candidate_approvals(service, adapter))

    assert result == {
        "listed": 1, "advanced": 1, "in_progress": 0, "failed": 0,
        "skipped": 0, "errors": 1, "embedded": 0,
    }


# ---------------------------------------------------------------------------
# review_candidate: the phase a candidate is stuck in
# ---------------------------------------------------------------------------


def _review(backend: Any) -> ReviewCandidateTool:
    tool = ReviewCandidateTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return tool


def _review_backend(*, approve: dict[str, Any]) -> MagicMock:
    backend = MagicMock()
    backend.fetch_candidate = AsyncMock(return_value={"uuid": "c-a"})
    backend.approve_candidate = AsyncMock(return_value=approve)
    backend.reject_candidate = AsyncMock(return_value=True)
    backend.fetch_memory_by_uuid = AsyncMock(return_value={"uuid": "c-a"})
    return backend


def _refusal(tool: ReviewCandidateTool, **kwargs: Any) -> tuple[str, str]:
    with pytest.raises(McpToolRefusal) as caught:
        asyncio.run(tool.endpoint(**kwargs))
    return caught.value.code, str(caught.value)


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("ingesting", "waiting for its evidence episode to be processed"),
        ("binding", "writing its facts"),
        ("rejecting", "being rejected"),
    ],
)
def test_approve_in_progress_names_the_phase(phase: str, expected: str) -> None:
    backend = _review_backend(
        approve={"status": "approval_in_progress", "uuid": "c-a", "phase": phase}
    )
    code, message = _refusal(_review(backend), uuid="c-a", decision="approve")
    assert code == "approval_in_progress"
    assert expected in message


def test_approve_in_progress_without_a_phase_blames_another_caller() -> None:
    backend = _review_backend(approve={"status": "approval_in_progress", "uuid": "c-a"})
    code, message = _refusal(_review(backend), uuid="c-a", decision="approve")
    assert code == "approval_in_progress"
    assert "another caller" in message


def test_approve_unsupported_ingest_unavailable_explains_the_process() -> None:
    backend = _review_backend(
        approve={"status": "unsupported", "reason": "ingest_unavailable"}
    )
    code, message = _refusal(_review(backend), uuid="c-a", decision="approve")
    assert code == "unsupported"
    assert "enrichment is not available in this process" in message


# ---------------------------------------------------------------------------
# list_candidates: the approval state of a structured row
# ---------------------------------------------------------------------------


def _list_tool(rows: list[dict[str, Any]]) -> ListCandidatesTool:
    backend = MagicMock()
    backend.list_candidates = AsyncMock(return_value=rows)
    tool = ListCandidatesTool()
    tool.get_backend = lambda: backend  # type: ignore[method-assign]
    return tool


@pytest.mark.parametrize("state", ["ingesting", "rejecting"])
def test_list_renders_the_approval_state_of_a_structured_row(state: str) -> None:
    tool = _list_tool([{
        "uuid": "c-1", "namespace": "tenant-a", "label": "uses postgres",
        "structured": {"subject_uuid": "s1", "assertions": []},
        "approval_state": state,
    }])
    out = asyncio.run(tool.endpoint())
    assert f"structured=yes approval_state={state}" in out
