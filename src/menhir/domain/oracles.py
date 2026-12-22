"""RetrievalOracle interface (R4) — the menhir-side port of the bench prototype.

The *retrieval* oracle altitude: per-candidate evidence scoring. An oracle OBSERVES a
candidate and returns an OracleResult (evidence, never final truth); it does not decide
(Warden) or write (Mutator). The query and result are immutable value objects; extension-facing candidate metadata
is detached to keep execution independent.

This is the interface half (R4). The cheap oracles (R6) and the one-pass combiner (R7) build
on it. Mirrors `docs/research/retrieval/oracle-amplified-retrieval.md` and the bench prototype
(`archolith_bench/oracle/models.py`), minus the bench-only fixture objects.

The R4 guarantee — *oracles are read-only* — is enforced structurally: a CandidateMemory's
metadata has read-only top-level keys. The executor gives each extension a private
copy of mutable nested values instead of sharing them across parallel evaluations.
"""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cached_property
from numbers import Real
from enum import Enum
from types import MappingProxyType
from typing import Mapping, Protocol, runtime_checkable

from menhir.domain.query_intent import IntentConfidence, IntentHit, classify_intent
from menhir.domain.scope import SCOPE_DIMENSIONS
from menhir.domain.temporal_lens import TemporalLens
from menhir.domain.temporal import RecallTemporalContext

SCOPE_KEYS: tuple[str, ...] = SCOPE_DIMENSIONS


class OraclePolarity(str, Enum):
    SUPPORT = "support"
    CONTRADICT = "contradict"
    MISSING = "missing"
    NEUTRAL = "neutral"


class OracleTarget(str, Enum):
    """Which retrieval property the oracle speaks to."""

    RELEVANCE = "relevance"
    CURRENTNESS = "currentness"
    HISTORICALITY = "historicality"
    CONFLICT = "conflict"
    SCOPE = "scope"
    SAFETY = "safety"


class Role(str, Enum):
    """Role-specific logits the combiner maintains (not one hidden score)."""

    RELEVANT = "relevant"
    CURRENT = "current"
    HISTORICAL = "historical"
    CONFLICT = "conflict"
    BLOCKED = "blocked"
    # A calibrated relevance logit (the cross-encoder), kept out of RELEVANT so the per-family
    # cap cannot flatten it. Present only on packets that carry such a result; wardens ignore it.
    RERANK = "rerank"


@dataclass(frozen=True)
class QueryContext:
    """Immutable query snapshot handed to every oracle."""

    text: str
    intent: str = TemporalLens.CURRENT  # one of TemporalLens: current | historical | any
    as_of_time: str | None = None
    as_of_world_only: bool = False  # True for world-time "as of <date>" queries (skip learned-at cutoff)
    repo: str | None = None
    branch: str | None = None
    project: str | None = None
    namespace: str | None = None
    files: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    temporal: RecallTemporalContext | None = None

    def __post_init__(self) -> None:
        TemporalLens(self.intent)  # Do not silently treat an invalid lens as current.

    @cached_property
    def task_intents(self) -> tuple[tuple[IntentHit, ...], IntentConfidence]:
        """Classify once per query snapshot; retain no query text beyond its lifetime."""
        hits, confidence = classify_intent(self.text)
        return tuple(hits), confidence


@dataclass(frozen=True)
class CandidateMemory:
    """Immutable candidate handed to every oracle.

    Oracles read ``metadata`` (a prefetched snapshot) — they never fetch the world, and they
    cannot replace top-level keys. Nested Python container types are preserved in the detached
    snapshot; extension oracles receive their own snapshot."""

    id: str
    content: str
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Freeze the mapping so an oracle cannot write through it (read-only guarantee).
        object.__setattr__(self, "metadata", MappingProxyType(deepcopy(dict(self.metadata))))


@dataclass(frozen=True)
class OracleResult:
    """One oracle's evidence about one candidate. Evidence, never final truth."""

    oracle: str
    probability: float
    confidence: float = 1.0
    polarity: OraclePolarity = OraclePolarity.SUPPORT
    target: OracleTarget = OracleTarget.RELEVANCE
    directness: float = 1.0
    scope_match: float = 1.0
    source_family: str = "semantic"
    note: str = ""
    failed: bool = False
    # Raw model score (log-odds) behind ``probability`` for oracles that have one. The combiner
    # routes such a result to the uncapped ``rerank`` role instead of ``relevant``.
    log_odds: float | None = None
    # Explicit as-of exclusions cannot be interpreted as support for historical answers.
    historical_boost_eligible: bool = True

    def __post_init__(self) -> None:
        for field_name in ("probability", "confidence", "directness", "scope_match"):
            value = getattr(self, field_name)
            if not isinstance(value, Real) or not 0.0 <= value <= 1.0 or not math.isfinite(value):
                raise ValueError(f"{field_name} must be finite and between 0 and 1")

    @staticmethod
    def neutral(
        oracle: str, *, note: str = "missing", failed: bool = False, source_family: str | None = None,
    ) -> "OracleResult":
        """A neutral/missing result — what an oracle returns when it has nothing to say
        (or on executor timeout). Missing is not falsity."""
        return OracleResult(
            oracle=oracle, probability=0.5, confidence=0.0,
            polarity=OraclePolarity.MISSING, note=note, failed=failed, source_family=source_family or oracle,
        )


def calibrated_rerank_logit(result: OracleResult) -> float | None:
    """The distinct uncapped channel only accepts applicable calibrated relevance scores."""
    raw = result.log_odds
    if (
        result.failed or result.polarity != OraclePolarity.SUPPORT
        or result.target != OracleTarget.RELEVANCE or result.source_family != "rerank"
        or (result.confidence, result.directness, result.scope_match) != (1.0, 1.0, 1.0)
        or not isinstance(raw, Real)
    ):
        return None
    try:
        return raw if math.isfinite(raw) else None
    except (OverflowError, TypeError, ValueError):
        return None


@runtime_checkable
class RetrievalOracle(Protocol):
    """A read-only per-candidate evidence scorer. Implementations expose ONLY ``evaluate``."""

    name: str

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult: ...


@runtime_checkable
class BatchRetrievalOracle(Protocol):
    """A read-only scorer that sees every candidate of a recall at once (one model batch).

    Returns ``{candidate_id: OracleResult}``; a candidate it leaves out counts as MISSING. It may
    raise: the executor turns a failure or timeout into MISSING for every candidate."""

    name: str

    async def evaluate_batch(
        self, query: QueryContext, candidates: list[CandidateMemory]
    ) -> dict[str, OracleResult]: ...


@dataclass
class OraclePacket:
    """Per-candidate reduction of all oracle results (the R7 OraclePacket).

    This is the retrieval-shaped evidence packet — NOT the task-shaped ColdStartBrief. It
    carries role logits (relevant/current/historical/conflict/blocked), a combined ranking
    probability, an uncertainty (from missing oracles), and an explainable rationale. It is
    what the combiner produces and what the Wardens consume downstream."""

    candidate_id: str
    results: list[OracleResult]
    role_logits: dict[str, float]
    combined_probability: float
    uncertainty: float
    rationale: list[str] = field(default_factory=list)
    # Filled by the log-space combiner: the signed weighted role terms and their sum.
    contributions: dict[str, float] = field(default_factory=dict)
    ranking_score: float | None = None

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "role_logits": {k: round(v, 4) for k, v in self.role_logits.items()},
            "combined_probability": round(self.combined_probability, 4),
            "uncertainty": round(self.uncertainty, 4),
            "rationale": self.rationale,
        }
