"""B8: pin scalar projection identity across the default silo storage spellings.

The digests were calculated independently from the ordered UTF-8 JSON bytes
of the pre-cutover fixture, not by calling a Menhir hash helper. Only positive
known assertion scopes are included; this is not a witness or binding policy.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from menhir.domain.projection import ProjectionMaterialization, ProjectionTarget, evaluate_projection
from menhir.infrastructure.realization_coverage_repository import ScalarStateProjectionHashSource
from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION, scalar_projection_target
from menhir.services.scalar_projection_hash import scalar_projection_absent_hash, scalar_projection_present_hash

_DEFAULT_PRESENT = "a7111564f2d618fca689e60cf79253c628aca0e5285d32226fc48c6f76979c73"
_DEFAULT_ABSENT = "3298670a615194f1268c715b11941200ee8e079474d8c8f6ec02f7c84f1a0c69"
_NAMED_PRESENT = "83e7c11ee182c3d37b278e509c802bbdbfdedcced1425e1f5eeb2c6b4c3ea74b"
_NAMED_ABSENT = "1e880514ece183bfd61233bad84271016649571483261ca9b2a50d453237acfa"
_NULL_SCOPE_ABSENT = "42e2f267c2565f1ebce6e4642d719956926bf31efa756e41de9badbfe41a21ae"

_SCOPES = [
    pytest.param("default", "default", ["default", ""], _DEFAULT_PRESENT, _DEFAULT_ABSENT, id="legacy-default"),
    pytest.param("", "default", ["default", ""], _DEFAULT_PRESENT, _DEFAULT_ABSENT, id="stored-empty"),
    pytest.param("Fixture-Team", "Fixture-Team", ["Fixture-Team"], _NAMED_PRESENT, _NAMED_ABSENT, id="named"),
]


def _assertions(stored_scope: str) -> list[dict[str, object]]:
    # Each parameter declares a known fixture scope; missing ownership is not a default case.
    shared = {
        "namespace": stored_scope,
        "subject_uuid": "fixture-entity",
        "subject_display": "Fixture entity",
        "attribute": "owned",
        "scope": "",
        "value_kind": "number",
        "unit": "count",
        "absolute_semantics": "ordinary",
    }
    return [
        {
            **shared, "assertion_id": "fixture-anchor", "operation": "absolute", "value": 180,
            "valid_at": "2026-01-02T00:00:00+00:00", "learned_at": "2026-01-02T00:00:00+00:00",
            "evidence_tier": "user", "episode_uuid": "fixture-ep-anchor",
        },
        {
            **shared, "assertion_id": "fixture-delta", "operation": "delta", "value": 3,
            "valid_at": "2026-01-03T00:00:00+00:00", "learned_at": "2026-01-03T00:00:00+00:00",
            "evidence_tier": "trusted_tool", "episode_uuid": "fixture-ep-delta",
        },
    ]


class _InstalledStateRecorder:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(self, query: str, params: dict[str, object]) -> list[dict[str, object]]:
        self.calls.append((query, params))
        return self.rows


@pytest.mark.unit
@pytest.mark.parametrize("target_present", [True, False], ids=["in-lifecycle", "outside-lifecycle"])
@pytest.mark.parametrize(("stored_scope", "logical", "bindings", "present", "absent"), _SCOPES)
def test_scalar_projection_folds_and_readback_match_frozen_hashes(
    stored_scope: str, logical: str, bindings: list[str], present: str, absent: str, target_present: bool,
) -> None:
    assertions = _assertions(stored_scope)
    target = scalar_projection_target(assertions[0])
    assert target == ProjectionTarget(
        subject_id="fixture-entity", key=("owned", "", "number", "count"), namespace=logical,
    )
    [outcome] = evaluate_projection(
        SCALAR_STATE_PROJECTION, list(reversed(assertions)), as_of=datetime(2026, 1, 4, tzinfo=timezone.utc),
    )
    assert isinstance(outcome, ProjectionMaterialization)
    assert outcome.target == target
    state = outcome.payload
    assert state.value == 183
    assert scalar_projection_present_hash(
        SCALAR_STATE_PROJECTION, target,
        value=state.value, valid_at=state.valid_at, contributor_ids=state.contributor_ids,
        effective_tier=state.effective_tier, episode_uuids=state.episode_uuids,
    ) == present
    assert scalar_projection_absent_hash(SCALAR_STATE_PROJECTION, target) == absent

    # A normal installed scalar has string value/time and can return lists in a different order.
    # Row existence, not lifecycle membership, determines physical absence.
    # The recorder verifies current query bindings, not backend behavior on unexpected ownership.
    installed = [{
        "value": "183", "valid_at": "2026-01-03T00:00:00Z[UTC]",
        "scalar_contributors": ["fixture-delta", "fixture-anchor"],
        "scalar_effective_tier": "trusted_tool",
        "episode_uuids": ["fixture-ep-delta", "fixture-ep-anchor"],
    }]
    for rows, golden in ((installed, present), ([], absent)):
        recorder = _InstalledStateRecorder(rows)
        assert ScalarStateProjectionHashSource(recorder).current_projection_hash(
            definition=SCALAR_STATE_PROJECTION, target=target, target_present=target_present,
        ) == golden
        [(query, params)] = recorder.calls
        assert "coalesce(n.view_current, true)" in query
        assert "$tenant_namespaces" in query
        assert params == {
            "subject_uuid": "fixture-entity", "attribute": "owned", "scope": "",
            "value_kind": "number", "unit": "count", "tenant_namespaces": bindings,
        }


@pytest.mark.unit
def test_absent_null_scope_target_is_not_absent_default_target() -> None:
    # This explicitly constructs a generic nullable target to pin hash bytes.
    # It does not classify an assertion with null ownership or query the graph.
    target = ProjectionTarget(subject_id="fixture-entity", key=("owned", "", "number", "count"), namespace=None)
    assert scalar_projection_absent_hash(SCALAR_STATE_PROJECTION, target) == _NULL_SCOPE_ABSENT
    assert _NULL_SCOPE_ABSENT != _DEFAULT_ABSENT
