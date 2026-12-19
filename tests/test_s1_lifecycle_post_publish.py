"""S1 lane "lifecycle", job Z2 (W15 post-publish): post-publish best-effort steps must never fail a published episode.

Copies the offline fixture style from tests/test_attempt_ownership_fences.py and
tests/test_s1_enrichment_steps_retry_policy.py.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
from menhir.infrastructure.publish_fence import FenceLost, PublishFenced, find_fence_exception
from menhir.domain.models import FreshnessState
from menhir.services import enrichment_steps_stamp as stamp
from menhir.services.enrichment_steps_stamp import stamp_and_finalize

pytestmark = pytest.mark.unit

_EXECUTOR = object()  # stands in for the claim-fence transaction


async def _hang(*args: object, **kwargs: object) -> None:
    await asyncio.sleep(3600)


@asynccontextmanager
async def _async_cm():
    yield


def _adapter() -> MagicMock:
    adapter = MagicMock()
    adapter.mark_episode_ready.return_value = True
    adapter.mark_episode_failed.return_value = True
    adapter.update_episode_processing.return_value = True
    adapter.stamp_ingest_metadata.return_value = SimpleNamespace(nodes_touched=1, edges_touched=1)
    adapter.fetch_node_freshness.return_value = {}
    adapter.update_edge_facts.return_value = 0
    adapter.anchor_semantic_to_structural.return_value = 0
    adapter.list_structure_projects.return_value = []
    return adapter


def _ctx(adapter: MagicMock, lifecycle: SimpleNamespace, llm: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        episode_uuid="ep-z2",
        claimed={"namespace": "team-a"},
        started=0.0,
        processing_attempts=1,
        worker_id="w15",
        graph_adapter=adapter,
        graphiti_client=SimpleNamespace(),
        lifecycle_service=lifecycle,
        llm=llm,
        ingest_gate=MagicMock(acquire=MagicMock(return_value=_async_cm())),
        processing_steps_total=5,
        settings_record_revisions=False,
        ready_warning_ms=8000,
        graphiti_add_episode_timeout_s=1.0,
        graphiti_episode_max_estimated_tokens=0,
        get_queue_depth=lambda: 0,
        inferred_self_mode="enforce",
        claim_fence=None,
        gate_fence=None,
    )


def _graphiti_result(nodes: list[SimpleNamespace], edges: list[SimpleNamespace]) -> SimpleNamespace:
    return SimpleNamespace(
        episode=SimpleNamespace(uuid="resolved-z2"),
        nodes=list(nodes),
        edges=list(edges),
        episodic_edges=[],
    )


def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    write_fence_lost: bool = False,
    timeouts: bool = False,
    repair_hang: bool = False,
    correlation_hang: bool = False,
    rehydrate_hang: bool = False,
    rehydrate_error: bool = False,
    anchor_error: bool = False,
) -> tuple[MagicMock, SimpleNamespace, SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    adapter = _adapter()
    lifecycle = SimpleNamespace(
        rehydrate_node=AsyncMock(return_value=None),
        record_conflict_pair=AsyncMock(return_value=("group", 0)),
    )
    llm = SimpleNamespace(repair_edge_facts=AsyncMock(return_value=["Alice knows Bob"]))
    if repair_hang:
        llm.repair_edge_facts = AsyncMock(side_effect=_hang)
    ctx = _ctx(adapter, lifecycle, llm)
    node = SimpleNamespace(uuid="n1", name="n1", content="c")
    edge = SimpleNamespace(uuid="e1", fact="[synthetic] Alice knows Bob", fact_source=None)
    result = _graphiti_result([node], [edge])

    checks = {"n": 0}

    def _fence_check(ctx: SimpleNamespace) -> None:
        checks["n"] += 1
        if write_fence_lost and checks["n"] > 1:  # check 1 precedes the first post-publish step
            # The claim moved (or an erase marked the episode) between publish and this step.
            raise FenceLost("erase_marker")

    monkeypatch.setattr(stamp, "_fence_check", _fence_check)

    async def _fenced_write_off_loop(ctx: SimpleNamespace, call):
        return call(_EXECUTOR)

    import menhir.services.enrichment_steps_finalize as finalize

    monkeypatch.setattr(stamp, "_fenced_write_off_loop", _fenced_write_off_loop)
    monkeypatch.setattr(finalize, "_fenced_write_off_loop", _fenced_write_off_loop)
    monkeypatch.setattr(stamp, "_stamp_progress", AsyncMock())
    monkeypatch.setattr(stamp, "_mark_ready", AsyncMock(return_value=True))

    if timeouts:
        import menhir.services.enrichment_steps_repair as repair

        monkeypatch.setattr(repair, "_POST_PUBLISH_CALL_TIMEOUT_S", 0.05)
    from menhir.services.correlation_service import CorrelationService

    if correlation_hang:
        monkeypatch.setattr(
            CorrelationService, "check_correlation", AsyncMock(side_effect=_hang)
        )
    else:
        monkeypatch.setattr(
            CorrelationService,
            "check_correlation",
            AsyncMock(return_value=SimpleNamespace(results=[], related=0, merged=0, conflicts=0)),
        )

    if rehydrate_hang:
        lifecycle.rehydrate_node = AsyncMock(side_effect=_hang)
    if rehydrate_error:
        lifecycle.rehydrate_node = AsyncMock(side_effect=RuntimeError("boom"))
    if anchor_error:
        monkeypatch.setattr(
            stamp,
            "_anchor_to_structural_entities",
            MagicMock(side_effect=GraphOperationNotImplemented("neo4j", "anchor_semantic_to_structural")),
        )

    return adapter, ctx, lifecycle, llm, result


@pytest.mark.asyncio
async def test_hung_post_publish_calls_time_out_and_episode_still_marked_ready(monkeypatch) -> None:
    """A hung repair_edge_facts (LLM-only) is bounded via enrichment_steps_repair's timeout so the
    episode is still marked ready, not failed. Correlation and rehydrate run as plain awaits
    (to_thread graph writes a timeout would abandon), so they are not hung here."""
    adapter, ctx, lifecycle, llm, result = _run(
        monkeypatch,
        timeouts=True,
        repair_hang=True,
    )
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}

    async with asyncio.timeout(5):
        await stamp_and_finalize(ctx, result)

    stamp._mark_ready.assert_awaited()
    adapter.mark_episode_failed.assert_not_called()
    llm.repair_edge_facts.assert_awaited()
    lifecycle.rehydrate_node.assert_awaited()


@pytest.mark.asyncio
async def test_slow_correlation_and_rehydrate_writes_are_not_cancelled_by_a_timeout(
    monkeypatch,
) -> None:
    """Correlation and rehydrate run graph writes in threads; the post-publish timeout must not
    cancel them. A call slower than the (shortened) timeout still runs to completion."""
    from menhir.services.correlation_service import CorrelationService

    adapter, ctx, lifecycle, _llm, result = _run(monkeypatch, timeouts=True)
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}
    finished: list[str] = []

    async def _slow_correlation(*_a: object, **_k: object) -> SimpleNamespace:
        await asyncio.sleep(0.3)
        finished.append("correlation")
        return SimpleNamespace(results=[], related=0, merged=0, conflicts=0)

    async def _slow_rehydrate(*_a: object, **_k: object) -> bool:
        await asyncio.sleep(0.3)
        finished.append("rehydrate")
        return True

    monkeypatch.setattr(CorrelationService, "check_correlation", _slow_correlation)
    lifecycle.rehydrate_node = _slow_rehydrate

    await stamp_and_finalize(ctx, result)

    assert finished == ["correlation", "rehydrate"]
    stamp._mark_ready.assert_awaited()


@pytest.mark.asyncio
async def test_post_publish_errors_do_not_fail_episode(monkeypatch) -> None:
    """rehydrate_node raising RuntimeError does not fail the episode."""
    adapter, ctx, lifecycle, llm, result = _run(monkeypatch, rehydrate_error=True)
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}

    await stamp_and_finalize(ctx, result)

    stamp._mark_ready.assert_awaited()
    adapter.mark_episode_failed.assert_not_called()


@pytest.mark.asyncio
async def test_anchor_graph_operation_not_implemented_still_propagates(monkeypatch) -> None:
    """#1254: GraphOperationNotImplemented from structural anchoring is not swallowed."""
    adapter, ctx, lifecycle, llm, result = _run(monkeypatch, anchor_error=True)
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}

    with pytest.raises(GraphOperationNotImplemented):
        await stamp_and_finalize(ctx, result)


@pytest.mark.asyncio
async def test_claim_lost_before_post_publish_skips_writes_without_failure(monkeypatch) -> None:
    """A FenceLost/erase-marked claim at a post-publish write propagates to the worker: no further
    post-publish writes, no ready mark, no compensation, no failure counter."""
    adapter, ctx, lifecycle, llm, result = _run(monkeypatch, write_fence_lost=True)
    compensate_if_erased = MagicMock()
    monkeypatch.setattr(stamp, "_compensate_if_erased", compensate_if_erased)

    with pytest.raises(FenceLost):
        await stamp_and_finalize(ctx, result)

    lifecycle.record_conflict_pair.assert_not_called()
    adapter.update_edge_facts.assert_not_called()
    adapter.mark_episode_failed.assert_not_called()
    stamp._mark_ready.assert_not_awaited()
    compensate_if_erased.assert_not_called()


def _wrap_implicit_context(inner: BaseException) -> Exception:
    try:
        raise inner
    except type(inner):
        try:
            raise RuntimeError("wrapped without from")
        except RuntimeError as outer:
            return outer


def _wrap_suppressed_context(inner: BaseException) -> Exception:
    try:
        raise inner
    except type(inner):
        try:
            raise RuntimeError("suppressed context") from None
        except RuntimeError as outer:
            return outer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raised",
    [
        PublishFenced("erasing_ops"),
        _wrap_implicit_context(FenceLost("erase_marker")),
        ExceptionGroup("batch", [PublishFenced("erase_marker")]),
    ],
    ids=["direct_publish_fenced", "implicit_context_fence_lost", "exception_group_publish_fenced"],
)
async def test_link_self_tiers_propagates_direct_and_wrapped_fence_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
) -> None:
    """#1348: link_self_tiers must propagate PublishFenced and wrapped FenceLost/PublishFenced."""
    adapter, ctx, _lifecycle, _llm, result = _run(monkeypatch)
    result.self_bound = True
    monkeypatch.setattr(stamp, "_receipt_self_bound", lambda _r: True)
    adapter.link_self_tiers.side_effect = raised

    with pytest.raises(type(raised)) as exc_info:
        await stamp_and_finalize(ctx, result)

    assert find_fence_exception(exc_info.value) is not None
    stamp._mark_ready.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raised",
    [
        PublishFenced("erasing_ops"),
        _wrap_implicit_context(FenceLost("erase_marker")),
        ExceptionGroup("batch", [FenceLost("erase_marker")]),
    ],
    ids=["direct_publish_fenced", "implicit_context_fence_lost", "exception_group_fence_lost"],
)
async def test_post_publish_best_effort_propagates_wrapped_fence_exceptions(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
) -> None:
    """#1348: post-publish best-effort blocks must not swallow wrapped fence exceptions."""
    adapter, ctx, lifecycle, _llm, result = _run(monkeypatch)
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}
    lifecycle.rehydrate_node = AsyncMock(side_effect=raised)

    with pytest.raises(type(raised)) as exc_info:
        await stamp_and_finalize(ctx, result)

    assert find_fence_exception(exc_info.value) is not None
    stamp._mark_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_publish_suppressed_context_fence_treated_as_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative control: ``raise ... from None`` hides an earlier fence, so best-effort continues."""
    adapter, ctx, lifecycle, _llm, result = _run(monkeypatch)
    adapter.fetch_node_freshness.return_value = {"n1": FreshnessState.COMPRESSED}
    lifecycle.rehydrate_node = AsyncMock(
        side_effect=_wrap_suppressed_context(FenceLost("erase_marker"))
    )

    await stamp_and_finalize(ctx, result)

    stamp._mark_ready.assert_awaited()
