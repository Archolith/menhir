"""Domain types for retrieval and scoring results."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any

import menhir.domain.retrieval_trace_models as retrieval_trace_models
from menhir.domain.retrieval_tuning import CandidateSource, RetrievalScoreKind
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.value_change import ValueChange

MAX_EXPLICIT_RECALL_RESULTS = 50
# Bound work before retrieval. Embedding truncation alone would leave other search lanes unbounded.
MAX_RECALL_QUERY_CHARS = 8_000


class InvalidQueryPresetError(ValueError):
    """Raised when a caller supplies an unsupported recall preset."""


class QueryPreset(str, Enum):
    RECENT = "recent"
    KNOWLEDGE = "knowledge"
    EMOTIONAL = "emotional"
    CONNECTED = "connected"
    CONFLICT = "conflict"


VALID_QUERY_PRESET_VALUES: tuple[str, ...] = tuple(preset.value for preset in QueryPreset)


def format_query_preset_values() -> str:
    """Return the canonical preset list for user-facing error messages."""
    return ", ".join(VALID_QUERY_PRESET_VALUES)


def parse_query_preset(value: str) -> QueryPreset:
    """Parse a preset string into QueryPreset with a stable error message."""
    try:
        return QueryPreset(value)
    except ValueError as exc:
        raise InvalidQueryPresetError(
            f"Invalid preset '{value}'. Use: {format_query_preset_values()}."
        ) from exc


# Weights: (alpha=adjacency, beta=recency, gamma=prominence, delta=conflict_boost)
#
# delta is non-zero only for CONFLICT preset — it surfaces nodes that are
# actively involved in an unresolved conflict when the caller wants to review them.
# EMOTIONAL preset retains delta=0.0; emotional arousal signals are deferred post-v1.
#: The relationship types that establish RECALL ADJACENCY (CF-247, owner ruling 2026-08-23).
#:
#: Before this existed, both the adjacency producer and the reinforcement consumer matched
#: relationships UNTYPED -- `MATCH (a)-[r]-(b)` and `MATCH ()-[r]->()`. The effective contract was
#: "every relationship type in the graph establishes adjacency", which nobody decided; it is simply
#: what an untyped pattern gives you. 30+ types are created across the codebase.
#:
#: **Only four of those could ever reach adjacency**, because both endpoints must be recall
#: candidates -- non-structural `:Entity`/`:Episodic` -- and the adjacency read takes no other
#: nodes. `ANCHORED_TO` targets a structural entity the recall filter excludes; the view
#: plumbing (`CURRENT_ANCHOR`, `CONTRIBUTED_TO`, `SUPERSEDED_ANCHOR`, `HISTORY_ENTRY`) targets
#: `:TypedAssertion`; `ADMITTED_ON` targets `:TurnEvidence`; `HAS_MEMBER`/`HAS_EPISODE` target
#: communities. None of them is recallable, so none of them was ever in play.
#:
#: The four that were: `RELATES_TO`, `MENTIONS`, `NEXT_EPISODE`, and `SUPERSEDES`.
#:
#: `SUPERSEDES` is the one that was doing damage. `artifact_repository.supersede_artifact` writes
#: it between two `:Entity` artifacts, so recalling a current artifact gave its SUPERSEDED
#: predecessor an adjacency boost -- the ranker learning that stale content is strongly associated
#: with the thing that replaced it. `NEXT_EPISODE` is dropped by the same ruling for a weaker
#: reason: temporal succession is not semantic relatedness, and two consecutive episodes about
#: unrelated subjects should not rank each other up.
ADJACENCY_EDGE_TYPES: tuple[str, ...] = ("RELATES_TO", "MENTIONS")


def adjacency_edge_pattern() -> str:
    """Emit the type disjunction for an adjacency relationship pattern (CF-247).

    Used by BOTH the producer (`fetch_adjacency_pairs`) and the consumer
    (`increment_edge_weights`). Emitting it from one place is the point of the finding: narrowing
    the consumer alone would produce a silent producer/consumer disagreement, where recall ranks on
    an edge it then declines to reinforce.

    The fragment is a constant built from this module's own tuple, never caller input.
    """
    # Read through the module global rather than closing over it at import: a test that swaps the
    # ruling must see the emitter follow, and that indirection is what makes this a single source
    # of truth rather than two copies that agree today.
    return "|".join(ADJACENCY_EDGE_TYPES)


PRESET_WEIGHTS: dict[QueryPreset, tuple[float, float, float, float]] = {
    QueryPreset.RECENT: (0.1, 0.5, 0.1, 0.0),
    QueryPreset.KNOWLEDGE: (0.2, 0.1, 0.1, 0.0),
    QueryPreset.EMOTIONAL: (0.1, 0.2, 0.1, 0.0),
    QueryPreset.CONNECTED: (0.4, 0.1, 0.1, 0.0),
    QueryPreset.CONFLICT: (0.1, 0.1, 0.1, 0.4),
}


@dataclass(frozen=True)
class TemporalFact:
    """Bi-temporal fact edge state linking an entity to another entity.

    Clock semantics:
    - valid_at / invalid_at = WORLD time (when the fact was/stopped being true)
    - created_at / expired_at = BELIEF time (when menhir learned it / learned it was superseded)
    - is_current_belief = (expired_at is None), or its replacement has not started yet
    """

    fact: str | None
    valid_at: str | None
    invalid_at: str | None
    created_at: str | None
    expired_at: str | None
    is_current_belief: bool
    # "current_belief" | "superseded_belief" | "ended" (believed, but its own end has passed;
    # only with the anchored-time switch, MENHIR_ANCHORED_TIME_RESOLVER, on).
    temporal_role: str
    # When the fact was said: the edge's reference_time (statement time, not world time). Set only
    # when the fact-said-time knob is on (default).
    said_at: str | None = None
    # Two-tier self: True when the inferred self tier holds a near-duplicate of this anchored fact
    # (the inferred copy is dropped from the same result). Set only with MENHIR_INFERRED_SELF_MODE on.
    corroborated: bool = False
    # What was stated since, when a value this fact states has changed (#1672): "rare coins owned:
    # later 37". The memory's ``changed_values`` has the dates. The graph may still hold the fact as a
    # current belief.
    later_value: str | None = None
    # True for a replaced fact that nobody asked for: the default shows up to two (#1672), and a list
    # surface may shorten them.
    unrequested: bool = False


@dataclass(frozen=True)
class VerifierEvidence:
    """Last successful register observation plus the distinct latest probe status."""

    verifier_uuid: str
    register_subject: str
    register_counter: str
    value: float | None = None
    display: str | None = None
    last_verified_at: str | None = None
    last_probe_at: str | None = None
    last_probe_status: str | None = None

    def context_line(self) -> str:
        value = self.display or (str(self.value) if self.value is not None else "unknown")
        if not self.last_verified_at:
            value = "unverified"
        return (
            f"  Register observation: {self.register_subject}.{self.register_counter} = {value}; "
            f"last successful verification: {self.last_verified_at or 'never'}; "
            f"latest probe: {self.last_probe_status or 'unknown'} at {self.last_probe_at or 'unknown'}. "
            "This observation does not verify the memory's prose."
        )


def parse_verifier_evidence(rows: object) -> tuple[VerifierEvidence, ...]:
    """Normalize graph projections; superseded register fan-in repeats the same binding."""
    if not isinstance(rows, (list, tuple)):
        return ()
    by_binding = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("verifier_uuid"):
            continue
        try:
            value = float(row["value"]) if row.get("value") is not None else None
            if value is not None and not math.isfinite(value):
                value = None
        except (ValueError, TypeError, OverflowError):
            value = None
        evidence = VerifierEvidence(
            verifier_uuid=str(row["verifier_uuid"]),
            register_subject=str(row.get("register_subject") or "unknown"),
            register_counter=str(row.get("register_counter") or "unknown"),
            value=value, display=row.get("display"), last_verified_at=row.get("last_verified_at"),
            last_probe_at=row.get("last_probe_at"), last_probe_status=row.get("last_probe_status"),
        )
        by_binding[evidence.verifier_uuid] = evidence
    return tuple(by_binding[key] for key in sorted(by_binding))


@dataclass(frozen=True)
class ScoredMemory:
    uuid: str
    name: str
    content: str | None
    scope: str
    memory_type: str
    final_score: float
    breakdown: retrieval_trace_models.RelevanceBreakdown
    retrieval_score: float | None = None
    retrieval_score_kind: RetrievalScoreKind = RetrievalScoreKind.GRAPHITI_RRF
    # Set only by the frontier warden gate (enable_warden_gate): the FLAG label.
    # None on the old path and for ADMITted items. Always a WardenLabel value when set.
    warden_label: WardenLabel | None = None
    temporal_facts: tuple[TemporalFact, ...] = ()
    # True for a View version that is no longer current. Recall leaves those out, so it is normally False.
    is_superseded_view: bool = False
    # Claim shape identifier: present only for counter-View surfaces, used in dedup to avoid
    # collapsing distinct view kinds against each other. Rank-inert (display/dedup only).
    view_kind: str | None = None
    # True for the DETERMINISTICALLY-injected current scalar_state View (CandidateSource.SCALAR_AUTHORITY,
    # Phase 4a.4): this result carries the authoritative CURRENT value for a surfaced slot, resolved by
    # slot-keyed lookup rather than embedding rank. The consumer uses it to lead the answer with the
    # current value ("30 coins now") and treat the other observations as its history/provenance. The
    # marker is DATA (Phase 4c) -- menhir states which surface is current; it composes no prose.
    is_scalar_authority: bool = False
    # Stale-anchor metadata set by Hook Center labeling. None when not evaluated.
    # Dict keys: stale_anchor (bool), stale_reason (str|None), dirty_at (str|None),
    # anchored_at (str|None), path (str|None).
    stale_anchor_info: dict[str, Any] | None = field(default=None)
    status: str | None = None
    artifact_status: str | None = None
    superseded_by: str | None = None
    # Verifier drift is an advisory, not proof that the prose is false.
    needs_review: bool = False
    review_reason: str | None = None
    review_flagged_at: str | None = None
    verifier_evidence: tuple[VerifierEvidence, ...] = ()
    # Two-tier self: "anchored" or "inferred" on the namespace's self entities; None elsewhere and
    # whenever MENHIR_INFERRED_SELF_MODE is off.
    self_tier: str | None = None
    # Who said it (RecallProvenance.to_dict() form); None for item types without episodes.
    provenance: dict[str, object] | None = None
    # Values this memory's text states that have changed since, closest to the question first (#1672).
    changed_values: tuple[ValueChange, ...] = ()
    preference_scope: dict[str, Any] | None = None
    # Every warden label that applies; the first equals ``warden_label``. Empty when unlabelled.
    warden_labels: tuple[WardenLabel, ...] = ()


@dataclass(frozen=True)
class ScalarAuthorityContributor:
    """One immutable observation participating in (or excluded from) an authority verdict."""

    assertion_id: str
    relation: str
    operation: str
    value: Any
    stated_span: str
    valid_at: str | None
    evidence_tier: str | None
    episode_uuid: str | None
    # Read-time event timing for counting occurrences only (None elsewhere). ``valid_at`` of an
    # occurrence is the session time, not the event time; these carry the grounded event date.
    source_sentence: str | None = None
    event_at: str | None = None
    event_basis: str | None = None
    mentioned_at: str | None = None


@dataclass(frozen=True)
class NewerApproximateValue:
    """A hedged same-slot value ("about 1300") newer than a View; listed beside it, never folded."""

    assertion_id: str
    value: Any
    quote: str
    valid_at: str | None


@dataclass(frozen=True)
class ScalarAuthorityVerdict:
    """Structured current/expired/as-of/history authority, distinct from ranked memory candidates."""

    kind: str  # current | expired | as_of | history
    status: str  # leads | advisory
    subject_uuid: str
    attribute: str
    scope: str
    value_kind: str
    unit: str
    value: Any
    valid_at: str | None
    view_uuid: str | None
    has_foundation: bool
    contributors: tuple[ScalarAuthorityContributor, ...] = ()
    contributors_total: int | None = 0  # None: the exact verified total is unavailable.
    contributors_truncated: bool = False
    next_offset: int | None = None
    # The View's scalar_basis ("counted" for a counting-lane View), on current verdicts.
    basis: str | None = None
    # Counting wording flag: the value is a lower bound of the happenings the user mentioned.
    lower_bound: bool = False
    # unit 4R match audit: JSON strings from the counted View; None outside match mode.
    count_uncertain: float | None = None
    count_actions: str | None = None
    count_items: str | None = None
    # Same-slot hedged values newer than the View that kept it advisory (#519); never the value.
    newer_approximate: tuple[NewerApproximateValue, ...] = ()


@dataclass(frozen=True)
class SourceMemory:
    """One entry of the additive source-memory section (raw episode content, not fused).

    Never a ranked candidate: `results` and `candidates_evaluated` are identical with
    the lane on or off. Ordered oldest-first by `reference_time`, then content, then uuid (#1161).

    ``rank`` is the entry's relevance position within its section (1 = best match, by
    cosine; ties keep the lane's search order). Display order stays chronological, so a
    consumer that must cut the section (``build_context`` under its token budget) keeps the
    lowest ranks first. ``None`` where no ranking was computed (``recall_history``, payloads
    from older servers).
    """

    uuid: str
    content: str
    reference_time: str | None
    cosine: float
    source: str | None
    rank: int | None = None
    retired: bool = False
    # True only for an episode appended by session-window expansion, not a search hit.
    is_session_neighbor: bool = False
    # Values the message states that have changed since (#1672).
    changed_values: tuple[ValueChange, ...] = ()
    preference_scope: dict[str, Any] | None = None


MAX_SOURCE_MEMORY_SOURCES = 20
MAX_SOURCE_MEMORY_SOURCE_CHARS = 200


def normalize_source_memory_sources(value: Any) -> tuple[str, ...]:
    """Validate a source-memory source filter: 1-20 non-blank strings, stripped, de-duplicated.

    Raises ValueError on anything else, including a bare string (which would otherwise
    iterate into characters) and an empty list (which would silently match nothing).
    """
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("source_memory_sources must be a list of strings")
    cleaned: list[str] = []
    for item in value:
        text = item.strip() if isinstance(item, str) else ""
        if not text or len(text) > MAX_SOURCE_MEMORY_SOURCE_CHARS:
            raise ValueError(
                "source_memory_sources entries must be "
                f"1-{MAX_SOURCE_MEMORY_SOURCE_CHARS} non-blank characters"
            )
        if text not in cleaned:
            cleaned.append(text)
        # Fail inside the loop so `cleaned` stays <= 21 items and the check stays linear.
        if len(cleaned) > MAX_SOURCE_MEMORY_SOURCES:
            break
    if not 1 <= len(cleaned) <= MAX_SOURCE_MEMORY_SOURCES:
        raise ValueError(
            f"source_memory_sources must hold 1-{MAX_SOURCE_MEMORY_SOURCES} distinct sources"
        )
    return tuple(cleaned)


# This note identifies a completed episode search with no matches on the existing
# backend response. Other empty outcomes (e.g. embedding unavailable) cannot
# establish that search ran and must not trigger an empty-namespace diagnostic.
RECALL_HISTORY_EMPTY_NOTE = (
    "No embedded memories matched. Memories are embedded when "
    "source-memory embedding is on; run scripts/backfill_episode_embeddings.py "
    "for older memories."
)


@dataclass(frozen=True)
class RecallHistoryResult:
    """Result of the recall_history drill-down: matching source memories, oldest first.

    Read-only over the episode-embedding search; never touches access state. ``note``
    is set (and ``memories`` empty) when nothing matched.
    """

    query: str
    memories: tuple[SourceMemory, ...]
    note: str | None = None


@dataclass
class WardenExecutionStatus:
    """Request-local receipt for ranked Entity enforcement, separate from configuration."""

    configured_guards: tuple[str, ...] = ()
    master_enabled: bool = False
    state: str = "disabled"
    evaluated: int = 0
    applied_guards: tuple[str, ...] = ()
    refused: int = 0
    flagged: int = 0
    unassessed: int = 0
    missing_candidate_metadata: int = 0
    metadata_gaps: tuple[str, ...] = ()
    excluded_result_types: tuple[str, ...] = ("source_memories", "authority_layers", "todos", "bootstrap_rows")

    def add_gap(self, gap: str) -> None:
        self.metadata_gaps = tuple(sorted({*self.metadata_gaps, gap}))

    def notice(self) -> str | None:
        if not self.configured_guards:
            return None
        if self.state == "failed":
            return "Warden checks failed; ranked results are unchecked."
        if not self.master_enabled:
            return "Configured Warden guards were not applied; master gate is off."
        if self.metadata_gaps or self.unassessed:
            return "Warden coverage is incomplete; some checks lack metadata or verdicts."
        return None


@dataclass(frozen=True)
class RecallResult:
    query: str
    preset: str
    results: list[ScoredMemory]
    candidates_evaluated: int
    nodes_touched: int
    note: str | None = None
    # Set when candidate generation failed and recall returned a degraded result.
    # This distinguishes a backend failure from a legitimate zero-match search.
    search_error: str | None = None
    warden_status: WardenExecutionStatus | None = None
    warden_notice: str | None = None
    # R0 retrieval observability: populated only when recall(trace=True).
    trace: retrieval_trace_models.RetrievalTrace | None = None
    # Phase 4c/7.J: an explicit authority layer, separate from flat ranked candidates. None when the
    # authority feature is disabled or no verdict was produced, preserving flag-off wire output.
    authority_layer: tuple[ScalarAuthorityVerdict, ...] | None = None
    # Source-memory lane: additive section of raw episode
    # memories next to `results`, oldest first. None when the lane is off or failed;
    # `results`/`candidates_evaluated` are identical either way.
    source_memories: tuple[SourceMemory, ...] | None = None
    # Deterministic query-text hint for anchored count questions.
    # None when the query does not match; omitted from wire output when None.
    query_hint: str | None = None
    # Additive entity-profile section (MENHIR_ENTITY_PROFILE_RECALL): compact profiles of the
    # top typed entities named by the ranked results. None when the flag is off or no profile was
    # built, preserving flag-off wire output.
    entity_profiles: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class CandidateData:
    """Internal type holding all pre-fetched metadata for one candidate."""

    uuid: str
    name: str
    content: str | None
    scope: str
    memory_type: str
    similarity: float
    last_accessed_days_ago: float
    edge_count: int
    adjacency_score: float
    freshness: str
    has_conflict: bool = False
    conflict_status: str | None = None
    source: CandidateSource = CandidateSource.VECTOR
    is_superseded_view: bool = False
    # Claim shape identifier: present only for counter-View surfaces, used in dedup to avoid
    # collapsing distinct view kinds against each other. Rank-inert (display/dedup only).
    view_kind: str | None = None
    retrieval_score: float | None = None
    retrieval_score_kind: RetrievalScoreKind = RetrievalScoreKind.GRAPHITI_RRF
    bm25_rank: int | None = None
    cosine_rank: int | None = None
    contributing_sources: frozenset[CandidateSource] = frozenset()
    content_rank: int | None = None
    content_cosine: float | None = None
    # True when a deterministically-injected current scalar_state View has a SOURCE FOUNDATION and may
    # LEAD as the authoritative current value (Phase 4b/G10). Decoupled from `source`: an injected View
    # is always CandidateSource.SCALAR_AUTHORITY (floor-exempt), but it is marked authoritative ONLY
    # when its effective tier rests on a foundation (not agent-only extraction) -- else it stays advisory.
    is_scalar_authority: bool = False
    status: str | None = None
    artifact_status: str | None = None
    superseded_by: str | None = None
    needs_review: bool = False
    review_reason: str | None = None
    review_flagged_at: str | None = None
    verifier_evidence: tuple[VerifierEvidence, ...] = ()
