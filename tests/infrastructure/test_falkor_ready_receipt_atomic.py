"""Offline composition tests for READY + receipt as ONE FalkorDB command.

The native path composes the queue READY write and the twin receipt write into one
``FalkorCommandPlan`` command. These tests pin the single dispatch, the guard vetoes, the
postcondition abort mapping and that unrelated failures pass through unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.episode_lifecycle_core import _READY_TWIN_READ_CYPHER_NATIVE
from menhir.infrastructure.falkor import NamespaceFenceLocks
from menhir.infrastructure.publish_fence import (
    _RECHECK_CYPHER_NATIVE,
    FenceLost,
)

D = "a" * 64
E = "b" * 64


class ResponseError(Exception):
    """Stands in for the driver error name the abort classification checks."""


class _Boom(RuntimeError):
    pass


class _FakeNativeStore:
    cypher_engine = "falkor"

    def __init__(self, *, twin_rows: list[dict[str, Any]] | None = None) -> None:
        self.fence_locks = NamespaceFenceLocks()
        self.twin_rows = (
            [{"pending_capture_id": "cap", "no_marker": True}] if twin_rows is None else twin_rows
        )
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.composed_calls: list[tuple[str, dict[str, Any]]] = []
        self.composed_rows: list[dict[str, Any]] = [
            {"veto": None, "mx_s0": 1, "mx_s1": 1}
        ]
        self.composed_error: Exception | None = None

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.calls.append((query, params))
        if "UNION ALL" in query or "$mx_p0" in query:
            return self._composed(query, params)
        if query == _RECHECK_CYPHER_NATIVE:
            return [{
                "q_found": True, "node_key": "ns", "state": "ENRICHING", "owner": "w",
                "instant_ok": True, "no_marker": True, "epoch": 0, "erasing_ops": 0,
                "resolved": None, "reserved": [],
            }]
        if query == _READY_TWIN_READ_CYPHER_NATIVE:
            return [dict(row) for row in self.twin_rows]
        if "AS node_key" in query:
            return [{"node_key": "ns"}]
        return self._composed(query, params)

    def _composed(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.composed_calls.append((query, params))
        if self.composed_error is not None:
            raise self.composed_error
        return [dict(row) for row in self.composed_rows]

def _fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "outcome": "complete", "unavailable_reason": None, "observation_sha256": D,
        "observation_schema_id": "graphiti-observation_1", "effective_inputs_sha256": E,
        "finalize_universe_sha256": E, "source_revision_sha256": D,
        "stage_contract_version": "c1", "graphiti_build": "g", "model_identities": ["m"],
        "model_contract_sha256": D, "prompt_bundle_sha256": D, "menhir_build": "1",
        "candidate_scope": "graphiti-job", "output_sha256": E,
    }
    base.update(over)
    return base


def _repo(store: _FakeNativeStore) -> EpisodeLifecycleRepository:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = store
    return repo


def _ready(repo: EpisodeLifecycleRepository) -> str:
    return repo.mark_episode_ready_with_receipt(
        "q1", worker_id="w", claim_started_at="2026-01-01T00:00:00Z", twin_uuid="t1",
        namespace="ns", gate_epoch=0, capture_id="cap", receipt_fields=_fields(),
        resolved_episode_uuid="t1", nodes_touched=1, edges_touched=2,
    )


def test_ready_and_receipt_are_one_composed_execute_call() -> None:
    store = _FakeNativeStore()
    assert _ready(_repo(store)) == "ready"
    assert len(store.composed_calls) == 1
    query, params = store.composed_calls[0]
    assert "SET n.processing_state = 'READY'" in query
    assert "SET t.ingest_graphiti_replay_outcome = $mx_p1.replay_outcome" in query
    assert params["mx_p0"]["episode_uuid"] == "q1"
    assert params["mx_p1"]["twin_uuid"] == "t1"
    assert params["mx_p1"]["replay_outcome"] == "complete"
    assert "RETURN CASE WHEN count(t) = 0 THEN 'twin_missing'" in query
    assert "WHEN count(_em) > 0 THEN 'twin_erasure_marker' END AS veto" in query


@pytest.mark.parametrize("veto", ["twin_missing", "twin_erasure_marker"])
def test_a_guard_veto_raises_fence_lost_with_its_reason(veto: str) -> None:
    store = _FakeNativeStore()
    store.composed_rows = [{"veto": veto, "mx_s0": 0, "mx_s1": 0}]
    with pytest.raises(FenceLost) as caught:
        _ready(_repo(store))
    assert caught.value.reason == veto


def test_a_postcondition_abort_maps_to_not_owner() -> None:
    store = _FakeNativeStore()
    store.composed_error = ResponseError("ArgumentError: step argument to range() can't be 0")
    assert _ready(_repo(store)) == "not_owner"


def test_an_unrelated_error_passes_through_unchanged() -> None:
    store = _FakeNativeStore()
    boom = _Boom("division by zero")
    store.composed_error = boom
    with pytest.raises(_Boom) as caught:
        _ready(_repo(store))
    assert caught.value is boom
