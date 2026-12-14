"""Bootstrap/context and memory/turn-evidence models.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from pydantic import BaseModel, Field, field_validator
from menhir.domain.turn_evidence_payload import (
    MAX_LABEL_CHARS, MAX_PATH_CHARS, MAX_REASONS, MAX_TURN_CHARS, metadata_json,
)
from menhir.services.ingest_limits import MAX_DIFF_CHARS, MAX_EPISODE_CHARS

class BootstrapContextRequest(BaseModel):
    reader_id: str = "default"
    workspace: str | None = None
    namespace: str | None = None
    query: str = ""
    limit: int = Field(default=5, ge=1, le=50)
    recent_limit: int = Field(default=5, ge=1, le=50)


class ContextRequest(BaseModel):
    include_warden_status: bool = False
    query: str
    max_tokens: int = Field(default=2000, ge=100, le=10000)
    preset: str = "knowledge"
    include_scores: bool = False
    namespace: str | None = None


class ContextResponse(BaseModel):
    query: str
    context: str
    token_estimate: int
    memory_count: int
    truncated: bool
    preset: str


class MemoryRequest(BaseModel):
    episode: str = Field(..., min_length=1, max_length=MAX_EPISODE_CHARS)
    source: str = "remote-api"
    session_id: str | None = None
    user_id: str | None = None
    # Same bound the enrichment compose path truncates at — reject at the API instead of
    # accepting a payload that would be silently clipped downstream.
    diff: str | None = Field(default=None, max_length=MAX_DIFF_CHARS)
    namespace: str | None = None
    occurred_at: str | None = None
    flagged: bool = False
    bootstrap_scope: str | None = None
    turn_evidence_uuid: str | None = None
    #: The user's verbatim words, supplied by the agent. Recorded as agent_quoted TurnEvidence:
    #: scalar perception input only, never user-tier grounds. Exclusive with turn_evidence_uuid.
    user_statement: str | None = None
    # Speaker of `episode`. Menhir never infers the speaker from the text (#271); grounded
    # episodes take it from their turn evidence.
    role: Literal["user", "assistant", "tool", "agent", "system"] | None = None
    #: Optional client key making resubmits safe: the same key + content returns the existing
    #: anchor (``idempotent_replay``); the same key with different content is a 409.
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=256)
    #: Store and embed for the source-memory lane only: no extraction and no evidence projection.
    #: For turns with nothing to extract, such as a fact-free question.
    store_only: bool = False


class MemoryResponse(BaseModel):
    episode_id: str
    #: True when ``idempotency_key`` matched an existing episode and nothing new was queued.
    idempotent_replay: bool = False
    #: Processing state of the replayed anchor (``PENDING`` / ``READY`` / ...); None otherwise.
    processing_state: str | None = None
    #: Without ``?wait=true``: the queue result (``queued``). With it: the terminal processing
    #: state after waiting -- ``ready``, ``failed``, or the still-pending state on timeout
    #: (``pending`` / ``enriching``). A cold-start evaluator got ``200 queued`` for a write whose
    #: enrichment had already failed for good, and the only trace was in the server log.
    status: str
    session_id: str
    flagged: bool = False
    bootstrap_scope: str | None = None
    #: Set when ``status`` is ``failed``: the error text and whether Menhir will retry it on its
    #: own (``retryable``), park it for an operator (``manual_review``), or never (``terminal``).
    error: str | None = None
    #: Guidance for a saved memory awaiting queue recovery.
    warning: str | None = None
    retry: str | None = None
    #: Set when ``wait`` elapsed before a terminal state.
    timed_out: bool = False
    #: With ``wait`` and ``status: ready``: how many entities the episode is linked to. ``0`` is a
    #: successful enrichment that extracted nothing recallable -- small models decline text that
    #: reads as meta ("SMOKE TEST: ...") or has no named things in it. Without the count a caller
    #: sees ``ready`` and an empty recall and cannot tell the two apart.
    entities_linked: int | None = None


_TurnLabel = Annotated[str, Field(max_length=MAX_LABEL_CHARS)]
_TurnPath = Annotated[str, Field(max_length=MAX_PATH_CHARS)]


class TurnEvidenceRequest(BaseModel):
    """A candidate user turn a host lifecycle producer's deterministic triage judged may hold durable
    evidence (ADR 0001). The producer captures the declarant and the triage reasons; the server never
    infers them and never runs an LLM here. Only `text` (+ role) is required."""
    text: str = Field(max_length=MAX_TURN_CHARS)
    role: _TurnLabel = "user"
    declarant: _TurnLabel | None = None
    session_id: _TurnLabel | None = None
    # Optional world time for replay/import producers. Live hooks omit this; recorded_at remains the
    # server receive time and processing cursor.
    occurred_at: _TurnLabel | None = None
    namespace: _TurnLabel | None = None
    source_kind: _TurnLabel = "unknown"
    source_id: _TurnLabel | None = None
    # Additive provenance labels (which producer captured this, at what version). Optional so
    # existing clients that omit them keep working unchanged; the server stores nulls.
    source_client: _TurnLabel | None = None
    hook_version: _TurnLabel | None = None
    cwd: _TurnPath | None = None
    transcript_path: _TurnPath | None = None
    triage_reason: list[_TurnLabel] | None = Field(default=None, max_length=MAX_REASONS)
    triage_version: _TurnLabel | None = None
    metadata: dict[str, Any] | None = None
    turn_key: _TurnLabel | None = None
    # Stable per-prompt id (Claude Code `prompt_id` UUID, CC v2.1.196+): unique per genuine turn, stable
    # across a double-fired retry. When present the server keys idempotency on it so two genuine
    # repetitions of the same text stay distinct evidence sources (G18). Optional -- older/other
    # producers omit it and the server falls back to text-keying.
    prompt_id: _TurnLabel | None = None

    @field_validator("metadata")
    @classmethod
    def check_metadata_size(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        metadata_json(value)
        return value


class EpisodeAdmissionRequest(BaseModel):
    """Join a memory to the captured turn it was written in response to, after the fact.

    Exists because a host's post-tool lifecycle event fires AFTER `add_memory` has already run, so it
    cannot supply `turn_evidence_uuid` on the original call -- it can only report the pairing
    afterwards.

    TRUST: no better than the caller. Both ids are caller-supplied and the server cannot check that
    this memory really came from that turn. This adds no forgery surface that does not already
    exist -- a client holding the same key can already POST a `:TurnEvidence` with
    `declarant='user'` (see `TurnEvidenceRequest`) and write memories -- but do not mistake the
    resulting edge for verification. See the CORRECTION in
    `.agent/archive/plans/menhir-evidence-projection-episodes.md`.
    """
    episode_uuid: str
    turn_evidence_uuid: str


class EpisodeAdmissionResponse(BaseModel):
    linked: bool
    #: uuid of the evidence projection minted from the turn's text, when this call minted one.
    #: None when the turn was already projected, was not user-declared, or did not resolve.
    projection_uuid: str | None = None


class TurnEvidenceResponse(BaseModel):
    turn_id: str
    created: bool
    recorded_at: str
    occurred_at: str | None = None
