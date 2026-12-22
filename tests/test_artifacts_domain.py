"""Unit tests for the L4 artifact domain policy (R9-lite trust rules).

Pure functions, no graph. These encode the four hard L4 invariants the bench pinned
down. They run at home with the full env; remotely the same assertions are exercised by
scratch probe (the package conftest needs httpx/graphiti, unavailable in CI sandbox)."""

from __future__ import annotations

import pytest

from menhir.domain.artifacts import (
    ArtifactSource,
    ArtifactStatus,
    Evidence,
    can_promote,
    confidence_for,
    decide_status,
    has_promotable_evidence,
    scope_for_status,
)


@pytest.mark.unit
def test_human_with_promotable_evidence_is_trusted() -> None:
    assert decide_status(source=ArtifactSource.HUMAN, has_promotable_evidence=True) is ArtifactStatus.TRUSTED


@pytest.mark.unit
def test_human_without_promotable_evidence_is_candidate() -> None:
    assert decide_status(source=ArtifactSource.HUMAN, has_promotable_evidence=False) is ArtifactStatus.CANDIDATE


@pytest.mark.unit
def test_llm_is_never_trusted_on_create() -> None:
    # invariant 4 — even with evidence, an LLM artifact is review-gated.
    assert decide_status(source=ArtifactSource.LLM, has_promotable_evidence=True) is ArtifactStatus.CANDIDATE


@pytest.mark.unit
def test_promote_requires_promotable_evidence_and_refuses_historical() -> None:
    assert can_promote(has_promotable_evidence=True, is_historical=False) is True   # invariant 3 satisfied
    assert can_promote(has_promotable_evidence=False, is_historical=False) is False  # invariant 3
    assert can_promote(has_promotable_evidence=True, is_historical=True) is False    # invariant 7


@pytest.mark.unit
def test_agent_inference_is_not_promotable_evidence() -> None:
    # Fix 1: LLM self-evidence can't justify trust; non-self kinds can.
    assert has_promotable_evidence(["agent_inference"]) is False
    assert has_promotable_evidence(["agent_inference", "git"]) is True
    assert has_promotable_evidence(["user"]) is True
    assert has_promotable_evidence([]) is False
    assert Evidence(kind="agent_inference", ref="x").is_promotable is False
    assert Evidence(kind="log", ref="x").is_promotable is True


@pytest.mark.unit
def test_confidence_reflects_trust_level() -> None:
    # Fix 4: trusted artifacts aren't left at the neutral 0.5 default.
    assert confidence_for(status=ArtifactStatus.TRUSTED, source=ArtifactSource.HUMAN) == 0.9
    assert confidence_for(status=ArtifactStatus.CANDIDATE, source=ArtifactSource.HUMAN) == 0.5
    assert confidence_for(status=ArtifactStatus.CANDIDATE, source=ArtifactSource.LLM) == 0.4


@pytest.mark.unit
def test_scope_mapping_matches_node_scope() -> None:
    assert scope_for_status(ArtifactStatus.CANDIDATE) == "CANDIDATE"
    assert scope_for_status(ArtifactStatus.TRUSTED) == "PERSISTENT"
    assert scope_for_status(ArtifactStatus.HISTORICAL) == "PERSISTENT"


@pytest.mark.unit
def test_evidence_structural_flag() -> None:
    assert Evidence(kind="git", ref="e8da67d").is_structural is True
    assert Evidence(kind="test", ref="t::x").is_structural is True
    assert Evidence(kind="agent_inference", ref="foo.py").is_structural is False


@pytest.mark.unit
def test_unknown_and_uppercase_evidence_kinds_are_not_promotable() -> None:
    """S4.3.7 F02: only known promotable kinds (git/test/user/log) justify trust."""
    assert has_promotable_evidence(["AGENT_INFERENCE"]) is False
    assert has_promotable_evidence(["bogus_kind"]) is False
    assert has_promotable_evidence([" GIT "]) is True
    assert Evidence(kind="AGENT_INFERENCE", ref="r").is_promotable is False
    assert Evidence(kind="unknown", ref="r").is_promotable is False
    assert Evidence(kind="GIT", ref="r").is_structural is True


@pytest.mark.unit
def test_artifact_create_params_guards_status_bounds_and_scrubbing() -> None:
    """S4.3.7 F02/F03/F04/F07: reject bogus status, clamp floats, scrub type/source."""
    from menhir.infrastructure.base.artifact_create import artifact_create_params

    params = artifact_create_params(
        artifact_id="art-1",
        artifact_type="decision",
        summary="summary",
        source="human",
        status="not-a-status",
        body="body",
        evidence=[{"kind": "AGENT_INFERENCE", "ref": "r1", "directness": 5.0}],
        anchors=[],
        source_confidence=float("nan"),
        now="2026-12-22T00:00:00Z",
    )
    assert params["status"] == "candidate"
    assert params["scope"] == "CANDIDATE"
    assert params["source_confidence"] == 0.5
    assert params["evidence"][0]["directness"] == 1.0
    assert params["evidence"][0]["is_structural"] is False

    # Unknown evidence kind never promotes a human artifact to TRUSTED
    untrusted = artifact_create_params(
        artifact_id="art-2",
        artifact_type="decision",
        summary="summary",
        source="human",
        status="trusted",
        body="body",
        evidence=[{"kind": "mystery", "ref": "r2", "directness": -3.0}],
        anchors=[],
        source_confidence=2.5,
        now="2026-12-22T00:00:00Z",
    )
    assert untrusted["status"] == "candidate"
    assert untrusted["scope"] == "CANDIDATE"
    assert untrusted["source_confidence"] == 1.0
    assert untrusted["evidence"][0]["directness"] == 0.0


@pytest.mark.unit
def test_evidence_directness_missing_key_defaults_to_one() -> None:
    """A MISSING directness key is trusted-by-default (1.0)."""
    from menhir.infrastructure.base.artifact_create import artifact_evidence_rows

    rows = artifact_evidence_rows([{"kind": "git", "ref": "e8da67d"}])
    assert rows[0]["directness"] == 1.0


@pytest.mark.unit
@pytest.mark.parametrize(
    "present_value",
    [None, "not-a-number", float("nan"), float("inf"), float("-inf")],
)
def test_evidence_directness_present_but_invalid_is_zero(present_value: object) -> None:
    """A PRESENT but invalid directness (None, non-numeric, NaN, infinite) is not trusted:
    it degrades to 0.0, never the missing-key default of 1.0."""
    from menhir.infrastructure.base.artifact_create import artifact_evidence_rows

    rows = artifact_evidence_rows([{"kind": "git", "ref": "e8da67d", "directness": present_value}])
    assert rows[0]["directness"] == 0.0


@pytest.mark.unit
def test_evidence_directness_finite_values_clamp_to_unit_range() -> None:
    """Finite values still clamp into 0..1."""
    from menhir.infrastructure.base.artifact_create import artifact_evidence_rows

    rows = artifact_evidence_rows([
        {"kind": "git", "ref": "high", "directness": 5.0},
        {"kind": "git", "ref": "neg", "directness": -3.0},
        {"kind": "git", "ref": "mid", "directness": 0.75},
    ])
    assert [r["directness"] for r in rows] == [1.0, 0.0, 0.75]


@pytest.mark.unit
def test_evidence_source_confidence_default_is_unchanged() -> None:
    """source_confidence behaviour is unchanged: a missing/invalid value falls back to 0.5
    (distinct from evidence directness, which degrades to 0.0)."""
    from menhir.infrastructure.base.artifact_create import artifact_create_params

    params = artifact_create_params(
        artifact_id="art-sc",
        artifact_type="decision",
        summary="s",
        source="human",
        status="candidate",
        body="b",
        evidence=[],
        anchors=[],
        source_confidence=float("nan"),
        now="2026-12-22T00:00:00Z",
    )
    assert params["source_confidence"] == 0.5
