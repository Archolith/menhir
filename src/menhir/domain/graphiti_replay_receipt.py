"""Versioned contract and offline reuse checks for coupled Graphiti observations."""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated, Any, Callable, Literal, Mapping

from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from menhir.domain.ingest_manifest import Count, Digest, ManifestModel

GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION = 1

# An opaque reference, never a prompt, payload, credential or locator: short, with no
# whitespace, path separator, key=value form or JSON structure.
Identifier = Annotated[
    str,
    StringConstraints(
        min_length=1, max_length=128, pattern=r'^[^\s/\\="\[\]{},]+$'
    ),
]


class _ReplayModel(ManifestModel):
    model_config = ConfigDict(frozen=True)


class ReplaySource(_ReplayModel):
    namespace: Identifier
    episode_id: Identifier
    source_revision_sha256: Digest
    causal_scope: Identifier
    causal_position: Count


class GraphitiReplayContract(_ReplayModel):
    stage_contract_version: Identifier
    graphiti_build: Identifier
    model_identities: tuple[Identifier, ...] = Field(min_length=1)
    model_contract_sha256: Digest
    prompt_bundle_sha256: Digest

    @field_validator("model_identities", mode="before")
    @classmethod
    def _accept_json_list_without_duplicates(cls, value: object) -> object:
        if isinstance(value, list):
            value = tuple(value)
        if (
            isinstance(value, tuple)
            and all(isinstance(item, str) for item in value)
            and len(set(value)) != len(value)
        ):
            raise ValueError("model identities must be unique")
        return value


class ReplayDependencies(_ReplayModel):
    effective_inputs_sha256: Digest
    causal_prefix_sha256: Digest
    candidate_scope: Identifier
    candidate_universe_sha256: Digest


class ObservationReference(_ReplayModel):
    schema_id: Identifier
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
    menhir_build: Identifier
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
    observation_schema_id: Identifier
    # Includes the source and relevant dependency evidence, permissions, and lifecycle vetoes.
    evidence_access: Literal["allowed", "erased", "denied", "unknown"]


class ReplayBlocked(ValueError):
    """The receipt cannot supply an observation under the current state."""


def load_graphiti_observation(
    receipt: GraphitiReplayReceipt,
    *,
    read_current: Callable[[], CurrentReplayState],
    read_artifact: Callable[[ReplaySource, ObservationReference], bytes | None],
    adapters: Mapping[str, TypeAdapter[Any]],
) -> Any:
    """Load a typed, content-addressed observation after checking the current replay state."""
    try:
        current = read_current()
    except Exception:
        raise ReplayBlocked("current replay state is unavailable") from None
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

    adapter = adapters.get(current.observation_schema_id)
    if adapter is None:
        raise ReplayBlocked("no adapter registered for the observation schema")

    try:
        artifact = read_artifact(current.source, result.observation)
    except Exception:
        raise ReplayBlocked("observation artifact lookup failed") from None
    if artifact is None:
        raise ReplayBlocked("observation artifact is unavailable")
    if not isinstance(artifact, bytes):
        raise ReplayBlocked("observation artifact is not bytes")
    if sha256(artifact).hexdigest() != result.observation.sha256:
        raise ReplayBlocked("observation digest does not match")
    try:
        observation = adapter.validate_json(artifact, strict=True)
    except ValidationError:
        raise ReplayBlocked("observation does not match its typed schema") from None

    try:
        latest = read_current()
    except Exception:
        raise ReplayBlocked("current replay state is unavailable") from None
    if latest != current:
        raise ReplayBlocked("replay state changed during observation lookup")
    return observation
