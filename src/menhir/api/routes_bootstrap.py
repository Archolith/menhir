"""Bootstrap and context endpoints.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.temporal import InvalidTemporalCutoff

from fastapi import HTTPException, Query, Request
from menhir.domain.bootstrap_scope import bootstrap_selection
from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.structural_memory import is_structural_memory_row
from .routes_support import (
    BootstrapContextRequest, ContextRequest, ContextResponse, _get_backend, _resolve_namespace,
)
from menhir.api.routes_core import router


def _bootstrap_selection_key(workspace: str | None) -> str:
    try:
        return bootstrap_selection(workspace)[0]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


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

    selection_key = _bootstrap_selection_key(workspace)
    backend = _get_backend(request)
    normalized_reader = _normalize_reader_id(reader_id)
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

    selection_key = _bootstrap_selection_key(body.workspace)
    # Pin and header are the selectors both bootstrap routes share. A POST body
    # may confirm that scope, but cannot use a receipt obtained for another one.
    resolved_namespace = _resolve_namespace(request, None)
    if body.namespace and _resolve_namespace(request, body.namespace) != resolved_namespace:
        raise HTTPException(
            status_code=409,
            detail="bootstrap scope must match; use the same X-Menhir-Namespace header for both calls",
        )
    backend = _get_backend(request)
    normalized_reader = _normalize_reader_id(body.reader_id)
    version = await backend.fetch_flagged_memory_bootstrap_version(
        workspace=body.workspace, namespace=resolved_namespace
    )
    if not _has_recent_flagged_bootstrap_read(
        normalized_reader, version, workspace=body.workspace, namespace=resolved_namespace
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

    if body.recent_limit == 0:
        recent_rows: list[dict[str, object]] = []
    else:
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


@router.post("/context", response_model=ContextResponse, response_model_exclude_none=True)
async def context(request: Request, body: ContextRequest) -> ContextResponse:
    backend = _get_backend(request)
    try:
        context_kwargs: dict[str, Any] = (
            {"include_warden_status": True} if body.include_warden_status else {}
        )
        if body.limit is not None:
            context_kwargs["limit"] = body.limit
        if body.counted_verdict_limit is not None:
            context_kwargs["counted_verdict_limit"] = body.counted_verdict_limit
        result = await backend.build_context(
            body.query,
            max_tokens=body.max_tokens,
            preset=body.preset,
            include_scores=body.include_scores,
            namespace=_resolve_namespace(request, body.namespace),
            **context_kwargs,
        )
    except (InvalidQueryPresetError, InvalidTemporalCutoff) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ContextResponse(
        query=str(result.get("query") or body.query),
        context=str(result.get("context") or ""),
        token_estimate=int(result.get("token_estimate") or 0),
        estimation_mode=result.get("estimation_mode"),
        memory_count=int(result.get("memory_count") or 0),
        memory_ids=[str(u) for u in (result.get("memory_ids") or [])],
        truncated=bool(result.get("truncated")),
        preset=str(result.get("preset") or body.preset),
        warden_status=result.get("warden_status") if body.include_warden_status else None,
        warden_notice=result.get("warden_notice"),
    )
