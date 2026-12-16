"""Tests for self-reinforcement guards (R8 anti-spiral rails)."""

from __future__ import annotations

import pytest

from menhir.domain.self_reinforcement import (
    PRODUCTIVE_OUTCOMES,
    TouchOutcome,
    durable_heat_allowed,
    episode_source_evidence_kind,
    evidence_kind_for_source,
    has_external_anchor,
    is_synthetic_only,
    resolve_touch,
    within_meta_depth_budget,
)

# --- Guard 5: EvidenceAnchorGate -------------------------------------------

def test_external_anchor_detection() -> None:
    assert has_external_anchor(["git", "agent_inference"]) is True
    assert has_external_anchor(["test"]) is True
    assert has_external_anchor(["agent_inference", "llm_summary"]) is False
    assert has_external_anchor([]) is False


# --- episode source -> evidence kind mapping (frontier provenance) ----------

def test_evidence_kind_for_source_maps_external_anchors() -> None:
    assert evidence_kind_for_source("user") == "user"
    assert evidence_kind_for_source("GIT") == "git"          # case-insensitive
    assert evidence_kind_for_source(" test ") == "test"      # trimmed


def test_evidence_kind_for_source_collapses_agent_and_unknown() -> None:
    # agent-harness labels and unknown provenance are self -> cannot anchor (rule zero).
    assert evidence_kind_for_source("claude-code") == "agent_inference"
    assert evidence_kind_for_source("codex") == "agent_inference"
    assert evidence_kind_for_source(None) == "agent_inference"
    assert evidence_kind_for_source("") == "agent_inference"
    # an already-self kind is preserved as-is.
    assert evidence_kind_for_source("llm_summary") == "llm_summary"


# --- Guard 2: SyntheticSupportCap ------------------------------------------

def test_synthetic_only_detection() -> None:
    assert is_synthetic_only(["agent_inference", "llm_summary", "retrieval_trace"]) is True
    assert is_synthetic_only(["agent_inference", "git"]) is False   # one real anchor
    assert is_synthetic_only([]) is True                            # nothing external


# --- Guard 1: ProductiveTouchGate ------------------------------------------

def test_touch_resolution() -> None:
    assert resolve_touch(outcome="test_passed") is TouchOutcome.PRODUCTIVE
    assert resolve_touch(outcome=None) is TouchOutcome.PENDING
    assert resolve_touch(outcome="retrieved_again") is TouchOutcome.UNPRODUCTIVE


def test_durable_heat_only_on_productive_outcome() -> None:
    assert durable_heat_allowed(outcome="user_confirmed") is True
    assert durable_heat_allowed(outcome=None) is False           # retrieval alone never heats
    assert durable_heat_allowed(outcome="just_retrieved") is False


# --- Guard 3: MetaMemoryDepthBudget ----------------------------------------

def test_meta_depth_budget() -> None:
    assert within_meta_depth_budget(1) is True
    assert within_meta_depth_budget(2) is True
    assert within_meta_depth_budget(3) is False
    assert within_meta_depth_budget(3, budget=4) is True


# ---------------------------------------------------------------------------
# SSOT parity and parametrized guard coverage
# ---------------------------------------------------------------------------

from menhir.domain.truth.kinds import (
    ANCHOR_KINDS,
    DEFAULT_EVIDENCE_KIND_REGISTRY,
    SELF_SOURCE_KINDS,
)


@pytest.mark.parametrize("kind", sorted(ANCHOR_KINDS))
def test_every_anchor_kind_is_external(kind: str) -> None:
    assert has_external_anchor([kind]) is True


@pytest.mark.parametrize("kind", sorted(SELF_SOURCE_KINDS))
def test_every_self_source_kind_is_synthetic_only(kind: str) -> None:
    assert is_synthetic_only([kind]) is True


@pytest.mark.parametrize("outcome", sorted(PRODUCTIVE_OUTCOMES))
def test_every_productive_outcome_resolves_productive_including_case_and_padding(
    outcome: str,
) -> None:
    variants = (outcome, outcome.upper(), f"  {outcome.upper()}  ")
    for variant in variants:
        assert resolve_touch(outcome=variant) is TouchOutcome.PRODUCTIVE


_PARITY_SOURCE_TABLE: tuple[tuple[object, tuple[str, ...]], ...] = (
    (None, ()),
    ("", ()),
    ("  ", ()),
    ("user", ("user",)),
    (" USER ", (" USER ",)),
    ("manual", ("manual",)),
    ("git", ("git",)),
    (" GIT ", (" GIT ",)),
    ("test", ("test",)),
    ("agent_inference", ("agent_inference",)),
    ("llm_summary", ("llm_summary",)),
    ("retrieval_trace", ("retrieval_trace",)),
    ("memory_call_hint", ("memory_call_hint",)),
    ("message", ("message",)),
    ("text", ("text",)),
    ("json", ("json",)),
    ("project-scan", ("project-scan",)),
    ("claude-code", ("claude-code",)),
    (5, ("agent_inference",)),
)


@pytest.mark.parametrize("source,support", _PARITY_SOURCE_TABLE)
def test_self_reinforcement_matches_default_registry(
    source: object, support: tuple[str, ...]
) -> None:
    """self_reinforcement thin-delegations must stay identical to the registry SSOT."""
    registry = DEFAULT_EVIDENCE_KIND_REGISTRY
    assert evidence_kind_for_source(source) == registry.evidence_kind_for_source(source)
    assert has_external_anchor(support) == registry.has_external_anchor(support)
    assert is_synthetic_only(support) == registry.is_synthetic_only(support)
    assert episode_source_evidence_kind(source) == registry.episode_source_evidence_kind(source)


def test_has_external_anchor_rejects_a_single_string() -> None:
    with pytest.raises(TypeError, match="single str or bytes"):
        has_external_anchor(" USER ")


def test_has_external_anchor_normalizes_padded_anchor() -> None:
    assert has_external_anchor([" USER "]) is True


def test_is_synthetic_only_graphiti_and_agent_inference() -> None:
    assert is_synthetic_only(["graphiti", "agent_inference"]) is True


def test_resolve_touch_blank_outcomes_are_pending() -> None:
    assert resolve_touch(outcome="") is TouchOutcome.PENDING
    assert resolve_touch(outcome="   ") is TouchOutcome.PENDING


@pytest.mark.parametrize(
    "value,expected_error",
    [
        (-1, ValueError),
        (True, TypeError),
        (float("nan"), TypeError),
    ],
)
def test_within_meta_depth_budget_rejects_invalid_meta_depth(
    value: object, expected_error: type[Exception]
) -> None:
    with pytest.raises(expected_error):
        within_meta_depth_budget(value)


def test_within_meta_depth_budget_rejects_negative_budget() -> None:
    with pytest.raises(ValueError):
        within_meta_depth_budget(0, budget=-1)


_EPISODE_SOURCE_TABLE: tuple[tuple[object, str | None], ...] = (
    (None, None),
    (5, None),
    ("", None),
    ("  ", None),
    ("message", None),
    ("MESSAGE", None),
    ("  message  ", None),
    ("text", None),
    ("TEXT", None),
    ("  text  ", None),
    ("json", None),
    ("JSON", None),
    ("  json  ", None),
    ("user", "user"),
    (" USER ", "user"),
    ("manual", "manual"),
    (" MANUAL ", "manual"),
    ("agent_inference", "agent_inference"),
    ("llm_summary", "llm_summary"),
    ("retrieval_trace", "retrieval_trace"),
    ("memory_call_hint", "memory_call_hint"),
    ("git", "agent_inference"),
    ("TEST", "agent_inference"),
    ("  TEST  ", "agent_inference"),
    ("project-scan", "agent_inference"),
    ("log", "agent_inference"),
    ("file", "agent_inference"),
    ("external", "agent_inference"),
    ("timestamp", "agent_inference"),
    ("document-ingest", "agent_inference"),
    ("claude-code", "agent_inference"),
)


@pytest.mark.parametrize("source,expected", _EPISODE_SOURCE_TABLE)
def test_episode_source_evidence_kind_table(source: object, expected: str | None) -> None:
    assert episode_source_evidence_kind(source) == expected
