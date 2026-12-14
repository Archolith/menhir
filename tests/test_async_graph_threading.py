"""Thread-affinity checks for synchronous graph calls in async services (#1261, #1271)."""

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
