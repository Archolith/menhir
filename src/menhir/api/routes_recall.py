"""Recall endpoints and recall query logging.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

import asyncio
from typing import Any, Annotated
from fastapi import HTTPException, Query, Request
from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.temporal import InvalidTemporalCutoff
from menhir.domain.recall_provenance import provenance_label
from menhir.domain.recall_visibility import memory_lifecycle_note
from .routes_support import (
    EntityProfileRequest, EntityProfileResponse, ListEntitiesRequest, ListEntitiesResponse, RecallHistoryRequest, RecallHistoryResponse, RecallMemory, RecallRequest, RecallResponse, RecallTimelineRequest, RecallTimelineResponse, SourceMemoryResponse, _get_backend, _require_runtime_context, _require_tier, _resolve_namespace,
)
from menhir.api.routes_core import logger, router

def _log_api_recall_query(body: Any, result: dict[str, Any], resolved_namespace: str | None) -> None:
    """Opt-in recall query log for POST /api/recall; never raises."""
    try:
        from menhir.config import MemorySettings
        from menhir.core.request_context import get_request_session
        from menhir.mcp.telemetry import telemetry_store

        settings = MemorySettings.from_env()
        if not settings.telemetry_record_recall_queries:
            return
        session = get_request_session()
        rows = [m for m in (result.get("results") or []) if isinstance(m, dict)]
        telemetry_store.record_recall_query(
            query=body.query,
            operation="api_recall",
            client_id=session.client_id if session else "",
            session_id=session.session_id if session else "",
            namespace=resolved_namespace,
            preset=str(result.get("preset") or body.preset),
            limit=body.limit,
            result_ids=[m.get("uuid") for m in rows],
            result_scores=[m.get("final_score") for m in rows],
            source_memory_ids=[
                s.get("id") or s.get("uuid")
                for s in (result.get("source_memories") or [])
                if isinstance(s, dict)
            ],
            store_query_text=not settings.privacy_redact,
        )
    except Exception:  # noqa: BLE001 - query logging must never break recall
        logger.debug("api recall query log skipped", exc_info=True)


@router.post("/recall", response_model=RecallResponse, response_model_exclude_none=True)
async def recall(request: Request, body: RecallRequest) -> RecallResponse:
    backend = _get_backend(request)
    recall_kwargs: dict[str, object] = {}
    if "limit" in body.model_fields_set:
        recall_kwargs["limit_is_explicit"] = True
    if body.include_warden_status:
        recall_kwargs["include_warden_status"] = True
    if body.trace:
        recall_kwargs["trace"] = True
    if body.source_memory_limit is not None:
        recall_kwargs["source_memory_limit"] = body.source_memory_limit
    if body.counted_verdict_limit is not None:
        recall_kwargs["counted_verdict_limit"] = body.counted_verdict_limit
    if body.source_memory_sources is not None:
        recall_kwargs["source_memory_sources"] = list(body.source_memory_sources)
    if body.file_context is not None:
        recall_kwargs["file_context"] = body.file_context
    if body.file_context_project is not None:
        recall_kwargs["file_context_project"] = body.file_context_project
    resolved_namespace = _resolve_namespace(request, body.namespace)
    try:
        result = await backend.recall(
            body.query,
            preset=body.preset,
            limit=body.limit,
            include_session=body.include_session,
            include_invalidated=body.include_invalidated,
            namespace=resolved_namespace,
            **recall_kwargs,
        )
    except (InvalidQueryPresetError, InvalidTemporalCutoff) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _log_api_recall_query(body, result, resolved_namespace)
    return RecallResponse(
        query=str(result.get("query") or body.query),
        preset=str(result.get("preset") or body.preset),
        results=[
            RecallMemory(
                verifier_evidence=m.get("verifier_evidence") or [],
                needs_review=m.get("needs_review") is True,
                review_reason=m.get("review_reason"),
                review_flagged_at=m.get("review_flagged_at"),
                review_advisory=(
                    "Verify the source before asserting this memory as current truth."
                    if m.get("needs_review") is True else None
                ),
                warden_label=m.get("warden_label"),
                warden_labels=list(
                    m.get("warden_labels") or ([m["warden_label"]] if m.get("warden_label") else [])
                ),
                status=m.get("status"),
                artifact_status=m.get("artifact_status"),
                superseded_by=m.get("superseded_by"),
                lifecycle_note=memory_lifecycle_note(
                    status=m.get("status"), artifact_status=m.get("artifact_status"),
                    superseded_by=m.get("superseded_by"),
                ),
                uuid=str(m.get("uuid") or ""),
                name=str(m.get("name") or ""),
                content=m.get("content"),
                scope=str(m.get("scope") or ""),
                memory_type=str(m.get("memory_type") or ""),
                final_score=float(m.get("final_score") or 0.0),
                retrieval_score=(
                    float(m["retrieval_score"])
                    if m.get("retrieval_score") is not None
                    else None
                ),
                retrieval_score_kind=str(
                    getattr(m.get("retrieval_score_kind"), "value", None)
                    or m.get("retrieval_score_kind")
                    or "graphiti_rrf"
                ),
                is_superseded_view=bool(m.get("is_superseded_view")),
                is_scalar_authority=bool(m.get("is_scalar_authority")),
                temporal_facts=m.get("temporal_facts") or [],
                preference_scope=m.get("preference_scope"),
                changed_values=m.get("changed_values") or None,
                provenance=(
                    m.get("provenance")
                    if provenance_label(m.get("provenance")) is not None
                    else None
                ),
            )
            for m in result.get("results", []) or []
        ],
        candidates_evaluated=int(result.get("candidates_evaluated") or 0),
        note=result.get("note"),
        warden_status=result.get("warden_status") if body.include_warden_status else None,
        warden_notice=result.get("warden_notice"),
        trace=result.get("trace"),
        authority_layer=result.get("authority_layer"),
        source_memories=[
            {**sm, "changed_values": sm.get("changed_values") or None}
            for sm in result["source_memories"]
        ] if result.get("source_memories") is not None else None,
        query_hint=result.get("query_hint"),
        entity_profiles=result.get("entity_profiles"),
    )


@router.post(
    "/recall/history",
    response_model=RecallHistoryResponse,
    response_model_exclude_none=True,
)
async def recall_history(request: Request, body: RecallHistoryRequest) -> RecallHistoryResponse:
    backend = _get_backend(request)
    try:
        result = await backend.recall_history(
            body.query,
            namespace=_resolve_namespace(request, body.namespace),
            limit=body.limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RecallHistoryResponse(
        query=str(result.get("query") or body.query),
        memories=[
            SourceMemoryResponse(
                uuid=str(m.get("uuid") or ""),
                content=str(m.get("content") or ""),
                reference_time=m.get("reference_time"),
                cosine=float(m.get("cosine") or 0.0),
                source=m.get("source"),
                retired=bool(m.get("retired")),
            )
            for m in result.get("memories", []) or []
        ],
        note=result.get("note"),
    )


@router.post(
    "/recall/timeline",
    response_model=RecallTimelineResponse,
    response_model_exclude_none=True,
)
async def recall_timeline(request: Request, body: RecallTimelineRequest) -> RecallTimelineResponse:
    backend = _get_backend(request)
    try:
        result = await backend.recall_timeline(
            namespace=_resolve_namespace(request, body.namespace),
            query=body.query,
            subject=body.subject,
            at=body.at,
            window_from=body.window_from,
            window_to=body.window_to,
            around=body.around,
            cursor=body.cursor,
            direction=body.direction,
            limit=body.limit,
            detail=body.detail,
            facts=body.facts,
            history_view=body.history_view,
            history_offset=body.history_offset,
            history_limit=body.history_limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RecallTimelineResponse(
        thread=str(result.get("thread") or "namespace"),
        subject_uuid=result.get("subject_uuid"),
        subject_name=result.get("subject_name"),
        entries=result.get("entries", []) or [],
        prev_cursor=result.get("prev_cursor"),
        next_cursor=result.get("next_cursor"),
        histories=result.get("histories", []) or [],
        note=result.get("note"),
        time_basis=str(result.get("time_basis") or "recorded"),
    )


@router.post(
    "/entities/profile",
    response_model=EntityProfileResponse,
    response_model_exclude_none=True,
)
async def get_entity_profile(request: Request, body: EntityProfileRequest) -> EntityProfileResponse:
    backend = _get_backend(request)
    try:
        result = await backend.get_entity_profile(
            subject=body.subject,
            namespace=_resolve_namespace(request, body.namespace),
            changes=body.changes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return EntityProfileResponse(**result)


@router.post(
    "/entities/list",
    response_model=ListEntitiesResponse,
    response_model_exclude_none=True,
)
async def list_entities(request: Request, body: ListEntitiesRequest) -> ListEntitiesResponse:
    backend = _get_backend(request)
    try:
        result = await backend.list_entities(
            namespace=_resolve_namespace(request, body.namespace),
            kind=body.kind,
            limit=body.limit,
            cursor=body.cursor,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ListEntitiesResponse(**result)


@router.get("/scalar-authority/{view_uuid}/contributors")
async def scalar_authority_contributors(
    request: Request,
    view_uuid: str,
    namespace: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 8,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, object]:
    """Expand a structured scalar-authority verdict's bounded provenance window."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "fetch_scalar_authority_contributors"):
        raise HTTPException(status_code=503, detail="scalar authority provenance unavailable")
    resolved = _resolve_namespace(request, namespace)
    from menhir.domain.namespace import stamped_namespace
    payload = await asyncio.to_thread(
        adapter.fetch_scalar_authority_contributors,
        view_uuid=view_uuid, limit=limit, offset=offset,
        namespace=stamped_namespace(resolved),
    )
    from menhir.services.occurrence_event_time import contributor_occurrence_timing

    def _public_contributor(raw: dict[str, object]) -> dict[str, object]:
        timing = contributor_occurrence_timing(raw)
        out = {k: v for k, v in raw.items() if k != "turn_text"}
        for field in ("source_sentence", "event_at", "event_basis", "mentioned_at"):
            if not out.get(field) and timing.get(field) is not None:
                out[field] = timing[field]
        return out

    payload = {
        **payload,
        "contributors": [
            _public_contributor(dict(c))
            for c in (payload.get("contributors") or [])
        ],
    }
    return {"view_uuid": view_uuid, **payload}


@router.get("/scalar-views/{view_uuid}/items")
async def scalar_view_items(
    request: Request,
    view_uuid: str,
    namespace: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, object]:
    """Page the items a scalar View (count or current value) was built from."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None:
        raise HTTPException(status_code=503, detail="scalar view items unavailable")
    resolved = _resolve_namespace(request, namespace)
    from menhir.services.scalar_view_items import fetch_scalar_view_items
    return await asyncio.to_thread(
        fetch_scalar_view_items, adapter,
        view_uuid=view_uuid, namespace=resolved, offset=offset, limit=limit,
    )
