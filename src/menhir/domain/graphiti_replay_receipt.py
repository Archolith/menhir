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
    #: The ``add_episode`` section's universe digest (written by the publish).
    candidate_universe_sha256: Digest
    #: The finalization section's universe digest (written by the READY transaction).
    finalize_universe_sha256: Digest | None = None


class ObservationReference(_ReplayModel):
    schema_id: Identifier
    sha256: Digest


class ReusableOutcome(_ReplayModel):
    outcome: Literal["complete", "no_output"]
    dependencies: ReplayDependencies
    observation: ObservationReference
    #: Digest of what the job wrote (uuids and counts); kept on the twin, never in the payload.
    output_sha256: Digest | None = None


class BlockedOutcome(_ReplayModel):
    outcome: Literal["failed", "unavailable"]
    reason: Identifier | None = None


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


# --------------------------------------------------------------------------- twin and split loading

#: Prefix of every receipt property on the twin ``:Episodic`` node.
TWIN_PREFIX = "ingest_graphiti_"
#: Written by the READY transaction for every receipt, reusable or not.
CONTEXT_TWIN_FIELDS = (
    "source_revision_sha256",
    "stage_contract_version",
    "graphiti_build",
    "model_identities",
    "model_contract_sha256",
    "prompt_bundle_sha256",
    "menhir_build",
    "candidate_scope",
    # Reference receipts only (a replay target): the source store and twin the digest points at.
    "observation_store_id",
    "replayed_from",
    # Migration targets (full receipts): the source twin this snapshot was migrated from.
    "migrated_from",
)
#: Written only when the receipt is reusable (null otherwise).
REUSABLE_TWIN_FIELDS = (
    "observation_sha256",
    "observation_schema_id",
    "effective_inputs_sha256",
    "finalize_universe_sha256",
    "output_sha256",
)
PENDING_FINALIZE = "pending_finalize"
FINALIZE_INTERRUPTED = "finalize_interrupted"


def receipt_from_twin(row: Mapping[str, Any]) -> GraphitiReplayReceipt:
    """Rebuild the receipt from a twin row.

    ``row`` holds the twin's ``ingest_graphiti_*`` properties plus ``namespace`` (the fence key)
    and ``episode_id`` (the queue uuid). Raises ``ReplayBlocked`` when the twin has no complete
    receipt (a ``pending_finalize`` twin, or one from a build that did not write it).
    """

    def field(name: str) -> Any:
        return row.get(TWIN_PREFIX + name)

    outcome = field("replay_outcome")
    try:
        source = ReplaySource(
            namespace=row.get("namespace"),
            episode_id=row.get("episode_id"),
            source_revision_sha256=field("source_revision_sha256"),
            causal_scope=row.get("namespace"),
            causal_position=field("publish_seq"),
        )
        contract = GraphitiReplayContract(
            stage_contract_version=field("stage_contract_version"),
            graphiti_build=field("graphiti_build"),
            model_identities=list(field("model_identities") or ()),
            model_contract_sha256=field("model_contract_sha256"),
            prompt_bundle_sha256=field("prompt_bundle_sha256"),
        )
        result: dict[str, Any]
        if outcome in ("complete", "no_output"):
            result = {
                "outcome": outcome,
                "dependencies": {
                    "effective_inputs_sha256": field("effective_inputs_sha256"),
                    "causal_prefix_sha256": field("causal_prefix_sha256"),
                    "candidate_scope": field("candidate_scope"),
                    "candidate_universe_sha256": field("universe_sha256"),
                    "finalize_universe_sha256": field("finalize_universe_sha256"),
                },
                "observation": {
                    "schema_id": field("observation_schema_id"),
                    "sha256": field("observation_sha256"),
                },
                "output_sha256": field("output_sha256"),
            }
        else:
            result = {"outcome": outcome, "reason": field("replay_reason")}
        return GraphitiReplayReceipt(
            receipt_schema_version=field("receipt_schema_version"),
            source=source,
            menhir_build=field("menhir_build"),
            contract=contract,
            result=result,
        )
    except ValidationError:
        raise ReplayBlocked(
            f"twin has no complete receipt (outcome {outcome}, reason {field('replay_reason')})"
        ) from None


class PreExecutionState(_ReplayModel):
    """What can be known before the target runs: no candidate universe exists yet."""

    source: ReplaySource
    contract: GraphitiReplayContract
    effective_inputs_sha256: Digest
    #: The causal prefix the replay expects (the source's recorded one).
    causal_prefix_sha256: Digest
    observation_schema_id: Identifier
    evidence_access: Literal["allowed", "erased", "denied", "unknown"]


class ObservedUniverse(_ReplayModel):
    """What a running replay observed for one section."""

    candidate_scope: Identifier
    universe_sha256: Digest
    #: The prefix Graphiti actually used; ``add_episode`` only.
    causal_prefix_sha256: Digest | None = None


def authorize_observation(
    receipt: GraphitiReplayReceipt,
    read_current_pre: Callable[[], PreExecutionState],
    read_artifact: Callable[[ReplaySource, ObservationReference], bytes | None],
    adapters: Mapping[str, TypeAdapter[Any]],
) -> Any:
    """Check source, contract, evidence access, effective inputs and the expected causal prefix,
    then read, verify and parse the artifact. ``read_artifact`` returns decompressed canonical
    bytes. The candidate universe is checked later by ``verify_candidate_universe``."""
    try:
        current = read_current_pre()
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
    if result.dependencies.effective_inputs_sha256 != current.effective_inputs_sha256:
        raise ReplayBlocked("effective inputs changed")
    if result.dependencies.causal_prefix_sha256 != current.causal_prefix_sha256:
        raise ReplayBlocked("causal prefix changed")
    return _read_verified_observation(receipt, current, read_current_pre, read_artifact, adapters)


def _read_verified_observation(
    receipt: GraphitiReplayReceipt,
    current: PreExecutionState,
    read_current_pre: Callable[[], PreExecutionState],
    read_artifact: Callable[[ReplaySource, ObservationReference], bytes | None],
    adapters: Mapping[str, TypeAdapter[Any]],
) -> Any:
    """Schema, adapter, read, digest and parse; then re-read the state, which must not move."""
    result = receipt.result
    assert isinstance(result, ReusableOutcome)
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
        latest = read_current_pre()
    except Exception:
        raise ReplayBlocked("current replay state is unavailable") from None
    if latest != current:
        raise ReplayBlocked("replay state changed during observation lookup")
    return observation


#: Contract fields a migration answers by running the current code and paying for what no
#: longer matches. A difference marks the code as changed; it never refuses.
MIGRATION_PAID_CONTRACT_FIELDS = (
    "graphiti_build",
    "prompt_bundle_sha256",
    "model_identities",
    "model_contract_sha256",
)


def authorize_migration(
    receipt: GraphitiReplayReceipt,
    read_current_pre: Callable[[], PreExecutionState],
    read_artifact: Callable[[ReplaySource, ObservationReference], bytes | None],
    adapters: Mapping[str, TypeAdapter[Any]],
) -> tuple[Any, tuple[str, ...]]:
    """The migrate gate (ADR 0011 amendment, gate table): ``(observation, changed fields)``.

    Refuses on evidence access, a blocked outcome, the source identity, revision or causal
    position, the stage contract, and the observation's schema, adapter, digest or parse.
    Build, prompt bundle, model and effective-input differences are returned, not refused: the
    migration runs the current code and pays for each request that no longer matches. The
    causal prefix is not compared; publish order and the verification points replace it.
    """
    try:
        current = read_current_pre()
    except Exception:
        raise ReplayBlocked("current replay state is unavailable") from None
    if current.evidence_access != "allowed":
        raise ReplayBlocked(f"evidence access is {current.evidence_access}")
    result = receipt.result
    if not isinstance(result, ReusableOutcome):
        raise ReplayBlocked(f"receipt outcome is {result.outcome}")
    if receipt.source != current.source:
        raise ReplayBlocked("source identity, revision, or causal position changed")
    if receipt.contract.stage_contract_version != current.contract.stage_contract_version:
        raise ReplayBlocked("stage contract changed; no registered migration declares it compatible")
    changed = [
        name for name in MIGRATION_PAID_CONTRACT_FIELDS
        if getattr(receipt.contract, name) != getattr(current.contract, name)
    ]
    if result.dependencies.effective_inputs_sha256 != current.effective_inputs_sha256:
        changed.append("effective_inputs_sha256")
    observation = _read_verified_observation(
        receipt, current, read_current_pre, read_artifact, adapters
    )
    return observation, tuple(changed)


def verify_candidate_universe(
    receipt: GraphitiReplayReceipt,
    capture: ObservedUniverse,
    section: Literal["add_episode", "finalize"],
) -> None:
    """Compare one section of the running replay's universe with the receipt's. Raises
    ``ReplayBlocked`` on any difference. For ``add_episode`` the causal prefix actually used is
    compared as well."""
    result = receipt.result
    if not isinstance(result, ReusableOutcome):
        raise ReplayBlocked(f"receipt outcome is {result.outcome}")
    deps = result.dependencies
    if capture.candidate_scope != deps.candidate_scope:
        raise ReplayBlocked("candidate scope changed")
    if section == "add_episode":
        expected = deps.candidate_universe_sha256
        if capture.causal_prefix_sha256 != deps.causal_prefix_sha256:
            raise ReplayBlocked("causal prefix actually used changed")
    elif section == "finalize":
        expected = deps.finalize_universe_sha256
        if expected is None:
            raise ReplayBlocked("receipt has no finalization universe")
    else:
        raise ReplayBlocked(f"unknown section {section}")
    if capture.universe_sha256 != expected:
        raise ReplayBlocked(f"{section} candidate universe changed")
