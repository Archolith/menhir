"""Release compatibility gate and registered-decision planning for ADR 0011 (D4)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import get_args

import pytest

from menhir.domain.ingest_compat import (
    DECISION_ACTION,
    CompatibilityDecision,
    CompatibilityRegistry,
    Decision,
    Subject,
)
from menhir.domain.ingest_manifest import DEPENDENCIES, Snapshot, Stage, plan
from menhir.services.ingest_stage_contracts import (
    DECLARED_STAGE_VERSIONS,
    REGISTRY,
)

STAGES = tuple(DEPENDENCIES)
_BASELINE = json.loads(
    (Path(__file__).parent / "fixtures" / "ingest-stage-baseline.json").read_text("utf-8")
)
LAST_RELEASE_STAGE_VERSIONS: dict[str, str] = _BASELINE["stages"]


def test_every_declared_version_change_has_a_registered_decision():
    assert set(DECLARED_STAGE_VERSIONS) == set(LAST_RELEASE_STAGE_VERSIONS)
    missing = [
        (stage, LAST_RELEASE_STAGE_VERSIONS[stage], version)
        for stage, version in DECLARED_STAGE_VERSIONS.items()
        if version != LAST_RELEASE_STAGE_VERSIONS[stage]
        and REGISTRY.lookup(stage, LAST_RELEASE_STAGE_VERSIONS[stage], version) is None
    ]
    assert not missing, (
        "declared stage versions moved without a registered compatibility decision: "
        f"{missing}; add one to menhir.services.ingest_stage_contracts.DECISIONS"
    )


def test_subjects_are_the_stages_plus_the_graph_schema():
    assert set(get_args(Subject)) == set(STAGES) | {"graph_schema"}
    assert set(DECISION_ACTION) == set(get_args(Decision))


def _decision(**overrides) -> CompatibilityDecision:
    values = dict(
        subject="embeddings",
        from_version="1",
        to_version="2",
        decision="reembed",
        evidence="tests/test_source_embedding_input_version.py",
        reason="input text changed",
        migration="ingest-apply --stage embeddings",
    )
    values.update(overrides)
    return CompatibilityDecision(**values)


@pytest.mark.parametrize(
    "overrides",
    [
        {"subject": "graph"},
        {"decision": "maybe"},
        {"to_version": "1"},
        {"evidence": "  "},
        {"reason": ""},
        {"migration": None},
        {"decision": "compatible"},
        {"subject": "graph_schema", "decision": "reembed"},
    ],
)
def test_invalid_decisions_are_rejected(overrides):
    with pytest.raises(ValueError):
        _decision(**overrides)


def test_duplicate_decisions_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        CompatibilityRegistry((_decision(), _decision(reason="again")))


def _snapshots() -> tuple[Snapshot, Snapshot]:
    stages = {
        name: {
            "version": "1",
            "inputs_sha256": "b" * 64,
            "coverage": {
                "unit": "episode",
                "expected": 2,
                "outcomes": {"complete": 2},
            },
        }
        for name in STAGES
    }
    source = {
        "manifest_schema_version": 1,
        "generation": "source",
        "dataset_sha256": "a" * 64,
        "namespaces": ["pilot-a"],
        "menhir_version": "s",
        "graphiti_version": "0.31.2.post3",
        "graph_schema_version": "1",
        "stages": stages,
    }
    target = copy.deepcopy(source)
    target["generation"] = "target"
    for record in target["stages"].values():
        del record["coverage"]
    return Snapshot.model_validate(source), Snapshot.model_validate(target)


def _bump(target: Snapshot, stage: Stage, **fields) -> Snapshot:
    stages = dict(target.stages)
    stages[stage] = stages[stage].model_copy(update=fields)
    return target.model_copy(update={"stages": stages})


def _actions(report) -> dict[str, str]:
    return {name: entry["action"] for name, entry in report["stages"].items()}


def test_without_a_registry_a_version_change_suggests_work():
    source, target = _snapshots()
    report = plan(source, _bump(target, "embeddings", version="2"))
    assert _actions(report)["embeddings"] == "reembed"
    assert _actions(report)["projections"] == "rebuild"


def test_unregistered_version_change_blocks_the_stage_and_dependents():
    source, target = _snapshots()
    report = plan(
        source, _bump(target, "embeddings", version="2"), CompatibilityRegistry()
    )
    actions = _actions(report)
    assert actions["embeddings"] == "blocked"
    assert "no registered" in report["stages"]["embeddings"]["reason"] or (
        "without a registered" in report["stages"]["embeddings"]["reason"]
    )
    assert actions["consolidation"] == actions["projections"] == "blocked"
    assert actions["source"] == actions["graphiti"] == "preserve"


def test_registered_decision_drives_the_action_and_is_reported():
    source, target = _snapshots()
    report = plan(
        source,
        _bump(target, "embeddings", version="2"),
        CompatibilityRegistry((_decision(),)),
    )
    entry = report["stages"]["embeddings"]
    assert entry["action"] == "reembed"
    assert entry["decision"] == "reembed"
    assert entry["evidence"] == "tests/test_source_embedding_input_version.py"
    assert _actions(report)["consolidation"] == "model_replay"


def test_non_propagating_decision_contains_the_work():
    source, target = _snapshots()
    report = plan(
        source,
        _bump(target, "embeddings", version="2"),
        CompatibilityRegistry((_decision(propagates=False),)),
    )
    actions = _actions(report)
    assert actions["embeddings"] == "reembed"
    assert actions["consolidation"] == actions["projections"] == "preserve"


def test_containment_never_covers_a_simultaneous_input_change():
    source, target = _snapshots()
    report = plan(
        source,
        _bump(target, "embeddings", version="2", inputs_sha256="c" * 64),
        CompatibilityRegistry((_decision(propagates=False),)),
    )
    assert _actions(report)["consolidation"] == "model_replay"


def test_unsupported_decision_blocks_the_stage_and_dependents():
    source, target = _snapshots()
    report = plan(
        source,
        _bump(target, "embeddings", version="2"),
        CompatibilityRegistry((_decision(decision="unsupported", migration=None),)),
    )
    actions = _actions(report)
    assert actions["embeddings"] == "blocked"
    assert actions["consolidation"] == "blocked"


@pytest.mark.parametrize("decision", ["unsupported", "compatible"])
def test_only_a_migration_can_be_contained(decision):
    with pytest.raises(ValueError, match="no migration to contain"):
        _decision(decision=decision, migration=None, propagates=False)


def test_registry_holds_an_immutable_copy_of_its_entries():
    entries = [_decision()]
    registry = CompatibilityRegistry(entries)
    entries.append(_decision(reason="duplicate added later"))
    assert registry.entries == (_decision(),)


def test_compatible_decision_still_requires_the_reuse_checks():
    source, target = _snapshots()
    registry = CompatibilityRegistry(
        (_decision(decision="compatible", migration=None),)
    )
    report = plan(source, _bump(target, "embeddings", version="2"), registry)
    assert _actions(report)["embeddings"] == "preserve"
    report = plan(
        source,
        _bump(target, "embeddings", version="2", inputs_sha256="c" * 64),
        registry,
    )
    assert _actions(report)["embeddings"] == "reembed"


def test_graph_schema_change_needs_a_compatible_decision():
    source, target = _snapshots()
    changed = target.model_copy(update={"graph_schema_version": "2"})
    assert set(_actions(plan(source, changed, CompatibilityRegistry())).values()) == {
        "blocked"
    }
    unsupported = CompatibilityRegistry(
        (
            CompatibilityDecision(
                "graph_schema", "1", "2", "unsupported", "adr", "drops a label"
            ),
        )
    )
    assert set(_actions(plan(source, changed, unsupported)).values()) == {"blocked"}
    compatible = CompatibilityRegistry(
        (
            CompatibilityDecision(
                "graph_schema", "1", "2", "compatible", "adr", "additive index"
            ),
        )
    )
    assert set(_actions(plan(source, changed, compatible)).values()) == {"preserve"}


def test_graphiti_version_change_stays_blocked_with_a_registry():
    source, target = _snapshots()
    changed = target.model_copy(update={"graphiti_version": "0.32.0"})
    assert _actions(plan(source, changed, REGISTRY))["graphiti"] == "blocked"


_CONTAINED_CONSOLIDATION = _decision(
    subject="consolidation",
    decision="targeted_model_replay",
    migration="replay consolidation",
    propagates=False,
)


@pytest.mark.parametrize(
    "embeddings",
    [{"version": "2"}, {"inputs_sha256": "c" * 64}],
    ids=["registered-reembed", "inputs-change"],
)
def test_containment_never_hides_work_forced_from_upstream(embeddings):
    # Consolidation's own migration is contained, but embeddings also changed, so
    # consolidation output changes for that reason too and projections must rebuild.
    source, target = _snapshots()
    target = _bump(_bump(target, "embeddings", **embeddings), "consolidation", version="2")
    report = plan(
        source, target, CompatibilityRegistry((_decision(), _CONTAINED_CONSOLIDATION))
    )
    actions = _actions(report)
    assert actions["embeddings"] == "reembed"
    assert actions["consolidation"] == "model_replay"
    assert actions["projections"] == "rebuild"


def test_contained_migration_alone_still_contains():
    source, target = _snapshots()
    report = plan(
        source,
        _bump(target, "consolidation", version="2"),
        CompatibilityRegistry((_CONTAINED_CONSOLIDATION,)),
    )
    assert _actions(report)["projections"] == "preserve"


def test_registered_graphiti_decision_never_covers_a_build_change():
    source, target = _snapshots()
    changed = _bump(target, "graphiti", version="2").model_copy(
        update={"graphiti_version": "0.32.0"}
    )
    registry = CompatibilityRegistry(
        (
            _decision(
                subject="graphiti",
                decision="deterministic_migration",
                migration="rename property",
                propagates=False,
            ),
        )
    )
    actions = _actions(plan(source, changed, registry))
    assert actions["graphiti"] == "blocked"
    assert actions["admission"] == actions["embeddings"] == actions["projections"] == "blocked"


def test_registered_migration_never_lightens_upstream_forced_work():
    source, target = _snapshots()
    target = _bump(
        _bump(target, "consolidation", inputs_sha256="c" * 64), "projections", version="2"
    )
    registry = CompatibilityRegistry(
        (
            _decision(
                subject="projections",
                decision="deterministic_migration",
                migration="rename field",
            ),
        )
    )
    entry = plan(source, target, registry)["stages"]["projections"]
    assert entry["action"] == "rebuild"
    assert "upstream" in entry["reason"] and "registered" in entry["reason"]


def test_registered_migration_never_absorbs_an_input_change():
    source, target = _snapshots()
    target = _bump(target, "source", version="2", inputs_sha256="c" * 64)
    registry = CompatibilityRegistry(
        (
            _decision(
                subject="source",
                decision="deterministic_migration",
                migration="rewrite capture",
            ),
        )
    )
    assert set(_actions(plan(source, target, registry)).values()) == {"blocked"}


def test_a_stale_target_version_is_blocked_against_the_build():
    # The operator copied an old manifest as the target: versions match the source, but this
    # build writes version 2, so the plan cannot describe its work.
    source, target = _snapshots()
    report = plan(source, target, REGISTRY, declared={"embeddings": "2"})
    entry = report["stages"]["embeddings"]
    assert entry["action"] == "blocked"
    assert "this build writes 2" in entry["reason"]
    assert _actions(report)["consolidation"] == _actions(report)["projections"] == "blocked"
    assert _actions(report)["source"] == "preserve"


def test_matching_declared_versions_plan_normally():
    source, target = _snapshots()
    # The target of a new build carries the declared versions; graphiti moved 1 -> 2 (#469) under a
    # registered compatible decision, so the work is still preserved.
    for stage, version in DECLARED_STAGE_VERSIONS.items():
        target = _bump(target, stage, version=version)
    report = plan(source, target, REGISTRY, declared=DECLARED_STAGE_VERSIONS)
    assert set(_actions(report).values()) == {"preserve"}


def test_a_compatible_graph_schema_decision_is_reported():
    source, target = _snapshots()
    changed = target.model_copy(update={"graph_schema_version": "2"})
    registry = CompatibilityRegistry(
        (CompatibilityDecision("graph_schema", "1", "2", "compatible", "adr", "index"),)
    )
    report = plan(source, changed, registry)
    assert report["graph_schema"] == {"decision": "compatible", "evidence": "adr"}
    assert "graph_schema" not in plan(source, target, registry)
