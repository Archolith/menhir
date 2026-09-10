"""Instrumentation for node-dedupe candidate payloads (plan item 1.8, step 1).

Node dedupe is ~18-21% of input tokens, and every candidate is built as
``{**candidate.attributes, candidate_id, name, entity_types, summary}`` -- so every Menhir
property Graphiti did not pop when hydrating the node is offered to the identity model.

The plan calls for a DENYLIST of confirmed infrastructure keys, never a whitelist, because a
custom typed attribute can legitimately distinguish two identities. Confirming them requires
observing what actually arrives. These tests pin the observation step; nothing is removed.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure import graphiti_model_patches as gmp

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_reported():
    gmp._reported_candidate_attribute_keys.clear()
    yield
    gmp._reported_candidate_attribute_keys.clear()


def _context(*candidates: dict) -> dict:
    return {"existing_nodes": list(candidates)}


def test_reports_menhir_owned_keys_and_not_the_prompts_own(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO"):
        gmp._report_candidate_attribute_keys(_context({
            "candidate_id": 0, "name": "NYC", "entity_types": ["Location"], "summary": "s",
            "processing_state": "READY", "fence_generation": 3,
        }))
    message = "\n".join(r.getMessage() for r in caplog.records)
    assert "processing_state" in message
    assert "fence_generation" in message
    for owned in ("candidate_id", "entity_types"):
        assert f"'{owned}'" not in message, "the prompt's own keys are not denylist candidates"


def test_each_key_is_reported_once_per_process(caplog: pytest.LogCaptureFixture) -> None:
    ctx = _context({"candidate_id": 0, "name": "n", "processing_state": "READY"})
    with caplog.at_level("INFO"):
        gmp._report_candidate_attribute_keys(ctx)
        gmp._report_candidate_attribute_keys(ctx)
    reports = [r for r in caplog.records if "denylist candidates" in r.getMessage()]
    assert len(reports) == 1, "a schema fact must not be logged per call"


def test_a_newly_appearing_key_is_still_reported(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        gmp._report_candidate_attribute_keys(_context({"name": "n", "processing_state": "READY"}))
        caplog.clear()
        gmp._report_candidate_attribute_keys(_context({"name": "n", "view_kind": "scalar_state"}))
    message = "\n".join(r.getMessage() for r in caplog.records)
    assert "view_kind" in message


def test_clean_candidates_report_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        gmp._report_candidate_attribute_keys(_context({
            "candidate_id": 0, "name": "NYC", "entity_types": ["Location"], "summary": "s",
        }))
    assert not [r for r in caplog.records if "denylist candidates" in r.getMessage()]


def test_odd_but_harmless_shapes_are_tolerated() -> None:
    gmp._report_candidate_attribute_keys({"existing_nodes": ["not-a-dict", None, 42]})
    gmp._report_candidate_attribute_keys({})
    gmp._report_candidate_attribute_keys({"existing_nodes": None})


def test_instrumentation_never_breaks_dedupe() -> None:
    """It is diagnostics on the critical ingest path; nothing it touches may propagate.

    The shapes above do not actually raise -- they are absorbed by `.get()` and the isinstance
    guards -- so on their own they never exercise the handler. Mutation testing caught that:
    narrowing `except Exception` to a type that cannot occur left the suite green. This case
    raises from inside the loop, which is the only thing that proves the guard is load-bearing.
    """

    class _ExplodingCandidates:
        def __iter__(self):
            raise RuntimeError("driver blew up mid-hydration")

    gmp._report_candidate_attribute_keys({"existing_nodes": _ExplodingCandidates()})

    class _ExplodingKeys(dict):
        def __iter__(self):
            raise RuntimeError("mapping blew up while enumerating keys")

    gmp._report_candidate_attribute_keys({"existing_nodes": [_ExplodingKeys()]})
