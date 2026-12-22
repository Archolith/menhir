"""Thread-affinity checks for synchronous graph calls in async services (#935, #1261, #1271)."""

from threading import get_ident
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.domain.models import ProcessingState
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
        claimed={"processing_started_at": "start"}, graph_adapter=SimpleNamespace(mark_episode_failed=mark),
    )
    await handle_enrichment_failure(ctx, RuntimeError("failed"))
    assert len(calls) == 1 and calls[0][1:] == ("ep", "worker", "start")
    assert calls[0][0] != get_ident()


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
