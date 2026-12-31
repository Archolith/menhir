"""Recall request/response models.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, field_validator, model_serializer
from menhir.domain.recall import (
    MAX_EXPLICIT_RECALL_RESULTS, MAX_RECALL_QUERY_CHARS, VerifierEvidence, normalize_source_memory_sources,
)

class RecallRequest(BaseModel):
    query: str = Field(max_length=MAX_RECALL_QUERY_CHARS)
    preset: str = "knowledge"
    limit: int = Field(default=10, ge=1, le=MAX_EXPLICIT_RECALL_RESULTS)
    namespace: str | None = None
    file_context: str | None = None
    file_context_project: str | None = None
    # Whether to include SESSION-scoped (not-yet-promoted-to-PERSISTENT) memories.
    # True, matching every MCP recall tool. It was False here for historical reasons, which
    # made the most basic first-run check -- write one memory, read it back over REST --
    # return nothing until the scheduler promoted it (never, under MENHIR_BENCHMARK_MODE).
    # A cold-start evaluator only found the fix by reading this comment. Pass false to see
    # promoted knowledge only.
    include_session: bool = True
    # Whether to include superseded View versions (view_current=false) — stale state kept for
    # history/provenance. Default false so they never compete with current state; set true for
    # historical/provenance/debug recall, where results carry is_superseded_view=true.
    include_superseded: bool = False
    # Whether source-time evidence may include expired/superseded relationship beliefs.
    # This enriches returned memories with history; it does not add invalidated candidates.
    include_invalidated: bool = False
    trace: bool = False
    include_warden_status: bool = False
    # Per-call source-memory section size override. None = deployment default
    # (MENHIR_FRONTIER_SOURCE_MEMORY_LIMIT); 0 = off for this call; >0 = that limit
    # for this call. The section carries SESSION-scoped
    # raw episodes, so it is off whenever include_session is False (promoted
    # knowledge only).
    source_memory_limit: int | None = Field(default=None, ge=0, le=50)
    counted_verdict_limit: int | None = Field(default=None, ge=0, le=50)
    # Keep only source memories whose ingest `source` is one of these exact strings (e.g.
    # ["agent-writer"]), applied before source_memory_limit. None = no filter. It does not
    # turn the section on: that is still source_memory_limit / the deployment default.
    source_memory_sources: list[str] | None = None

    @field_validator("source_memory_sources")
    @classmethod
    def _clean_source_memory_sources(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else list(normalize_source_memory_sources(value))


class RecallTemporalFact(BaseModel):
    fact: str | None = None
    valid_at: str | None = None
    invalid_at: str | None = None
    created_at: str | None = None
    expired_at: str | None = None
    is_current_belief: bool = True
    temporal_role: str = "current_belief"
    said_at: str | None = None
    # What was stated since, when a value this fact states has changed: "rare coins owned: later 37".
    later_value: str | None = None


class ValueChangeResponse(BaseModel):
    """A value the text states, and the one stated since. It does not say that the text is wrong."""

    subject: str
    name: str
    old_value: str
    old_date: str
    new_value: str
    new_date: str
    rank: int = 1  # 1 = closest to the question.


class RecallMemory(BaseModel):
    warden_label: str | None = None  # includes future for explicit future cutoffs
    verifier_evidence: list[VerifierEvidence] = Field(default_factory=list)
    needs_review: bool = False
    review_reason: str | None = None
    review_flagged_at: str | None = None
    review_advisory: str | None = None
    status: str | None = None
    artifact_status: str | None = None
    superseded_by: str | None = None
    lifecycle_note: str | None = None
    uuid: str
    name: str
    content: str | None
    scope: str
    memory_type: str
    final_score: float
    retrieval_score: float | None = None
    retrieval_score_kind: str = "graphiti_rrf"
    relevance_basis: str = "rank_score_threshold_not_similarity"
    # True only for a superseded View surfaced via include_superseded (the "clearly labeled" flag).
    is_superseded_view: bool = False
    # True for the deterministically-injected current scalar_state View: the authoritative CURRENT
    # value for a surfaced slot (Phase 4a.4/4c). The consumer leads its answer with this.
    is_scalar_authority: bool = False
    # Source/world-time evidence attached to this result. ``created_at``/``expired_at`` remain
    # belief-time metadata and must never substitute for a missing ``valid_at``.
    temporal_facts: list[RecallTemporalFact] = Field(default_factory=list)
    # Who recorded this item (said_by user|agent|mixed|unknown, sources, first_seen_at,
    # turn_evidence_ids); omitted when not resolved.
    provenance: dict[str, object] | None = None
    # Values this memory's text states that have changed since; omitted when there are none.
    changed_values: list[ValueChangeResponse] | None = None
    preference_scope: dict[str, Any] | None = None


class ScalarAuthorityContributorResponse(BaseModel):
    assertion_id: str
    relation: str
    operation: str
    value: Any
    stated_span: str
    valid_at: str | None = None
    evidence_tier: str | None = None
    episode_uuid: str | None = None
    source_sentence: str | None = None
    event_at: str | None = None
    event_basis: str | None = None
    mentioned_at: str | None = None


class NewerApproximateValueResponse(BaseModel):
    assertion_id: str
    value: Any = None
    quote: str
    valid_at: str | None = None


class ScalarAuthorityVerdictResponse(BaseModel):
    kind: str
    status: str
    subject_uuid: str
    attribute: str
    scope: str
    value_kind: str
    unit: str
    value: Any
    valid_at: str | None = None
    view_uuid: str | None = None
    has_foundation: bool
    contributors: list[ScalarAuthorityContributorResponse] = Field(default_factory=list)
    contributors_total: int | None = 0
    contributors_truncated: bool = False
    next_offset: int | None = None
    basis: str | None = None
    lower_bound: bool = False
    count_uncertain: float | None = None
    count_actions: str | None = None
    count_items: str | None = None
    newer_approximate: list[NewerApproximateValueResponse] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _serialize_unavailable_total(self, serialize: SerializerFunctionWrapHandler):
        """Keep the explicit unavailable signal on the otherwise exclude-none REST response."""
        data = serialize(self)
        if self.contributors_total is None:
            data["contributors_total"] = None
        return data


class SourceMemoryResponse(BaseModel):
    """One entry of the additive source-memory section (raw episode content, oldest first)."""

    uuid: str
    content: str
    reference_time: str | None = None
    cosine: float
    source: str | None = None
    # Relevance position within the section (1 = best); the list itself is oldest first.
    rank: int | None = None
    # Set only on historical surfaces, for a memory retired via retire_memory.
    retired: bool = False
    is_session_neighbor: bool = False
    changed_values: list[ValueChangeResponse] | None = None
    preference_scope: dict[str, Any] | None = None


class CompactProfileRelationResponse(BaseModel):
    """One current relation in a compact entity profile (mirrors ``compact_payload``)."""

    kind: str
    label: str
    other_name: str
    to_self: bool
    holder_is_self_entity: bool


class CompactProfileStateResponse(BaseModel):
    """One current typed value in a compact entity profile."""

    attribute: str
    value: Any = None
    change_kind: str | None = None
    changed_at: str | None = None
    previous_value: Any = None


class CompactProfileFactResponse(BaseModel):
    """One current fact (and the text it replaced) in a compact entity profile."""

    text: str
    replaced_text: str | None = None


class CompactProfileResponse(BaseModel):
    """Compact projection of one recalled entity, mirroring ``compact_payload`` keys."""

    uuid: str
    name: str
    kind: str | None = None
    names: list[str] = Field(default_factory=list)
    relations: list[CompactProfileRelationResponse] = Field(default_factory=list)
    state: list[CompactProfileStateResponse] = Field(default_factory=list)
    facts: list[CompactProfileFactResponse] = Field(default_factory=list)
    disputed: bool = False
    state_incomplete: bool = False


class RecallResponse(BaseModel):
    query: str
    preset: str
    results: list[RecallMemory]
    candidates_evaluated: int
    note: str | None = None
    warden_status: dict[str, object] | None = None
    warden_notice: str | None = None
    trace: dict[str, object] | None = None
    authority_layer: list[ScalarAuthorityVerdictResponse] | None = None
    source_memories: list[SourceMemoryResponse] | None = None
    query_hint: str | None = None
    # Additive entity-profile section (MENHIR_ENTITY_PROFILE_RECALL); None when the flag is off
    # or nothing was built, so it is omitted from the exclude-none response exactly like the
    # other optional sections.
    entity_profiles: list[CompactProfileResponse] | None = None


class RecallHistoryRequest(BaseModel):
    query: str
    namespace: str | None = None
    limit: int = Field(default=30, ge=1, le=50)


class RecallHistoryResponse(BaseModel):
    query: str
    memories: list[SourceMemoryResponse] = Field(default_factory=list)
    note: str | None = None


class RecallTimelineFactResponse(BaseModel):
    fact: str
    valid_at: str | None = None
    invalid_at: str | None = None
    expired_at: str | None = None
    time_basis: str = "world"


class RecallTimelineEntryResponse(BaseModel):
    uuid: str
    recorded_at: str
    created_at: str | None = None
    session_id: str | None = None
    source: str | None = None
    headline: str
    content: str | None = None
    facts: list[RecallTimelineFactResponse] = Field(default_factory=list)
    is_anchor: bool = False
    # A memory retired via retire_memory stays on the timeline, labelled.
    retired: bool = False


class RecallTimelineHistoryEntryResponse(BaseModel):
    valid_at: str
    value: Any = None
    operation: str | None = None
    time_basis: str | None = None
    quote: str | None = None
    episode_uuid: str | None = None


class RecallTimelineHistoryResponse(BaseModel):
    kind: str
    view_uuid: str
    label: str
    total: int
    offset: int
    entries: list[RecallTimelineHistoryEntryResponse] = Field(default_factory=list)
    prev_offset: int | None = None
    next_offset: int | None = None


class RecallTimelineRequest(BaseModel):
    namespace: str | None = None
    query: str | None = None
    subject: str | None = None
    at: str | None = None
    window_from: str | None = None
    window_to: str | None = None
    around: str | None = None
    cursor: str | None = None
    direction: str = Field(default="both", pattern="^(before|after|both)$")
    limit: int = Field(default=10, ge=1, le=50)
    detail: str = Field(default="headline", pattern="^(headline|full)$")
    facts: bool = False
    history_view: str | None = None
    history_offset: int | None = Field(default=None, ge=0)
    history_limit: int = Field(default=10, ge=1, le=50)


class RecallTimelineResponse(BaseModel):
    thread: str
    subject_uuid: str | None = None
    subject_name: str | None = None
    entries: list[RecallTimelineEntryResponse] = Field(default_factory=list)
    prev_cursor: str | None = None
    next_cursor: str | None = None
    histories: list[RecallTimelineHistoryResponse] = Field(default_factory=list)
    note: str | None = None
    time_basis: str = "recorded"


class EntityProfileRequest(BaseModel):
    subject: str = Field(min_length=1)
    namespace: str | None = None
    changes: str = Field(default="latest", pattern="^(latest|all)$")


class EntityProfileValueChangeResponse(BaseModel):
    kind: str
    previous_value: Any = None
    changed_at: str | None = None
    said_at: str | None = None
    learned_at: str | None = None
    assertion_id: str = ""


class EntityProfilePastFactResponse(BaseModel):
    uuid: str
    text: str
    relation: str | None = None
    source_uuid: str
    source_name: str | None = None
    target_uuid: str
    target_name: str | None = None
    kind: str
    by_uuid: str | None = None
    by_text: str | None = None
    changed_at: str | None = None
    said_at: str | None = None
    learned_at: str | None = None
    tier: str | None = None
    attribution: str | None = None


class EntityProfileFactResponse(BaseModel):
    uuid: str
    text: str
    relation: str | None = None
    source_uuid: str
    source_name: str | None = None
    target_uuid: str
    target_name: str | None = None
    valid_at: str | None = None
    tier: str | None = None
    disputed: bool = False
    replaces: list[EntityProfilePastFactResponse] = Field(default_factory=list)
    attribution: str | None = None


class EntityProfileDisputeResponse(BaseModel):
    kept_uuid: str
    kept_text: str
    cause_uuid: str
    cause_text: str
    kept_by: str | None = None
    tier: str | None = None


class EntityProfileNameCountResponse(BaseModel):
    name: str
    count: int


class EntityProfileValueResponse(BaseModel):
    attribute: str
    scope: str
    value_kind: str
    unit: str
    value: Any = None
    since: str | None = None
    since_said_at: str | None = None
    evidence_tier: str
    basis: str
    tier: str | None = None
    changes: list[EntityProfileValueChangeResponse] = Field(default_factory=list)


class EntityProfileEndedValueResponse(BaseModel):
    attribute: str
    scope: str
    value_kind: str
    unit: str
    last_value: Any = None
    ended_at: str | None = None
    ended_said_at: str | None = None
    tier: str | None = None
    changes: list[EntityProfileValueChangeResponse] = Field(default_factory=list)


class EntityProfileDisputedValueResponse(BaseModel):
    attribute: str
    scope: str
    value_kind: str
    unit: str
    values: list[Any] = Field(default_factory=list)
    tier: str | None = None


class EntityProfileIdentityResponse(BaseModel):
    high: int = 0
    medium: int = 0
    low: int = 0
    flagged_names: list[str] = Field(default_factory=list)
    proposed_merges: list[str] = Field(default_factory=list)


class EntityProfileRelationResponse(BaseModel):
    kind: str
    role: str | None = None
    label: str
    holder_is_self_entity: bool
    other_uuid: str
    other_name: str
    to_self: bool
    current: bool
    source: str
    fact_uuid: str
    raw: str
    since: str | None = None
    until: str | None = None
    attribution: str | None = None
    episodes: list[str] = Field(default_factory=list)


class EntityProfileResponse(BaseModel):
    uuid: str
    name: str
    kind: str | None = None
    is_self: bool = False
    names: list[EntityProfileNameCountResponse] = Field(default_factory=list)
    facts: list[EntityProfileFactResponse] = Field(default_factory=list)
    upcoming_facts: list[EntityProfileFactResponse] = Field(default_factory=list)
    past_facts: list[EntityProfilePastFactResponse] = Field(default_factory=list)
    values: list[EntityProfileValueResponse] = Field(default_factory=list)
    ended_values: list[EntityProfileEndedValueResponse] = Field(default_factory=list)
    disputed_facts: list[EntityProfileDisputeResponse] = Field(default_factory=list)
    disputed_values: list[EntityProfileDisputedValueResponse] = Field(default_factory=list)
    relations: list[EntityProfileRelationResponse] = Field(default_factory=list)
    mention_count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    state_incomplete: bool = False
    truncated: list[str] = Field(default_factory=list)
    identity: EntityProfileIdentityResponse | None = None
    names_sampled: bool | None = None


class ListEntitiesRequest(BaseModel):
    namespace: str | None = None
    kind: str | None = None
    limit: int = Field(default=50, ge=1, le=200)
    cursor: str | None = None


class ListEntitiesEntityResponse(BaseModel):
    uuid: str
    name: str
    entity_kind: str | None = None
    is_self: bool = False
    mention_count: int = 0
    last_seen: str | None = None


class ListEntitiesResponse(BaseModel):
    entities: list[ListEntitiesEntityResponse] = Field(default_factory=list)
    next_cursor: str | None = None
