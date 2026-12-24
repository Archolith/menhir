"""Operator CLI coverage and fail-closed compatibility checks for ADR 0011."""

from __future__ import annotations

import copy
import json
import os
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from menhir.cli import app
from menhir.services.ingest_stage_contracts import DECLARED_STAGE_VERSIONS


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
    for name, record in target["stages"].items():
        del record["coverage"]
        # A target names the versions this build writes; graphiti is 2 since #469 (compatible
        # with the source's 1 through the registered decision).
        record["version"] = DECLARED_STAGE_VERSIONS.get(name, record["version"])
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
        # The CLI plans with the built-in registry, which has no decision for 1 -> 2.
        (
            "embeddings",
            "version",
            "2",
            {
                "embeddings": "blocked",
                "consolidation": "blocked",
                "projections": "blocked",
            },
        ),
        ("projections", "version", "2", {"projections": "blocked"}),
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


def test_export_requires_an_explicit_bolt_address(tmp_path, manifests):
    source, _ = manifests
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(source), encoding="utf-8")

    result = CliRunner().invoke(
        app, ["ingest-export", str(contract), "bolt://localhost"]
    )
    assert result.exit_code == 2
    assert "explicit port" in result.output


def test_export_requires_offline_attestation_for_falkor(tmp_path, manifests):
    from click import unstyle

    _, target = manifests
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(target), encoding="utf-8")
    snapshot = tmp_path / "snapshot.rdb"
    snapshot.touch()

    result = CliRunner().invoke(app, ["ingest-export", str(contract), f"falkor:{snapshot}"])

    assert result.exit_code == 2
    assert "--offline-snapshot" in unstyle(result.output)


def test_planner_rejects_receipt_inventory_outside_declared_scope(tmp_path, manifests):
    source, _ = manifests
    source["receipt_inventory"] = {
        "source_capture_version": 1,
        "embedding_input_version": 1,
        "by_namespace": {"foreign": None},
    }
    result = _run(tmp_path, source)
    assert result.exit_code == 2


def test_coverage_with_no_evaluated_units_never_supports_reuse(tmp_path, manifests):
    source, target = manifests
    source["stages"]["graphiti"]["coverage"] = {
        "unit": "episode",
        "expected": 0,
        "outcomes": {},
    }
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stages"]["graphiti"] == {
        "action": "blocked",
        "reason": "source stage coverage records no evaluated units",
    }
    assert report["stages"]["source"]["action"] == "preserve"
    assert report["stage_counts"]["blocked"] == 5
    assert report["estimated_migration_cost"] == "unknown"


def test_namespace_withheld_by_an_active_erasure_blocks_reuse(tmp_path, manifests):
    source, target = manifests
    counts = {
        "queue_episodes": 2,
        "ready_episodes": 2,
        "failed_episodes": 0,
        "queue_source_receipts": 2,
        "source_memory_vectors": 2,
        "source_memory_vector_receipts": 2,
    }
    source["receipt_inventory"] = {
        "source_capture_version": 1,
        "embedding_input_version": 1,
        "by_namespace": {"pilot-a": counts, "pilot-b": None},
    }
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stage_counts"]["blocked"] == 6
    assert {stage["reason"] for stage in report["stages"].values()} == {
        "an active erasure withheld a namespace's receipt inventory"
    }

    source["receipt_inventory"]["by_namespace"]["pilot-b"] = counts
    result = _run(tmp_path, source, target)
    assert json.loads(result.stdout)["compatibility"]["stage_counts"]["preserve"] == 6


def _legacy():
    return {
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
    }


def test_whitespace_padded_strings_are_rejected_not_stripped(tmp_path, manifests):
    source, _ = manifests
    source["generation"] = " source "
    result = _run(tmp_path, source)
    assert result.exit_code == 2
    assert "generation" in result.output


def test_all_disabled_target_with_changed_dataset_is_blocked(tmp_path, manifests):
    source, target = manifests
    target["dataset_sha256"] = "f" * 64
    for record in target["stages"].values():
        record["enabled"] = False
    result = _run(tmp_path, source, target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stage_counts"]["blocked"] == 6
    assert report["estimated_migration_cost"] == "unknown"


def test_all_disabled_target_with_legacy_source_is_blocked(tmp_path, manifests):
    _, target = manifests
    for record in target["stages"].values():
        record["enabled"] = False
    result = _run(tmp_path, _legacy(), target)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)["compatibility"]
    assert report["stage_counts"]["blocked"] == 6
    assert report["estimated_migration_cost"] == "unknown"


def test_target_manifest_rejects_declared_coverage(tmp_path, manifests):
    source, target = manifests
    target["stages"]["graphiti"]["coverage"] = source["stages"]["graphiti"]["coverage"]
    result = _run(tmp_path, source, target)
    assert result.exit_code == 2
    assert "coverage" in result.output


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["dataset"].update(turn_count="5"),
        lambda d: d["dataset"].update(turn_count=True),
        lambda d: d["dataset"].update(namespaces=[]),
        lambda d: d["dataset"].update(namespaces="pilot-a"),
        lambda d: d["graph_snapshot"].update(named_docker_volume=5),
        lambda d: d["graph_schema_and_inventory"].update(embeddings="x"),
    ],
)
def test_legacy_manifest_is_strictly_typed(tmp_path, mutate):
    legacy = _legacy()
    mutate(legacy)
    result = _run(tmp_path, legacy)
    assert result.exit_code == 2


def test_legacy_manifest_still_allows_unknown_metadata_keys(tmp_path):
    legacy = _legacy()
    legacy["extra_metadata"] = {"note": "kept"}
    legacy["dataset"]["note"] = "kept"
    result = _run(tmp_path, legacy)
    assert result.exit_code == 0, result.output


def test_cli_errors_do_not_echo_supplied_keys_or_extra_field_names(
    tmp_path, manifests
):
    source, _ = manifests
    source["stages"]["secret-stage-key"] = source["stages"]["graphiti"]
    source["stages"]["graphiti"]["secret_extra_field"] = 1
    result = _run(tmp_path, source)
    assert result.exit_code == 2
    assert "secret-stage-key" not in result.output
    assert "secret_extra_field" not in result.output
    assert "stages" in result.output and "graphiti" in result.output
    assert "<key>" in result.output


def test_deeply_nested_manifest_exits_cleanly(tmp_path):
    path = tmp_path / "deep.json"
    path.write_text(
        '{"manifest_schema_version": 1, "x": ' + "[" * 100000 + "]" * 100000 + "}",
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["ingest-plan", str(path)])
    assert result.exit_code == 2
    assert "valid JSON" in result.output
    assert not isinstance(result.exception, RecursionError)


def test_export_bad_environment_is_a_clean_error(tmp_path, manifests, monkeypatch):
    _, target = manifests
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(target), encoding="utf-8")
    from menhir.config import MemorySettings

    def boom():
        raise ValueError("secret-env-value")

    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(boom))
    result = CliRunner().invoke(
        app, ["ingest-export", str(contract), "bolt://127.0.0.1:7687"]
    )
    assert result.exit_code == 1
    assert "secret-env-value" not in result.output
    assert "Could not configure" in result.output
    assert isinstance(result.exception, SystemExit)


def _fake_export(monkeypatch, coverage):
    """Stub the graph read; returns the kwargs the export passed to it."""
    from types import SimpleNamespace

    import menhir.infrastructure.ingest_receipt_inventory as inventory_module
    import menhir.infrastructure.neo4j as neo4j_module
    from menhir.config import MemorySettings
    from menhir.domain.ingest_manifest import ReceiptInventory
    from menhir.infrastructure.providers import ProviderConfig

    seen: dict = {}

    class _Graph:
        def __init__(self, **_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def execute(self, query, *_, **__):
            assert "db.info()" in query
            return [{"id": "store-1"}]

    def read(graph, namespaces, **kwargs):
        seen.update(kwargs)
        inventory = ReceiptInventory(
            source_capture_version=1,
            embedding_input_version=1,
            graphiti_receipt_schema_version=1,
            by_namespace=dict.fromkeys(namespaces),
        )
        return inventory, coverage

    settings = SimpleNamespace(neo4j_database="neo4j", neo4j_user="u", neo4j_password="p")
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(
        ProviderConfig,
        "for_graphiti_embedder",
        staticmethod(lambda _s: SimpleNamespace(embed_model=" m-1 ")),
    )
    monkeypatch.setattr(neo4j_module, "Neo4jRepository", _Graph)
    monkeypatch.setattr(inventory_module, "read_snapshot_receipts", read)
    monkeypatch.setattr(inventory_module, "read_graphiti_coverage", lambda *_a, **_k: None)
    return seen


@pytest.mark.parametrize(
    ("version", "outcomes"),
    [("1", {"complete": 2}), ("9", {"stale": 2})],
    ids=["matching-version", "contract-declares-another-version"],
)
def test_export_marks_receipts_stale_when_the_contract_version_differs(
    tmp_path, manifests, monkeypatch, version, outcomes
):
    from menhir.domain.ingest_manifest import Coverage

    _, target = manifests
    target["stages"]["embeddings"]["version"] = version
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(target), encoding="utf-8")
    coverage = Coverage(
        unit="episode", expected=2, outcomes={"complete": 2}, basis="observed_snapshot"
    )
    seen = _fake_export(monkeypatch, coverage)
    result = CliRunner().invoke(
        app, ["ingest-export", str(contract), "bolt://127.0.0.1:7687"]
    )
    assert result.exit_code == 0, result.output
    exported = json.loads(result.stdout)["stages"]["embeddings"]["coverage"]
    assert exported["outcomes"] == outcomes and exported["expected"] == 2
    # The export reads coverage against the embedder recall uses, normalized.
    assert seen["embedding_model"] == "m-1"
    # It records the store id, so ingest-apply can refuse another graph (review F7).
    assert json.loads(result.stdout)["store_id"] == "store-1"


def test_export_uses_read_only_snapshot_endpoint(tmp_path, manifests, monkeypatch):
    from types import SimpleNamespace

    import menhir.infrastructure.neo4j as neo4j_module
    from menhir.cli import replay_endpoint
    from menhir.domain.ingest_manifest import Coverage

    _, target = manifests
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(target), encoding="utf-8")
    snapshot = tmp_path / "snapshot.rdb"
    seen = _fake_export(
        monkeypatch,
        Coverage(unit="episode", expected=2, outcomes={"complete": 2}, basis="observed_snapshot"),
    )

    def open_store(_settings, *, read_only):
        seen["read_only"] = read_only
        return neo4j_module.Neo4jRepository()

    def parse(address):
        assert address == f"falkor:{snapshot}"
        return SimpleNamespace(embedded_path=snapshot, open_store=open_store)

    monkeypatch.setattr(replay_endpoint, "parse_replay_endpoint", parse)
    result = CliRunner().invoke(
        app, ["ingest-export", str(contract), f"falkor:{snapshot}", "--offline-snapshot"],
    )

    assert result.exit_code == 0, result.output
    assert seen["read_only"] is True
    assert seen["embedding_model"] == "m-1"
    exported = json.loads(result.stdout)
    assert exported["store_id"] == "store-1"
    assert exported["stages"]["embeddings"]["coverage"]["outcomes"] == {"complete": 2}


@pytest.mark.parametrize("version", ['"1"', "1.0", "null"])
def test_native_schema_version_must_be_the_integer_one(tmp_path, manifests, version):
    source, _ = manifests
    text = json.dumps(source).replace(
        '"manifest_schema_version": 1', f'"manifest_schema_version": {version}'
    )
    path = tmp_path / "manifest.json"
    path.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(app, ["ingest-plan", str(path)])
    assert result.exit_code == 2


@pytest.mark.parametrize("value", [True, -1, 1.5, "2"])
def test_coverage_counts_must_be_non_negative_integers(tmp_path, manifests, value):
    source, _ = manifests
    source["stages"]["graphiti"]["coverage"]["outcomes"] = {"complete": value}
    source["stages"]["graphiti"]["coverage"]["expected"] = value
    result = _run(tmp_path, source)
    assert result.exit_code == 2


@pytest.mark.parametrize("value", [True, -1, 1.5])
def test_coverage_expected_must_be_a_non_negative_integer(tmp_path, manifests, value):
    source, _ = manifests
    source["stages"]["graphiti"]["coverage"]["expected"] = value
    result = _run(tmp_path, source)
    assert result.exit_code == 2


def test_malformed_json_is_a_clean_error(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text('{"manifest_schema_version": 1,', encoding="utf-8")
    result = CliRunner().invoke(app, ["ingest-plan", str(path)])
    assert result.exit_code == 2
    assert "valid JSON" in result.output


@pytest.mark.online
def test_export_round_trips_recorded_runtime_receipts(
    tmp_path, manifests, test_neo4j_repo
):
    from menhir.infrastructure.episode_repository import EpisodeRepository

    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    source, target = manifests
    source["namespaces"] = target["namespaces"] = [
        "pilot-a",
        "empty",
        "sealed",
        "default",
    ]
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps(source), encoding="utf-8")
    text = "a private synthetic episode"
    digest = sha256(text.encode("utf-8")).hexdigest()
    for uuid, namespace in (
        ("receipted", "pilot-a"),
        ("unreceipted", "pilot-a"),
        ("marked", "pilot-a"),
        ("tombstone", "pilot-a"),
        ("foreign", "other"),
        ("withheld", "sealed"),
        ("old-default", ""),
        ("new-default", "default"),
    ):
        repo.create_pending_episode(
            episode_uuid=uuid,
            name=uuid,
            content=text,
            session_id="session",
            user_id="test-user",
            source="user",
            source_confidence=1.0,
            namespace=namespace,
        )
    assert repo.set_episode_content_embedding(
        "receipted",
        [0.25, 0.75],
        "fake-model",
        expected_content=text,
        embedding_input_sha256=digest,
    )
    assert repo.set_episode_content_embedding("unreceipted", [1.0, 0.0], "legacy-model")
    # Creating the episode already made this namespace's fence node.
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'sealed'}) SET f.erasing_ops = ['erase-test']"
    )
    graph.execute(
        """
        MATCH (a:Episodic {uuid: 'receipted'}), (b:Episodic {uuid: 'unreceipted'}),
              (t:Episodic {uuid: 'tombstone'})
        SET a.processing_state = 'READY', a.resolved_episode_uuid = 'twin',
            b.processing_state = 'FAILED', b.resolved_episode_uuid = 'failed-twin', t.erased_at = datetime()
        REMOVE b.ingest_source_capture_version
        CREATE (:ErasureMarker {subject_uuid: 'marked', namespace_key: 'pilot-a'}),
               (:Episodic {uuid: 'twin', menhir_memory_uuid: 'receipted', namespace: 'pilot-a',
                          processing_state: 'READY', valid_at: datetime(),
                          ingest_graphiti_receipt_schema_version: 1, ingest_graphiti_replay_outcome: 'unavailable'}),
               (:Episodic {uuid: 'failed-twin', menhir_memory_uuid: 'unreceipted', namespace: 'pilot-a',
                          valid_at: datetime(), ingest_graphiti_receipt_schema_version: 1,
                          ingest_graphiti_replay_outcome: 'failed'}),
               (:Episodic {uuid: 'projection', namespace: 'pilot-a', processing_state: 'PENDING',
                          is_evidence_projection: true})
        """
    )
    graph_state = "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props ORDER BY elementId(n)"
    before = graph.execute(graph_state)
    result = CliRunner().invoke(
        app, ["ingest-export", str(contract), os.environ["MENHIR_TEST_NEO4J_URI"]]
    )
    assert result.exit_code == 0, result.output
    assert graph.execute(graph_state) == before
    assert text not in result.stdout and digest not in result.stdout
    snapshot = json.loads(result.stdout)
    # Only the observed stages (vectors, #469 graphiti receipt) are kept, and an erasing
    # namespace withholds their coverage.
    assert snapshot["stages"] == {
        "embeddings": {
            "version": "1",
            "inputs_sha256": "b" * 64,
            "enabled": True,
            "coverage": None,
        },
        "graphiti": {
            "version": "1",
            "inputs_sha256": "b" * 64,
            "enabled": True,
            "coverage": None,
        },
    }
    inventory = snapshot["receipt_inventory"]["by_namespace"]
    assert inventory["pilot-a"] == {
        "queue_episodes": 2,
        "ready_episodes": 1,
        "failed_episodes": 1,
        "queue_source_receipts": 1,
        "source_memory_vectors": 2,
        "source_memory_vector_receipts": 1,
        "graphiti_replay_unavailable": 1,
        "graphiti_replay_failed": 1,
        # No replay store in this sidecar: unknown, not zero (#469 Phase 3).
        "graphiti_observations": None,
        "graphiti_replay_vectors": None,
    }
    assert inventory["default"]["queue_episodes"] == 2
    assert inventory["empty"]["queue_episodes"] == 0
    assert inventory["sealed"] is None
    assert "other" not in inventory

    planned = _run(tmp_path, snapshot, target)
    assert planned.exit_code == 0, planned.output
    report = json.loads(planned.stdout)
    assert report["source"]["receipt_inventory"]["by_namespace"] == inventory
    assert set(report["source"]["recorded_stage_coverage"].values()) == {"unknown"}
    assert report["compatibility"]["stage_counts"]["blocked"] == 6

    graph.execute(
        """
        MATCH (g:Episodic {uuid: 'twin'})
        SET g.namespace = 'other'
        CREATE (:ErasureMarker {subject_uuid: 'failed-twin', namespace_key: 'pilot-a'})
        """
    )
    obscured = CliRunner().invoke(
        app, ["ingest-export", str(contract), os.environ["MENHIR_TEST_NEO4J_URI"]]
    )
    assert obscured.exit_code == 0, obscured.output
    safe_counts = json.loads(obscured.stdout)["receipt_inventory"]["by_namespace"][
        "pilot-a"
    ]
    assert safe_counts["graphiti_replay_unavailable"] == 0
    assert safe_counts["graphiti_replay_failed"] == 0
