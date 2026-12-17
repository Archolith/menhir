"""Self-reinforcement guards (R8 / retrieval-control-rails.md) — anti-spiral rails.

Rule zero: *a memory being retrieved is evidence of attention, not evidence that it is true,
current, or useful.* These guards stop retrieval from reinforcing itself without external or
productive evidence (the RetrievalGravityWell / MetaMemoryRecursion / SyntheticSupportLoop /
StaleHeatLeak failure modes).

Guards 1 (touch gate), 2 and 5 (assertion guards), and 3 have no production enforcement yet:
- Guard 1 ProductiveTouchGate  -- a retrieval touch only increases durable heat on a
                                  productive outcome (user/test/compile/accepted answer).
- Guard 2 SyntheticSupportCap  -- a support chain of only agent-generated memories cannot
                                  back a current-truth assertion.
- Guard 5 EvidenceAnchorGate   -- every current-truth assertion needs >=1 non-self anchor
                                  (user/log/test/git/file/external/manual/timestamp), not
                                  LLM-said-it-before.
- Guard 3 MetaMemoryDepthBudget -- cap memory-call-hint chains.
(Guard 6 RetrievalExhaustionPenalty already lives in domain/exhaustion.py.)

Pure functions over transparent signals; no graph access. Current consumers are
EvidenceOracle (diagnostic only; it is not in default_oracles) and the frontier's
episode-source mapping. None of these guards is surfaced by domain/warden.py or consumed
by a mutator yet.
"""

from __future__ import annotations

from enum import Enum

# Evidence-kind constants — SSOT lives in domain/truth/kinds.py.
from menhir.domain.truth.kinds import (
    ANCHOR_KINDS,  # noqa: F401  (re-export)
    DEFAULT_EVIDENCE_KIND_REGISTRY,
    SELF_SOURCE_KINDS,  # noqa: F401  (re-export)
)

# Productive outcomes that justify increasing a memory's durable heat (Guard 1).
PRODUCTIVE_OUTCOMES: frozenset[str] = frozenset(
    {"user_confirmed", "test_passed", "code_compiled", "external_supported",
     "answer_accepted", "contradiction_resolved", "manual_approved"}
)

_DEFAULT_META_DEPTH_BUDGET = 2


def evidence_kind_for_source(source: object) -> str:
    """Map a freeform episode ``source`` label onto an evidence kind (rule-zero conservative).

    Thin delegation to DEFAULT_EVIDENCE_KIND_REGISTRY. Known external-anchor labels pass
    through; a label that is already a self kind is kept; everything else (agent harness
    names, unknown provenance, or non-string input) collapses to ``agent_inference`` so an
    agent-authored memory does not masquerade as externally anchored."""
    return DEFAULT_EVIDENCE_KIND_REGISTRY.evidence_kind_for_source(source)


def has_external_anchor(support_kinds: list[str] | tuple[str, ...]) -> bool:
    """Guard 5 core: is there at least one non-self anchor in the support set?"""
    return DEFAULT_EVIDENCE_KIND_REGISTRY.has_external_anchor(support_kinds)


def is_synthetic_only(support_kinds: list[str] | tuple[str, ...]) -> bool:
    """Guard 2 core: is the support chain made ONLY of self/agent-generated sources?

    Empty support counts as synthetic-only (nothing external backs it). This is the exhaustive
    complement of has_external_anchor."""
    return DEFAULT_EVIDENCE_KIND_REGISTRY.is_synthetic_only(support_kinds)


def episode_source_evidence_kind(source: object) -> str | None:
    """Map a caller-supplied episode ``source`` label to an evidence kind at read time.

    Thin delegation to DEFAULT_EVIDENCE_KIND_REGISTRY. Only ``user`` and ``manual`` map to
    themselves, and even those are anchors only because services/ingest_intake.py
    (evaluate_user_tier_claim) or infrastructure/temporal_repository.py gated the claim at
    write time. Every other label is unverified."""
    return DEFAULT_EVIDENCE_KIND_REGISTRY.episode_source_evidence_kind(source)


class TouchOutcome(str, Enum):
    """What happened to a pending retrieval touch (Guard 1)."""

    PRODUCTIVE = "productive"      # a productive outcome occurred -> durable heat may rise
    PENDING = "pending"           # retrieved, no outcome yet -> no durable heat
    UNPRODUCTIVE = "unproductive"  # retrieved, no progress -> no durable heat (maybe penalty)


def resolve_touch(*, outcome: object) -> TouchOutcome:
    """Guard 1 (ProductiveTouchGate): classify a retrieval touch.

    None, non-string, or blank/whitespace outcomes are PENDING. Otherwise the outcome is
    strip().lower()-normalized and checked against PRODUCTIVE_OUTCOMES. Only PRODUCTIVE may
    increase durable heat — retrieval alone never does."""
    if outcome is None or not isinstance(outcome, str):
        return TouchOutcome.PENDING
    normalized = outcome.strip().lower()
    if not normalized:
        return TouchOutcome.PENDING
    return TouchOutcome.PRODUCTIVE if normalized in PRODUCTIVE_OUTCOMES else TouchOutcome.UNPRODUCTIVE


def durable_heat_allowed(*, outcome: object) -> bool:
    """Convenience: may this touch increase durable retrieval weight? (Guard 1.)"""
    return resolve_touch(outcome=outcome) is TouchOutcome.PRODUCTIVE


def within_meta_depth_budget(meta_depth: int, *, budget: int = _DEFAULT_META_DEPTH_BUDGET) -> bool:
    """Guard 3 (MetaMemoryDepthBudget): is a memory-call-hint chain within the depth cap?"""
    for name, value in (("meta_depth", meta_depth), ("budget", budget)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name} must be an int, not {type(value).__name__}")
    if meta_depth < 0 or budget < 0:
        raise ValueError("meta_depth and budget must not be negative")
    return meta_depth <= budget
