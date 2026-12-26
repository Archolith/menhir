"""Offline guard: prior-version retirement never touches a reread-blocked message's rows.

Each of the four retirement statements must collect the reread-blocked turn ids among
``$turn_ids`` before its retirement match and filter those turns out of what it retires.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import pytest

from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorReversionRepository
from menhir.infrastructure.falkor_backend.turn_evidence import (
    retire_prior_version_occurrences_falkor,
)
from menhir.infrastructure.reversion_repository import PerceptionReversionRepository
from menhir.infrastructure.turn_evidence_repository_occurrences import (
    TurnEvidenceOccurrencesMixin,
)

pytestmark = pytest.mark.unit

_COLLECT_START = "OPTIONAL MATCH (bt:TurnEvidence)"
_COLLECT_WHERE = "WHERE bt.turn_id IN $turn_ids AND bt.claim_reread_blocked = true"
_COLLECT_END = "collect(bt.turn_id) AS blocked_turns"
_RETIRE_MATCH = "OPTIONAL MATCH (h:TypedAssertionHead)"
_BLOCKED_FILTER = "NOT (a.episode_uuid IN blocked_turns)"
_RETIRE_SET = "SET a.superseded"
_ROW = {"retired": 1, "subjects": ["s-1"], "fence_ok": True}


class _Recorder:
    """Tiny graph double: records each execute() call and returns one plausible row."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return [dict(row) for row in self._rows]


class _OccurrenceRetireRepo(TurnEvidenceOccurrencesMixin):
    def __init__(self, neo4j: _Recorder) -> None:
        self._neo4j = neo4j


def _capture(call: Callable[[_Recorder], object]) -> tuple[object, str, dict[str, Any]]:
    recorder = _Recorder([_ROW])
    result = call(recorder)
    assert len(recorder.calls) == 1
    query, params = recorder.calls[0]
    return result, query, params


def _assert_retires_except_reread_blocked(query: str, params: dict[str, Any]) -> None:
    collect_at = query.index(_COLLECT_START)
    collect_end = query.index(_COLLECT_END, collect_at) + len(_COLLECT_END)
    assert _COLLECT_WHERE in query[collect_at:collect_end]
    match_at = query.index(_RETIRE_MATCH, collect_end)
    set_at = query.index(_RETIRE_SET, match_at)
    filter_at = query.index(_BLOCKED_FILTER, match_at)
    assert filter_at < set_at
    assert params.get("turn_ids") == ["t1"]
    for line in query[collect_end:set_at].splitlines():
        if re.search(r"\bWITH\b", line):
            assert "blocked_turns" in line, line


def test_neo4j_reversion_retire_excludes_reread_blocked_turns() -> None:
    result, query, params = _capture(
        lambda rec: PerceptionReversionRepository(rec).retire_scalar_prior_version(
            "ns", ["t1"], perceiver_rank=2, perceiver_version="v1.1", keep_ids=["keep-1"]
        )
    )
    assert result == {"retired": 1, "subjects": ["s-1"]}
    _assert_retires_except_reread_blocked(query, params)


def test_falkor_reversion_retire_excludes_reread_blocked_turns() -> None:
    result, query, params = _capture(
        lambda rec: FalkorReversionRepository(rec).retire_scalar_prior_version(
            "ns", ["t1"], perceiver_rank=2, perceiver_version="v1.1", keep_ids=["keep-1"]
        )
    )
    assert result == {"retired": 1, "subjects": ["s-1"]}
    _assert_retires_except_reread_blocked(query, params)


def test_neo4j_occurrence_retire_excludes_reread_blocked_turns() -> None:
    result, query, params = _capture(
        lambda rec: _OccurrenceRetireRepo(rec).retire_prior_version_occurrences(
            "ns",
            ["t1"],
            perceiver_version="v1.1",
            run_id="run-1",
            incarnation="inc-1",
            epoch=7,
            keep_ids=["keep-1"],
            promote_ids=["promote-1"],
        )
    )
    assert result == ["s-1"]
    _assert_retires_except_reread_blocked(query, params)


def test_falkor_occurrence_retire_excludes_reread_blocked_turns() -> None:
    result, query, params = _capture(
        lambda rec: retire_prior_version_occurrences_falkor(
            rec,
            namespace="ns",
            turn_ids=["t1"],
            perceiver_version="v1.1",
            run_id="run-1",
            incarnation="inc-1",
            epoch=7,
            keep_ids=["keep-1"],
            promote_ids=["promote-1"],
        )
    )
    assert result == [_ROW]
    _assert_retires_except_reread_blocked(query, params)
