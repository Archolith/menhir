"""Memory/namespace deletion, flagging, stats, and phase3 endpoints.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

from typing import Any, Annotated
from fastapi import HTTPException, Query, Request
from .routes_handlers import (
    phase3_reset_impl, phase3_run_impl, phase3_status_impl, phase3_views_impl,
)
from .routes_support import (
    FlagResponse, Phase3ResetResponse, Phase3RunRequest, Phase3RunResponse, Phase3StatusResponse, Phase3ViewsResponse, StatsResponse, UnflagResponse, _capability_payload, _get_backend, _require_phase3_adapter, _require_runtime_context, _require_tier, _service_payload, _try_record_destructive_op_rest,
)
from menhir.api.routes_core import router
from menhir.domain.erasure import own_erase_id
from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS
from menhir.services.erasure_resend import NAMESPACE_ERASE_UNFINISHED, raise_if_refused

@router.delete("/memory/{uuid}")
async def delete_memory(request: Request, uuid: str) -> dict:
    _require_tier("operator")
    _try_record_destructive_op_rest("delete_memory")
    backend = _get_backend(request)
    # The saga's own outcome, not a flattened bool: the reply says which outcome occurred, and
    # only an unfinished namespace erase is refused (409) rather than reported.
    outcome = await backend.erase_memory(uuid)
    if outcome.get("reason") == NAMESPACE_ERASE_UNFINISHED:
        raise_if_refused(outcome)
    codes = outcome.get("incomplete_reasons")
    op_id = own_erase_id(outcome)
    derived = outcome.get("derived")
    blocked = derived.get("reread_blocked_sources") if isinstance(derived, dict) else None
    return {
        "uuid": uuid,
        "deleted": outcome.get("reason") in DELETION_SUCCEEDED_REASONS,
        "reason": outcome.get("reason"),
        **({"op_id": op_id} if op_id is not None else {}),
        **({"incomplete_reasons": list(codes)} if codes else {}),
        **(
            {"derived": {"reread_blocked_sources": list(blocked)}}
            if isinstance(blocked, list) and blocked
            else {}
        ),
    }


@router.delete("/namespace/{namespace}")
async def delete_namespace(
    request: Request,
    namespace: str,
    max_nodes: Annotated[int, Query(ge=0)] = 200,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    """Tear down a namespace silo. Refuses the default/shared namespace (400).

    Safety gate: refuses (400) when the namespace has more than `max_nodes` nodes,
    unless `force=true`. Use `dry_run=true` to inspect the node count first without
    deleting anything -- this is a blast-radius guard, not a backup.
    """
    _require_tier("operator")
    backend = _get_backend(request)
    try:
        result = await backend.delete_namespace(
            namespace, max_nodes=max_nodes, force=force, dry_run=dry_run
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not dry_run:
        _try_record_destructive_op_rest("delete_namespace")
    return result


@router.post("/memory/{uuid}/flag", response_model=FlagResponse)
async def flag_memory(
    request: Request,
    uuid: str,
    bootstrap_scope: str | None = None,
    pin_priority: int | None = Query(default=None, ge=0, le=100),
) -> FlagResponse:
    _require_tier("agent")
    backend = _get_backend(request)
    kwargs: dict[str, Any] = {}
    if bootstrap_scope is not None:
        kwargs["bootstrap_scope"] = bootstrap_scope
    if pin_priority is not None:
        kwargs["pin_priority"] = pin_priority
    flagged = await backend.flag_memory(uuid, **kwargs)
    fetch_by_uuid = getattr(backend, "fetch_memory_by_uuid", None)
    row = await fetch_by_uuid(uuid) if flagged and fetch_by_uuid is not None else None
    return FlagResponse(
        uuid=uuid,
        flagged=flagged,
        bootstrap_scope=(row or {}).get("bootstrap_scope"),
        # The rank this call set; null means it left the stored rank unchanged.
        pin_priority=pin_priority if flagged else None,
    )


@router.post("/memory/{uuid}/unflag", response_model=UnflagResponse)
async def unflag_memory(request: Request, uuid: str) -> UnflagResponse:
    _require_tier("agent")
    backend = _get_backend(request)
    unflagged = await backend.unflag_memory(uuid)
    return UnflagResponse(uuid=uuid, unflagged=unflagged)


@router.get("/stats", response_model=StatsResponse)
async def stats(
    request: Request,
    since_hours: Annotated[int, Query(ge=1, le=168)] = 24,
) -> StatsResponse:
    runtime_ctx = _require_runtime_context(request)
    backend = _get_backend(request)
    built = runtime_ctx.built
    op_stats = await backend.fetch_operation_stats(since_hours=since_hours)
    enrichment = await backend.fetch_enrichment_rate(since_hours=since_hours)
    queue_depth = await backend.get_queue_depth()
    scheduler_snapshot = await backend.scheduler_status_snapshot()
    capabilities = runtime_ctx.capabilities
    return StatsResponse(
        since_hours=since_hours,
        startup_mode=capabilities.startup_mode if capabilities is not None else None,
        capabilities=_capability_payload(runtime_ctx),
        services=_service_payload(runtime_ctx),
        queue_depth=queue_depth,
        enrichment_enabled=bool(built.ingest_service and built.ingest_service.enrichment_enabled()),
        scheduler=scheduler_snapshot,
        enrichment=enrichment,
        operations=op_stats,
    )


@router.post("/phase3/run", response_model=Phase3RunResponse)
async def phase3_run(request: Request, body: Phase3RunRequest) -> Phase3RunResponse:
    """Run one personal-memory View consolidation pass over a single namespace (black-box eval
    surface for archolith-bench). Mirrors the scheduler job: real LLM, all bias guards pinned on,
    batch re-fold, isolated to the explicit namespace so it never touches other silos."""
    return await phase3_run_impl(
        request,
        body,
        require_tier=_require_tier,
        require_phase3_adapter=_require_phase3_adapter,
    )


@router.get("/phase3/status", response_model=Phase3StatusResponse)
async def phase3_status(
    request: Request,
    namespace: Annotated[str, Query(min_length=1)],
) -> Phase3StatusResponse:
    """Report whether a namespace is dirty (Phase 3 would consolidate it) and its evidence count."""
    return await phase3_status_impl(
        request,
        namespace,
        require_phase3_adapter=_require_phase3_adapter,
    )


@router.get("/views", response_model=Phase3ViewsResponse)
async def phase3_views(
    request: Request,
    namespace: Annotated[str, Query(min_length=1)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> Phase3ViewsResponse:
    """List current counter Views for a namespace, each with full value history (current +
    superseded, so currentness/supersession is inspectable). USER Views and `subject='perception'`
    abstention receipts (F1 observability, out of recall) are returned separately."""
    return await phase3_views_impl(
        request,
        namespace,
        limit,
        require_phase3_adapter=_require_phase3_adapter,
    )


@router.post("/phase3/reset", response_model=Phase3ResetResponse)
async def phase3_reset(
    request: Request,
    namespace: Annotated[str, Query(min_length=1)],
) -> Phase3ResetResponse:
    """Tear down a throwaway Phase 3 namespace: the graphiti group partition (Views + watermark,
    via the default-refusing delete) PLUS its `:TurnEvidence` (namespace-keyed, not covered by the
    group_id-based partition delete). Refuses the default/shared namespace."""
    return await phase3_reset_impl(
        request,
        namespace,
        require_tier=_require_tier,
        try_record_destructive_op_rest=_try_record_destructive_op_rest,
        require_phase3_adapter=_require_phase3_adapter,
        get_backend=_get_backend,
    )
