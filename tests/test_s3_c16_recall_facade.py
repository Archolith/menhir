"""S3 C16 recall facade, recovery, and caller-boundary regressions."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request

from menhir.config import MemorySettings
from menhir.services import recall_pipeline_run
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService


def _service(**kwargs):
    return RecallService(
        graphiti_client=SimpleNamespace(), graph_adapter=SimpleNamespace(),
        scoring_service=ScoringService(), **kwargs,
    )


def test_conservative_facade_defaults_keep_frozen_and_experimental_flags_unchanged():
    settings = MemorySettings()
    service = _service()
    assert not service.scalar_view_authority_enabled
    assert not service.scalar_history_enabled
    assert not service.counting_enabled
    assert service.inferred_self_mode == "off"
    assert service.stale_lead_demotion is True  # #168 freeze, not a settings knob
    assert not settings.retrieval_tuning().enable_facet_shadow
    assert not settings.retrieval_tuning().enable_facet_candidates


def test_frozen_switches_are_not_reactivated_by_legacy_env(monkeypatch):
    from menhir.config.feature_flags import RETIRED

    pairs = (
        ("MENHIR_COUNT_ANCHOR_HINT_ENABLED", "anchored_count_hint"),
        ("MENHIR_STALE_LEAD_DEMOTION_ENABLED", "stale_lead_demotion"),
        ("MENHIR_PERSONAL_MEMORY_COUNTING_RECALL_AUTHORITY_ONLY", "counting_recall_authority_only"),
        ("MENHIR_PERSONAL_MEMORY_COUNTING_WORDING_ENABLED", "counting_wording_enabled"),
    )
    for var, _attr in pairs:
        monkeypatch.setenv(var, "false")
        assert "#168 freeze" in RETIRED[var]
    settings = MemorySettings.from_env()
    tuning = settings.retrieval_tuning()
    svc = _service()
    for _var, attr in pairs:
        assert getattr(svc, attr) is True
        assert not hasattr(settings, attr)
        assert not hasattr(tuning, attr)


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "field"), [
    ({"limit": -1}, "limit"), ({"limit": 0}, "limit"),
    ({"candidate_k": -1}, "candidate_k"), ({"candidate_k": 0}, "candidate_k"),
])
async def test_invalid_budgets_rejected_before_search(monkeypatch, options, field):
    run = AsyncMock()
    monkeypatch.setattr("menhir.services.recall_service.run_recall", run)
    with pytest.raises(ValueError, match=field):
        await _service().recall("example", **options)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_primary_search_propagates_programming_error():
    service = _service()
    async def incompatible_search(query):
        raise AssertionError("a bad signature must fail before entering the provider")

    service.graphiti_client.search_scored = incompatible_search
    with pytest.raises(TypeError, match="num_results"):
        await service.recall("example")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_cancelled", [False, True])
async def test_run_recall_waits_for_owned_lane_cleanup(monkeypatch, caller_cancelled):
    started = asyncio.Event()
    cleaned = asyncio.Event()
    route_ready = asyncio.Event()
    lane = None

    async def run_lane():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    async def pipeline(service, query, *, owned_tasks):
        nonlocal lane
        lane = asyncio.create_task(run_lane())
        owned_tasks.append(lane)
        await started.wait()
        route_ready.set()
        if caller_cancelled:
            await asyncio.Event().wait()
        raise RuntimeError("pipeline failed")

    monkeypatch.setattr(recall_pipeline_run, "_run_recall", pipeline)
    recall = asyncio.create_task(recall_pipeline_run.run_recall(_service(), "example"))
    await route_ready.wait()
    if caller_cancelled:
        recall.cancel()
    try:
        with pytest.raises(asyncio.CancelledError if caller_cancelled else RuntimeError):
            await recall
        assert cleaned.is_set()
        assert lane is not None and lane.done()
    finally:
        if lane is not None:
            await asyncio.gather(lane, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_rejects_rehydration_while_prior_work_is_draining(monkeypatch):
    service = _service()
    started = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()
    start_rehydration = AsyncMock()
    monkeypatch.setattr(service, "_fire_rehydration", start_rehydration)

    async def pending():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            draining.set()
            await release.wait()

    previous = asyncio.create_task(pending())
    service._track_rehydration_task(previous)
    await started.wait()
    shutdown = asyncio.create_task(service.shutdown())
    await draining.wait()
    try:
        service._schedule_rehydration("too-late")
        assert service._rehydration_tasks == {previous}
    finally:
        release.set()
        await shutdown
        await asyncio.sleep(0)
    service._schedule_rehydration("already-closed")
    assert not service._rehydration_tasks
    start_rehydration.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_server", [False, True])
async def test_remote_hook_sends_an_explicit_no_access_update(monkeypatch, old_server):
    from menhir.cli._backend_context import BackendContextBuilder

    calls = []

    async def post(url, *, json, headers):
        calls.append(json)
        assert url.endswith("/build_context")
        assert json["update_access"] is False

        def raise_for_status():
            if old_server:
                raise RuntimeError("server does not accept the no-touch option")

        return SimpleNamespace(raise_for_status=raise_for_status, json=lambda: {"context": "hello"})

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return SimpleNamespace(post=post)

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr("menhir.cli._backend_context.httpx.AsyncClient", FakeClient)
    hook = BackendContextBuilder("https://example.invalid")
    if old_server:
        with pytest.raises(RuntimeError, match="does not accept"):
            await hook.build_context("q")
    else:
        assert (await hook.build_context("q")).context == "hello"
    assert len(calls) == 1  # Never retry without the read-only option.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,wanted",
    [({}, {}), ({"update_access": True}, {}), ({"update_access": False}, {"update_access": False})],
)
async def test_backend_context_preserves_default_wire_and_allows_hook_opt_out(monkeypatch, options, wanted):
    import logging

    import httpx
    from fastapi import FastAPI

    from menhir.api import routes_handlers
    from menhir.api.routes_support import _BACKEND_METHODS, _required_tier_for_operation
    from menhir.core.backend_client import BackendClient
    from menhir.core.backend_runtime_data_ops_recall import RecallReadsMixin
    from menhir.domain.recall import RecallResult
    from menhir.services.context_builder import ContextBuilderService

    service = _service()
    service.recall = AsyncMock(return_value=RecallResult(
        query="example", preset="knowledge", results=[], candidates_evaluated=0, nodes_touched=0,
    ))
    backend = RecallReadsMixin()
    backend.built = SimpleNamespace(context_builder=ContextBuilderService(service))
    backend._effective_session_id = lambda: None
    monkeypatch.setattr(routes_handlers, "get_pinned_namespace", lambda: "")
    monkeypatch.setattr(routes_handlers, "get_request_tool_allowlist", lambda: None)
    monkeypatch.setattr(routes_handlers, "get_client_tool_allowlist", frozenset)
    wire = []
    app = FastAPI()

    @app.post("/api/internal/backend/{operation}")
    async def dispatch(request: Request, operation: str, body: dict):
        wire.append(body)
        return await routes_handlers.backend_invoke_impl(
            request, operation, body, backend_methods=_BACKEND_METHODS,
            required_tier_for_operation=_required_tier_for_operation,
            require_tier=lambda _tier: None, try_record_destructive_op_rest=lambda _op: None,
            resolve_caller_session=lambda _req: SimpleNamespace(session_id="test"),
            get_backend=lambda _req: backend, drain_background_errors=lambda _sid: [],
            logger=logging.getLogger(__name__),
        )

    async with httpx.AsyncClient(
        base_url="https://example.invalid", transport=httpx.ASGITransport(app=app),
    ) as transport:
        client = BackendClient("https://example.invalid", client=transport, settings=MemorySettings())
        await client.build_context("example", **options)

    assert len(wire) == 1
    assert {k: v for k, v in wire[0].items() if k == "update_access"} == wanted
    assert {k: v for k, v in service.recall.await_args.kwargs.items() if k == "update_access"} == wanted
