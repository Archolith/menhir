"""Flag, health/ready, stats, and phase3 models.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from menhir.api.routes_support_core import _require_runtime_context

class FlagResponse(BaseModel):
    uuid: str
    flagged: bool
    bootstrap_scope: str | None = None
    pin_priority: int | None = None


class UnflagResponse(BaseModel):
    uuid: str
    unflagged: bool


class HealthResponse(BaseModel):
    status: str
    services: dict[str, str]
    # Set when the LLM provider has rejected our credentials since the last successful
    # call: a server can be "ok" and "full" and still unable to enrich anything.
    provider_auth_failure: str | None = None
    # Set after a billing refusal (HTTP 402 or insufficient_quota 429) until a call of that kind
    # succeeds: enrichment cannot
    # progress until credits are added, so a polling driver should stop instead of waiting.
    provider_quota_exhausted: str | None = None
    startup_mode: str | None = None
    # Echoes MENHIR_INSTANCE_ID when set, so a client (e.g. a smoke launcher) can
    # confirm it is talking to the exact server it started and not a different
    # process that happens to hold the same port. Absent/None in normal use.
    instance_id: str | None = None


class ReadyResponse(BaseModel):
    status: str
    startup_mode: str
    capabilities: dict[str, bool]
    failures: list[str]
    provider_auth_failure: str | None = None
    provider_quota_exhausted: str | None = None


class StatsResponse(BaseModel):
    since_hours: int
    startup_mode: str | None = None
    capabilities: dict[str, bool]
    services: dict[str, str]
    queue_depth: int
    enrichment_enabled: bool
    scheduler: dict[str, Any] | None = None
    enrichment: dict[str, Any]
    operations: list[dict[str, Any]]


class Phase3RunRequest(BaseModel):
    namespace: str = Field(..., min_length=1)
    k: int = Field(default=3, ge=1, le=9)
    source: str = "perception"
    call_budget: int | None = None


class Phase3RunResponse(BaseModel):
    namespace: str
    phase3_selected: bool
    dirty_after: bool
    namespaces_dirty: int
    namespaces_processed: int
    views_written: int
    abstained: int
    corrections_applied: int
    llm_calls: int
    counter_enabled: bool = False
    scalar_llm_calls: int = 0
    event_dirty_after: bool | None = None
    scalar_enabled: bool = False
    scalar_namespaces_processed: int = 0
    scalar_states_written: int = 0
    scalar_advisory: int = 0
    scalar_repair_pending: int = 0
    scalar_namespaces_erase_refused: int = 0
    scalar_rebuilds_failed: int = 0
    event_history_enabled: bool = False
    counting_enabled: bool = False
    counting_namespaces_processed: int = 0
    counting_batches: int = 0
    counting_occurrences_stored: int = 0
    counting_advisory: int = 0
    counting_llm_calls: int = 0
    counting_namespaces_failed: int = 0
    counting_namespaces_busy: int = 0
    counting_namespaces_fenced: int = 0
    counting_namespaces_erase_refused: int = 0
    counting_rebuilds_failed: int = 0
    counting_dirty_after: bool | None = None
    # 4R match only (None otherwise): decide outcomes and rows the k samples did not agree on.
    counting_decided_counted: int | None = None
    counting_decided_uncertain: int | None = None
    counting_decided_repeat: int | None = None
    counting_decided_same_event: int | None = None
    counting_decided_swapped: int | None = None
    counting_decided_deferred: int | None = None
    counting_gate_dropped: int | None = None
    # The event-history lane was archived (#399 bucket 3); these stay as fixed zero/None values so
    # existing clients keep parsing the response.
    event_namespaces_processed: int = 0
    event_namespaces_failed: int = 0
    event_assertions_recorded: int = 0
    event_assertions_created: int = 0
    event_views_rebuilt: int = 0
    event_llm_calls: int = 0
    # Per-lane stage counts and no_output/stalled flags (#170 item 4); None when the scalar lane did not run.
    lane_outcomes: dict[str, dict[str, Any]] | None = None
    # False when any lane failed closed for the namespace or left a subject's Views unrebuilt;
    # failed_lanes then names each one.
    ok: bool = True
    failed_lanes: list[dict[str, Any]] = Field(default_factory=list)


class Phase3StatusResponse(BaseModel):
    namespace: str
    dirty: bool
    turn_evidence: int


class Phase3ViewsResponse(BaseModel):
    namespace: str
    count: int
    views: list[dict[str, Any]]
    receipts: list[dict[str, Any]]


class Phase3ResetResponse(BaseModel):
    namespace: str
    nodes_deleted: int
    turn_evidence_deleted: int
    # The erase's own id, when the backend gave the reset one; the key is omitted otherwise.
    op_id: str | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_op_id(self, serialize: SerializerFunctionWrapHandler):
        """Keep the reply free of `"op_id": null`; the key is absent when the erase has no id."""
        data = serialize(self)
        if self.op_id is None:
            data.pop("op_id", None)
        return data


def _require_phase3_adapter(request: Request):
    """Return the graph adapter for Phase 3 endpoints, or 503 if the runtime is not ready."""
    runtime_ctx = _require_runtime_context(request)
    adapter = getattr(runtime_ctx.built, "graph_adapter", None)
    if adapter is None:
        raise HTTPException(status_code=503, detail="phase 3 consolidation unavailable")
    return runtime_ctx, adapter
