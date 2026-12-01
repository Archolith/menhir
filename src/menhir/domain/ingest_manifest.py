"""File-only snapshot coverage and compatibility under ADR 0011."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

if TYPE_CHECKING:
    from menhir.domain.ingest_compat import CompatibilityDecision, CompatibilityRegistry

Stage = Literal[
    "source", "graphiti", "admission", "embeddings", "consolidation", "projections"
]
Action = Literal[
    "preserve", "transform", "rebuild", "reembed", "model_replay", "blocked", "disabled"
]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
# Reject, never strip: " 1 " is a different value from "1" and must not alias it.
NonEmpty = Annotated[
    str, StringConstraints(min_length=1, pattern=r"^\S(?:[\s\S]*\S)?$")
]
Count = Annotated[int, Field(ge=0)]
Outcome = Literal["complete", "no_output", "unknown", "stale", "failed", "blocked"]

DEPENDENCIES: dict[Stage, tuple[Stage, ...]] = {
    "source": (),
    "graphiti": ("source",),
    "admission": ("graphiti",),
    "embeddings": ("source", "graphiti"),
    "consolidation": ("admission", "embeddings"),
    "projections": ("consolidation",),
}
CHANGED_ACTION: dict[Stage, Action] = {
    "source": "blocked",
    "graphiti": "model_replay",
    "admission": "transform",
    "embeddings": "reembed",
    "consolidation": "model_replay",
    "projections": "rebuild",
}
LEGACY_VERSION = "1.0.0-adr0011-baseline"


class ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LegacyModel(BaseModel):
    # Type checking is strict, but unknown keys stay allowed: the preserved pilot file
    # may carry metadata that must not break the census.
    model_config = ConfigDict(strict=True)


class Coverage(ManifestModel):
    unit: NonEmpty
    expected: Count
    outcomes: dict[Outcome, Count]
    # Labels where the counts came from. Observed counts still rest on the declared dataset
    # digest and namespace scope, so neither basis changes what the planner accepts.
    basis: Literal["observed_snapshot", "operator_declared"] = "operator_declared"

    @model_validator(mode="after")
    def check_total(self) -> Coverage:
        if sum(self.outcomes.values()) != self.expected:
            raise ValueError("coverage outcome counts must sum to expected")
        return self

    @property
    def usable(self) -> bool:
        # Zero evaluated units proves nothing about the stage, so it never supports reuse.
        return self.expected > 0 and (
            self.outcomes.get("complete", 0) + self.outcomes.get("no_output", 0)
            == self.expected
        )


class StageRecord(ManifestModel):
    # The digest represents external input/dependency state, not merely the source text.
    # Include applicable policy, ordering and time, and candidate universe/revision.
    version: NonEmpty
    inputs_sha256: Digest
    enabled: bool = True
    coverage: Coverage | None = None

    @model_validator(mode="after")
    def check_disabled(self) -> StageRecord:
        if not self.enabled and self.coverage is not None:
            raise ValueError("disabled stages cannot declare evaluated coverage")
        return self


class NamespaceReceiptCounts(ManifestModel):
    queue_episodes: Count
    ready_episodes: Count
    failed_episodes: Count
    queue_source_receipts: Count
    source_memory_vectors: Count
    source_memory_vector_receipts: Count
    graphiti_replay_unavailable: Count | None = None
    graphiti_replay_failed: Count | None = None
    # Retained observation payloads and vectors in the sidecar; None means unknown.
    graphiti_observations: Count | None = None
    graphiti_replay_vectors: Count | None = None

    @model_validator(mode="after")
    def check_totals(self) -> NamespaceReceiptCounts:
        if (
            self.ready_episodes + self.failed_episodes > self.queue_episodes
            or self.queue_source_receipts > self.queue_episodes
            or self.source_memory_vectors > self.queue_episodes
            or self.source_memory_vector_receipts > self.source_memory_vectors
            or (self.graphiti_replay_unavailable or 0)
            + (self.graphiti_replay_failed or 0)
            > self.queue_episodes
        ):
            raise ValueError("receipt inventory counts exceed their population")
        return self


class ReceiptInventory(ManifestModel):
    source_capture_version: Annotated[int, Field(gt=0)]
    embedding_input_version: Annotated[int, Field(gt=0)]
    graphiti_receipt_schema_version: Annotated[int, Field(gt=0)] | None = None
    # Null means that an active erasure fence withheld the namespace's inventory.
    by_namespace: dict[NonEmpty, NamespaceReceiptCounts | None]


class Snapshot(ManifestModel):
    manifest_schema_version: Literal[1]
    generation: NonEmpty
    dataset_sha256: Digest
    namespaces: list[NonEmpty] = Field(min_length=1)
    # Producer IDs and semantic stage versions serve distinct purposes. Changing only a
    # producer build does not invalidate a stage with the same semantic contract.
    menhir_version: NonEmpty
    graphiti_version: NonEmpty
    graph_schema_version: NonEmpty
    stages: dict[Stage, StageRecord]
    receipt_inventory: ReceiptInventory | None = None
    # The Neo4j store id (``db.info()``) of the graph ``ingest-export`` read. ``ingest-apply``
    # refuses a graph with another id, so one snapshot's manifest cannot drive another's run.
    store_id: NonEmpty | None = None

    @model_validator(mode="after")
    def check_namespaces(self) -> Snapshot:
        if len(set(self.namespaces)) != len(self.namespaces):
            raise ValueError("namespace scope contains duplicates")
        if self.receipt_inventory is not None and set(
            self.receipt_inventory.by_namespace
        ) != set(self.namespaces):
            raise ValueError(
                "receipt inventory must match the declared namespace scope"
            )
        return self


class LegacyDataset(LegacyModel):
    """Aggregate counts recorded by the restored LongMemEval-S pilot."""

    fixture_sha256: Digest
    namespaces: list[NonEmpty] = Field(min_length=1)
    turn_count: Count


class LegacyCoverage(LegacyModel):
    turn_evidence_nodes: Count
    episodes_failed_remaining: Count
    typed_assertions: Count
    scalar_views: Count
    scalar_history_views: Count
    validate_run_verdict: Literal["PASS", "FAIL"]


class LegacyEmbeddings(LegacyModel):
    episodes_with_content_embedding: Count
    episodes_total: Count
    entities_with_name_embedding: Count
    entities_total: Count
    relates_to_with_fact_embedding: Count
    relates_to_total: Count


class LegacyInventory(LegacyModel):
    embeddings: LegacyEmbeddings


class LegacyGraphSnapshot(LegacyModel):
    named_docker_volume: NonEmpty


class LegacySnapshot(LegacyModel):
    manifest_schema_version: Literal["1.0.0-adr0011-baseline"]
    dataset: LegacyDataset
    processing_coverage: LegacyCoverage
    graph_schema_and_inventory: LegacyInventory
    graph_snapshot: LegacyGraphSnapshot
    unavailable_metadata: list[str] = Field(default_factory=list)


_SNAPSHOT_ADAPTER = TypeAdapter(
    Annotated[Snapshot | LegacySnapshot, Field(discriminator="manifest_schema_version")]
)


def load_snapshot(path: Path) -> Snapshot | LegacySnapshot:
    return _SNAPSHOT_ADAPTER.validate_python(_read_manifest(path))


def load_target(path: Path) -> Snapshot:
    target = Snapshot.model_validate(_read_manifest(path))
    if any(record.coverage is not None for record in target.stages.values()):
        raise ValueError("target manifest stages must not declare coverage")
    return target


def load_export_contract(path: Path) -> Snapshot:
    # The exporter discards declared stages, so a source manifest is an acceptable contract.
    return Snapshot.model_validate(_read_manifest(path))


def declared_field_names() -> frozenset[str]:
    """Field names declared by the manifest models, safe to echo in error locations."""

    def walk(cls: type[BaseModel]) -> set[str]:
        names = set(cls.model_fields)
        for sub in cls.__subclasses__():
            names |= walk(sub)
        return names

    return frozenset(walk(ManifestModel) | walk(LegacyModel))


def _read_manifest(path: Path) -> object:
    data = json.loads(path.read_bytes(), object_pairs_hook=_unique_object)
    if isinstance(data, dict):
        version = data.get("manifest_schema_version")
        if type(version) not in {int, str}:
            raise ValueError(
                "manifest_schema_version must be an integer or a legacy version string"
            )
    return data


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("manifest contains duplicate object keys")
    return result


def census(snapshot: Snapshot | LegacySnapshot) -> dict[str, object]:
    if isinstance(snapshot, LegacySnapshot):
        coverage = snapshot.processing_coverage
        return {
            "generation": snapshot.graph_snapshot.named_docker_volume,
            "dataset_sha256": snapshot.dataset.fixture_sha256,
            "namespace_count": len(snapshot.dataset.namespaces),
            "recorded_stage_coverage": {stage: "unknown" for stage in DEPENDENCIES},
            "legacy_observations": {
                "fixture_turns": snapshot.dataset.turn_count,
                **coverage.model_dump(),
                "embedding_inventory": snapshot.graph_schema_and_inventory.embeddings.model_dump(),
            },
            "unavailable_metadata": snapshot.unavailable_metadata,
        }
    return {
        "generation": snapshot.generation,
        "dataset_sha256": snapshot.dataset_sha256,
        "namespace_count": len(snapshot.namespaces),
        "namespaces": snapshot.namespaces,
        "recorded_stage_coverage": {
            stage: _coverage_report(snapshot.stages.get(stage))
            for stage in DEPENDENCIES
        },
        **(
            {"receipt_inventory": snapshot.receipt_inventory.model_dump()}
            if snapshot.receipt_inventory
            else {}
        ),
    }


def _coverage_report(record: StageRecord | None) -> str | dict[str, object]:
    if record is None:
        return "unknown"
    if not record.enabled:
        return "disabled"
    return record.coverage.model_dump() if record.coverage is not None else "unknown"


def plan(
    source: Snapshot | LegacySnapshot,
    target: Snapshot,
    registry: CompatibilityRegistry | None = None,
    declared: Mapping[Stage, str] | None = None,
) -> dict[str, object]:
    """Classify candidate work at generation scope without approving a migration.

    With a registry, a stage or graph schema version change needs a registered decision or the
    stage is blocked. Without one, a version change only suggests a candidate action.
    ``declared`` holds the versions this build writes; a target that names another version for
    such a stage is blocked, because the plan would describe work this build cannot do.
    """
    actions: dict[Stage, Action] = {}
    contained: set[Stage] = set()
    stages: dict[Stage, dict[str, str]] = {}
    for stage, dependencies in DEPENDENCIES.items():
        wanted = target.stages.get(stage)
        if declared is not None and stage in declared and wanted is not None:
            if wanted.version != declared[stage]:
                actions[stage] = "blocked"
                stages[stage] = {
                    "action": "blocked",
                    "reason": (
                        f"target declares version {wanted.version} but this build writes "
                        f"{declared[stage]}"
                    ),
                }
                continue
        action, reason, entry = _classify(
            source, target, stage, dependencies, actions, registry, contained
        )
        actions[stage] = action
        stages[stage] = {"action": action, "reason": reason}
        if entry is not None:
            stages[stage].update(decision=entry.decision, evidence=entry.evidence)
    report: dict[str, object] = {"target_generation": target.generation}
    if (
        registry is not None
        and isinstance(source, Snapshot)
        and source.graph_schema_version != target.graph_schema_version
    ):
        schema = registry.lookup(
            "graph_schema", source.graph_schema_version, target.graph_schema_version
        )
        if schema is not None:
            report["graph_schema"] = {
                "decision": schema.decision,
                "evidence": schema.evidence,
            }
    return {
        **report,
        "stages": stages,
        "stage_counts": {
            action: sum(value == action for value in actions.values())
            for action in (
                "preserve",
                "transform",
                "rebuild",
                "reembed",
                "model_replay",
                "blocked",
                "disabled",
            )
        },
        "estimated_migration_cost": (
            "zero_model_calls"
            if all(action in {"preserve", "disabled"} for action in actions.values())
            else "unknown"
        ),
    }


def _classify(
    source: Snapshot | LegacySnapshot,
    target: Snapshot,
    stage: Stage,
    dependencies: tuple[Stage, ...],
    actions: dict[Stage, Action],
    registry: CompatibilityRegistry | None,
    contained: set[Stage],
) -> tuple[Action, str, CompatibilityDecision | None]:
    wanted = target.stages.get(stage)
    if wanted is None:
        return "blocked", "target stage contract is unknown", None
    if isinstance(source, LegacySnapshot):
        return "blocked", "legacy inventory lacks versioned stage receipts", None
    if source.dataset_sha256 != target.dataset_sha256 or set(source.namespaces) != set(
        target.namespaces
    ):
        return "blocked", "dataset digest or namespace scope changed", None
    if source.graph_schema_version != target.graph_schema_version:
        schema = (
            registry.lookup(
                "graph_schema", source.graph_schema_version, target.graph_schema_version
            )
            if registry is not None
            else None
        )
        if schema is None:
            return (
                "blocked",
                "graph schema changed without a registered compatibility decision",
                None,
            )
        if schema.decision != "compatible":
            return "blocked", f"graph schema change is {schema.decision}", schema
    if source.receipt_inventory is not None and any(
        counts is None for counts in source.receipt_inventory.by_namespace.values()
    ):
        return (
            "blocked",
            "an active erasure withheld a namespace's receipt inventory",
            None,
        )
    if not wanted.enabled:
        return "disabled", "stage is disabled in the target", None
    if any(
        actions[dependency] in {"blocked", "disabled"} for dependency in dependencies
    ):
        return "blocked", "an upstream stage is blocked or disabled", None
    current = source.stages.get(stage)
    if current is None or not current.enabled or current.coverage is None:
        return "blocked", "source stage coverage is unknown or disabled", None
    if current.coverage.expected == 0:
        return "blocked", "source stage coverage records no evaluated units", None
    if not current.coverage.usable:
        return "blocked", "source stage coverage is incomplete", None
    if registry is None:
        if (current.version, current.inputs_sha256) != (
            wanted.version,
            wanted.inputs_sha256,
        ):
            return (
                CHANGED_ACTION[stage],
                "semantic version or external inputs changed",
                None,
            )
        if stage == "graphiti" and source.graphiti_version != target.graphiti_version:
            return (
                "blocked",
                "Graphiti version changed without a stage compatibility decision",
                None,
            )
        if _upstream_requires_work(dependencies, actions, contained):
            return CHANGED_ACTION[stage], "an upstream stage requires work", None
        return (
            "preserve",
            "matching contract, inputs, upstream stages, and recorded coverage",
            None,
        )
    return _classify_registered(
        source, target, stage, current, wanted, dependencies, actions, registry, contained
    )


# Heavier work subsumes lighter work when several causes apply to one stage.
_ACTION_WEIGHT: dict[Action, int] = {
    "preserve": 0,
    "transform": 1,
    "rebuild": 2,
    "reembed": 3,
    "model_replay": 4,
    "blocked": 5,
}


def _upstream_requires_work(
    dependencies: tuple[Stage, ...], actions: dict[Stage, Action], contained: set[Stage]
) -> bool:
    return any(
        actions[dependency] != "preserve" and dependency not in contained
        for dependency in dependencies
    )


def _classify_registered(
    source: Snapshot,
    target: Snapshot,
    stage: Stage,
    current: StageRecord,
    wanted: StageRecord,
    dependencies: tuple[Stage, ...],
    actions: dict[Stage, Action],
    registry: CompatibilityRegistry,
    contained: set[Stage],
) -> tuple[Action, str, CompatibilityDecision | None]:
    """Every cause of work is weighed; a registered decision never hides another cause."""
    from menhir.domain.ingest_compat import DECISION_ACTION

    entry = None
    causes: list[tuple[Action, str]] = []
    if current.version != wanted.version:
        entry = registry.lookup(stage, current.version, wanted.version)
        if entry is None:
            return (
                "blocked",
                "stage version changed without a registered compatibility decision",
                None,
            )
        decided = DECISION_ACTION[entry.decision]
        if decided is not None:
            causes.append((decided, f"registered {entry.decision}: {entry.reason}"))
    # A stage decision covers the stage contract, not the Graphiti build that feeds it.
    if stage == "graphiti" and source.graphiti_version != target.graphiti_version:
        return "blocked", "Graphiti build changed; no decision covers a build change", entry
    if current.inputs_sha256 != wanted.inputs_sha256:
        causes.append((CHANGED_ACTION[stage], "external inputs changed"))
    if _upstream_requires_work(dependencies, actions, contained):
        causes.append((CHANGED_ACTION[stage], "an upstream stage requires work"))
    if not causes:
        return (
            "preserve",
            "matching contract, inputs, upstream stages, and recorded coverage",
            entry,
        )
    action = max((cause[0] for cause in causes), key=_ACTION_WEIGHT.__getitem__)
    # Contained only when the reviewed migration is the sole reason this stage has work.
    decision_only = (
        entry is not None
        and DECISION_ACTION[entry.decision] is not None
        and len(causes) == 1
    )
    if decision_only and not entry.propagates and action != "blocked":
        contained.add(stage)
    return action, "; ".join(reason for _, reason in causes), entry
