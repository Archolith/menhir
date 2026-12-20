"""Shared helpers, policies, and models for REST API routes."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from menhir.core.backend_impl import RuntimeProvider
from menhir.core.backend_protocol import MemoryBackend
from menhir.core.runtime import RuntimeContext
from menhir.domain.session import MemorySession, new_session
from menhir.domain.recall import MAX_EXPLICIT_RECALL_RESULTS, VerifierEvidence, normalize_source_memory_sources
from menhir.tiers import TIER_RANK
from menhir.infrastructure.telemetry import record_destructive_op
from menhir.mcp.service_access import (
    get_pinned_namespace,
    get_request_session,
    get_request_tier,
)
from menhir.services.ingest_limits import MAX_DIFF_CHARS, MAX_EPISODE_CHARS

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.api.routes_support.
from menhir.api.routes_support_core import (
    logger, _TIER_RANK, _require_tier, _try_record_destructive_op_rest, _get_runtime_context, _require_runtime_context, _capability_payload, _provider_auth_failure_text, _provider_quota_exhausted_text, _service_payload, _get_backend, _resolve_caller_session, _caller_header, _resolve_namespace,
)
from menhir.api.routes_support_recall import (
    EntityProfileRequest, EntityProfileResponse, ListEntitiesRequest, ListEntitiesResponse, RecallRequest, RecallTemporalFact, RecallMemory, ScalarAuthorityContributorResponse, NewerApproximateValueResponse, ScalarAuthorityVerdictResponse, SourceMemoryResponse, RecallResponse, RecallHistoryRequest, RecallHistoryResponse, RecallTimelineFactResponse, RecallTimelineEntryResponse, RecallTimelineHistoryEntryResponse, RecallTimelineHistoryResponse, RecallTimelineRequest, RecallTimelineResponse,
)
from menhir.api.routes_support_context import (
    BootstrapContextRequest, ContextRequest, ContextResponse, MemoryRequest, MemoryResponse, TurnEvidenceRequest, EpisodeAdmissionRequest, EpisodeAdmissionResponse, TurnEvidenceResponse,
)
from menhir.api.routes_support_tool_events import (
    ToolEventRequest, ToolEventResponse, StaleAnchorVerificationRequest, StaleAnchorVerificationResponse,
)
from menhir.api.routes_support_status import (
    FlagResponse, UnflagResponse, HealthResponse, ReadyResponse, StatsResponse, Phase3RunRequest, Phase3RunResponse, Phase3StatusResponse, Phase3ViewsResponse, Phase3ResetResponse, _require_phase3_adapter,
)
from menhir.api.routes_support_admin import (
    _BACKEND_METHODS, _OP_TIER_OPERATOR, _OP_TIER_AGENT, DEPRECATED_OPERATIONS, _VALID_CLIENT_TIERS, deprecated_operation_notice, record_deprecated_operation_call, _required_tier_for_operation, MintClientRequest, MintClientResponse, RevokeClientResponse, ClientSummary, ListClientsResponse, _get_client_token_store,
)

__all__ = [
    'logger',
    '_TIER_RANK',
    '_require_tier',
    '_try_record_destructive_op_rest',
    '_get_runtime_context',
    '_require_runtime_context',
    '_capability_payload',
    '_provider_auth_failure_text',
    '_provider_quota_exhausted_text',
    '_service_payload',
    '_get_backend',
    '_resolve_caller_session',
    '_caller_header',
    '_resolve_namespace',
    'EntityProfileRequest',
    'EntityProfileResponse',
    'ListEntitiesRequest',
    'ListEntitiesResponse',
    'RecallRequest',
    'RecallTemporalFact',
    'RecallMemory',
    'ScalarAuthorityContributorResponse',
    'NewerApproximateValueResponse',
    'ScalarAuthorityVerdictResponse',
    'SourceMemoryResponse',
    'RecallResponse',
    'RecallHistoryRequest',
    'RecallHistoryResponse',
    'RecallTimelineFactResponse',
    'RecallTimelineEntryResponse',
    'RecallTimelineHistoryEntryResponse',
    'RecallTimelineHistoryResponse',
    'RecallTimelineRequest',
    'RecallTimelineResponse',
    'BootstrapContextRequest',
    'ContextRequest',
    'ContextResponse',
    'MemoryRequest',
    'MemoryResponse',
    'TurnEvidenceRequest',
    'EpisodeAdmissionRequest',
    'EpisodeAdmissionResponse',
    'TurnEvidenceResponse',
    'ToolEventRequest',
    'ToolEventResponse',
    'StaleAnchorVerificationRequest',
    'StaleAnchorVerificationResponse',
    'FlagResponse',
    'UnflagResponse',
    'HealthResponse',
    'ReadyResponse',
    'StatsResponse',
    'Phase3RunRequest',
    'Phase3RunResponse',
    'Phase3StatusResponse',
    'Phase3ViewsResponse',
    'Phase3ResetResponse',
    '_require_phase3_adapter',
    '_BACKEND_METHODS',
    '_OP_TIER_OPERATOR',
    '_OP_TIER_AGENT',
    'DEPRECATED_OPERATIONS',
    'deprecated_operation_notice',
    'record_deprecated_operation_call',
    '_required_tier_for_operation',
    '_VALID_CLIENT_TIERS',
    'MintClientRequest',
    'MintClientResponse',
    'RevokeClientResponse',
    'ClientSummary',
    'ListClientsResponse',
    '_get_client_token_store',
    'annotations',
    'logging',
    'Any',
    'Literal',
    'HTTPException',
    'Request',
    'BaseModel',
    'Field',
    'field_validator',
    'RuntimeProvider',
    'MemoryBackend',
    'RuntimeContext',
    'MemorySession',
    'new_session',
    'MAX_EXPLICIT_RECALL_RESULTS',
    'VerifierEvidence',
    'normalize_source_memory_sources',
    'TIER_RANK',
    'record_destructive_op',
    'get_pinned_namespace',
    'get_request_session',
    'get_request_tier',
    'MAX_DIFF_CHARS',
    'MAX_EPISODE_CHARS',
]
