"""A stored error reduced for an erase keeps its grade and quotes nothing (#895)."""

from __future__ import annotations

import itertools

import pytest

from menhir.infrastructure.episode_lifecycle_core import (
    CONTEXT_WINDOW_MARKERS,
    is_context_window_error_text,
    is_recoverable_context_window_error,
)
from menhir.infrastructure.fence_reasons import (
    PERMANENT_FENCE_REASONS,
    TRANSIENT_FENCE_REASONS,
)
from menhir.infrastructure.openai_rate_limit import (
    BILLING_TEXT_MARKERS,
    billing_marker_in_text,
)
from menhir.services import enrichment_failures as failures

pytestmark = pytest.mark.unit

CANARY = "CANARY my mother's address"


def _markers() -> list[str]:
    """Every marker list of the grader module, found by name so a new list cannot be missed."""
    found: set[str] = set(CONTEXT_WINDOW_MARKERS) | set(BILLING_TEXT_MARKERS)
    for name, value in vars(failures).items():
        if name.endswith("_MARKERS") and name != "_GRADING_MARKERS":
            found.update(value)
        elif name.endswith("_REASON_CODE"):
            found.add(value)
    found.add(failures.SelfSubjectEndpointCollisionError.reason_code)
    return sorted(found)


def _grades(text: str) -> tuple[object, ...]:
    return (
        failures.classify_enrichment_failure(text),
        failures.is_graphiti_output_parse_error(text),
        failures.is_budget_refusal(text),
        failures.is_session_window_refusal(text),
        is_context_window_error_text(text),
        is_recoverable_context_window_error(text),
        billing_marker_in_text(text),
    )


def _check(text: str) -> None:
    reduced = failures.content_free_failure_text(text)
    assert "canary" not in reduced.lower() and "mother" not in reduced.lower()
    assert _grades(reduced) == _grades(text), (text, reduced)
    assert failures.content_free_failure_text(reduced) == reduced


def test_each_marker_and_each_pair_keeps_the_grade() -> None:
    markers = _markers()
    assert len(markers) > 40
    for marker in markers:
        _check(f"{CANARY} {marker.upper()} {CANARY}")
    for first, second in itertools.combinations(markers, 2):
        _check(f"{first} {CANARY} {second}")
    _check(CANARY)


@pytest.mark.parametrize("prefix", failures._FENCE_PREFIXES)
def test_fence_text_keeps_its_prefix_and_only_a_known_reason(prefix: str) -> None:
    for reason in PERMANENT_FENCE_REASONS | TRANSIENT_FENCE_REASONS:
        text = f"{prefix} {reason}"
        assert failures.content_free_failure_text(text) == text
        _check(f"{prefix} {reason} {CANARY}")
    _check(f"{prefix} {CANARY} timeout n_ctx")
    _check(f"{prefix}")


@pytest.mark.parametrize(
    "text",
    ["", "  ", "pending_transient_exhausted", "zero_extraction_reset",
     "lease_expired_reset_attempts_exhausted", "deleted_by_user"],
)
def test_menhirs_own_codes_are_kept(text: str) -> None:
    assert failures.content_free_failure_text(text) == text
