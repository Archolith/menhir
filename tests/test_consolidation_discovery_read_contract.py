"""Report query/binding parity without running consolidation or a graph engine."""

from __future__ import annotations

import re
from typing import Any

import pytest

from menhir.domain.namespace import tenant_scope_cypher
from menhir.infrastructure.count_decision_repository import CountDecisionRepository
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    marker_native_match_cypher,
)
from menhir.infrastructure.falkor_backend.publication_and_counting import FalkorCountDecisionRepository
from menhir.infrastructure.falkor_backend.turn_evidence import FalkorTurnEvidenceRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

pytestmark = pytest.mark.unit

READ_REPOSITORIES = (TurnEvidenceRepository, FalkorTurnEvidenceRepository)
NEO_NULL_KEY = "\x00null"
FALKOR_NULL_KEY = "::nul::null"
LOGICAL_DISCOVERY = "CASE WHEN coalesce(t.namespace, '') IN ['', 'default'] THEN 'default' ELSE t.namespace END"
CURSOR_PARTITION = "coalesce(t.namespace, $null_key) AS ck"
SCOPED_EVIDENCE = "($tenant_namespaces IS NULL OR coalesce(t.namespace, t.group_id, '') IN $tenant_namespaces)"
EVIDENCE_ROW = {"uuid": "fixture-turn", "valid_at": "2026-12-17T12:00:00Z", "content": "blue shape"}
SCALAR_GATE = (
    "MATCH (s:ScalarConsolidationWatermark {group_id: ck}) WHERE s.perceiver_version = $spv "
    "AND s.cursor_at IS NOT NULL AND (t.recorded_at < s.cursor_at "
    "OR (t.recorded_at = s.cursor_at AND t.turn_id <= s.cursor_uuid))"
)
_FALKOR_COUNTING_KEY = re.compile(
    r"WITH (?:t|t, ns), CASE WHEN ck = '' THEN \$null_key ELSE ck END AS ck WHERE NOT \(.*?\]\) "
)


def _without_falkor_counting_key(query: str, backend: type, watermark: str | None) -> str:
    """Drop the one step only FalkorDB's counting reads have: some keys stop its server (#1787)."""
    query, found = _FALKOR_COUNTING_KEY.subn("", query)
    wanted = backend is FalkorTurnEvidenceRepository and watermark == "CountingConsolidationWatermark"
    assert found == int(wanted)
    return query


_WRAPPED_LEFT = re.compile(r"toString\((\w+\.\w+)\) (<=|<|>)")
_WRAPPED_RIGHT = re.compile(r"(<=|<|>) toString\((\w+\.\w+)\)")


def _without_falkor_text_comparison(query: str, backend: type, watermark: str | None) -> str:
    """Drop the toString() only FalkorDB needs: it misreads range comparisons on indexed text."""
    query, right = _WRAPPED_RIGHT.subn(r"\1 \2", query)
    query, left = _WRAPPED_LEFT.subn(r"\1 \2", query)
    cursor_read = watermark in ("ScalarConsolidationWatermark", "CountingConsolidationWatermark")
    assert (left + right > 0) == (backend is FalkorTurnEvidenceRepository and cursor_read)
    return query


class ReadTrace:
    """Capture a production read selector's statement and return a harmless stub row."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        query = " ".join(query.split())
        assert query.startswith("MATCH ")
        assert not re.search(r"\b(MERGE|CREATE|SET|DELETE|REMOVE|DROP|CALL)\b", query)
        self.calls.append((query, params))
        return self.rows


@pytest.mark.parametrize(("method", "kwargs", "watermark"), [
    ("list_dirty_evidence_namespaces", {}, "ConsolidationWatermark"),
    ("list_scalar_dirty_evidence_namespaces", {"perceiver_version": "scalar-v1"}, "ScalarConsolidationWatermark"),
    (
        "list_counting_dirty_evidence_namespaces",
        {"perceiver_version": "count-v1", "scalar_perceiver_version": "scalar-v1"},
        "CountingConsolidationWatermark",
    ),
])
def test_dirty_reads_keep_one_logical_projection_and_independent_cursors(method, kwargs, watermark) -> None:
    traces = []
    for backend, null_key in zip(READ_REPOSITORIES, (NEO_NULL_KEY, FALKOR_NULL_KEY), strict=True):
        db = ReadTrace([{"namespace": "default"}, {"namespace": "project-blue"}])
        assert getattr(backend(db), method)(limit=7, **kwargs) == ["default", "project-blue"]
        (query, params), = db.calls
        query = _without_falkor_text_comparison(query, backend, watermark)
        traces.append(_without_falkor_counting_key(query, backend, watermark))
        assert f"{LOGICAL_DISCOVERY} AS ns" in query
        assert "t.role = 'user' AND t.declarant = 'user'" in query
        assert "t.text IS NOT NULL AND t.text <> ''" in query
        assert "$tenant_namespaces" not in query  # discovery remains unscoped
        assert "$keys" not in query
        assert "RETURN ns AS namespace" in query
        assert params["limit"] == 7
        if watermark == "ConsolidationWatermark":
            assert "max(t.recorded_at) AS newest" in query
            assert "ORDER BY newest DESC LIMIT $limit" in query
            assert "ConsolidationWatermark {group_id: ns}" in query
            assert "newest > watermark" in query
            assert params == {"limit": 7}
        else:
            assert CURSOR_PARTITION in query
            assert f"{watermark} {{group_id: ck}}" in query
            assert "WITH ns, max(CASE" in query
            assert "WHERE unprocessed = 1 RETURN ns AS namespace ORDER BY ns LIMIT $limit" in query
            assert "w.perceiver_version <> $pv" in query
            assert "(ckey = w.cursor_at AND tuuid > w.cursor_uuid)" in query
            assert params["pv"] == kwargs["perceiver_version"]
            assert params["null_key"] == null_key
            if watermark == "CountingConsolidationWatermark":
                assert SCALAR_GATE in query
                assert params["spv"] == "scalar-v1"
            else:
                assert SCALAR_GATE not in query and "spv" not in params
    assert traces[0] == traces[1]


@pytest.mark.parametrize(("namespace", "aliases"), [
    ("project-blue", ["project-blue"]),
    ("Project-Blue", ["Project-Blue"]),
    ("default", ["default", ""]),
    ("", ["default", ""]),
])
@pytest.mark.parametrize(("method", "kwargs", "watermark"), [
    ("load_user_evidence", {}, None),
    ("load_next_scalar_evidence_batch", {"perceiver_version": "scalar-v1"}, "ScalarConsolidationWatermark"),
    (
        "load_next_counting_evidence_batch",
        {"perceiver_version": "count-v1", "scalar_perceiver_version": "scalar-v1"},
        "CountingConsolidationWatermark",
    ),
])
def test_scoped_evidence_reads_agree_on_aliases_and_cursor_partitions(namespace, aliases, method, kwargs, watermark) -> None:
    traces = []
    for backend, null_key in zip(READ_REPOSITORIES, (NEO_NULL_KEY, FALKOR_NULL_KEY), strict=True):
        cursor_field = "newest_recorded_at" if watermark is None else "cursor_at"
        row = {**EVIDENCE_ROW, cursor_field: "2026-12-17T12:01:00Z"}
        db = ReadTrace([row])
        assert getattr(backend(db), method)(namespace, limit=7, **kwargs) == [row]
        (query, params), = db.calls
        query = _without_falkor_text_comparison(query, backend, watermark)
        assert tenant_scope_cypher("t") == SCOPED_EVIDENCE
        assert SCOPED_EVIDENCE in query
        assert params["tenant_namespaces"] == aliases
        assert params["limit"] == 7
        assert "t.role = 'user' AND t.declarant = 'user'" in query
        assert "t.text IS NOT NULL AND t.text <> ''" in query
        assert "$keys" not in query  # cursor partition is read from the row, not the binding
        if watermark is None:
            assert marker_native_match_cypher("t", "_em", id_prop="turn_id") in query
            assert fence_idle_match_cypher("t") in query
            assert "_em IS NULL AND " + fence_idle_cypher() in query
            assert "ORDER BY coalesce(t.occurred_at, t.recorded_at), t.recorded_at, t.turn_id" in query
            assert "WITH collect(t) AS ts, max(t.recorded_at) AS newest UNWIND ts AS t" in query
            assert "toString(newest) AS newest_recorded_at" in query
            # Different engines supply the current time differently for old rows with no timestamps.
            query = query.replace("t.recorded_at, datetime()", "t.recorded_at, clock")
            query = query.replace("t.recorded_at, $now", "t.recorded_at, clock")
        else:
            assert CURSOR_PARTITION in query
            assert f"{watermark} {{group_id: ck}}" in query
            assert "(ckey = cca AND t.turn_id > cu)" in query
            assert "toString(ckey) AS cursor_at" in query
            assert "ORDER BY ckey, t.turn_id LIMIT $limit" in query
            expected_keys = [*aliases, null_key] if namespace in ("", "default") else aliases
            assert params["keys"] == expected_keys and params["null_key"] == null_key
            assert params["pv"] == kwargs["perceiver_version"]
            if watermark == "CountingConsolidationWatermark":
                assert SCALAR_GATE in query
                assert params["spv"] == "scalar-v1"
            else:
                assert SCALAR_GATE not in query and "spv" not in params
        traces.append(_without_falkor_counting_key(query, backend, watermark))
    assert traces[0] == traces[1]


def test_owed_rebuild_listing_returns_the_stored_watermark_keys_on_both_backends() -> None:
    # Fails if a key is normalized (the claim would then open a different watermark and the list
    # would never clear), if a list of blanks is listed forever, or if the order lets one namespace
    # that keeps failing hold the others out of the limit.
    traces = []
    for backend in READ_REPOSITORIES:
        db = ReadTrace([{"namespace": ""}, {"namespace": "project-blue"}])
        assert backend(db).list_counting_owed_namespaces(limit=7) == ["", "project-blue"]
        (query, params), = db.calls
        assert "size([s IN coalesce(w.rebuild_subjects, []) WHERE s <> '']) > 0" in query
        assert "RETURN w.group_id AS namespace" in query
        assert "ORDER BY w.last_claim_attempt_at, w.group_id LIMIT $limit" in query
        assert params == {"limit": 7}
        traces.append(query)
    assert traces[0] == traces[1]


def test_the_graph_adapter_delegates_the_owed_rebuild_listing() -> None:
    # The runner treats a failed listing as optional, so a missing delegate would go unnoticed there.
    adapter = MemoryGraphAdapter.__new__(MemoryGraphAdapter)
    db = ReadTrace([{"namespace": "project-blue"}])
    adapter._turn_evidence = TurnEvidenceRepository(db)
    assert adapter.list_counting_owed_namespaces(limit=3) == ["project-blue"]
    assert db.calls[0][1] == {"limit": 3}


@pytest.mark.parametrize("backend", [CountDecisionRepository, FalkorCountDecisionRepository])
def test_pending_decision_read_keeps_a_normal_named_discovery_result(backend) -> None:
    db = ReadTrace([{"namespace": "project-blue"}])
    assert backend(db).pending_decision_namespaces(
        perceiver_version="count-v1", max_attempts=3, cooldown_s=60, limit=7,
    ) == ["project-blue"]
    (query, params), = db.calls
    assert "RETURN DISTINCT a.namespace AS namespace ORDER BY namespace LIMIT $limit" in query
    assert {key: params[key] for key in ("pv", "max", "limit")} == {"pv": "count-v1", "max": 3, "limit": 7}
    if backend is CountDecisionRepository:
        assert "$cooldown" in query and params["cooldown"] == 60
        assert "cutoff" not in params
    else:
        assert "toString(a.count_decided_at) < $cutoff" in query and isinstance(params["cutoff"], str)
        assert "cooldown" not in params
