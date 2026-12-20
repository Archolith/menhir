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
    EntityProfileRequest,
    EntityProfileResponse,
    FlagResponse,
    HealthResponse,
    ListClientsResponse,
    ListEntitiesRequest,
    ListEntitiesResponse,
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

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.api.routes. Importing the handler
# modules below registers their routes on the shared router, in the
# original file order.
from menhir.api.routes_core import logger, router, _INTERNAL_BACKEND_PREFIX
from menhir.api.routes_system import health, ready
from menhir.api.routes_recall import (
    _log_api_recall_query, get_entity_profile, list_entities, recall, recall_history, recall_timeline, scalar_authority_contributors, scalar_view_items,
)
from menhir.api.routes_bootstrap import bootstrap_flagged, bootstrap_context, context
from menhir.api.routes_ingest import (
    ingest_memory, _count_linked_entities, _terminal_status_from_row, record_turn_evidence, link_episode_admission,
)
from menhir.api.routes_tool_events import (
    record_tool_event, tool_events_dirty, tool_events_stale, record_stale_anchor_verification, list_stale_anchor_verifications,
)
from menhir.api.routes_mutations import (
    delete_memory, delete_namespace, flag_memory, unflag_memory, stats, phase3_run, phase3_status, phase3_views, phase3_reset,
)
from menhir.api.routes_admin import backend_invoke, mint_client, list_clients, revoke_client

__all__ = [
    'logger',
    'router',
    '_INTERNAL_BACKEND_PREFIX',
    'health',
    'ready',
    '_log_api_recall_query',
    'recall',
    'recall_history',
    'recall_timeline',
    'get_entity_profile',
    'list_entities',
    'scalar_authority_contributors',
    'scalar_view_items',
    'bootstrap_flagged',
    'bootstrap_context',
    'context',
    'ingest_memory',
    '_count_linked_entities',
    '_terminal_status_from_row',
    'record_turn_evidence',
    'link_episode_admission',
    'record_tool_event',
    'tool_events_dirty',
    'tool_events_stale',
    'record_stale_anchor_verification',
    'list_stale_anchor_verifications',
    'delete_memory',
    'delete_namespace',
    'flag_memory',
    'unflag_memory',
    'stats',
    'phase3_run',
    'phase3_status',
    'phase3_views',
    'phase3_reset',
    'backend_invoke',
    'mint_client',
    'list_clients',
    'revoke_client',
    'annotations',
    'asyncio',
    'logging',
    'uuid4',
    'Any',
    'Annotated',
    'APIRouter',
    'Depends',
    'HTTPException',
    'Query',
    'Request',
    'utc_now_iso',
    '_drain_background_errors',
    'bootstrap_selection',
    'IdempotencyKeyConflict',
    'InvalidQueryPresetError',
    'provenance_label',
    'memory_lifecycle_note',
    'new_session',
    'is_structural_memory_row',
    'get_request_session',
    'enforce_route_tool_allowlist',
    'ScrubbingAPIRoute',
    'backend_invoke_impl',
    'list_clients_impl',
    'mint_client_impl',
    'phase3_reset_impl',
    'phase3_run_impl',
    'phase3_status_impl',
    'phase3_views_impl',
    'revoke_client_impl',
    'BootstrapContextRequest',
    'ClientSummary',
    'ContextRequest',
    'ContextResponse',
    'EntityProfileRequest',
    'EntityProfileResponse',
    'FlagResponse',
    'HealthResponse',
    'ListClientsResponse',
    'ListEntitiesRequest',
    'ListEntitiesResponse',
    'MemoryRequest',
    'MemoryResponse',
    'EpisodeAdmissionRequest',
    'EpisodeAdmissionResponse',
    'MintClientRequest',
    'MintClientResponse',
    'Phase3ResetResponse',
    'Phase3RunRequest',
    'Phase3RunResponse',
    'Phase3StatusResponse',
    'Phase3ViewsResponse',
    'ReadyResponse',
    'RecallHistoryRequest',
    'RecallHistoryResponse',
    'RecallMemory',
    'RecallRequest',
    'RecallResponse',
    'RecallTimelineRequest',
    'RecallTimelineResponse',
    'RevokeClientResponse',
    'RuntimeContext',
    'SourceMemoryResponse',
    'StaleAnchorVerificationRequest',
    'StaleAnchorVerificationResponse',
    'StatsResponse',
    'ToolEventRequest',
    'ToolEventResponse',
    'TurnEvidenceRequest',
    'TurnEvidenceResponse',
    'UnflagResponse',
    '_BACKEND_METHODS',
    '_OP_TIER_AGENT',
    '_OP_TIER_OPERATOR',
    '_VALID_CLIENT_TIERS',
    '_capability_payload',
    '_get_backend',
    '_get_client_token_store',
    '_get_runtime_context',
    '_require_phase3_adapter',
    '_require_runtime_context',
    '_require_tier',
    '_required_tier_for_operation',
    '_resolve_caller_session',
    '_resolve_namespace',
    '_provider_auth_failure_text',
    '_provider_quota_exhausted_text',
    '_service_payload',
    '_try_record_destructive_op_rest',
]
