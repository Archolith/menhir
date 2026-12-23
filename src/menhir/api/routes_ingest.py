"""Memory ingest, turn evidence, and episode admission endpoints.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

import asyncio
from typing import Annotated
from fastapi import HTTPException, Query, Request
from menhir.domain.ingest import IdempotencyKeyConflict
from menhir.domain.namespace import namespace_group_id_error
from menhir.domain.session import new_session
from menhir.domain.turn_role import TURN_ROLES, normalize_turn_role
from menhir.mcp.service_access import get_request_session
from menhir.services.evidence_projection import project_admitted_turn
from menhir.services.ingest_models import parse_occurred_at
from .routes_support import (
    MemoryRequest, MemoryResponse, EpisodeAdmissionRequest, EpisodeAdmissionResponse, TurnEvidenceRequest, TurnEvidenceResponse, _get_backend, _require_runtime_context, _require_tier, _resolve_caller_session, _resolve_namespace,
)
from menhir.api.routes_core import router

def _check_write_input(
    request: Request, namespace: str | None, occurred_at: str | None
) -> str | None:
    """Resolve the write's namespace and validate its occurred_at, returning the namespace.

    Both checks reject the write before anything is queued: a namespace that cannot carry a
    group id, and an occurred_at that is neither blank nor an ISO-8601 timestamp.
    """

    resolved_namespace = _resolve_namespace(request, namespace)
    namespace_error = namespace_group_id_error(resolved_namespace)
    if namespace_error is not None:
        raise HTTPException(status_code=400, detail=namespace_error)
    if (occurred_at or "").strip():
        try:
            parse_occurred_at(occurred_at)
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    "occurred_at must be an ISO-8601 timestamp "
                    "(for example 2026-03-04T09:30:00Z)."
                ),
            ) from exc
    return resolved_namespace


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
    namespace = _check_write_input(request, body.namespace, body.occurred_at)
    try:
        result = await backend.queue_episode(
            body.episode,
            user_id=session.user_id,
            session_id=session.session_id,
            source=body.source,
            diff=body.diff,
            namespace=namespace,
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
    declarant = None
    if (body.declarant or "").strip():
        declarant = normalize_turn_role(body.declarant)
        if declarant is None:
            raise HTTPException(
                status_code=400,
                detail=f"declarant must be one of {'|'.join(sorted(TURN_ROLES))}",
            )
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None or not hasattr(adapter, "record_turn_evidence"):
        raise HTTPException(status_code=503, detail="turn-evidence capture unavailable")
    try:
        result = await asyncio.to_thread(
            adapter.record_turn_evidence,
            text=text,
            role=body.role,
            declarant=declarant,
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
    if not str(result.get("turn_id") or "").strip():
        # The write was refused (erase in flight, or the turn was erased): not a success.
        raise HTTPException(
            status_code=503,
            headers={"Retry-After": "5"},
            detail="turn was not recorded: an erase is in progress or the turn was erased",
        )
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
        # Shared with ingest intake (create, else recover the PENDING node an earlier attempt left).
        outcome = await asyncio.to_thread(
            project_admitted_turn,
            adapter,
            turn_evidence_uuid=turn_evidence_uuid,
            session_id=getattr(session, "session_id", "") or "",
            user_id=getattr(session, "user_id", "") or "",
            namespace=resolved_namespace,
        )
        queue_uuid = outcome.queue_uuid
        projection_uuid = queue_uuid if outcome.created else None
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
