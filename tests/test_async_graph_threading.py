"""Thread-affinity checks for synchronous graph calls in async services (#935, #1261, #1271)."""

import asyncio
from threading import Event, get_ident
from time import perf_counter, sleep
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest

from menhir.domain.models import ProcessingState
from menhir.infrastructure.finish_in_thread import finish_in_thread
from menhir.services import enrichment_steps_failure
from menhir.services.enrichment_steps_failure import handle_enrichment_failure
from menhir.services.ingest_queue import IngestQueueMixin
from menhir.services.recall_support_frontier import RecallFrontierMixin

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("retry", [False, True])
async def test_queue_state_read_runs_off_loop(retry: bool) -> None:
    threads = []

    def fetch(uuid):
        threads.append(get_ident())
        return {"processing_state": ProcessingState.FAILED if retry else ProcessingState.PENDING}

    service = SimpleNamespace(
        graph_adapter=SimpleNamespace(fetch_episode_processing=fetch),
        _enrichment_enabled=True, _queued_episode_ids=set(),
        _ensure_enrichment_worker=AsyncMock(return_value=True),
        _enqueue_pending_episode=AsyncMock(return_value=True),
    )
    enqueue = IngestQueueMixin.requeue_failed_episode if retry else IngestQueueMixin.enqueue_pending_episode
    assert await enqueue(service, "ep")
    service._enqueue_pending_episode.assert_awaited_once_with("ep")
    assert len(threads) == 1 and threads[0] != get_ident()


async def test_failure_write_runs_off_loop_and_preserves_claim() -> None:
    calls = []

    def mark(uuid, text, **kwargs):
        calls.append((get_ident(), uuid, kwargs["worker_id"], kwargs["claim_started_at"]))
        return False  # Lost ownership. No failure events should be emitted.

    ctx = SimpleNamespace(
        started=perf_counter(), episode_uuid="ep", worker_id="worker",
        claimed={"processing_started_at": "start"}, claim_fence=None,
        failure_text_epoch=None, graph_adapter=SimpleNamespace(mark_episode_failed=mark),
    )
    await handle_enrichment_failure(ctx, RuntimeError("failed"))
    assert len(calls) == 1 and calls[0][1:] == ("ep", "worker", "start")
    assert calls[0][0] != get_ident()


async def test_shutdown_during_the_failure_write_still_reports_the_failure(monkeypatch) -> None:
    started, release, events = Event(), Event(), []

    def mark(*args, **kwargs):
        started.set()
        assert release.wait(5)
        events.append("written")
        return True

    for name in ("record_lifecycle_event", "record_mcp_event", "record_failure_event"):
        monkeypatch.setattr(enrichment_steps_failure, name, lambda name=name, **kwargs: events.append(name))
    ctx = SimpleNamespace(
        started=perf_counter(), episode_uuid="ep", worker_id="worker", claimed={}, processing_attempts=1,
        claim_fence=None, failure_text_epoch=None,
        get_queue_depth=lambda: 0, graph_adapter=SimpleNamespace(mark_episode_failed=mark),
    )
    task = asyncio.create_task(handle_enrichment_failure(ctx, RuntimeError("failed")))
    await asyncio.to_thread(started.wait, 5)
    for _ in range(2):  # A second cancel must not cut the wait short either.
        task.cancel()
        await asyncio.sleep(0.01)
    assert not task.done() and events == []
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["written", "record_lifecycle_event", "record_mcp_event", "record_failure_event"]


async def test_finish_in_thread_passes_on_results_and_errors() -> None:
    assert await finish_in_thread(lambda a, *, b: a + b, 1, b=2) == (3, None)
    with pytest.raises(ValueError, match="no"):
        await finish_in_thread(int, "no")


async def test_finish_in_thread_keeps_the_cancel_when_the_write_fails() -> None:
    started, release = Event(), Event()

    def write():
        started.set()
        assert release.wait(5)
        raise ValueError("write failed")

    task = asyncio.create_task(finish_in_thread(write))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    await asyncio.sleep(0.01)
    release.set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    assert isinstance(caught.value.__cause__, ValueError)


async def test_finish_in_thread_waits_quietly_inside_a_cancelled_anyio_scope(monkeypatch) -> None:
    """The scope repeats its cancel on every loop pass; without the shield the wait spins."""
    waits, real_wait = [], asyncio.wait

    async def counted(*args, **kwargs):
        waits.append(1)
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(asyncio, "wait", counted)
    outcome = []
    with anyio.move_on_after(0.02) as scope:
        outcome.append(await finish_in_thread(lambda: sleep(0.2) or "written"))
        await asyncio.sleep(5)
        outcome.append("not cancelled")
    assert outcome == [("written", None)]
    assert scope.cancelled_caught
    assert len(waits) <= 2


async def test_finish_in_thread_finishes_when_the_caller_times_out() -> None:
    written = []

    async def caller():
        _, cancelled = await finish_in_thread(lambda: (sleep(0.1), written.append("write")))
        written.append("report")
        if cancelled is not None:
            raise cancelled

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(caller(), 0.02)
    assert written == ["write", "report"]


async def test_finish_in_thread_reports_when_the_loop_is_closing() -> None:
    """``asyncio.run`` cancels every task at once, so the write must not be one of them."""
    written = []

    async def caller():
        _, cancelled = await finish_in_thread(lambda: (sleep(0.1), written.append("write")))
        written.append("report")
        if cancelled is not None:
            raise cancelled

    async def main():
        task = asyncio.create_task(caller())
        await asyncio.sleep(0.02)
        assert not task.done()

    await asyncio.to_thread(asyncio.run, main())
    assert written == ["write", "report"]


async def test_provenance_read_runs_off_loop() -> None:
    calls = []

    def fetch(*, namespace, candidate_uuids):
        calls.append((get_ident(), namespace, candidate_uuids))
        return []

    backend = SimpleNamespace(suppressible_provenance=fetch)
    service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=backend))
    result = await RecallFrontierMixin._plan_view_authority_suppression(
        service, "How many rare coins do I own right now?", "team", [{"uuid": "entity"}],
    )
    assert not result
    assert len(calls) == 1 and calls[0][1:] == ("team", ["entity"])
    assert calls[0][0] != get_ident()


async def test_falkor_publish_lock_key_read_runs_off_loop(monkeypatch) -> None:
    from menhir.infrastructure.falkor import _run_composed_publish
    from menhir.infrastructure.publish_fence import PublishFenced

    threads = []

    def refuse(repo, claim, *, error):
        threads.append(get_ident())
        raise error("queue_node_missing")

    monkeypatch.setattr("menhir.infrastructure.publish_fence.claim_lock_key", refuse)
    publish = AsyncMock()
    fence = SimpleNamespace(claim=SimpleNamespace(reserved_twin_uuid="twin"))
    with pytest.raises(PublishFenced, match="queue_node_missing"):
        await _run_composed_publish(object(), SimpleNamespace(), fence, publish, (), {})
    publish.assert_not_awaited()
    assert len(threads) == 1 and threads[0] != get_ident()


async def test_scalar_evidence_check_runs_off_loop(monkeypatch) -> None:
    from menhir.services import scalar_consolidation

    monkeypatch.setattr(scalar_consolidation, "_warned_no_scalar_evidence", False)
    threads = []

    def evidence_exists():
        threads.append(get_ident())
        return True

    targets = await scalar_consolidation.select_scalar_targets(
        SimpleNamespace(evidence_exists=evidence_exists),
        namespaces=["team"], perceiver_version="v2", max_namespaces=1,
    )
    assert targets == ["team"]
    assert len(threads) == 1 and threads[0] != get_ident()


async def test_verifier_seeding_runs_off_loop(monkeypatch) -> None:
    from menhir.core import runtime_scheduler

    threads = []
    scheduler = SimpleNamespace(start=AsyncMock(), status_snapshot=lambda: {"running": True})
    # A class, because _start_scheduler also uses the name in isinstance().
    fake_class = type("FakeScheduler", (), {"__new__": lambda cls, **kwargs: scheduler})
    monkeypatch.setattr(runtime_scheduler, "MaintenanceScheduler", fake_class)
    monkeypatch.setattr(runtime_scheduler, "_state", SimpleNamespace(scheduler=None))
    monkeypatch.setattr(runtime_scheduler, "make_view_embedder", lambda settings: None)
    monkeypatch.setattr(runtime_scheduler, "view_embedder_version", lambda settings: "test")
    monkeypatch.setattr(
        runtime_scheduler, "runtime_graph_backend", lambda built: SimpleNamespace(verifiers=lambda: "repo"),
    )
    monkeypatch.setattr(
        "menhir.services.verifier_sync.seed_default_verifiers",
        lambda repo: threads.append((repo, get_ident())),
    )
    built = SimpleNamespace(
        settings=SimpleNamespace(
            verifier_sync_enabled=True, structure_watcher_enabled=False, artifact_reconcile_mode="off",
        ),
        ingest_service=object(), graph_adapter=object(),
    )
    assert await runtime_scheduler._start_scheduler(built) is scheduler
    assert len(threads) == 1 and threads[0][0] == "repo" and threads[0][1] != get_ident()
