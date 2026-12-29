"""S1 audit, lane 8: enrichment steps and retry policy (W30, W31, W34, W43-W47).

Every test here fails on the code as it stood before the lane; the invariant is in each docstring.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from menhir.services.enrichment_failures import classify_enrichment_failure
from menhir.services.ingest_gate import IngestGate

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# W31: failure classification
# ---------------------------------------------------------------------------


def test_typed_budget_error_with_no_message_is_graded_not_defaulted_to_retryable() -> None:
    """Invariant: a typed error is graded even when its message is absent (107)."""
    assert classify_enrichment_failure(None, error_type="EnrichmentDeadlineExceeded") != "retryable"
    assert classify_enrichment_failure(None, error_type="LlmBudgetExceeded") == "manual_review"


def test_untyped_empty_failure_stays_retryable() -> None:
    assert classify_enrichment_failure(None) == "retryable"


def test_per_job_budget_refusal_beats_a_chained_transient_payment_error() -> None:
    """Invariant: a deterministic per-job refusal is never retried, whatever it chains (108)."""
    per_job = "episode e1 exceeded its per-job LLM budget (14 calls, limit 10)"
    exc = RuntimeError(per_job)
    request = httpx.Request("POST", "https://provider.test/v1/chat/completions")
    exc.__context__ = openai.APIStatusError(
        "Error code: 402",
        response=httpx.Response(402, request=request, headers={"Retry-After": "120"}),
        body=None,
    )
    assert classify_enrichment_failure(exc) == "manual_review"


@pytest.mark.parametrize(
    "text",
    [
        "429 billing_hard_limit_reached",
        "Error code: 400 credit_balance_too_low",
        "credit_balance_exhausted: top up",
    ],
)
def test_billing_hard_limits_are_not_retryable(text: str) -> None:
    """Invariant: every billing marker the provider module recognises parks (109)."""
    assert classify_enrichment_failure(text) != "retryable"


def test_quarantine_failure_parks_for_review() -> None:
    from menhir.infrastructure.evidence_publication_intents import PublicationQuarantined

    exc = PublicationQuarantined("Graphiti evidence quarantined by publication intent (reason: tombstoned)")
    assert classify_enrichment_failure(exc, error_type="PublicationQuarantined") != "retryable"


# ---------------------------------------------------------------------------
# W30: retry policy
# ---------------------------------------------------------------------------


def test_failed_retry_delay_is_capped() -> None:
    """Invariant: the backoff never exceeds MAX_FAILED_RETRY_DELAY_S (112)."""
    from menhir.services.scheduler_tasks_queue import compute_failed_retry_delay_s

    assert compute_failed_retry_delay_s(40) <= 3600
    assert compute_failed_retry_delay_s(1) == 30


class _Ingest:
    def __init__(self) -> None:
        self.requeued: list[str] = []

    def get_queue_depth(self) -> int:
        return 0

    def get_max_enrichment_attempts(self) -> int:
        return 3

    def get_context_window_retry_attempts(self) -> int:
        return 6

    def get_llm_session_window_seconds(self) -> int:
        return 900

    async def requeue_failed_episode(self, episode_uuid: str) -> bool:
        self.requeued.append(episode_uuid)
        return True


class _Graph:
    def __init__(self, rows: list[dict], *, twin: bool = False) -> None:
        self.rows = rows
        self.twin = twin

    def fetch_failed_episode_retry_candidates(self, limit: int = 100) -> list[dict]:
        return list(self.rows)

    def linked_twin_artifact(self, episode_uuid: str):
        return {"uuid": "twin"} if self.twin else None

    def park_failed_episode_retry(self, episode_uuid: str, *, failed_at: str, reason: str) -> bool:
        return True


def _row(uuid: str, *, error: str, transient: int = 0, attempts: int = 1) -> dict:
    return {
        "uuid": uuid,
        "processing_state": "FAILED",
        "processing_attempts": attempts,
        "transient_retries": transient,
        "processing_error": error,
        "processing_completed_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
    }


@pytest.mark.asyncio
async def test_transient_cap_binds_context_window_rows_too() -> None:
    """Invariant: TRANSIENT_RETRY_CAP bounds every requeued class, not only 'retryable' (105)."""
    from menhir.services.scheduler_tasks_conflicts import TRANSIENT_RETRY_CAP, retry_process_candidate

    ingest = _Ingest()
    row = _row(
        "ctx-1",
        error="the request exceeds the available context size, try increasing it (n_ctx)",
        transient=TRANSIENT_RETRY_CAP,
    )
    with patch("menhir.services.scheduler_tasks_conflicts.record_failure_event"):
        action = await retry_process_candidate(
            _Graph([row]), ingest, row, 3, datetime.now(timezone.utc) + timedelta(days=1)
        )
    assert action == "exhausted"
    assert ingest.requeued == []


@pytest.mark.asyncio
async def test_one_failing_candidate_does_not_abort_the_pass() -> None:
    """Invariant: a per-row exception is counted and the pass continues (106)."""
    from menhir.services import scheduler_tasks_conflicts as mod

    rows = [_row("bad", error="Failed to load model"), _row("good", error="Failed to load model")]
    real = mod.retry_process_candidate

    async def _flaky(graph, ingest, row, max_attempts, now):
        if row["uuid"] == "bad":
            raise RuntimeError("boom")
        return await real(graph, ingest, row, max_attempts, now)

    with patch.object(mod, "retry_process_candidate", _flaky), patch.object(mod, "record_failure_event"):
        counts = await mod.retry_failed_enrichments(_Ingest(), _Graph(rows), failed_retry_limit=10)
    assert counts["errors"] == 1
    assert counts["requeued"] + counts["waiting"] == 1


# ---------------------------------------------------------------------------
# W43, W45: helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["2026-03-04T05:06:07+00:00", "2026-03-04T05:06:07Z", "2026-03-04T05:06:07", "2026-03-04T05:06:07[UTC]"],
)
def test_iso_reference_time_strings_are_honoured(value: str) -> None:
    """Invariant: a stored ISO string is parsed, never replaced by 'now' (096)."""
    from menhir.services.enrichment_steps_helpers import coerce_reference_time

    got = coerce_reference_time(value)
    assert got == datetime(2026, 3, 4, 5, 6, 7, tzinfo=timezone.utc)


def test_secret_straddling_the_diff_truncation_boundary_is_redacted_and_fits() -> None:
    """Invariant: redaction runs before truncation and the budget is judged on the final body (098)."""
    from menhir.services.enrichment_steps_helpers import compose_episode_body

    secret = "ghp_" + "a1B2c3D4e5" * 4
    for pad in range(0, 80):
        diff = "x" * (300 + pad) + " " + secret + " tail"
        body = compose_episode_body({"content": "c", "diff": diff}, 100)
        assert secret not in body
        assert secret[:20] not in body
        assert len(body) <= 4 * 100


# ---------------------------------------------------------------------------
# W44: synthetic edge repair
# ---------------------------------------------------------------------------


class _Adapter:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.threads: list[int] = []

    def update_edge_facts(self, updates: list[dict]) -> None:
        self.threads.append(threading.get_ident())
        self.updates.extend(updates)


def _ctx(llm: object | None, adapter: _Adapter) -> SimpleNamespace:
    return SimpleNamespace(episode_uuid="ep-1", llm=llm, graph_adapter=adapter, claim_fence=None)


def _synthetic(uuid: str, *, name: object = "rel") -> SimpleNamespace:
    from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX

    return SimpleNamespace(uuid=uuid, fact=f"{SYNTHETIC_FACT_PREFIX}Alice rel Bob", name=name)


@pytest.mark.asyncio
async def test_no_llm_still_strips_the_synthetic_prefix_off_the_loop() -> None:
    """Invariant: with no repair model the fallback is still written (097), on a worker thread."""
    from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX
    from menhir.services.enrichment_steps import _repair_synthetic_edge_facts

    adapter = _Adapter()
    await _repair_synthetic_edge_facts(_ctx(None, adapter), [_synthetic("e1")], "content")
    assert [u["fact_source"] for u in adapter.updates] == ["synthetic_fallback"]
    assert not adapter.updates[0]["fact"].startswith(SYNTHETIC_FACT_PREFIX)
    assert adapter.threads and adapter.threads[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_edge_with_no_name_does_not_raise() -> None:
    from menhir.services.enrichment_steps import _repair_synthetic_edge_facts

    adapter = _Adapter()
    llm = SimpleNamespace(repair_edge_facts=AsyncMock(return_value=["Alice knows Bob"]))
    await _repair_synthetic_edge_facts(_ctx(llm, adapter), [_synthetic("e1", name=None)], "content")
    assert adapter.updates[0]["fact_source"] == "llm_repaired"


@pytest.mark.asyncio
async def test_repaired_fact_is_stored_stripped() -> None:
    from menhir.services.enrichment_steps import _repair_synthetic_edge_facts

    adapter = _Adapter()
    llm = SimpleNamespace(repair_edge_facts=AsyncMock(return_value=["  Alice knows Bob  "]))
    await _repair_synthetic_edge_facts(_ctx(llm, adapter), [_synthetic("e1")], "content")
    assert adapter.updates[0]["fact"] == "Alice knows Bob"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["Alice knows Bob", "Alice\x7fknows Bob", "Alice\x85knows Bob"])
async def test_line_breaking_controls_are_rejected(bad: str) -> None:
    from menhir.services.enrichment_steps import _repair_synthetic_edge_facts

    adapter = _Adapter()
    llm = SimpleNamespace(repair_edge_facts=AsyncMock(return_value=[bad]))
    await _repair_synthetic_edge_facts(_ctx(llm, adapter), [_synthetic("e1")], "content")
    assert adapter.updates[0]["fact_source"] == "synthetic_fallback"


# ---------------------------------------------------------------------------
# W47: one namespace normalizer
# ---------------------------------------------------------------------------


def test_claimed_namespace_normalizes_padding_and_blank() -> None:
    """Invariant: every step reads the namespace through one normalizer (100)."""
    from menhir.services.enrichment_steps_helpers import claimed_namespace

    assert claimed_namespace(SimpleNamespace(claimed={"namespace": "  team-a "})) == "team-a"
    assert claimed_namespace(SimpleNamespace(claimed={"namespace": "   "})) == "default"
    assert claimed_namespace(SimpleNamespace(claimed={})) == "default"


# ---------------------------------------------------------------------------
# W46: quarantine and episodic edges
# ---------------------------------------------------------------------------


def _extraction_ctx(intents: object) -> object:
    from menhir.services.enrichment_steps import EnrichmentContext

    return EnrichmentContext(
        episode_uuid="ep-q",
        claimed={"namespace": "team-a", "content": "hello"},
        started=perf_counter(),
        processing_attempts=1,
        worker_id="w1",
        graph_adapter=MagicMock(),
        graphiti_client=SimpleNamespace(),
        lifecycle_service=None,
        llm=None,
        ingest_gate=IngestGate(1),
        processing_steps_total=5,
        settings_record_revisions=False,
        ready_warning_ms=8000,
        graphiti_add_episode_timeout_s=300.0,
        graphiti_episode_max_estimated_tokens=12000,
        get_queue_depth=lambda: 0,
        evidence_publication_intents=intents,
    )


@pytest.mark.asyncio
async def test_quarantined_publication_fails_the_episode_instead_of_stamping_it() -> None:
    """Invariant: a publication intent that did not finalize never reaches READY (099b)."""
    from menhir.infrastructure.evidence_publication_intents import PublicationQuarantined
    from menhir.services import enrichment_steps_extraction as mod

    intents = MagicMock()
    intents.begin.return_value = SimpleNamespace(dispatch_allowed=True, intent_key="k", status="OPEN")
    intents.finalize_remote_outcome.return_value = SimpleNamespace(
        finalized=False, reason="tombstoned", candidate_count=1, tombstone_count=1
    )
    result = SimpleNamespace(episode=SimpleNamespace(uuid="remote-1"))
    ctx = _extraction_ctx(intents)
    with (
        patch.object(mod, "add_episode_with_timeout", AsyncMock(return_value=result)),
        patch.object(mod, "_stamp_progress", AsyncMock()),
        patch.object(mod, "record_lifecycle_event"),
        patch.object(mod, "stamp_and_finalize", AsyncMock()) as stamp,
    ):
        with pytest.raises(PublicationQuarantined):
            await mod.run_graphiti_extraction(ctx, finalize_under_gate=True)
    stamp.assert_not_awaited()


@pytest.mark.asyncio
async def test_link_artifact_edge_uuids_reach_the_metadata_stamp() -> None:
    """Invariant: finalize-from-link passes the twin's MENTIONS uuids on (099a)."""
    from menhir.services import enrichment_steps_early as mod

    ctx = _extraction_ctx(None)
    ctx.claimed["resolved_episode_uuid"] = "twin-1"
    ctx.graph_adapter.linked_twin_artifact.return_value = {
        "resolved_episode_uuid": "twin-1",
        "completed": True,
        "entity_uuids": ["n1"],
        "edge_uuids": [],
        "episodic_edge_uuids": ["m1", "m2"],
    }
    with patch.object(mod, "stamp_and_finalize", AsyncMock()) as stamp:
        assert await mod.finalize_from_link(ctx) is True
    result = stamp.await_args.args[1]
    assert [e.uuid for e in result.episodic_edges] == ["m1", "m2"]


# ---------------------------------------------------------------------------
# Review round 1: namespace through the pipeline, event-loop offload, task retention
# ---------------------------------------------------------------------------


class _SpyGate:
    def __init__(self) -> None:
        self.group_ids: list[str] = []

    def acquire(self, group_id: str):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            self.group_ids.append(group_id)
            yield

        return _cm()


@pytest.mark.asyncio
async def test_padded_namespace_is_normalized_through_finalize_from_link() -> None:
    """Invariant: the gate group sees the normalized namespace (100)."""
    from dataclasses import replace

    from menhir.services import enrichment_steps_early as mod

    ctx = _extraction_ctx(None)
    gate = _SpyGate()
    ctx = replace(ctx, ingest_gate=gate)
    ctx.claimed["namespace"] = "  team-a "
    ctx.claimed["resolved_episode_uuid"] = "twin-1"
    ctx.graph_adapter.linked_twin_artifact.return_value = {
        "resolved_episode_uuid": "twin-1",
        "completed": True,
        "entity_uuids": ["n1"],
    }
    with patch.object(mod, "stamp_and_finalize", AsyncMock()):
        assert await mod.finalize_from_link(ctx) is True
    assert gate.group_ids == ["team-a"]


@pytest.mark.asyncio
async def test_stamp_progress_and_mark_ready_run_off_the_event_loop() -> None:
    """Invariant: step graph writes execute on a worker thread, never the loop thread (095)."""
    from menhir.services.enrichment_steps_finalize import _mark_ready, _stamp_progress

    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    class _A:
        def update_episode_processing(self, *a, **k) -> bool:
            seen["stamp"] = threading.get_ident()
            return True

        def mark_episode_ready(self, *a, **k) -> bool:
            seen["ready"] = threading.get_ident()
            return True

    ctx = SimpleNamespace(
        episode_uuid="e", worker_id="w", processing_steps_total=5, graph_adapter=_A(),
        claimed={}, claim_fence=None, gate_fence=None,
    )
    await _stamp_progress(ctx, stage="x")
    await _mark_ready(
        ctx, resolved_episode_uuid="r", nodes_touched=0, edges_touched=0, node_uuids=[], edge_uuids=[]
    )
    assert seen["stamp"] != loop_thread
    assert seen["ready"] != loop_thread


@pytest.mark.asyncio
async def test_detached_ingest_write_task_is_retained_until_done() -> None:
    """Invariant: a detached ingest write is strongly referenced while pending (010)."""
    from menhir.core import backend_runtime_data_ops_ingest as mod

    release = asyncio.Event()

    async def _work() -> None:
        await release.wait()

    task = asyncio.create_task(_work())
    mod._retain_task(task)
    assert task in mod._INGEST_WRITE_TASKS
    release.set()
    await task
    await asyncio.sleep(0)
    assert task not in mod._INGEST_WRITE_TASKS


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [False, True])
async def test_failure_logs_omit_private_exception_details(recorded, monkeypatch, caplog) -> None:
    from menhir.services import enrichment_steps_failure as step

    caplog.set_level("INFO", logger=step.logger.name)
    ctx = SimpleNamespace(
        episode_uuid="ep-1", worker_id="worker", started=perf_counter(), claimed={"namespace": "audit-project"},
        graph_adapter=MagicMock(), claim_fence=None, failure_text_epoch=None,
        processing_attempts=1, get_queue_depth=lambda: 0,
    )
    ctx.graph_adapter.mark_episode_failed.return_value = recorded
    monkeypatch.setattr(step, "_coverage_receipt", MagicMock(return_value=None))
    for name in ("record_lifecycle_event", "record_mcp_event", "record_failure_event"):
        monkeypatch.setattr(step, name, MagicMock())

    try:
        raise RuntimeError("PRIVATE_ENRICHMENT_MARKER")
    except RuntimeError as exc:
        await step.handle_enrichment_failure(ctx, exc)

    assert step.record_failure_event.call_count == int(recorded)
    if recorded:
        assert step.record_mcp_event.call_args.kwargs.get("namespace") == "audit-project"
    assert "PRIVATE_ENRICHMENT_MARKER" not in caplog.text
    assert "RuntimeError" in caplog.text
    assert "ep-1" in caplog.text


@pytest.mark.asyncio
async def test_repair_logs_omit_private_exception_details(caplog) -> None:
    from menhir.services.enrichment_steps import _repair_synthetic_edge_facts

    caplog.set_level("DEBUG", logger="menhir.services.enrichment_steps")
    adapter = _Adapter()
    llm = SimpleNamespace(repair_edge_facts=AsyncMock(side_effect=RuntimeError("PRIVATE_ENRICHMENT_MARKER")))
    await _repair_synthetic_edge_facts(_ctx(llm, adapter), [_synthetic("e1")], "content")
    assert adapter.updates[0]["fact_source"] == "synthetic_fallback"
    assert "PRIVATE_ENRICHMENT_MARKER" not in caplog.text
    assert "RuntimeError" in caplog.text
