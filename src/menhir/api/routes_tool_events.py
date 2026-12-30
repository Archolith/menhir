"""Tool-event recording and stale-anchor endpoints.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

import asyncio
from typing import Annotated
from fastapi import HTTPException, Query, Request
from menhir.clock import utc_now_iso
from .routes_support import (
    StaleAnchorVerificationRequest, StaleAnchorVerificationResponse, ToolEventRequest, ToolEventResponse, _require_runtime_context, _require_tier, _resolve_namespace,
)
from menhir.api.routes_core import logger, router

@router.post("/tool-events", response_model=ToolEventResponse)
async def record_tool_event(request: Request, body: ToolEventRequest) -> ToolEventResponse:
    """Hook Center v0: accept a normalized tool/file event and DETERMINISTICALLY mark the affected
    structure-file node dirty (so stale file references become detectable). No file content, no
    transcript, no LLM, no structure rebuild. Forward-compatible name: v0 handles `file_changed`;
    other `event_type`s are accepted-and-ignored so future tool events don't break older servers."""
    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    if body.event_type != "file_changed":
        # accept-and-ignore: keeps the endpoint forward-compatible for later tool-event kinds.
        return ToolEventResponse(accepted=True, event_type=body.event_type, operation=body.operation,
                                 matched=0, marked_dirty=False, ignored_reason="unsupported event_type in v0")
    path = (body.path or "").strip()
    if not path:
        raise HTTPException(status_code=400, detail="path is required for a file_changed event")
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "record_file_event"):
        raise HTTPException(status_code=503, detail="tool-event capture unavailable")
    # Derive only the structural scope from project_root. Artifact repository identity is separate.
    project = (body.project or "").strip() or None
    if project is None and body.project_root:
        import os as _os
        project = _os.path.basename(body.project_root.rstrip("/\\")) or None
    try:
        result = await asyncio.to_thread(
            adapter.record_file_event,
            path=path,
            operation=body.operation,
            old_path=body.old_path,
            project=project,
            after_hash=body.after_hash,
            mtime=body.mtime,
            source_client=body.source_client,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Artifact source reconciliation is a second, independent consumer of the
    # same event. It runs after the structural mark has already been recorded so
    # a reconciliation refusal cannot roll back or suppress stale detection --
    # the hook is a low-latency accelerator, not the coverage backstop.
    reconciliation = None
    if hasattr(adapter, "reconcile_file_event_source"):
        repository = (body.repository or "").strip()
        if not repository:
            reconciliation = {
                "attempted": True,
                "applied": False,
                "reason": "repository_identity_missing",
            }
        else:
            try:
                reconciliation = await asyncio.to_thread(
                    adapter.reconcile_file_event_source,
                    path=path,
                    operation=body.operation,
                    old_path=body.old_path,
                    repository=repository,
                    after_hash=body.after_hash,
                    git_commit=body.git_commit,
                )
            except Exception as exc:  # noqa: BLE001 - never fail the hook on this leg
                logger.warning("artifact source reconciliation failed for %s: %s", path, exc)
                reconciliation = {"attempted": True, "applied": False, "reason": "error"}
            if reconciliation and not reconciliation.get("attempted"):
                reconciliation = None  # not corpus material; nothing worth reporting

    return ToolEventResponse(
        accepted=True, event_type=body.event_type, operation=body.operation,
        matched=int(result.get("matched", 0)), marked_dirty=bool(result.get("marked_dirty", False)),
        project_fallback_used=bool(result.get("project_fallback_used", False)),
        matched_project=result.get("matched_project"),
        artifact_reconciliation=reconciliation,
    )


@router.get("/tool-events/dirty")
async def tool_events_dirty(request: Request, project: str | None = None) -> dict:
    """Diagnostic: current dirty files + stale anchored memories (recall/visibility for Hook Center)."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if (
        adapter is None
        or not callable(getattr(adapter, "list_dirty_files", None))
        or not callable(getattr(adapter, "stale_anchored_memories", None))
    ):
        raise HTTPException(status_code=503, detail="tool-event diagnostics unavailable")
    dirty = await asyncio.to_thread(adapter.list_dirty_files, project=project)
    resolved_namespace = _resolve_namespace(request, None)
    stale = await asyncio.to_thread(
        adapter.stale_anchored_memories, project=project, namespace=resolved_namespace,
    )
    if hasattr(adapter, "tool_event_dirty_stats"):
        counts = await asyncio.to_thread(
            adapter.tool_event_dirty_stats, project=project, namespace=resolved_namespace
        )
    else:
        counts = {"dirty_files": len(dirty), "stale_anchors": len(stale)}
    return {"dirty_files": dirty, "stale_anchors": stale,
            "counts": counts}


@router.get("/tool-events/stale")
async def tool_events_stale(
    request: Request,
    project: str | None = None,
    limit: Annotated[int, Query(ge=0, le=500)] = 200,
) -> dict:
    """Readonly: return stale anchored memories without the full dirty-file diagnostic."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "stale_anchored_memories"):
        raise HTTPException(status_code=503, detail="tool-event diagnostics unavailable")
    stale = await asyncio.to_thread(
        adapter.stale_anchored_memories, project=project, limit=limit,
        namespace=_resolve_namespace(request, None),
    )
    return {"stale_anchors": stale, "count": len(stale)}


@router.post("/tool-events/stale-verifications", response_model=StaleAnchorVerificationResponse)
async def record_stale_anchor_verification(request: Request,
                                           body: StaleAnchorVerificationRequest) -> StaleAnchorVerificationResponse:
    """Record a stale-anchor verification receipt (audit-only). Validates outcome and
    stores a durable StaleAnchorVerification node. Does not clear dirty flags or refresh
    structure."""
    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "record_stale_anchor_verification"):
        raise HTTPException(status_code=503, detail="stale-anchor verification unavailable")
    verified_at = body.verified_at or utc_now_iso().replace("+00:00", "Z")
    try:
        result = await asyncio.to_thread(
            adapter.record_stale_anchor_verification,
            memory_uuid=body.memory_uuid, namespace=_resolve_namespace(request, None),
            project=body.project, path=body.path,
            outcome=body.outcome, verified_by=body.verified_by, basis=body.basis,
            current_file_hash=body.current_file_hash, notes=body.notes,
            verified_at=verified_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return StaleAnchorVerificationResponse(
        accepted=bool(result.get("accepted", False)),
        verification=result.get("verification", {}),
    )


@router.get("/tool-events/stale-verifications")
async def list_stale_anchor_verifications(
    request: Request,
    memory_uuid: str | None = None,
    project: str | None = None,
    path: str | None = None,
    limit: Annotated[int, Query(ge=0, le=500)] = 50,
) -> dict:
    """Return stored stale-anchor verification receipts, optionally filtered."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "list_stale_anchor_verifications"):
        raise HTTPException(status_code=503, detail="stale-anchor verification unavailable")
    rows = await asyncio.to_thread(
        adapter.list_stale_anchor_verifications,
        namespace=_resolve_namespace(request, None),
        memory_uuid=memory_uuid, project=project, path=path, limit=limit,
    )
    return {"verifications": rows, "count": len(rows)}
