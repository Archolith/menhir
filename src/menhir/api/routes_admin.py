"""Internal backend invocation and admin client endpoints.

Part of menhir.api.routes; handlers register on the shared router at import.
"""

from __future__ import annotations

from typing import Any
from fastapi import Request
from menhir.core.backend_impl import _drain_background_errors
from menhir.mcp.service_access import get_request_session
from .routes_handlers import (
    backend_invoke_impl, list_clients_impl, mint_client_impl, revoke_client_impl,
)
from .routes_support import (
    ListClientsResponse, MintClientRequest, MintClientResponse, RevokeClientResponse, _BACKEND_METHODS, _VALID_CLIENT_TIERS, _get_backend, _get_client_token_store, _require_tier, _required_tier_for_operation, _resolve_caller_session, _try_record_destructive_op_rest,
)
from menhir.api.routes_core import logger, router, _INTERNAL_BACKEND_PREFIX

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
