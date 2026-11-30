"""REST API endpoints for remote memory access."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4
from typing import Any
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from menhir.clock import utc_now_iso
from menhir.core.backend_impl import _drain_background_errors
from menhir.domain.bootstrap_scope import bootstrap_selection
from menhir.domain.ingest import IdempotencyKeyConflict
from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.recall_provenance import provenance_label
from menhir.domain.recall_visibility import memory_lifecycle_note
from menhir.domain.session import new_session
from menhir.domain.structural_memory import is_structural_memory_row
from menhir.mcp.service_access import get_request_session

from .route_tools import enforce_route_tool_allowlist
from .scrub_route import ScrubbingAPIRoute
from .routes_handlers import (
    backend_invoke_impl,
    list_clients_impl,
    mint_client_impl,
    phase3_reset_impl,
    phase3_run_impl,
    phase3_status_impl,
    phase3_views_impl,
    revoke_client_impl,
)

from .routes_support import (
    BootstrapContextRequest,
    ClientSummary,
    ContextRequest,
    ContextResponse,
    FlagResponse,
    HealthResponse,
    ListClientsResponse,
    MemoryRequest,
    MemoryResponse,
    EpisodeAdmissionRequest,
    EpisodeAdmissionResponse,
    MintClientRequest,
    MintClientResponse,
    Phase3ResetResponse,
    Phase3RunRequest,
    Phase3RunResponse,
    Phase3StatusResponse,
    Phase3ViewsResponse,
    ReadyResponse,
    RecallHistoryRequest,
    RecallHistoryResponse,
    RecallMemory,
    RecallRequest,
    RecallResponse,
    RecallTimelineRequest,
    RecallTimelineResponse,
    RevokeClientResponse,
    RuntimeContext,
    SourceMemoryResponse,
    StaleAnchorVerificationRequest,
    StaleAnchorVerificationResponse,
    StatsResponse,
    ToolEventRequest,
    ToolEventResponse,
    TurnEvidenceRequest,
    TurnEvidenceResponse,
    UnflagResponse,
    _BACKEND_METHODS,
    _OP_TIER_AGENT,
    _OP_TIER_OPERATOR,
    _VALID_CLIENT_TIERS,
    _capability_payload,
    _get_backend,
    _get_client_token_store,
    _get_runtime_context,
    _require_phase3_adapter,
    _require_runtime_context,
    _require_tier,
    _required_tier_for_operation,
    _resolve_caller_session,
    _resolve_namespace,
    _provider_auth_failure_text,
    _provider_quota_exhausted_text,
    _service_payload,
    _try_record_destructive_op_rest,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api",
    route_class=ScrubbingAPIRoute,
    dependencies=[Depends(enforce_route_tool_allowlist)],
)
_INTERNAL_BACKEND_PREFIX = "/internal/backend"


@router.get("/health", response_model=HealthResponse)
async def health(request: Request) -> HealthResponse:
    runtime_ctx = _get_runtime_context(request)
    capabilities = runtime_ctx.capabilities if runtime_ctx is not None else None
    settings = getattr(request.app.state, "settings", None)
    status = "ok" if runtime_ctx is not None else "starting"
    return HealthResponse(
        status=status,
        services=_service_payload(runtime_ctx),
        startup_mode=capabilities.startup_mode if capabilities is not None else None,
        instance_id=str(settings.instance_id) or None if settings is not None else None,
        provider_auth_failure=_provider_auth_failure_text(),
        provider_quota_exhausted=_provider_quota_exhausted_text(),
    )


@router.get("/ready", response_model=ReadyResponse)
async def ready(request: Request) -> ReadyResponse:
    runtime_ctx = _get_runtime_context(request)
    capabilities = runtime_ctx.capabilities if runtime_ctx is not None else None
    if capabilities is None:
        return ReadyResponse(
            status="starting",
            startup_mode="unavailable",
            capabilities=_capability_payload(None),
            failures=["runtime not initialized"],
        )
    auth_failure = _provider_auth_failure_text()
    quota_exhausted = _provider_quota_exhausted_text()
    status = (
        "ready"
        if capabilities.enrichment_ready and auth_failure is None and quota_exhausted is None
        else "degraded"
    )
    return ReadyResponse(
        status=status,
        startup_mode=capabilities.startup_mode,
        capabilities=_capability_payload(runtime_ctx),
        failures=list(capabilities.failures),
        provider_auth_failure=auth_failure,
        provider_quota_exhausted=quota_exhausted,
    )


def _log_api_recall_query(body: Any, result: dict[str, Any], resolved_namespace: str | None) -> None:
    """Opt-in recall query log for POST /api/recall; never raises."""
    try:
        from menhir.config import MemorySettings
        from menhir.mcp.telemetry import telemetry_store

        settings = MemorySettings.from_env()
        if not settings.telemetry_record_recall_queries:
            return
        rows = [m for m in (result.get("results") or []) if isinstance(m, dict)]
        telemetry_store.record_recall_query(
            query=body.query,
            token=None,
            operation="api_recall",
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
            include_superseded=body.include_superseded,
            include_invalidated=body.include_invalidated,
            namespace=resolved_namespace,
            **recall_kwargs,
        )
    except InvalidQueryPresetError as exc:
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
        source_memories=result.get("source_memories"),
        query_hint=result.get("query_hint"),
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
    payload = {
        **payload,
        "contributors": [
            {k: v for k, v in dict(c).items() if k != "turn_text"}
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


@router.get("/bootstrap/flagged")
async def bootstrap_flagged(
    request: Request,
    reader_id: str = "default",
    workspace: str | None = None,
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, object]:
    """Read scoped pins and issue a reader-local bootstrap receipt."""
    from menhir.mcp.formatters import (
        _flagged_pin_counts,
        _normalize_reader_id,
        _project_skipped_memory_rows,
        _workspace_pin_fields,
    )
    from menhir.mcp.lifecycle import _remember_flagged_bootstrap_read

    backend = _get_backend(request)
    normalized_reader = _normalize_reader_id(reader_id)
    selection_key, _allowed = bootstrap_selection(workspace)
    # Resolved server-side, like every other REST read of memory content. This route took no
    # namespace at all, so a pinned client's bootstrap pins were drawn from every silo --
    # and `workspace` is not a substitute: it selects a bootstrap SCOPE, not a tenant.
    #
    # The version hash takes the same namespace as the rows. If it did not, two clients pinned
    # to different silos would receive different pins under the SAME version string, and the
    # receipt in `_remember_flagged_bootstrap_read` would report a client as freshly
    # bootstrapped on content it never saw.
    resolved_namespace = _resolve_namespace(request, None)
    rows = await backend.fetch_flagged_memories(
        limit=limit, workspace=workspace, namespace=resolved_namespace
    )
    rows = [row for row in rows if not is_structural_memory_row(row)]
    rows = await _project_skipped_memory_rows(backend, rows)
    version = await backend.fetch_flagged_memory_bootstrap_version(
        workspace=workspace, namespace=resolved_namespace
    )
    # CF-238: the receipt is keyed on the RAW workspace and the RESOLVED namespace, separately.
    # `/bootstrap/context` must build its key from the same two values or the handshake can
    # never match.
    _remember_flagged_bootstrap_read(
        normalized_reader, version, workspace=workspace, namespace=resolved_namespace
    )
    workspace_fields = await _workspace_pin_fields(
        backend, selection_key, workspace=workspace, namespace=resolved_namespace
    )
    return {
        "reader_id": normalized_reader,
        "bootstrap_selection": selection_key,
        "bootstrap_ready": True,
        "flagged_version": version,
        **_flagged_pin_counts(version, selection_key, len(rows)),
        **workspace_fields,
        "items": rows,
    }


@router.post("/bootstrap/context")
async def bootstrap_context(
    request: Request, body: BootstrapContextRequest
) -> dict[str, object]:
    """Return scoped recent/relevant context after the matching pin receipt."""
    from menhir.mcp.formatters import (
        _compact_scored_item,
        _memory_lifecycle_fields,
        _normalize_reader_id,
        _project_skipped_memory_rows,
    )
    from menhir.mcp.lifecycle import _has_recent_flagged_bootstrap_read
    from types import SimpleNamespace

    backend = _get_backend(request)
    normalized_reader = _normalize_reader_id(body.reader_id)
    # Resolved, not read raw off the body: this route reads memory content and must honour the
    # server-side namespace pin like every other REST read. It previously used body.namespace
    # directly and so was exempt from it.
    resolved_namespace = _resolve_namespace(request, body.namespace)
    # CF-238. Two different tenants are in play here and conflating them is the defect.
    #
    # `resolved_namespace` above scopes the CONTENT this route reads, and honours `body.namespace`.
    # The RECEIPT's tenant is a different thing: it must be whatever `/bootstrap/flagged` used, and
    # that route takes no namespace argument at all -- it resolves server-side from the pin or the
    # header only. Passing `body.namespace` in here made the check side ask about a tenant the
    # record side could never have written.
    #
    # This route also used to fold the namespace into the workspace
    # (`body.workspace or resolved_namespace`) and compute the version with NO namespace, while the
    # record side keyed on the raw workspace and versioned WITH the namespace -- so both halves of
    # the comparison diverged and a pinned client that omitted `workspace` could never clear the
    # gate. Both halves are now derived exactly as the record side derives them.
    resolved_receipt_namespace = _resolve_namespace(request, None)
    selection_key, _allowed = bootstrap_selection(body.workspace)
    version = await backend.fetch_flagged_memory_bootstrap_version(
        workspace=body.workspace, namespace=resolved_receipt_namespace
    )
    if not _has_recent_flagged_bootstrap_read(
        normalized_reader, version, workspace=body.workspace, namespace=resolved_receipt_namespace
    ):
        raise HTTPException(
            status_code=409,
            detail="bootstrap receipt required for the current workspace pin version",
        )

    relevant: list[dict[str, object]] = []
    if body.query.strip():
        recalled = await backend.recall(
            body.query.strip(),
            limit=body.limit,
            include_session=True,
            namespace=resolved_namespace,
        )
        relevant = [
            _compact_scored_item(SimpleNamespace(**row))
            for row in recalled.get("results", [])
        ]

    recent_rows = await backend.fetch_recent_memories(
        limit=body.recent_limit * 3,
        namespace=resolved_namespace,
    )
    recent = [
        {**row, **_memory_lifecycle_fields(row)}
        for row in recent_rows
        if not bool(row.get("user_flagged")) and not is_structural_memory_row(row)
    ][: body.recent_limit]
    recent = await _project_skipped_memory_rows(backend, recent)
    return {
        "reader_id": normalized_reader,
        "bootstrap_selection": selection_key,
        "bootstrap_verified": True,
        "flagged_version": version,
        "relevant": relevant,
        "recent": recent,
    }


@router.post("/context", response_model=ContextResponse)
async def context(request: Request, body: ContextRequest) -> ContextResponse:
    backend = _get_backend(request)
    try:
        context_kwargs = {"include_warden_status": True} if body.include_warden_status else {}
        result = await backend.build_context(
            body.query,
            max_tokens=body.max_tokens,
            preset=body.preset,
            include_scores=body.include_scores,
            namespace=_resolve_namespace(request, body.namespace),
            **context_kwargs,
        )
    except InvalidQueryPresetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ContextResponse(
        query=str(result.get("query") or body.query),
        context=str(result.get("context") or ""),
        token_estimate=int(result.get("token_estimate") or 0),
        memory_count=int(result.get("memory_count") or 0),
        truncated=bool(result.get("truncated")),
        preset=str(result.get("preset") or body.preset),
    )


@router.post("/memory", response_model=MemoryResponse)
async def ingest_memory(
    request: Request,
    body: MemoryRequest,
    wait: Annotated[bool, Query(description="Wait for enrichment to complete")] = False,
) -> MemoryResponse:
    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    backend = _get_backend(request)
    caller_session = _resolve_caller_session(request)
    if body.user_id is not None:
        session = new_session(body.user_id, session_id=body.session_id)
    elif body.session_id is not None:
        session = new_session(caller_session.user_id, session_id=body.session_id)
    else:
        session = caller_session
    ingest_kwargs: dict[str, object] = {}
    if body.flagged:
        ingest_kwargs["flagged"] = True
    if body.bootstrap_scope is not None:
        ingest_kwargs["bootstrap_scope"] = body.bootstrap_scope
    if (body.user_statement or "").strip():
        if (body.turn_evidence_uuid or "").strip():
            raise HTTPException(
                status_code=400,
                detail="user_statement and turn_evidence_uuid are mutually exclusive",
            )
        ingest_kwargs["user_statement"] = body.user_statement
    if body.role is not None:
        ingest_kwargs["role"] = body.role
    if body.idempotency_key is not None:
        ingest_kwargs["idempotency_key"] = body.idempotency_key
    if body.store_only:
        ingest_kwargs["store_only"] = True
    try:
        result = await backend.queue_episode(
            body.episode,
            user_id=session.user_id,
            session_id=session.session_id,
            source=body.source,
            diff=body.diff,
            namespace=_resolve_namespace(request, body.namespace),
            occurred_at=body.occurred_at,
            turn_evidence_uuid=body.turn_evidence_uuid,
            **ingest_kwargs,
        )
    except IdempotencyKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    status = str(result.get("status") or "")
    error = result.get("error") if status == "failed" else None
    warning = result.get("warning")
    retry: str | None = None
    timed_out = False
    entities_linked: int | None = None
    if wait and status != "failed":
        row = await runtime_ctx.built.ingest_service.wait_for_episode_processing(
            str(result.get("episode_id") or ""), timeout_s=60.0
        )
        status, error, retry, timed_out = _terminal_status_from_row(row, fallback=status)
        if status not in {"queued", "pending"}:
            warning = None
        if status == "ready":
            entities_linked = await _count_linked_entities(runtime_ctx, row, str(result.get("episode_id") or ""))
    return MemoryResponse(
        episode_id=str(result.get("episode_id") or ""),
        status=status,
        session_id=session.session_id,
        flagged=body.flagged,
        bootstrap_scope=body.bootstrap_scope,
        error=error,
        warning=warning,
        retry=retry,
        timed_out=timed_out,
        entities_linked=entities_linked,
        idempotent_replay=bool(result.get("idempotent_replay")),
        processing_state=result.get("processing_state") or None,
    )


async def _count_linked_entities(
    runtime_ctx: object, row: dict[str, object] | None, episode_id: str
) -> int | None:
    """How many entities the write is linked to, or None when it cannot be determined.

    The API's ``episode_id`` is Menhir's anchor node; Graphiti stores the extracted entities
    against its own ``:Episodic`` node, which the anchor records as ``resolved_episode_uuid``.
    Counting against the anchor always read 0 -- verified against a graph whose entities were
    recallable -- so resolve first and fall back to the anchor only when unresolved.
    """

    adapter = getattr(getattr(runtime_ctx, "built", None), "graph_adapter", None)
    fetch = getattr(adapter, "fetch_linked_entity_uuids_for_episode", None)
    target = str((row or {}).get("resolved_episode_uuid") or episode_id or "")
    if fetch is None or not target:
        return None
    try:
        return len(await asyncio.to_thread(fetch, target))
    except Exception:  # noqa: BLE001 - advisory count; the write is already committed
        return None


def _terminal_status_from_row(
    row: dict[str, object] | None, *, fallback: str
) -> tuple[str, str | None, str | None, bool]:
    """Turn a processing row into (status, error, retry, timed_out) for a waited write.

    ``wait_for_episode_processing`` returns the row once it is READY or FAILED, or the last row
    it saw when the timeout elapsed. A missing row means the anchor was never written; keep the
    queue status rather than invent one.
    """

    if row is None:
        return fallback, None, None, False
    state = row.get("processing_state")
    state_text = str(getattr(state, "value", state) or "").lower()
    if state_text == "failed":
        from menhir.services.enrichment_failures import classify_enrichment_failure

        error_text = str(row.get("processing_error") or "") or None
        return "failed", error_text, classify_enrichment_failure(error_text), False
    if state_text == "ready":
        return "ready", None, None, False
    return (state_text or fallback), None, None, True


@router.post("/turn-evidence", response_model=TurnEvidenceResponse)
async def record_turn_evidence(request: Request, body: TurnEvidenceRequest) -> TurnEvidenceResponse:
    """Capture one candidate user turn as a `:TurnEvidence` node (ADR 0001). Idempotent on turn_key.
    Selective evidence only — the producer triages before posting; the server runs no LLM. Raw
    evidence never enters normal recall; Phase 3 reads role=user evidence."""
    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if body.role not in ("user", "assistant", "tool", "agent"):
        raise HTTPException(status_code=400, detail="role must be one of user|assistant|tool|agent")
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "record_turn_evidence"):
        raise HTTPException(status_code=503, detail="turn-evidence capture unavailable")
    try:
        result = await asyncio.to_thread(
            adapter.record_turn_evidence,
            text=text,
            role=body.role,
            declarant=body.declarant,
            session_id=body.session_id,
            occurred_at=body.occurred_at,
            namespace=_resolve_namespace(request, body.namespace),
            source_kind=body.source_kind,
            source_id=body.source_id,
            source_client=body.source_client,
            hook_version=body.hook_version,
            cwd=body.cwd,
            transcript_path=body.transcript_path,
            triage_reason=body.triage_reason,
            triage_version=body.triage_version,
            metadata=body.metadata,
            turn_key=body.turn_key,
            prompt_id=body.prompt_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return TurnEvidenceResponse(
        turn_id=result["turn_id"],
        created=result["created"],
        recorded_at=result["recorded_at"],
        occurred_at=result.get("occurred_at"),
    )


@router.post("/episode-admission", response_model=EpisodeAdmissionResponse)
async def link_episode_admission(
    request: Request, body: EpisodeAdmissionRequest
) -> EpisodeAdmissionResponse:
    """Join a memory to the captured turn it answered, and project that turn's text.

    A host's post-tool lifecycle event fires AFTER `add_memory` has run, so it cannot pass
    `turn_evidence_uuid` on the original call; it reports the pairing here instead. Draws
    `(:Episodic)-[:ADMITTED_ON]->(:TurnEvidence)` and mints the evidence projection, so a scalar
    assertion extracted from the user's words can reach entities extracted from those same words.

    MATCH-only on both endpoints: an id naming nothing draws nothing and MERGEs no stub, so a wrong
    or stale id is inert rather than corrupting.

    NOT A VERIFICATION STEP. Both ids come from the caller and the server cannot confirm the memory
    actually came from that turn. It grants nothing a same-key client lacks -- such a client can
    already write a `:TurnEvidence` claiming `declarant='user'` -- but the resulting edge must not be
    read as proof a human spoke. Same `agent` tier as turn capture, for exactly that reason.
    """
    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    episode_uuid = (body.episode_uuid or "").strip()
    turn_evidence_uuid = (body.turn_evidence_uuid or "").strip()
    if not episode_uuid or not turn_evidence_uuid:
        raise HTTPException(
            status_code=400, detail="episode_uuid and turn_evidence_uuid are both required")
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "link_episode_admission"):
        raise HTTPException(status_code=503, detail="episode admission unavailable")
    ingest_service = getattr(runtime_ctx.built, "ingest_service", None)
    if ingest_service is None or not hasattr(
        ingest_service, "enqueue_pending_episode"
    ):
        raise HTTPException(status_code=503, detail="episode enrichment queue unavailable")
    enrichment_enabled = getattr(ingest_service, "enrichment_enabled", None)
    if not callable(enrichment_enabled) or not enrichment_enabled():
        raise HTTPException(status_code=503, detail="episode enrichment is disabled")

    # Resolved once and used for BOTH the link and the projection below. They must be the same
    # value: linking in one namespace while projecting from another is precisely the split that
    # let a caller reach a foreign turn's text.
    resolved_namespace = _resolve_namespace(request, None)

    linked = bool(await asyncio.to_thread(
        adapter.link_episode_admission,
        episode_uuid=episode_uuid, turn_evidence_uuid=turn_evidence_uuid,
        namespace=resolved_namespace,
    ))

    # Only project once the join actually landed. Projecting after a failed link would enrich a turn
    # that no memory references, which is capture-volume enrichment -- the cost ADR 0001 rejected.
    projection_uuid = None
    # A store-only memory declined extraction of its text; projecting its turn here would extract
    # it anyway. The link above still records provenance.
    is_store_only = getattr(adapter, "episode_is_store_only", None)
    store_only = (
        linked and is_store_only is not None
        and await asyncio.to_thread(is_store_only, episode_uuid) is True
    )
    if linked and not store_only and hasattr(adapter, "create_evidence_projection"):
        session = get_request_session()
        projection_uuid = await asyncio.to_thread(
            adapter.create_evidence_projection,
            turn_evidence_uuid=turn_evidence_uuid,
            projection_uuid=str(uuid4()),
            name=f"evidence-projection-{turn_evidence_uuid}",
            session_id=getattr(session, "session_id", "") or "",
            user_id=getattr(session, "user_id", "") or "",
            namespace=resolved_namespace,
        )
        queue_uuid = projection_uuid
        if queue_uuid is None and hasattr(
            adapter, "find_pending_evidence_projection_uuid"
        ):
            # Creation is idempotent. If an earlier request created the durable PENDING node but
            # failed while enqueueing it, the retry must recover and enqueue that same node rather
            # than interpreting "already exists" as completed work.
            queue_uuid = await asyncio.to_thread(
                adapter.find_pending_evidence_projection_uuid,
                turn_evidence_uuid=turn_evidence_uuid,
                namespace=resolved_namespace,
            )
        if queue_uuid:
            # False is an idempotent outcome (already queued, or it raced into ENRICHING), not a
            # refusal. Exceptions remain visible, and a retry can recover the durable PENDING node.
            enqueued = await ingest_service.enqueue_pending_episode(queue_uuid)
            if not enqueued and not enrichment_enabled():
                # Close the small race between the pre-write capability check and enqueue. The
                # durable PENDING projection remains discoverable for a later retry.
                raise HTTPException(
                    status_code=503,
                    detail="evidence projection created but enrichment became disabled",
                )
    return EpisodeAdmissionResponse(linked=linked, projection_uuid=projection_uuid)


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
    project = body.project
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
        artifact_reconciliation=reconciliation,
    )


@router.get("/tool-events/dirty")
async def tool_events_dirty(request: Request, project: str | None = None) -> dict:
    """Diagnostic: current dirty files + stale anchored memories (recall/visibility for Hook Center)."""
    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "list_dirty_files"):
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


@router.delete("/memory/{uuid}")
async def delete_memory(request: Request, uuid: str) -> dict:
    _require_tier("operator")
    _try_record_destructive_op_rest("delete_memory")
    backend = _get_backend(request)
    # Deliberately still delete_memory, not erase_memory. Both run the same erasure saga -- the
    # only difference is that this one flattens the outcome to a bool. Switching the REST route
    # to the richer call is an external API change with its own contract test, so it is a
    # separate decision rather than a side effect of adding erase_memory.
    deleted = await backend.delete_memory(uuid)
    return {"uuid": uuid, "deleted": deleted}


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


@router.get("/noticing/status")
async def noticing_status(
    request: Request,
    subject_prefix: str = "",
    namespace: str = "",
) -> dict[str, Any]:
    """Return current P3 noticing baselines, open alarms, and recently cleared notices."""
    import asyncio

    from menhir.mcp import contracts
    from menhir.services.noticing_status import get_noticing_status_sync

    _require_tier("readonly")
    runtime_ctx = _require_runtime_context(request)
    built = getattr(runtime_ctx, "built", None)
    settings = getattr(built, "settings", None) if built is not None else None
    if settings is None:
        settings = getattr(runtime_ctx, "settings", None)
    enabled = bool(getattr(settings, "noticing_enabled", False)) if settings is not None else False
    pinned_ns = contracts.get_pinned_namespace()
    # Unpinned callers: query param takes precedence over header; pinned callers always use pin.
    resolved_namespace = _resolve_namespace(request, namespace.strip() or None)
    return await asyncio.to_thread(
        get_noticing_status_sync,
        subject_prefix=subject_prefix,
        namespace=resolved_namespace or "",
        caller_pinned_namespace=pinned_ns,
        noticing_enabled=enabled,
    )


@router.post("/noticing/deliver")
async def noticing_deliver(request: Request) -> dict[str, Any]:
    """Evaluate and atomically claim P3 contextual alerts for a command or prompt hook."""
    import asyncio

    from menhir.mcp import contracts
    from menhir.services.noticing_delivery import (
        DeliveryContext,
        deliver_contextual_alerts_sync,
    )

    _require_tier("agent")
    runtime_ctx = _require_runtime_context(request)
    built = getattr(runtime_ctx, "built", None)
    settings = getattr(built, "settings", None) if built is not None else None
    if settings is None:
        settings = getattr(runtime_ctx, "settings", None)
    enabled = bool(getattr(settings, "noticing_enabled", False)) if settings is not None else False
    if not enabled:
        return {"enabled": False, "alerts": []}

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    pinned_ns = contracts.get_pinned_namespace()
    resolved_namespace = _resolve_namespace(request, str(body.get("namespace") or "").strip() or None)
    raw_paths = body.get("file_paths") or ()
    file_paths = tuple(str(p) for p in raw_paths if p) if isinstance(raw_paths, list) else ()

    ctx = DeliveryContext(
        session_id=str(body.get("session_id") or "").strip(),
        surface=str(body.get("surface") or "api").strip() or "api",
        namespace=resolved_namespace or "",
        caller_pinned_namespace=pinned_ns,
        workspace=str(body.get("workspace") or "").strip(),
        project=str(body.get("project") or "").strip(),
        repository=str(body.get("repository") or "").strip(),
        subject=str(body.get("subject") or "").strip(),
        operation=str(body.get("operation") or "").strip(),
        query=str(body.get("query") or "").strip(),
        file_paths=file_paths,
    )
    alerts = await asyncio.to_thread(
        deliver_contextual_alerts_sync,
        ctx,
        noticing_enabled=True,
    )
    return {"enabled": True, "alerts": alerts}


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


@router.post(f"{_INTERNAL_BACKEND_PREFIX}/{{operation}}", include_in_schema=False)
async def backend_invoke(request: Request, operation: str, body: dict[str, Any] | None = None) -> Any:
    return await backend_invoke_impl(
        request,
        operation,
        body,
        backend_methods=_BACKEND_METHODS,
        required_tier_for_operation=_required_tier_for_operation,
        require_tier=_require_tier,
        try_record_destructive_op_rest=_try_record_destructive_op_rest,
        resolve_caller_session=_resolve_caller_session,
        get_backend=_get_backend,
        drain_background_errors=_drain_background_errors,
        logger=logger,
    )


# ---------------------------------------------------------------------------
# Per-client token tier — admin endpoints (mint / revoke)
# ---------------------------------------------------------------------------
# Auth for /api/admin/* is enforced by BearerAuthMiddleware's admin gate
# (operator key or loopback origin), which binds the operator tier before the
# handler runs. _require_tier("operator") below is defense-in-depth.

@router.post("/admin/clients", response_model=MintClientResponse)
async def mint_client(request: Request, body: MintClientRequest) -> MintClientResponse:
    return await mint_client_impl(
        request,
        body,
        require_tier=_require_tier,
        valid_client_tiers=_VALID_CLIENT_TIERS,
        get_client_token_store=_get_client_token_store,
        try_record_destructive_op_rest=_try_record_destructive_op_rest,
        get_request_session_func=get_request_session,
    )


@router.get("/admin/clients", response_model=ListClientsResponse)
async def list_clients(request: Request) -> ListClientsResponse:
    return await list_clients_impl(
        request,
        require_tier=_require_tier,
        get_client_token_store=_get_client_token_store,
    )


@router.post("/admin/clients/{client_id}/revoke", response_model=RevokeClientResponse)
async def revoke_client(request: Request, client_id: str) -> RevokeClientResponse:
    return await revoke_client_impl(
        request,
        client_id,
        require_tier=_require_tier,
        get_client_token_store=_get_client_token_store,
        try_record_destructive_op_rest=_try_record_destructive_op_rest,
    )
