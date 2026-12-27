"""Extracted handler implementations for REST API routes."""

from __future__ import annotations

from menhir.domain.temporal import InvalidTemporalCutoff

import asyncio
import inspect
import logging
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.recall import InvalidQueryPresetError
from menhir.infrastructure.circuit_breaker import provider_unavailable_reason
from menhir.infrastructure.structure_write_fence import (
    StructureNameConflict,
    StructureNameOwned,
)
from menhir.core.tenancy import (
    NAMESPACE_TARGET_OPERATIONS,
    namespace_target_refusal,
    require_namespace_target,
    resolve_namespace_filter,
)
from menhir.core.request_context import get_request_tool_allowlist
from menhir.mcp.service_access import get_client_tool_allowlist, get_pinned_namespace
from menhir.services.counting_consolidation import effective_counting_perceiver_version

from .routes_support import (
    ClientSummary,
    ListClientsResponse,
    MintClientRequest,
    MintClientResponse,
    Phase3ResetResponse,
    Phase3RunRequest,
    Phase3RunResponse,
    Phase3StatusResponse,
    Phase3ViewsResponse,
    RevokeClientResponse,
)

logger = logging.getLogger(__name__)


async def _scalar_dirty(adapter: Any, settings: Any, namespace: str) -> bool:
    """Whether the live scalar cursor still has work for `namespace`.

    Same selector and perceiver version the scheduler uses (`select_scalar_targets`). With the
    scalar lane off nothing consumes that work, so it is never reported dirty."""
    if settings is None or not getattr(settings, "personal_memory_scalar_state_enabled", False):
        return False
    dirty = await asyncio.to_thread(
        adapter.list_scalar_dirty_namespaces,
        perceiver_version=getattr(settings, "personal_memory_scalar_state_perceiver_version", "v1"),
        limit=500,
    )
    return namespace in dirty


async def phase3_run_impl(
    request: Request,
    body: Phase3RunRequest,
    *,
    require_tier: Callable[[str], None],
    require_phase3_adapter: Callable[[Request], tuple[Any, Any]],
) -> Phase3RunResponse:
    require_tier("agent")
    runtime_ctx, adapter = require_phase3_adapter(request)
    settings = getattr(runtime_ctx.built, "settings", None)
    if settings is None:
        raise HTTPException(status_code=503, detail="phase 3 consolidation unavailable")
    from menhir.config.settings_model import parse_extra_body
    from menhir.infrastructure.sync_llm import make_sync_chat
    from menhir.infrastructure.view_embedder import make_view_embedder, view_embedder_version
    from menhir.services.lane_outcomes import failed_lanes
    from menhir.services.scheduler_tasks import consolidate_personal_memory

    pm_model = getattr(settings, "personal_memory_consolidation_chat_model", "") or None
    pm_extra_body = parse_extra_body(
        getattr(settings, "personal_memory_consolidation_chat_extra_body", "") or "",
        env_name="MENHIR_PERSONAL_MEMORY_CHAT_EXTRA_BODY")
    pm_timeout_s = float(getattr(settings, "personal_memory_consolidation_chat_timeout_s", 0) or 0)
    from menhir.infrastructure.graphiti_client import sync_client_breakers

    chat_breaker, embed_breaker = sync_client_breakers(
        getattr(runtime_ctx.built, "graphiti_client", None), settings)
    chat = make_sync_chat(
        settings, model=pm_model,
        max_tokens=getattr(settings, "personal_memory_consolidation_max_tokens", 8192),
        disable_reasoning=bool(getattr(
            settings, "personal_memory_consolidation_disable_reasoning", False)),
        **({"extra_body": pm_extra_body} if pm_extra_body else {}),
        **({"timeout_s": pm_timeout_s} if pm_timeout_s > 0 else {}),
        **({"breaker": chat_breaker} if chat_breaker is not None else {}))
    if chat is None:
        raise HTTPException(
            status_code=503,
            detail="no sync chat provider configured for personal-memory consolidation",
        )
    embed = make_view_embedder(
        settings, **({"breaker": embed_breaker} if embed_breaker is not None else {}))
    # A consolidation pass MUTATES the namespace it runs over, so the namespace is the target
    # of the action, not a filter on it -- forcing the pin here would silently re-aim the run at
    # the caller's own silo and consolidate data it did not ask to touch. Refused instead.
    ns = require_namespace_target(body.namespace, action="run consolidation over")
    selected = await _scalar_dirty(adapter, settings, ns)
    try:
        result = await consolidate_personal_memory(
            adapter,
            llm_complete=chat,
            embed=embed,
            namespaces=[ns],
            k=body.k,
            source=body.source,
            call_budget=body.call_budget,
            enable_scalar_state=getattr(settings, "personal_memory_scalar_state_enabled", False),
            scalar_state_perceiver_version=getattr(
                settings,
                "personal_memory_scalar_state_perceiver_version",
                "v1",
            ),
            scalar_threshold=getattr(settings, "personal_memory_scalar_threshold", 1.0),
            scalar_embed_version=view_embedder_version(settings),
            scalar_history_enabled=getattr(
                settings, "personal_memory_scalar_history_enabled", False),
            scalar_approximate_enabled=bool(
                getattr(settings, "personal_memory_scalar_approximate_enabled", True)),
            scalar_evaluation_receipts_enabled=bool(getattr(
                settings, "personal_memory_scalar_evaluation_receipts_enabled", False)),
            enable_counting=getattr(settings, "personal_memory_counting_enabled", False),
            counting_perceiver_version=getattr(
                settings, "personal_memory_counting_perceiver_version", "v1"),
            counting_lease_seconds=getattr(
                settings, "personal_memory_counting_lease_seconds", 900),
        )
    except Exception as exc:
        # #743: a billing refusal or an open breaker is a known provider state the breaker
        # already reported, not a server fault. The pass stopped; the namespace stays dirty.
        reason = provider_unavailable_reason(exc)
        if reason is None:
            raise
        logger.warning("phase 3 consolidation of %s stopped: %s", ns, reason)
        raise HTTPException(
            status_code=503, detail=f"phase 3 consolidation unavailable: {reason}"
        ) from None
    dirty_after = await _scalar_dirty(adapter, settings, ns)
    counting_dirty_after = None
    if (getattr(settings, "personal_memory_counting_enabled", False)
            and getattr(settings, "personal_memory_scalar_state_enabled", False)):
        counting_dirty_after = bool(await asyncio.to_thread(
            adapter.load_next_counting_batch,
            ns,
            perceiver_version=effective_counting_perceiver_version(
                getattr(settings, "personal_memory_counting_perceiver_version", "v1")),
            scalar_perceiver_version=getattr(
                settings, "personal_memory_scalar_state_perceiver_version", "v1"),
            limit=1,
        ))
    failed = failed_lanes(result, [ns])
    return Phase3RunResponse(
        ok=not failed,
        failed_lanes=failed,
        namespace=ns,
        phase3_selected=selected,
        dirty_after=dirty_after,
        namespaces_dirty=int(result.get("namespaces_dirty", 0) or 0),
        namespaces_processed=int(result.get("namespaces_processed", 0) or 0),
        views_written=int(result.get("views_written", 0) or 0),
        abstained=int(result.get("abstained", 0) or 0),
        corrections_applied=int(result.get("corrections_applied", 0) or 0),
        llm_calls=int(result.get("llm_calls", 0) or 0),
        counter_enabled=False,
        scalar_llm_calls=int(result.get("scalar_llm_calls", 0) or 0),
        scalar_enabled=bool(getattr(settings, "personal_memory_scalar_state_enabled", False)),
        scalar_namespaces_processed=int(result.get("scalar_namespaces_processed", 0) or 0),
        scalar_states_written=int(result.get("scalar_states_written", 0) or 0),
        scalar_advisory=int(result.get("scalar_advisory", 0) or 0),
        scalar_repair_pending=int(result.get("scalar_repair_pending", 0) or 0),
        scalar_namespaces_erase_refused=int(
            result.get("scalar_namespaces_erase_refused", 0) or 0),
        scalar_rebuilds_failed=int(result.get("scalar_rebuilds_failed", 0) or 0),
        counting_enabled=bool(getattr(settings, "personal_memory_counting_enabled", False)),
        counting_namespaces_processed=int(
            result.get("counting_namespaces_processed", 0) or 0),
        counting_batches=int(result.get("counting_batches", 0) or 0),
        counting_occurrences_stored=int(
            result.get("counting_occurrences_stored", 0) or 0),
        counting_advisory=int(result.get("counting_advisory", 0) or 0),
        counting_llm_calls=int(result.get("counting_llm_calls", 0) or 0),
        counting_namespaces_failed=int(
            result.get("counting_namespaces_failed", 0) or 0),
        counting_namespaces_busy=int(
            result.get("counting_namespaces_busy", 0) or 0),
        counting_namespaces_fenced=int(
            result.get("counting_namespaces_fenced", 0) or 0),
        counting_namespaces_erase_refused=int(
            result.get("counting_namespaces_erase_refused", 0) or 0),
        counting_rebuilds_failed=int(result.get("counting_rebuilds_failed", 0) or 0),
        counting_dirty_after=counting_dirty_after,
        counting_decided_counted=result.get("counting_decided_counted"),
        counting_decided_uncertain=result.get("counting_decided_uncertain"),
        counting_decided_repeat=result.get("counting_decided_repeat"),
        counting_decided_same_event=result.get("counting_decided_same_event"),
        counting_decided_swapped=result.get("counting_decided_swapped"),
        counting_decided_deferred=result.get("counting_decided_deferred"),
        counting_gate_dropped=result.get("counting_gate_dropped"),
        lane_outcomes=result.get("lane_outcomes"),
    )


async def phase3_status_impl(
    request: Request,
    namespace: str,
    *,
    require_phase3_adapter: Callable[[Request], tuple[Any, Any]],
) -> Phase3StatusResponse:
    runtime_ctx, adapter = require_phase3_adapter(request)
    settings = getattr(getattr(runtime_ctx, "built", None), "settings", None)
    # A read, so the pin forces rather than refuses -- the caller gets a correct answer about
    # its own silo instead of an error. Without this, `?namespace=` was taken verbatim and a
    # pinned client could count another tenant's turn evidence.
    namespace = resolve_namespace_filter(namespace) or namespace
    dirty = await _scalar_dirty(adapter, settings, namespace)
    turn_evidence = await asyncio.to_thread(adapter.count_turn_evidence, namespace)
    return Phase3StatusResponse(namespace=namespace, dirty=dirty, turn_evidence=int(turn_evidence))


async def phase3_views_impl(
    request: Request,
    namespace: str,
    limit: int,
    *,
    require_phase3_adapter: Callable[[Request], tuple[Any, Any]],
) -> Phase3ViewsResponse:
    _, adapter = require_phase3_adapter(request)
    # A read of View CONTENT -- counter values and their history -- so the pin forces. This was
    # the widest of the four: `?namespace=` named any silo and returned its Views verbatim.
    namespace = resolve_namespace_filter(namespace) or namespace
    counters = await asyncio.to_thread(adapter.list_counters, namespace=namespace, limit=limit)
    views: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = []
    for row in counters:
        record = dict(row)
        subject = str(record.get("subject") or "")
        if subject == "perception":
            receipts.append(record)
            continue
        history = await asyncio.to_thread(
            adapter.counter_history,
            subject=subject,
            counter=str(record.get("counter") or ""),
            namespace=namespace,
        )
        record["current"] = True
        record["history"] = history
        record["superseded"] = [h for h in history if not h.get("current", True)]
        views.append(record)
    return Phase3ViewsResponse(
        namespace=namespace, count=len(views), views=views, receipts=receipts
    )


async def phase3_reset_impl(
    request: Request,
    namespace: str,
    *,
    require_tier: Callable[[str], None],
    try_record_destructive_op_rest: Callable[[str], None],
    require_phase3_adapter: Callable[[Request], tuple[Any, Any]],
    get_backend: Callable[[Request], Any],
) -> Phase3ResetResponse:
    # CF-9: operator, not agent. `backend.reset_namespace` is the namespace delete that the
    # MCP `delete_namespace` tool exposes at `required_tier = "operator"`, and a strictly wider
    # blast radius than `DELETE /memory/{uuid}`, which is already operator-only for a single
    # node. The transport was the only thing deciding how much authority destroying an entire
    # tenant required.
    require_tier("operator")
    try_record_destructive_op_rest("phase3_reset")
    require_phase3_adapter(request)
    backend = get_backend(request)
    try:
        result = await backend.reset_namespace(namespace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Phase3ResetResponse(
        namespace=namespace,
        nodes_deleted=result["nodes_deleted"],
        turn_evidence_deleted=result["turn_evidence_deleted"],
        op_id=result.get("op_id"),
    )


#: Operations without `namespace` that a pinned client may still call: deployment-wide numbers
#: and summaries, the operational sections `get_memory_stats` already shows a pinned client.
PINNED_GLOBAL_OPERATIONS = frozenset({
    "fetch_operation_stats",
    "fetch_failure_summary",
    "fetch_enrichment_rate",
    "fetch_lifecycle_summary",
    "get_queue_depth",
    "get_max_enrichment_attempts",
    "circuit_breaker_snapshots",
})


def _refuse_restricted_client(operation: str, method: Any) -> None:
    """Refuse what the generic dispatch cannot bound for a restricted client.

    A tool allowlist names tools, and this route names backend operations, so an allowlisted
    client is refused the route. A pinned client keeps every operation that takes `namespace`
    (`_pin_backend_invoke_namespace` forces its silo onto a filter and refuses another silo as a
    mutation target); the rest address objects by uuid or read
    every silo, and the tools that wrap them check ownership in the tool, which a direct caller
    skips. Those are refused unless listed in PINNED_GLOBAL_OPERATIONS.
    """
    if get_request_tool_allowlist() is not None or get_client_tool_allowlist():
        raise HTTPException(
            status_code=403,
            detail=(
                f"`{operation}`: this client has a tool allowlist, which the internal backend "
                "route cannot apply; use the MCP endpoint"
            ),
        )
    if not get_pinned_namespace() or operation in PINNED_GLOBAL_OPERATIONS:
        return
    try:
        accepts_namespace = "namespace" in inspect.signature(method).parameters
    except (TypeError, ValueError):
        accepts_namespace = False
    if not accepts_namespace:
        raise HTTPException(
            status_code=403,
            detail=(
                f"`{operation}` is not scoped to a namespace and this client is pinned to one; "
                "use the MCP endpoint"
            ),
        )


def _pin_backend_invoke_namespace(
    operation: str,
    method: Any,
    call_kwargs: dict[str, Any],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Force a pinned client's namespace onto this dispatch.

    `/api/internal/backend/{operation}` is menhir's own RPC channel, but it is mounted under
    `/api/` and gated only by the operation's tier -- so it is reachable directly by any client
    holding a token of that tier, not just by menhir's own backend client. It passed the request
    body to the backend method verbatim, which meant a client pinned to one silo reached every
    silo by naming one (or naming none) in the body.

    That is CF-30's finding recurring in the surface CF-30 did not cover. The named REST routes
    were fixed by routing them through `_resolve_namespace`; this generic dispatch was not, and
    it re-exposes the SAME operations those routes wrap -- `recall`, `fetch_recent_memories`,
    `list_conflict_groups` and the rest -- with the pin skipped. Per-site enforcement fixed what
    existed and exempted what came next, which is the recurring shape of this whole cluster.

    For a FILTER, behaviour matches `BaseTool._apply_pinned_namespace` and `_resolve_namespace`:
    the pin wins, a mismatch is logged rather than rejected, and an unpinned client is
    untouched. For a TARGET (below), this and `_apply_pinned_namespace` both refuse. The surfaces
    must not disagree about what a pinned client's request means.

    Injection is possible only where the target method declares `namespace`. Operations that do
    not are unchanged here -- they are object-addressed or global, and their tenancy is CF-33
    step 4's ownership-at-load work, not something this boundary can decide.

    **Targets refuse (#1642).** For the operations in `NAMESPACE_TARGET_OPERATIONS` the
    namespace is what gets deleted, reset or promoted, not a filter. Forcing the pin there turned
    `reset_namespace(namespace="theirs")` into a reset of the caller's own silo, and the
    backend's own guard could not tell, because it only ever saw the rewritten value. Those
    operations are refused with 403 before the backend runs; an omitted target still gets the
    pin, as `require_namespace_target` does.
    """
    pinned = get_pinned_namespace()
    if not pinned:
        return call_kwargs
    action = NAMESPACE_TARGET_OPERATIONS.get(operation)
    if action is not None:
        refusal = namespace_target_refusal(
            str(call_kwargs.get("namespace") or ""), pin=pinned, action=action
        )
        if refusal:
            logger.warning(
                "namespace pin: refused backend_invoke `%s` aimed at another namespace", operation
            )
            raise HTTPException(status_code=403, detail=refusal)
    try:
        accepts_namespace = "namespace" in inspect.signature(method).parameters
    except (TypeError, ValueError):  # builtins / C-level callables
        accepts_namespace = False
    if not accepts_namespace:
        return call_kwargs
    requested = str(call_kwargs.get("namespace") or "").strip()
    if requested and requested != pinned:
        logger.warning(
            "namespace pin: backend_invoke client requested namespace=%r for `%s`; forcing %r",
            requested,
            operation,
            pinned,
        )
    call_kwargs["namespace"] = pinned
    return call_kwargs


def _log_invoke_failure(logger: logging.Logger, operation: str, body: object) -> None:
    """Log a crashed dispatch from inside its ``except`` block, so the traceback is kept."""
    # NEVER log the body. It carries caller content -- raw episode text via
    # queue_episode, and whatever else a client submits -- and this path runs at
    # ERROR under the default INFO threshold, so it persists to server.log with no
    # debug mode and no redaction (privacy.py does not sit on this boundary).
    # Argument NAMES are not caller content; values always are.
    keys = sorted(body) if isinstance(body, dict) else []
    logger.exception(
        "backend_invoke failed: operation=%s body_type=%s body_keys=%d %r",
        operation,
        type(body).__name__,
        len(keys),
        keys,
    )


async def backend_invoke_impl(
    request: Request,
    operation: str,
    body: dict[str, Any] | None,
    *,
    backend_methods: set[str],
    required_tier_for_operation: Callable[[str], str],
    require_tier: Callable[[str], None],
    try_record_destructive_op_rest: Callable[[str], None],
    resolve_caller_session: Callable[[Request], Any],
    get_backend: Callable[[Request], Any],
    drain_background_errors: Callable[[str], list[str]],
    logger: logging.Logger,
) -> Any:
    if operation not in backend_methods:
        raise RuntimeError(f"Unknown backend operation: {operation}")
    required_tier = required_tier_for_operation(operation)

    # CF-257. A deprecated operation still runs for whoever is entitled to it, but every call is
    # counted and every refusal explains what to use instead. Both outcomes are recorded: removal
    # is gated on an observation window showing no LEGITIMATE use, and refusals alone cannot show
    # that -- an operator may still be relying on it.
    from menhir.api.routes_support import (
        deprecated_operation_notice,
        record_deprecated_operation_call,
    )
    deprecation_notice = deprecated_operation_notice(operation)
    if deprecation_notice is None:
        require_tier(required_tier)
    else:
        try:
            require_tier(required_tier)
        except HTTPException as exc:
            record_deprecated_operation_call(operation, admitted=False)
            logger.warning(
                "Refused a deprecated operation: operation=%s required_tier=%s",
                operation, required_tier,
            )
            # The tier decision and its status code are preserved; only the guidance is added,
            # so a caller learns the migration target from the failure itself rather than from
            # a changelog they may never read.
            raise HTTPException(
                status_code=exc.status_code,
                detail=f"{exc.detail}. {deprecation_notice}",
            ) from exc

    backend = get_backend(request)
    method = getattr(backend, operation)
    try:
        _refuse_restricted_client(operation, method)
        # Before the destructive-op record: a target refusal (#1642) changes nothing, and the
        # audit must not show a delete or reset that never ran.
        call_kwargs = _pin_backend_invoke_namespace(operation, method, dict(body or {}), logger)
    except HTTPException:
        if deprecation_notice is not None:
            record_deprecated_operation_call(operation, admitted=False)
        raise
    if deprecation_notice is not None:
        # Counted only once every refusal has passed: the admitted count is the evidence of
        # legitimate use that gates removing the operation.
        record_deprecated_operation_call(operation, admitted=True)
        logger.warning(
            "Deprecated operation invoked: operation=%s -- see DEPRECATED_OPERATIONS", operation
        )
    if required_tier == "operator":
        try_record_destructive_op_rest(operation)
    caller_session = resolve_caller_session(request)
    try:
        result = await method(**call_kwargs)
    except (InvalidQueryPresetError, InvalidTemporalCutoff) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (StructureNameConflict, StructureNameOwned) as exc:
        # A rename of an indexed checkout is a refusal, not a crash (it is a RuntimeError, so
        # the ValueError mapping below would miss it). 409 keeps it distinguishable from 400.
        # A document write can also be refused because another project owns the name.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        # #132. A backend refusal is an answer, not a crash. The named REST routes already map
        # these; this dispatch is what the MCP tools actually use, and without the mapping the
        # tools' `except ValueError` never runs in HTTP mode -- delete_namespace's cap refusal
        # reached agents as an opaque 500 with the force/dry_run guidance lost. BackendClient
        # turns 403/400 back into PermissionError/ValueError so both modes behave alike.
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ErasedWriteRefusedError:
        # A refusal, not a crash: the app's handler answers 410 or 503, with no traceback.
        raise
    except Exception:
        _log_invoke_failure(logger, operation, body)
        raise
    warnings = drain_background_errors(caller_session.session_id)
    if not warnings:
        return result
    response = JSONResponse(content=result)
    encoded_warnings = __import__("json").dumps(warnings)
    response.headers["x-menhir-bg-warnings"] = encoded_warnings
    return response


async def mint_client_impl(
    request: Request,
    body: MintClientRequest,
    *,
    require_tier: Callable[[str], None],
    valid_client_tiers: frozenset[str],
    get_client_token_store: Callable[[Request], Any],
    try_record_destructive_op_rest: Callable[[str], None],
    get_request_session_func: Callable[[], Any],
) -> MintClientResponse:
    require_tier("operator")
    if body.tier not in valid_client_tiers:
        raise HTTPException(status_code=422, detail=f"tier must be one of {sorted(valid_client_tiers)}")
    if not body.client_name.strip():
        raise HTTPException(status_code=422, detail="client_name is required")
    store = get_client_token_store(request)
    try_record_destructive_op_rest("admin.mint_client")
    from menhir.api.auth import LOOPBACK_BOOTSTRAP_ID

    session = get_request_session_func()
    is_bootstrap = session is not None and session.client_id == LOOPBACK_BOOTSTRAP_ID
    if is_bootstrap:
        minted = store.mint_bootstrap(body.client_name.strip(), body.tier)
        if minted is None:
            raise HTTPException(
                status_code=409,
                detail="A client token already exists; bootstrap mint is closed",
            )
        raw, record = minted
    else:
        raw, record = store.mint(body.client_name.strip(), body.tier)
    return MintClientResponse(
        client_id=record.client_id,
        client_name=record.client_name,
        tier=record.tier,
        token=raw,
    )


async def list_clients_impl(
    request: Request,
    *,
    require_tier: Callable[[str], None],
    get_client_token_store: Callable[[Request], Any],
) -> ListClientsResponse:
    require_tier("operator")
    store = get_client_token_store(request)
    return ListClientsResponse(
        clients=[
            ClientSummary(
                client_id=r.client_id,
                client_name=r.client_name,
                tier=r.tier,
                created_at=r.created_at,
            )
            for r in store.all()
        ]
    )


async def revoke_client_impl(
    request: Request,
    client_id: str,
    *,
    require_tier: Callable[[str], None],
    get_client_token_store: Callable[[Request], Any],
    try_record_destructive_op_rest: Callable[[str], None],
) -> RevokeClientResponse:
    require_tier("operator")
    store = get_client_token_store(request)
    try_record_destructive_op_rest("admin.revoke_client")
    revoked = store.revoke(client_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="No such client_id")
    return RevokeClientResponse(client_id=client_id, revoked=True)
