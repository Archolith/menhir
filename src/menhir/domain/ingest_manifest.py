"""File-only snapshot coverage and compatibility under ADR 0011."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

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


def plan(source: Snapshot | LegacySnapshot, target: Snapshot) -> dict[str, object]:
    """Classify candidate work at generation scope without approving a migration."""
    actions: dict[Stage, Action] = {}
    stages: dict[Stage, dict[str, str]] = {}
    for stage, dependencies in DEPENDENCIES.items():
        action, reason = _classify(source, target, stage, dependencies, actions)
        actions[stage] = action
        stages[stage] = {"action": action, "reason": reason}
    return {
        "target_generation": target.generation,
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
) -> tuple[Action, str]:
    wanted = target.stages.get(stage)
    if wanted is None:
        return "blocked", "target stage contract is unknown"
    if isinstance(source, LegacySnapshot):
        return "blocked", "legacy inventory lacks versioned stage receipts"
    if source.dataset_sha256 != target.dataset_sha256 or set(source.namespaces) != set(
        target.namespaces
    ):
        return "blocked", "dataset digest or namespace scope changed"
    if source.graph_schema_version != target.graph_schema_version:
        return (
            "blocked",
            "graph schema changed without a registered compatibility decision",
        )
    if source.receipt_inventory is not None and any(
        counts is None for counts in source.receipt_inventory.by_namespace.values()
    ):
        return (
            "blocked",
            "an active erasure withheld a namespace's receipt inventory",
        )
    if not wanted.enabled:
        return "disabled", "stage is disabled in the target"
    if any(
        actions[dependency] in {"blocked", "disabled"} for dependency in dependencies
    ):
        return "blocked", "an upstream stage is blocked or disabled"
    current = source.stages.get(stage)
    if current is None or not current.enabled or current.coverage is None:
        return "blocked", "source stage coverage is unknown or disabled"
    if current.coverage.expected == 0:
        return "blocked", "source stage coverage records no evaluated units"
    if not current.coverage.usable:
        return "blocked", "source stage coverage is incomplete"
    if (current.version, current.inputs_sha256) != (
        wanted.version,
        wanted.inputs_sha256,
    ):
        return CHANGED_ACTION[stage], "semantic version or external inputs changed"
    if stage == "graphiti" and source.graphiti_version != target.graphiti_version:
        return (
            "blocked",
            "Graphiti version changed without a stage compatibility decision",
        )
    if any(actions[dependency] != "preserve" for dependency in dependencies):
        return CHANGED_ACTION[stage], "an upstream stage requires work"
    return (
        "preserve",
        "matching contract, inputs, upstream stages, and recorded coverage",
    )
