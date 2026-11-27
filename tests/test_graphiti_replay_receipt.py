"""Offline replay receipt contract for ADR 0011."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from menhir.domain.graphiti_replay_receipt import (
    CurrentReplayState,
    GraphitiReplayContract,
    GraphitiReplayReceipt,
    ObservationReference,
    ReplayBlocked,
    ReplayDependencies,
    ReplaySource,
    load_graphiti_observation,
)


class SyntheticObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resolved_ids: list[str]


ADAPTER = TypeAdapter(SyntheticObservation)


@pytest.fixture
def receipt_and_state():
    artifact = b'{"resolved_ids":["synthetic-entity"]}'
    source = ReplaySource(
        namespace="pilot-a",
        episode_id="episode-1",
        source_revision_sha256="a" * 64,
        causal_scope="generation-1",
        causal_position=7,
    )
    contract = GraphitiReplayContract(
        stage_contract_version="combined-v1",
        graphiti_build="0.31.2.post3",
        model_identities=("synthetic-extraction", "synthetic-resolution"),
        model_contract_sha256="b" * 64,
        prompt_bundle_sha256="c" * 64,
    )
    dependencies = ReplayDependencies(
        effective_inputs_sha256="d" * 64,
        causal_prefix_sha256="e" * 64,
        candidate_scope="pilot-a:resolution-index",
        candidate_universe_sha256="f" * 64,
    )
    ref = ObservationReference(
        schema_id="synthetic.v1", sha256=sha256(artifact).hexdigest()
    )
    receipt = GraphitiReplayReceipt(
        receipt_schema_version=1,
        source=source,
        menhir_build="test-build",
        contract=contract,
        result={
            "outcome": "complete",
            "dependencies": dependencies,
            "observation": ref,
        },
    )
    current = CurrentReplayState(
        source=source,
        contract=contract,
        dependencies=dependencies,
        observation_schema_id=ref.schema_id,
        evidence_access="allowed",
    )
    return receipt, current, artifact


def test_saved_receipt_loads_typed_observation_from_same_scope(receipt_and_state):
    receipt, current, artifact = receipt_and_state
    restored = GraphitiReplayReceipt.model_validate_json(receipt.model_dump_json())
    state = Mock(return_value=current)
    storage = Mock(return_value=artifact)

    result = load_graphiti_observation(
        restored, read_current=state, read_artifact=storage, adapter=ADAPTER
    )

    assert result.resolved_ids == ["synthetic-entity"]
    storage.assert_called_once_with(current.source, restored.result.observation)
    assert state.call_count == 2


def test_valid_empty_outcome_loads_explicit_empty_observation(receipt_and_state):
    receipt, current, _ = receipt_and_state
    artifact = b'{"resolved_ids":[]}'
    saved = receipt.model_dump(mode="json")
    saved["result"]["outcome"] = "no_output"
    saved["result"]["observation"]["sha256"] = sha256(artifact).hexdigest()
    empty = GraphitiReplayReceipt.model_validate_json(json.dumps(saved))

    assert (
        load_graphiti_observation(
            empty,
            read_current=lambda: current,
            read_artifact=lambda *_: artifact,
            adapter=ADAPTER,
        ).resolved_ids
        == []
    )


@pytest.mark.parametrize("status", ["erased", "denied", "unknown"])
def test_unverified_evidence_access_never_loads_artifact(receipt_and_state, status):
    receipt, current, _ = receipt_and_state
    storage = Mock()
    withheld = current.model_copy(update={"evidence_access": status})
    with pytest.raises(ReplayBlocked, match=f"evidence access is {status}"):
        load_graphiti_observation(
            receipt,
            read_current=lambda: withheld,
            read_artifact=storage,
            adapter=ADAPTER,
        )
    storage.assert_not_called()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("source", "namespace", "another-namespace"),
        ("source", "source_revision_sha256", "0" * 64),
        ("source", "causal_position", 8),
        ("dependencies", "causal_prefix_sha256", "0" * 64),
        ("dependencies", "candidate_universe_sha256", "0" * 64),
        ("dependencies", "candidate_scope", "another-candidate-index"),
        ("dependencies", "effective_inputs_sha256", "0" * 64),
        ("contract", "graphiti_build", "other-fork"),
        ("contract", "prompt_bundle_sha256", "0" * 64),
    ],
)
def test_changed_state_never_loads_artifact(receipt_and_state, section, field, value):
    receipt, current, _ = receipt_and_state
    original = getattr(current, section)
    changed = current.model_copy(
        update={section: original.model_copy(update={field: value})}
    )
    storage = Mock()
    with pytest.raises(ReplayBlocked, match="changed"):
        load_graphiti_observation(
            receipt,
            read_current=lambda: changed,
            read_artifact=storage,
            adapter=ADAPTER,
        )
    storage.assert_not_called()


def test_erasure_during_lookup_blocks_returning_loaded_payload(receipt_and_state):
    receipt, current, artifact = receipt_and_state
    state = Mock(
        side_effect=[current, current.model_copy(update={"evidence_access": "erased"})]
    )
    with pytest.raises(ReplayBlocked, match="state changed"):
        load_graphiti_observation(
            receipt,
            read_current=state,
            read_artifact=lambda *_: artifact,
            adapter=ADAPTER,
        )


def test_changed_observation_schema_never_loads_artifact(receipt_and_state):
    receipt, current, _ = receipt_and_state
    changed = current.model_copy(update={"observation_schema_id": "synthetic.v2"})
    storage = Mock()
    with pytest.raises(ReplayBlocked, match="observation schema changed"):
        load_graphiti_observation(
            receipt,
            read_current=lambda: changed,
            read_artifact=storage,
            adapter=ADAPTER,
        )
    storage.assert_not_called()


@pytest.mark.parametrize(
    ("artifact", "reason"), [(None, "unavailable"), (b"{}", "digest")]
)
def test_missing_or_tampered_artifact_blocks_reuse(receipt_and_state, artifact, reason):
    receipt, current, _ = receipt_and_state
    with pytest.raises(ReplayBlocked, match=reason):
        load_graphiti_observation(
            receipt,
            read_current=lambda: current,
            read_artifact=lambda *_: artifact,
            adapter=ADAPTER,
        )


def test_matching_digest_does_not_bypass_typed_validation(receipt_and_state):
    receipt, current, _ = receipt_and_state
    artifact = b'{"resolved_ids":[42]}'
    saved = receipt.model_dump(mode="json")
    saved["result"]["observation"]["sha256"] = sha256(artifact).hexdigest()
    malformed = GraphitiReplayReceipt.model_validate_json(json.dumps(saved))
    with pytest.raises(ReplayBlocked, match="typed schema"):
        load_graphiti_observation(
            malformed,
            read_current=lambda: current,
            read_artifact=lambda *_: artifact,
            adapter=ADAPTER,
        )


@pytest.mark.parametrize("outcome", ["failed", "unavailable", "no_output", "complete"])
def test_receipt_shape_requires_reference_only_for_reusable_outcomes(
    receipt_and_state, outcome
):
    receipt, current, _ = receipt_and_state
    data = receipt.model_dump(mode="json")
    if outcome in {"failed", "unavailable"}:
        bad = {**data, "result": {**data["result"], "outcome": outcome}}
        blocked = GraphitiReplayReceipt.model_validate_json(
            json.dumps({**data, "result": {"outcome": outcome}})
        )
        storage = Mock()
        with pytest.raises(ReplayBlocked, match=outcome):
            load_graphiti_observation(
                blocked,
                read_current=lambda: current,
                read_artifact=storage,
                adapter=ADAPTER,
            )
        storage.assert_not_called()
    else:
        bad = {**data, "result": {"outcome": outcome}}
    with pytest.raises(ValidationError):
        GraphitiReplayReceipt.model_validate_json(json.dumps(bad))


@pytest.mark.parametrize("version", [True, 2, "1"])
def test_unknown_or_ambiguous_schema_version_is_rejected(receipt_and_state, version):
    receipt, _, _ = receipt_and_state
    data = receipt.model_dump(mode="json")
    data["receipt_schema_version"] = version
    with pytest.raises(ValidationError):
        GraphitiReplayReceipt.model_validate_json(json.dumps(data))


def test_generated_json_schema_matches_model():
    path = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "graphiti-replay-receipt.schema.json"
    )
    assert (
        json.loads(path.read_text(encoding="utf-8"))
        == GraphitiReplayReceipt.model_json_schema()
    )
