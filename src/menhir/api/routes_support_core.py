"""Request-context, tier, and backend-resolution helpers for the API routes.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

import logging
from fastapi import HTTPException, Request
from menhir.core.backend_impl import RuntimeProvider
from menhir.core.backend_protocol import MemoryBackend
from menhir.core.runtime import RuntimeContext
from menhir.domain.session import MemorySession, new_session
from menhir.tiers import TIER_RANK
from menhir.infrastructure.telemetry import record_destructive_op
from menhir.mcp.service_access import get_pinned_namespace, get_request_session, get_request_tier

logger = logging.getLogger("menhir.api.routes_support")


_TIER_RANK = TIER_RANK


def _require_tier(required: str) -> None:
    tier = get_request_tier()
    if tier and _TIER_RANK.get(tier, -1) < _TIER_RANK.get(required, 0):
        raise HTTPException(
            status_code=403,
            detail=f"Token tier '{tier}' cannot invoke this endpoint (requires '{required}')",
        )


def _try_record_destructive_op_rest(name: str) -> None:
    """Record operator-tier REST endpoint invocation for audit log (best-effort, non-blocking)."""
    try:
        tier = get_request_tier()
        session = get_request_session()
        user_id = session.user_id if session else ""
        session_id = session.session_id if session else ""
        record_destructive_op(
            surface="rest",
            name=name,
            tier=tier,
            session_id=session_id,
            user_id=user_id,
        )
    except Exception:
        pass  # Telemetry failures must never disrupt the caller


def _get_runtime_context(request: Request) -> RuntimeContext | None:
    return getattr(request.app.state, "runtime_ctx", None)


def _require_runtime_context(request: Request) -> RuntimeContext:
    runtime_ctx = _get_runtime_context(request)
    if runtime_ctx is None:
        raise HTTPException(status_code=503, detail="menhir runtime is not ready")
    return runtime_ctx


#: Structured candidates can be stored but not yet approved (the approval saga is a later unit).
_STRUCTURED_CANDIDATE_CAPABILITIES = {
    "structured_candidates": True,
    "structured_candidate_approval": False,
    "structured_candidate_approval_entity": True,
}


def _capability_payload(runtime_ctx: RuntimeContext | None) -> dict[str, bool]:
    capabilities = runtime_ctx.capabilities if runtime_ctx is not None else None
    if capabilities is None:
        return {
            "neo4j_ready": False,
            "embedder_ready": False,
            "llm_ready": False,
            "reads_ready": False,
            "queue_writes_ready": False,
            "enrichment_ready": False,
            **_STRUCTURED_CANDIDATE_CAPABILITIES,
        }
    return {
        "neo4j_ready": capabilities.neo4j_ready,
        "embedder_ready": capabilities.embedder_ready,
        "llm_ready": capabilities.llm_ready,
        "reads_ready": capabilities.reads_ready,
        "queue_writes_ready": capabilities.queue_writes_ready,
        "enrichment_ready": capabilities.enrichment_ready,
        **_STRUCTURED_CANDIDATE_CAPABILITIES,
    }


def _provider_auth_failure_text() -> str | None:
    from menhir.infrastructure.observability import last_provider_auth_failure

    failure = last_provider_auth_failure()
    return failure.summary() if failure is not None else None


def _provider_quota_exhausted_text() -> str | None:
    from menhir.infrastructure.observability import last_provider_quota_exhaustion

    exhaustion = last_provider_quota_exhaustion()
    return exhaustion.summary() if exhaustion is not None else None


def _service_payload(runtime_ctx: RuntimeContext | None) -> dict[str, str]:
    if runtime_ctx is None:
        return {"runtime": "starting"}
    built = runtime_ctx.built
    capabilities = runtime_ctx.capabilities
    return {
        "neo4j": "ok" if capabilities is None or capabilities.neo4j_ready else "unavailable",
        "graphiti": "ok" if capabilities is None or capabilities.graphiti_ready else "degraded",
        "ingest": "ok" if built.ingest_service and built.ingest_service.enrichment_enabled() else "queue_only",
        "recall": "ok" if capabilities is None or capabilities.reads_ready else "degraded",
        "llm_auth": "rejected" if _provider_auth_failure_text() else "ok",
    }


def _get_backend(request: Request) -> MemoryBackend:
    runtime_ctx = _require_runtime_context(request)
    from menhir.core.backend_scrub import wrap_backend

    return wrap_backend(RuntimeProvider(
        runtime_ctx.built,
        process_session=runtime_ctx.session,
        caller_session=_resolve_caller_session(request),
    ))


def _resolve_caller_session(request: Request, *, default_user_id: str = "remote-api") -> MemorySession:
    bound_session = get_request_session()
    if bound_session is not None:
        return bound_session

    user_id = _caller_header(request, "user-id") or default_user_id
    session_id = _caller_header(request, "session-id") or None
    return new_session(user_id, session_id=session_id)


def _caller_header(request: Request, suffix: str) -> str:
    """Read ``x-menhir-<suffix>``.

    The deprecated ``x-yawn-<suffix>`` alias is no longer accepted: two spellings for the
    same identity assertion is one more than a caller needs, and no client sends the old one.
    """
    return (request.headers.get(f"x-menhir-{suffix}") or "").strip()


def _resolve_namespace(request: Request, body_namespace: str | None) -> str | None:
    """Namespace precedence: server-side pin, then request body, then x-menhir-namespace header.

    None preserves the legacy global behavior (no isolation); an explicit value scopes
    the operation to that silo.

    THE PIN WINS, and it is checked first. `MENHIR_CLIENT_NAMESPACES` binds a client to a
    namespace server-side, and `BaseTool._apply_pinned_namespace` documents the guarantee as
    absolute: a pinned client "cannot escape it, whether by passing another namespace or by
    omitting the argument entirely". That was true only of MCP tools. REST never consulted the
    pin at all, so a credential restricted to one namespace through MCP reached every namespace
    through HTTP by putting one in the request body -- the same client, the same server-side
    policy, one transport enforcing it.

    Nothing new is needed to fix that: the auth middleware already binds the request session
    (carrying `client_name`) on this path, so `get_pinned_namespace()` resolves here exactly as
    it does under MCP. It was simply never called.

    A mismatch is logged rather than rejected, matching the tool path's behaviour precisely --
    the two surfaces must not disagree about what a pinned client's request means.
    """
    pinned = get_pinned_namespace()
    if pinned:
        requested = (body_namespace or _caller_header(request, "namespace") or "").strip()
        if requested and requested != pinned:
            logger.warning(
                "namespace pin: REST client requested namespace=%r; forcing %r",
                requested,
                pinned,
            )
        return pinned
    if body_namespace:
        return body_namespace
    return _caller_header(request, "namespace") or None
