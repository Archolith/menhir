"""Operator CLI coverage and fail-closed compatibility checks for ADR 0011."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from menhir.cli import app


@pytest.fixture
def manifests():
    source = {
        "manifest_schema_version": 1,
        "generation": "source",
        "dataset_sha256": "a" * 64,
        "namespaces": ["pilot-a", "pilot-b"],
        "menhir_version": "local-source",
        "graphiti_version": "0.31.2.post3",
        "graph_schema_version": "1",
        "stages": {
            name: {
                "version": "1",
                "inputs_sha256": "b" * 64,
                "coverage": {
                    "unit": "episode",
                    "expected": 2,
                    "outcomes": {"complete": 1, "no_output": 1},
                },
            }
            for name in (
                "source",
                "graphiti",
                "admission",
                "embeddings",
                "consolidation",
                "projections",
            )
        },
    }
    target = copy.deepcopy(source)
    target.update(
        generation="target",
        menhir_version="local-target",
        namespaces=["pilot-b", "pilot-a"],
    )
    for record in target["stages"].values():
        del record["coverage"]
    return source, target


def _run(tmp_path: Path, *manifests: dict):
    paths = []
    for index, data in enumerate(manifests):
        path = tmp_path / f"manifest-{index}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        paths.append(str(path))
    return CliRunner().invoke(app, ["ingest-plan", *paths])


def test_noop_preserves_successful_empty_and_ignores_unrelated_build(
    tmp_path, manifests
):
    result = _run(tmp_path, *manifests)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["dry_run"] is True
    assert (
        report["source"]["recorded_stage_coverage"]["graphiti"]["outcomes"]["no_output"]
        == 1
    )
    assert report["compatibility"]["stage_counts"]["preserve"] == 6
    assert report["compatibility"]["estimated_migration_cost"] == "zero_model_calls"


@pytest.mark.parametrize(
    ("stage", "field", "value", "actions"),
    [
        (
            "graphiti",
            "inputs_sha256",
            "c" * 64,
            {
                "graphiti": "model_replay",
                "admission": "transform",
                "embeddings": "reembed",
                "consolidation": "model_replay",
                "projections": "rebuild",
            },
        ),
        (
            "embeddings",
            "version",
            "2",
            {
                "embeddings": "reembed",
                "consolidation": "model_replay",
                "projections": "rebuild",
            },
        ),
        ("projections", "version", "2", {"projections": "rebuild"}),
        (
            "consolidation",
            "enabled",
            False,
            {"consolidation": "disabled", "projections": "blocked"},
        ),
    ],
)
def test_invalidation_reaches_only_declared_dependents(
    tmp_path, manifests, stage, field, value, actions
):
    source, target = manifests
    target["stages"][stage][field] = value
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert {name: stage["action"] for name, stage in report["stages"].items()} == {
        name: actions.get(name, "preserve") for name in source["stages"]
    }
    assert report["estimated_migration_cost"] == "unknown"


@pytest.mark.parametrize("outcome", ["unknown", "stale", "failed", "blocked"])
def test_incomplete_coverage_is_blocked_and_propagates(tmp_path, manifests, outcome):
    source, target = manifests
    source["stages"]["graphiti"]["coverage"]["outcomes"] = {"complete": 1, outcome: 1}
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stage_counts"]["preserve"] == 1
    assert report["stage_counts"]["blocked"] == 5


@pytest.mark.parametrize(
    "field, value",
    [
        ("dataset_sha256", "f" * 64),
        ("namespaces", ["another-namespace"]),
        ("graph_schema_version", "2"),
        ("graphiti_version", "0.31.3"),
    ],
)
def test_generation_changes_do_not_get_implicit_compatibility(
    tmp_path, manifests, field, value
):
    source, target = manifests
    target[field] = value
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stage_counts"]["blocked"] == (
        5 if field == "graphiti_version" else 6
    )


def test_missing_target_stage_contract_blocks_that_stage_and_dependents(
    tmp_path, manifests
):
    source, target = manifests
    del target["stages"]["embeddings"]
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert (
        report["stages"]["embeddings"]["reason"] == "target stage contract is unknown"
    )
    assert report["stage_counts"]["blocked"] == 3


def test_legacy_census_treats_counts_as_observations_without_compatibility(
    tmp_path, manifests
):
    _, target = manifests
    legacy = {
        "manifest_schema_version": "1.0.0-adr0011-baseline",
        "dataset": {
            "fixture_sha256": "a" * 64,
            "namespaces": ["pilot-a", "pilot-b"],
            "turn_count": 2,
        },
        "graph_snapshot": {"named_docker_volume": "frozen"},
        "processing_coverage": {
            "turn_evidence_nodes": 2,
            "typed_assertions": 3,
            "scalar_views": 2,
            "scalar_history_views": 2,
            "episodes_failed_remaining": 1,
            "validate_run_verdict": "FAIL",
        },
        "graph_schema_and_inventory": {
            "embeddings": {
                "episodes_with_content_embedding": 2,
                "episodes_total": 4,
                "entities_with_name_embedding": 2,
                "entities_total": 3,
                "relates_to_with_fact_embedding": 3,
                "relates_to_total": 3,
            }
        },
        "unavailable_metadata": ["accepted pre-resolution observations"],
    }
    result = _run(tmp_path, legacy, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["source"]["legacy_observations"]["episodes_failed_remaining"] == 1
    assert report["source"]["legacy_observations"]["validate_run_verdict"] == "FAIL"
    assert set(report["source"]["recorded_stage_coverage"].values()) == {"unknown"}
    assert report["compatibility"]["stage_counts"]["blocked"] == 6


def test_cli_rejects_bad_coverage_without_echoing_input(tmp_path, manifests):
    source, _ = manifests
    source["stages"]["source"]["coverage"]["expected"] = 3
    source["stages"]["graphiti"]["inputs_sha256"] = "private-invalid-value"
    result = _run(tmp_path, source)
    assert result.exit_code == 2
    assert "coverage" in result.output and "inputs_sha256" in result.output
    assert "private-invalid-value" not in result.output


@pytest.mark.parametrize(
    "contents",
    [
        '{"manifest_schema_version": true}',
        '{"manifest_schema_version": 1, "manifest_schema_version": 1}',
    ],
)
def test_cli_rejects_ambiguous_manifest_versions(tmp_path, contents):
    path = tmp_path / "manifest.json"
    path.write_text(contents, encoding="utf-8")
    result = CliRunner().invoke(app, ["ingest-plan", str(path)])
    assert result.exit_code == 2
    assert "version" in result.output or "duplicate" in result.output
