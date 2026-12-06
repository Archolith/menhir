"""Offline tests for the production Graphiti-stage coverage receipt."""

from __future__ import annotations

import re

import pytest

from menhir.domain.graphiti_coverage_receipt import (
    COVERAGE_FIELDS,
    COVERAGE_PREFIX,
    GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION,
    GraphitiCoverageReceipt,
    coverage_current_cypher,
    coverage_outcome_cypher,
    coverage_params,
    coverage_set_clauses,
)


def receipt() -> GraphitiCoverageReceipt:
    return GraphitiCoverageReceipt(
        stage_version="v7",
        outcome="complete",
        reason=None,
        menhir_build="menhir-2024.1",
        graphiti_build="graphiti-0.20",
        settings_sha256="abc123",
        chat_model="gpt-5",
    )


def test_coverage_params_keys_match_param_fields() -> None:
    params = coverage_params(receipt())
    assert set(params) == {f"cov_{name}" for name in COVERAGE_FIELDS[:8]}
    assert set(params) == {
        "cov_schema_version",
        "cov_stage_version",
        "cov_outcome",
        "cov_reason",
        "cov_menhir_build",
        "cov_graphiti_build",
        "cov_settings_sha256",
        "cov_chat_model",
    }


def test_coverage_params_none_receipt_is_all_none() -> None:
    params = coverage_params(None)
    assert set(params) == {f"cov_{name}" for name in COVERAGE_FIELDS[:8]}
    assert all(value is None for value in params.values())


def test_coverage_params_sets_schema_version() -> None:
    params = coverage_params(receipt())
    assert params["cov_schema_version"] == GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION == 1


def test_coverage_params_carries_receipt_values() -> None:
    params = coverage_params(receipt())
    assert params["cov_stage_version"] == "v7"
    assert params["cov_outcome"] == "complete"
    assert params["cov_reason"] is None
    assert params["cov_menhir_build"] == "menhir-2024.1"
    assert params["cov_graphiti_build"] == "graphiti-0.20"
    assert params["cov_settings_sha256"] == "abc123"
    assert params["cov_chat_model"] == "gpt-5"


def test_coverage_params_normalises_empty_strings_to_none() -> None:
    params = coverage_params(
        GraphitiCoverageReceipt(
            stage_version="v7",
            outcome="failed",
            reason="RuntimeError",
            menhir_build="m",
            graphiti_build="g",
            settings_sha256="",
            chat_model="",
        )
    )
    assert params["cov_settings_sha256"] is None
    assert params["cov_chat_model"] is None
    assert params["cov_reason"] == "RuntimeError"


def test_invalid_outcome_raises() -> None:
    with pytest.raises(ValueError, match="outcome"):
        GraphitiCoverageReceipt(
            stage_version="v7",
            outcome="partial",  # type: ignore[arg-type]
            reason=None,
            menhir_build="m",
            graphiti_build="g",
        )


@pytest.mark.parametrize("field", ["stage_version", "menhir_build", "graphiti_build"])
def test_whitespace_build_raises(field: str) -> None:
    kwargs = {
        "stage_version": "v7",
        "outcome": "complete",
        "reason": None,
        "menhir_build": "m",
        "graphiti_build": "g",
    }
    kwargs[field] = " padded "
    with pytest.raises(ValueError, match=field):
        GraphitiCoverageReceipt(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "reason",
    ["bad reason with spaces", "", "x" * 121, "no/slashes", "no=equals"],
)
def test_free_text_reason_raises(reason: str) -> None:
    with pytest.raises(ValueError, match="reason"):
        GraphitiCoverageReceipt(
            stage_version="v7",
            outcome="failed",
            reason=reason,
            menhir_build="m",
            graphiti_build="g",
        )


def test_identifier_reason_is_accepted() -> None:
    ok = GraphitiCoverageReceipt(
        stage_version="v7",
        outcome="failed",
        reason="GraphitiValidationError",
        menhir_build="m",
        graphiti_build="g",
    )
    assert ok.reason == "GraphitiValidationError"


def test_set_clauses_order_and_exact_text_for_ready() -> None:
    clauses = coverage_set_clauses("n", "READY")
    assert clauses == (
        f"n.{COVERAGE_PREFIX}schema_version = $cov_schema_version",
        f"n.{COVERAGE_PREFIX}stage_version = $cov_stage_version",
        f"n.{COVERAGE_PREFIX}outcome = $cov_outcome",
        f"n.{COVERAGE_PREFIX}reason = $cov_reason",
        f"n.{COVERAGE_PREFIX}menhir_build = $cov_menhir_build",
        f"n.{COVERAGE_PREFIX}graphiti_build = $cov_graphiti_build",
        f"n.{COVERAGE_PREFIX}settings_sha256 = $cov_settings_sha256",
        f"n.{COVERAGE_PREFIX}chat_model = $cov_chat_model",
        f"n.{COVERAGE_PREFIX}bound_state = CASE WHEN $cov_schema_version IS NULL "
        "THEN null ELSE 'READY' END",
        f"n.{COVERAGE_PREFIX}bound_at = CASE WHEN $cov_schema_version IS NULL "
        "THEN null ELSE datetime() END",
    )


def test_set_clauses_for_failed_state() -> None:
    clauses = coverage_set_clauses("n", "FAILED")
    assert clauses[-2] == (
        f"n.{COVERAGE_PREFIX}bound_state = CASE WHEN $cov_schema_version IS NULL "
        "THEN null ELSE 'FAILED' END"
    )


def test_invalid_node_raises() -> None:
    for node in ["", "0n", "n-x", "n x", "n.x", "n-x"]:
        with pytest.raises(ValueError, match="node"):
            coverage_set_clauses(node, "READY")
        with pytest.raises(ValueError, match="node"):
            coverage_current_cypher(node)
        with pytest.raises(ValueError, match="node"):
            coverage_outcome_cypher(node)


def test_invalid_bound_state_raises() -> None:
    with pytest.raises(ValueError, match="bound state"):
        coverage_set_clauses("n", "PENDING")  # type: ignore[arg-type]


def test_current_predicate_contains_clock_comparisons() -> None:
    predicate = coverage_current_cypher("n")
    assert predicate.startswith("(") and predicate.endswith(")")
    assert f"n.{COVERAGE_PREFIX}schema_version = 1" in predicate
    assert f"n.{COVERAGE_PREFIX}bound_state = n.processing_state" in predicate
    assert f"n.{COVERAGE_PREFIX}bound_at IS NOT NULL" in predicate
    assert "n.processing_completed_at IS NOT NULL" in predicate
    assert (
        f"n.{COVERAGE_PREFIX}bound_at.epochSeconds = n.processing_completed_at.epochSeconds"
        in predicate
    )
    assert f"n.{COVERAGE_PREFIX}bound_at.nanosecond = n.processing_completed_at.nanosecond" in predicate


def test_outcome_case_contains_all_four_result_branches() -> None:
    expression = coverage_outcome_cypher("n")
    assert len(re.findall(r"\bCASE\b", expression)) == 1
    assert len(re.findall(r"\bEND\b", expression)) == 1
    assert expression.startswith("CASE WHEN ") and expression.endswith(" END")
    assert f"THEN n.{COVERAGE_PREFIX}outcome" in expression
    assert "THEN 'stale'" in expression
    assert "THEN 'failed'" in expression
    assert "ELSE 'unknown' END" in expression
    assert "$graphiti_declared_version" in expression
    assert f"n.{COVERAGE_PREFIX}outcome IN ['complete', 'no_output']" in expression
    assert f"n.{COVERAGE_PREFIX}stage_version <> $graphiti_declared_version" in expression
    assert "n.processing_state IN ['PENDING', 'ENRICHING']" in expression
