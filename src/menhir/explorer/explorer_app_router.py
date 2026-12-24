"""Explorer route registration.

Part of menhir.explorer.app; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from typing import Any
from fastapi import HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from menhir.explorer.recall_lab import (
    DEFAULT_ARMS, RecallLabRequest, redact_recall_lab_history_row, run_recall_lab,
)
from menhir.explorer.recall_packet_prototype import (
    QUERY_FILTERED_PACKET_VERSION, build_query_filtered_recall_packet,
)
from menhir.explorer.extraction_lab import (
    ExtractionLabRequest, redact_extraction_lab_history_row, run_extraction_lab,
)
from menhir.explorer.bench_runs import (
    BenchRunCatalog, BenchRunTaskReader, CONTRACT_VERSION, _outcome_counts, _filtered_task_ids, _nav_neighbors, _normalize_outcome, _outcome_from_primary,
)
from menhir.privacy import redact_rows
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.mcp.telemetry import telemetry_store
from menhir.explorer.explorer_app_core import (
    QueryFilteredPacketRequest, JSONResponse, FEATURE_WINDOWS, TEMPLATES,
)
from menhir.explorer.explorer_app_helpers import (
    _recent_episodes, _queued_episodes, _failed_episodes, _recovered_episodes, _successful_episodes, _recent_sessions, _flagged_nodes, _candidates, _search_entities, _node_detail, _session_detail, _graph_elements, _session_graph_elements, _feature_report, _reveal, _redact_detail, _redact_session, _redact_graph_elements, _runtime_recall_service, _runtime_llm, _recall_lab_store, _extraction_lab_store, _require_explorer_readonly, _require_explorer_agent, _request_graph_backend,
)
from menhir.mcp.withheld import withheld_fields


def create_explorer_router() -> Any:
    """Create an APIRouter with all explorer routes for mounting onto an app.

    Routes assume app.state.graph_backend and app.state.candidate_service are available.
    """
    from fastapi import APIRouter, Depends

    # Tier enforcement is applied to the ROUTER, not written into each route body.
    # api/routes.py carries 23 explicit `_require_tier(...)` calls across its own endpoints;
    # this router carried 36 routes and zero. Enforcing per-route here would fix the 36 that
    # exist and silently exempt the 37th, which is the failure mode this codebase keeps
    # reproducing. A router-level dependency cannot be forgotten by a new route.
    #
    # readonly is the FLOOR. The mutating routes below re-assert a higher tier in their own
    # bodies; the dependency does not weaken those.
    router = APIRouter(dependencies=[Depends(_require_explorer_readonly)])

    @router.get("/explorer", response_class=HTMLResponse)
    async def explorer_home(request: Request) -> HTMLResponse:
        repo_obj = _request_graph_backend(request)
        rev = _reveal(request)
        # CF-107: the explorer shares its event loop with the API and MCP surfaces, so a page that
        # runs its queries inline parks all three. This handler alone makes nine round trips.
        episodes = await asyncio.to_thread(_recent_episodes, repo_obj)
        pending = await asyncio.to_thread(PendingActionStore().fetch_pending, limit=50)
        return TEMPLATES.TemplateResponse(
            request,
            "index.html",
            {
                "queued_episodes": redact_rows(await asyncio.to_thread(_queued_episodes, repo_obj), reveal=rev),
                "successful_episodes": redact_rows(await asyncio.to_thread(_successful_episodes, repo_obj), reveal=rev),
                "failed_episodes": redact_rows(await asyncio.to_thread(_failed_episodes, repo_obj), reveal=rev),
                "recovered_episodes": redact_rows(await asyncio.to_thread(_recovered_episodes, repo_obj), reveal=rev),
                "episodes": redact_rows(episodes, reveal=rev),
                "sessions": redact_rows(await asyncio.to_thread(_recent_sessions, repo_obj), reveal=rev),
                "flagged": redact_rows(await asyncio.to_thread(_flagged_nodes, repo_obj), reveal=rev),
                "candidates": redact_rows(await asyncio.to_thread(_candidates, repo_obj), reveal=rev),
                "entities": redact_rows(await asyncio.to_thread(_search_entities, repo_obj, ""), reveal=rev),
                "pending_actions": redact_rows(pending, reveal=rev),
                "mcp_events": redact_rows(telemetry_store.fetch_recent(limit=50), reveal=rev),
                "initial_episode_uuid": episodes[0]["uuid"] if episodes else "",
                "privacy_redact": not rev,
            },
        )

    @router.get("/explorer/features", response_class=HTMLResponse)
    async def feature_dashboard(
        request: Request,
        window: str = Query(default="all"),
    ) -> HTMLResponse:
        if window not in FEATURE_WINDOWS:
            window = "all"
        return TEMPLATES.TemplateResponse(
            request,
            "features.html",
            {"report": await asyncio.to_thread(_feature_report, window)},
        )

    @router.get("/explorer/recall-lab", response_class=HTMLResponse)
    async def recall_lab_dashboard(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "recall_lab.html",
            {
                "default_arms": DEFAULT_ARMS,
                "privacy_redact": not _reveal(request),
            },
        )

    @router.post("/explorer/api/recall-lab/run", response_class=JSONResponse)
    async def recall_lab_api(request: Request, body: RecallLabRequest) -> JSONResponse:
        # Above the router-level readonly floor: runs live recall and can spend
        # LLM/embedder budget even when the run is not saved.
        _require_explorer_agent()
        recall_service = _runtime_recall_service(request)
        if recall_service is None:
            raise HTTPException(
                status_code=503,
                detail="Recall Lab requires the full Menhir runtime",
            )
        reveal = _reveal(request)
        payload = await run_recall_lab(
            recall_service,
            body,
            reveal=reveal,
            judge_llm=_runtime_llm(request),
        )
        # Request scope cannot prove the ownership of every contribution to a run.
        # Do not offer this payload to a history store, including an injected store.
        payload["saved"] = False
        payload["saved_run_id"] = None
        payload["save_reason"] = "unverified_scope"
        return JSONResponse(payload)

    @router.get("/explorer/api/recall-lab/history", response_class=JSONResponse)
    async def recall_lab_history(request: Request, limit: int = Query(default=100, ge=1, le=500)) -> JSONResponse:
        rows = await asyncio.to_thread(
            _recall_lab_store(request).fetch_recall_lab_runs,
            limit=limit,
        )
        reveal = _reveal(request)
        return JSONResponse({"runs": [redact_recall_lab_history_row(r, reveal=reveal) for r in rows]})

    @router.get("/explorer/api/recall-lab/history/{run_id}", response_class=JSONResponse)
    async def recall_lab_history_detail(request: Request, run_id: int) -> JSONResponse:
        row = await asyncio.to_thread(
            _recall_lab_store(request).fetch_recall_lab_run,
            run_id,
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Recall Lab run not found")
        return JSONResponse(redact_recall_lab_history_row(row, reveal=_reveal(request)))

    @router.get("/explorer/extraction-lab", response_class=HTMLResponse)
    async def extraction_lab_dashboard(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "extraction_lab.html",
            {
                "privacy_redact": not _reveal(request),
            },
        )

    @router.post("/explorer/api/extraction-lab/run", response_class=JSONResponse)
    async def extraction_lab_api(request: Request, body: ExtractionLabRequest) -> JSONResponse:
        # Above the router-level readonly floor: a real extraction -- LLM calls plus an
        # extraction_lab_runs row. A readonly token must not be able to spend extraction budget.
        _require_explorer_agent()
        payload = await run_extraction_lab(body, graph_backend=_request_graph_backend(request))
        result_payload = payload.model_dump(mode="json")
        store = _extraction_lab_store(request)
        run_id = await asyncio.to_thread(
            store.record_extraction_lab_run,
            request_payload=body.model_dump(mode="json"),
            result_payload=result_payload,
        )
        result_payload["saved"] = run_id is not None
        result_payload["saved_run_id"] = run_id
        return JSONResponse(result_payload)

    @router.get("/explorer/api/extraction-lab/history", response_class=JSONResponse)
    async def extraction_lab_history(request: Request, limit: int = Query(default=100, ge=1, le=500)) -> JSONResponse:
        rows = await asyncio.to_thread(
            _extraction_lab_store(request).fetch_extraction_lab_runs,
            limit=limit,
        )
        reveal = _reveal(request)
        return JSONResponse({"runs": [redact_extraction_lab_history_row(r, reveal=reveal) for r in rows]})

    @router.get("/explorer/api/extraction-lab/history/{run_id}", response_class=JSONResponse)
    async def extraction_lab_history_detail(request: Request, run_id: int) -> JSONResponse:
        row = await asyncio.to_thread(_extraction_lab_store(request).fetch_extraction_lab_run, run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Extraction Lab run not found")
        return JSONResponse(redact_extraction_lab_history_row(row, reveal=_reveal(request)))

    @router.get("/explorer/api/features", response_class=JSONResponse)
    async def feature_dashboard_api(
        request: Request,
        window: str = Query(default="all"),
    ) -> JSONResponse:
        if window not in FEATURE_WINDOWS:
            window = "all"
        return JSONResponse(await asyncio.to_thread(_feature_report, window))

    @router.get("/explorer/partials/queue", response_class=HTMLResponse)
    async def queue_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_queue.html",
            {"queued_episodes": redact_rows(await asyncio.to_thread(_queued_episodes, _request_graph_backend(request)), reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/failed", response_class=HTMLResponse)
    async def failed_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_failed.html",
            {"failed_episodes": redact_rows(await asyncio.to_thread(_failed_episodes, _request_graph_backend(request)), reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/successful", response_class=HTMLResponse)
    async def successful_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_successful.html",
            {"successful_episodes": redact_rows(await asyncio.to_thread(_successful_episodes, _request_graph_backend(request)), reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/recovered", response_class=HTMLResponse)
    async def recovered_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_recovered.html",
            {"recovered_episodes": redact_rows(await asyncio.to_thread(_recovered_episodes, _request_graph_backend(request)), reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/pending_actions", response_class=HTMLResponse)
    async def pending_actions_partial(request: Request) -> HTMLResponse:
        pending = await asyncio.to_thread(PendingActionStore().fetch_pending, limit=50)
        return TEMPLATES.TemplateResponse(
            request,
            "_pending_actions.html",
            {"pending_actions": redact_rows(pending, reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/mcp_events", response_class=HTMLResponse)
    async def mcp_events_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_mcp_events.html",
            {"mcp_events": redact_rows(telemetry_store.fetch_recent(limit=50), reveal=_reveal(request))},
        )

    @router.get("/explorer/partials/episodes", response_class=HTMLResponse)
    async def episodes_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, "_episodes.html", {"episodes": redact_rows(await asyncio.to_thread(_recent_episodes, _request_graph_backend(request)), reveal=_reveal(request))})

    @router.get("/explorer/partials/sessions", response_class=HTMLResponse)
    async def sessions_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, "_sessions.html", {"sessions": redact_rows(await asyncio.to_thread(_recent_sessions, _request_graph_backend(request)), reveal=_reveal(request))})

    @router.get("/explorer/partials/flagged", response_class=HTMLResponse)
    async def flagged_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, "_flagged.html", {"flagged": redact_rows(await asyncio.to_thread(_flagged_nodes, _request_graph_backend(request)), reveal=_reveal(request))})

    @router.get("/explorer/partials/candidates", response_class=HTMLResponse)
    async def candidates_partial(request: Request) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(request, "_candidates.html", {"candidates": redact_rows(await asyncio.to_thread(_candidates, _request_graph_backend(request)), reveal=_reveal(request))})

    @router.post("/explorer/candidates/{uuid}/approve", response_class=JSONResponse)
    async def approve_candidate(request: Request, uuid: str) -> JSONResponse:
        # Above the router-level readonly floor: mutates graph state by promoting a candidate
        # into the memory graph.
        _require_explorer_agent()
        result = await request.app.state.candidate_service.approve(uuid)
        if result["status"] == "not_found":
            raise HTTPException(status_code=404, detail="Candidate not found")
        return JSONResponse(result)

    @router.post("/explorer/candidates/{uuid}/reject", response_class=JSONResponse)
    async def reject_candidate(request: Request, uuid: str) -> JSONResponse:
        # Above the router-level readonly floor: mutates graph state by rejecting a candidate,
        # which is durable and not reversible from this UI.
        _require_explorer_agent()
        result = await request.app.state.candidate_service.reject(uuid)
        if result["status"] == "not_found":
            raise HTTPException(status_code=404, detail="Candidate not found")
        return JSONResponse(result)

    @router.get("/explorer/partials/entities", response_class=HTMLResponse)
    async def entities_partial(request: Request, query: str = Query(default="", max_length=120)) -> HTMLResponse:
        return TEMPLATES.TemplateResponse(
            request,
            "_entities.html",
            {"entities": redact_rows(await asyncio.to_thread(_search_entities, _request_graph_backend(request), query), reveal=_reveal(request)), "query": query},
        )

    @router.get("/explorer/partials/node/{uuid}", response_class=HTMLResponse)
    async def node_detail_partial(request: Request, uuid: str) -> HTMLResponse:
        detail = await asyncio.to_thread(_node_detail, _request_graph_backend(request), uuid)
        if detail is None:
            raise HTTPException(status_code=404, detail="Node not found")
        detail = _redact_detail(detail, reveal=_reveal(request))
        if detail.get("withheld"):
            detail = {**detail, **withheld_fields(detail["withheld"])}
        return TEMPLATES.TemplateResponse(request, "_detail.html", {"detail": detail})

    @router.get("/explorer/partials/session/{session_id}", response_class=HTMLResponse)
    async def session_detail_partial(request: Request, session_id: str) -> HTMLResponse:
        detail = await asyncio.to_thread(_session_detail, _request_graph_backend(request), session_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Session not found")
        detail = _redact_session(detail, reveal=_reveal(request))
        return TEMPLATES.TemplateResponse(request, "_session_detail.html", {"session": detail})

    @router.get("/explorer/api/graph/{uuid}", response_class=JSONResponse)
    async def graph_api(request: Request, uuid: str, depth: int = Query(default=1, ge=1, le=2)) -> JSONResponse:
        detail = await asyncio.to_thread(_node_detail, _request_graph_backend(request), uuid)
        if detail is None:
            raise HTTPException(status_code=404, detail="Node not found")
        elements = await asyncio.to_thread(_graph_elements, _request_graph_backend(request), uuid, depth)
        payload: dict[str, Any] = {"elements": _redact_graph_elements(elements, reveal=_reveal(request))}
        if detail.get("withheld"):
            payload |= withheld_fields(detail["withheld"])
        return JSONResponse(payload)

    @router.get("/explorer/api/session/{session_id}", response_class=JSONResponse)
    async def session_graph_api(request: Request, session_id: str) -> JSONResponse:
        detail = await asyncio.to_thread(_session_detail, _request_graph_backend(request), session_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Session not found")
        elements = await asyncio.to_thread(_session_graph_elements, _request_graph_backend(request), session_id)
        return JSONResponse({"elements": _redact_graph_elements(elements, reveal=_reveal(request))})

    @router.post("/explorer/privacy/{state}", response_class=JSONResponse)
    async def set_privacy(request: Request, state: str) -> JSONResponse:
        """Per-browser privacy toggle via the ``menhir_reveal`` cookie.

        ``state=hide`` sets reveal=0 (redact); ``state=reveal`` sets reveal=1 (show, honored
        only on a loopback bind by ``_reveal``). Returns the effective state.

        DELIBERATELY left at the router's readonly floor despite being a POST. It mutates a
        per-browser cookie, not server state, and the direction that matters -- reveal -- is
        independently gated: ``_reveal`` honours the cookie only on a loopback bind, so setting
        it from a proxied request grants nothing. Escalating this to agent would restrict
        turning redaction ON, which is the safe direction.
        """
        if state not in ("hide", "reveal"):
            raise HTTPException(status_code=400, detail="state must be 'hide' or 'reveal'")
        resp = JSONResponse({"redact": state == "hide"})
        resp.set_cookie("menhir_reveal", "1" if state == "reveal" else "0", httponly=False, samesite="strict")
        return resp

    # ---- Benchmark Tasks (Recall Lab integration) ----

    def _bench_catalog(request: Request) -> BenchRunCatalog:
        catalog = getattr(request.app.state, "bench_run_catalog", None)
        if catalog is None:
            from menhir.explorer.bench_runs import default_bench_run_provider
            catalog = default_bench_run_provider()
            request.app.state.bench_run_catalog = catalog
        return catalog

    def _bench_task_reader(request: Request) -> BenchRunTaskReader:
        existing = getattr(request.app.state, "bench_task_reader", None)
        if existing is not None:
            return existing
        catalog = _bench_catalog(request)
        reader = BenchRunTaskReader(
            catalog=catalog,
            repo_provider=lambda: _request_graph_backend(request),
        )
        request.app.state.bench_task_reader = reader
        return reader

    @router.get("/explorer/recall-lab/bench-runs", response_class=HTMLResponse)
    async def bench_runs_list(request: Request) -> HTMLResponse:
        rev = _reveal(request)
        catalog = _bench_catalog(request)
        runs = catalog.list_runs()
        return TEMPLATES.TemplateResponse(
            request,
            "bench_runs.html",
            {"runs": runs, "privacy_redact": not rev, "configured": catalog.is_configured},
        )

    @router.get("/explorer/recall-lab/bench-runs/{run_id}", response_class=HTMLResponse)
    async def bench_run_detail(
        request: Request,
        run_id: str,
        outcome: str = Query(default="all"),
    ) -> HTMLResponse:
        rev = _reveal(request)
        catalog = _bench_catalog(request)
        run = catalog.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Benchmark run not found")
        outcome = _normalize_outcome(outcome)
        outcome_counts = _outcome_counts(run.tasks) if hasattr(run, "tasks") and run.tasks else {}
        return TEMPLATES.TemplateResponse(
            request,
            "bench_run_detail.html",
            {"run": run, "privacy_redact": not rev, "outcome": outcome, "outcome_counts": outcome_counts},
        )

    @router.get("/explorer/recall-lab/bench-runs/{run_id}/tasks/{namespace}", response_class=HTMLResponse)
    async def bench_task_detail(
        request: Request,
        run_id: str,
        namespace: str,
        outcome: str | None = Query(default=None),
    ) -> HTMLResponse:
        rev = _reveal(request)
        reader = _bench_task_reader(request)
        task = reader.get_task_detail(run_id, namespace, reveal=rev)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if not outcome or outcome not in ("all", "failed", "passed", "unscored"):
            outcome = _outcome_from_primary(task.get("primary_outcome"))
        # Compute prev/next within the same outcome category
        run_obj = _bench_catalog(request).get_run(run_id)
        prev_ns: str | None = None
        next_ns: str | None = None
        nav_position: int = 0
        nav_total: int = 0
        if run_obj is not None and hasattr(run_obj, "tasks") and run_obj.tasks:
            ordered = _filtered_task_ids(run_obj.tasks, outcome)
            nav_total = len(ordered)
            prev_ns, next_ns = _nav_neighbors(ordered, namespace)
            try:
                nav_position = ordered.index(namespace) + 1
            except ValueError:
                nav_position = 0
        nav_label = {"all": "Task", "failed": "Failed task", "passed": "Passed task", "unscored": "Not scored task"}.get(outcome or "all", "Task")
        return TEMPLATES.TemplateResponse(
            request,
            "bench_task_detail.html",
            {
                "task": task,
                "privacy_redact": not rev,
                "outcome": outcome,
                "prev_task": prev_ns,
                "next_task": next_ns,
                "nav_position": nav_position,
                "nav_total": nav_total,
                "nav_label": nav_label,
            },
        )

    @router.get("/explorer/api/recall-lab/bench-runs", response_class=JSONResponse)
    async def bench_runs_api(request: Request) -> JSONResponse:
        rev = _reveal(request)
        catalog = _bench_catalog(request)
        runs = catalog.list_runs()
        payload = {
            "contract": CONTRACT_VERSION,
            "runs": [
                {
                    "run_id": r.run_id,
                    "label": r.label,
                    "variant": r.variant,
                    "model": r.model,
                    "total_items": r.total_items,
                    "completed_items": r.completed_items,
                    "is_active": r.is_active,
                    "graph_source_run_id": r.live_graph_source_run_id,
                    "source_warning": r.source_warning,
                    "arm": r.arm,
                    "started_at": r.started_at,
                }
                for r in runs
            ],
        }
        if not rev:
            from menhir.explorer.bench_runs import _redact_nested
            payload = _redact_nested(payload)
        return JSONResponse(payload)

    @router.get("/explorer/api/recall-lab/bench-runs/{run_id}", response_class=JSONResponse)
    async def bench_run_api(request: Request, run_id: str) -> JSONResponse:
        rev = _reveal(request)
        catalog = _bench_catalog(request)
        run = catalog.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Benchmark run not found")
        payload = {
            "contract": CONTRACT_VERSION,
            "run_id": run.run_id,
            "label": run.label,
            "variant": run.variant,
            "model": run.model,
            "total_items": run.total_items,
            "completed_items": run.completed_items,
            "is_active": run.is_active,
            "graph_source_run_id": run.live_graph_source_run_id,
            "source_warning": run.source_warning,
            "arm": run.arm,
            "started_at": run.started_at,
            "menhir_commit": run.menhir_commit,
            "bench_commit": run.bench_commit,
            "attempts": run.attempts,
            "noncanonical": run.noncanonical,
            "resumed": run.resumed,
            "phases": run.phases,
            "harness_exit": run.harness_exit,
            "arms": run.arms,
            "tasks": [
                {
                    "namespace": t.namespace,
                    "question_id": t.question_id,
                    "question": t.question,
                    "question_type": t.question_type,
                    "turns": t.turns,
                    "typed_assertions": t.typed_assertions,
                    "scalar_views": t.scalar_views,
                    "graph_available": t.graph_available,
                    "source_warning": t.source_warning,
                    "scalar_consolidated": t.scalar_consolidated,
                    "ready": t.ready,
                }
                for t in run.tasks
            ],
        }
        if not rev:
            from menhir.explorer.bench_runs import _redact_nested
            payload = _redact_nested(payload)
        return JSONResponse(payload)

    @router.get("/explorer/api/recall-lab/bench-runs/{run_id}/tasks/{namespace}", response_class=JSONResponse)
    async def bench_task_api(request: Request, run_id: str, namespace: str) -> JSONResponse:
        reader = _bench_task_reader(request)
        task = reader.get_task_detail(run_id, namespace, reveal=_reveal(request))
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return JSONResponse(task)

    @router.post(
        "/explorer/api/recall-lab/bench-runs/{run_id}/tasks/{namespace}/recall-packet",
        response_class=JSONResponse,
    )
    async def bench_task_query_filtered_packet_api(
        request: Request,
        run_id: str,
        namespace: str,
        body: QueryFilteredPacketRequest,
    ) -> JSONResponse:
        """Select with production recall, then type and budget the selected evidence."""
        # Above the router-level readonly floor. Runs PRODUCTION recall and budgets evidence --
        # the same resource-spending class as the recall/extraction lab endpoints above.
        _require_explorer_agent()
        reader = _bench_task_reader(request)
        task = reader.get_task_detail(run_id, namespace, reveal=_reveal(request))
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        recall_service = _runtime_recall_service(request)
        if recall_service is None:
            raise HTTPException(
                status_code=503,
                detail="Query-filtered packets require the full Menhir runtime",
            )

        recall_request = RecallLabRequest(
            query=body.query,
            namespace=namespace,
            limit=body.limit,
            candidate_k=max(50, body.limit),
            include_session=True,
            include_superseded=False,
            include_invalidated=True,
            judge=False,
            arms=[DEFAULT_ARMS[0]],
        )
        recall_payload = await run_recall_lab(
            recall_service,
            recall_request,
            reveal=_reveal(request),
            judge_llm=None,
        )
        arms = list(recall_payload.get("arms") or [])
        arm = arms[0] if arms else None
        if not arm or not arm.get("ok") or arm.get("degraded"):
            detail = (arm or {}).get("error") or (arm or {}).get("search_error")
            raise HTTPException(
                status_code=502,
                detail=f"Production recall failed: {detail or 'unknown error'}",
            )

        full_packet = (
            (task.get("live_graph") or {}).get("recall_packet")
            or {"version": None, "sections": []}
        )
        packet = build_query_filtered_recall_packet(
            full_packet,
            arm.get("results") or [],
            body.query,
            authority_layer=arm.get("authority_layer") or [],
            max_chars=body.max_chars,
            max_general=body.max_general,
        )
        return JSONResponse(
            {
                "contract": QUERY_FILTERED_PACKET_VERSION,
                "run_id": run_id,
                "namespace": namespace,
                "retrieval": {
                    "arm": arm.get("id"),
                    "result_count": len(arm.get("results") or []),
                    "candidates_evaluated": arm.get("candidates_evaluated"),
                    "elapsed_ms": arm.get("elapsed_ms"),
                    "authority_layer": arm.get("authority_layer"),
                },
                "packet": packet,
            }
        )

    return router
