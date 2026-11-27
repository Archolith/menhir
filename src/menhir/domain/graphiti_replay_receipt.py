"""Versioned contract and offline reuse checks for coupled Graphiti observations."""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated, Callable, Literal, TypeVar

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from menhir.domain.ingest_manifest import Count, Digest, ManifestModel, NonEmpty

GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION = 1


class _ReplayModel(ManifestModel):
    model_config = ConfigDict(frozen=True)


class ReplaySource(_ReplayModel):
    namespace: NonEmpty
    episode_id: NonEmpty
    source_revision_sha256: Digest
    causal_scope: NonEmpty
    causal_position: Count


class GraphitiReplayContract(_ReplayModel):
    stage_contract_version: NonEmpty
    graphiti_build: NonEmpty
    model_identities: tuple[NonEmpty, ...] = Field(min_length=1)
    model_contract_sha256: Digest
    prompt_bundle_sha256: Digest


class ReplayDependencies(_ReplayModel):
    effective_inputs_sha256: Digest
    causal_prefix_sha256: Digest
    candidate_scope: NonEmpty
    candidate_universe_sha256: Digest


class ObservationReference(_ReplayModel):
    schema_id: NonEmpty
    sha256: Digest


class ReusableOutcome(_ReplayModel):
    outcome: Literal["complete", "no_output"]
    dependencies: ReplayDependencies
    observation: ObservationReference


class BlockedOutcome(_ReplayModel):
    outcome: Literal["failed", "unavailable"]


class GraphitiReplayReceipt(_ReplayModel):
    """An ADR 0011 record with no inline payload or storage locator."""

    model_config = ConfigDict(
        json_schema_extra={"$schema": "https://json-schema.org/draft/2020-12/schema"}
    )

    receipt_schema_version: Literal[1]
    source: ReplaySource
    menhir_build: NonEmpty
    contract: GraphitiReplayContract
    result: Annotated[ReusableOutcome | BlockedOutcome, Field(discriminator="outcome")]

    @field_validator("receipt_schema_version", mode="before")
    @classmethod
    def _require_integer_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("receipt schema version must be an integer")
        return value


class CurrentReplayState(_ReplayModel):
    """Independent state supplied by the authorized snapshot or replay coordinator."""

    source: ReplaySource
    contract: GraphitiReplayContract
    dependencies: ReplayDependencies
    observation_schema_id: NonEmpty
    # Includes the source and relevant dependency evidence, permissions, and lifecycle vetoes.
    evidence_access: Literal["allowed", "erased", "denied", "unknown"]


class ReplayBlocked(ValueError):
    """The receipt cannot supply an observation under the current state."""


_Observation = TypeVar("_Observation")


def load_graphiti_observation(
    receipt: GraphitiReplayReceipt,
    *,
    read_current: Callable[[], CurrentReplayState],
    read_artifact: Callable[[ReplaySource, ObservationReference], bytes | None],
    adapter: TypeAdapter[_Observation],
) -> _Observation:
    """Load a typed, content-addressed observation after checking the current replay state."""
    current = read_current()
    if current.evidence_access != "allowed":
        raise ReplayBlocked(f"evidence access is {current.evidence_access}")
    result = receipt.result
    if not isinstance(result, ReusableOutcome):
        raise ReplayBlocked(f"receipt outcome is {result.outcome}")
    if receipt.source != current.source:
        raise ReplayBlocked("source identity, revision, or causal position changed")
    if receipt.contract != current.contract:
        raise ReplayBlocked("Graphiti, model, or prompt contract changed")
    if result.dependencies != current.dependencies:
        raise ReplayBlocked("effective inputs or dependency state changed")
    if result.observation.schema_id != current.observation_schema_id:
        raise ReplayBlocked("observation schema changed")

    artifact = read_artifact(current.source, result.observation)
    if artifact is None:
        raise ReplayBlocked("observation artifact is unavailable")
    if sha256(artifact).hexdigest() != result.observation.sha256:
        raise ReplayBlocked("observation digest does not match")
    try:
        observation = adapter.validate_json(artifact, strict=True)
    except ValidationError:
        raise ReplayBlocked("observation does not match its typed schema") from None

    if read_current() != current:
        raise ReplayBlocked("replay state changed during observation lookup")
    return observation
