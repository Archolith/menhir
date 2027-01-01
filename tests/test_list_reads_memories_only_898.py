"""#898: list reads return memories only, and the twin gate drops rows before ORDER BY/LIMIT."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.memory_queries_flagged import _flagged_twin_exclusion_cypher
from menhir.infrastructure.startup_memory_reads import (
    EVIDENCE_PROJECTION_NAME_PREFIX,
    startup_queue_twin_drop_cypher,
    startup_queue_twin_erasure_cypher,
)
from menhir.services.evidence_projection import project_admitted_turn

#: Every list read that can return a Graphiti twin of a queue node must drop it.
_TWIN_MARKERS = (
    startup_queue_twin_erasure_cypher(),
    "coalesce(_q.is_evidence_projection, false)",
    "_erased_twins = 0",
    "_projection_twins = 0",
)

#: The memory-only gate #898 adds to the listing reads.
_MEMORY_ONLY_MARKERS = (
    non_structural_memory_cypher("n"),
    "NOT coalesce(n['raw_capture'], false)",
)


class _QueryRecordingStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _FalkorQueryRecordingStore(_QueryRecordingStore):
    cypher_engine = "falkor"


_RECORDING_STORES = pytest.mark.parametrize(
    "store_class", [_QueryRecordingStore, _FalkorQueryRecordingStore], ids=["neo4j", "falkor"]
)


def _recent_read(
    namespace: str | None = None, *, native: bool = False
) -> tuple[str, dict[str, Any]]:
    """Render the recent-memory query the way the existing tenant-scope tests do."""
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    MemoryQueryRepository(neo4j)._fetch_recent_memories_impl(5, namespace=namespace, native=native)
    return neo4j.execute.call_args[0][0], neo4j.execute.call_args[1]["params"]


def _recording_read(
    store_class: type[_QueryRecordingStore], method: str, argument: str, **kwargs: Any
) -> tuple[str, dict[str, Any]]:
    store = store_class()
    assert getattr(MemoryQueryRepository(store), method)(argument, limit=10, **kwargs) == []
    assert len(store.calls) == 1
    return store.calls[0]


def _assert_twin_gate_precedes_page(query: str) -> None:
    """The twin gate must be rendered, and rendered before ORDER BY and LIMIT."""
    for marker in _TWIN_MARKERS:
        assert marker in query, f"missing twin gate piece: {marker}"
        assert query.index(marker) < query.index("ORDER BY")
        assert query.index(marker) < query.index("LIMIT $limit")
    # The twin check is an aggregate over an OPTIONAL MATCH, never an existence subquery:
    # FalkorDB mis-evaluates those when they compare against another node.
    erasure = startup_queue_twin_erasure_cypher()
    region = query[
        query.index(erasure) : query.index(erasure)
        + len(erasure)
        + len(startup_queue_twin_drop_cypher())
    ]
    assert "NOT EXISTS" not in region


def _assert_memory_only_precedes_page(query: str) -> None:
    for marker in _MEMORY_ONLY_MARKERS:
        assert marker in query, f"missing memory-only piece: {marker}"
        assert query.index(marker) < query.index("ORDER BY")
        assert query.index(marker) < query.index("LIMIT $limit")


@pytest.mark.parametrize("native", [False, True])
def test_recent_memories_drop_twins_before_the_page_cut(native: bool) -> None:
    """Fails if a Graphiti copy of a queue node can take a recent-memory page slot."""
    query, _params = _recent_read("ns1", native=native)

    _assert_twin_gate_precedes_page(query)


@_RECORDING_STORES
def test_by_scope_drops_twins_before_the_page_cut(
    store_class: type[_QueryRecordingStore],
) -> None:
    """Fails if an erased or evidence-projection twin survives the by-scope listing."""
    query, _params = _recording_read(store_class, "fetch_memories_by_scope", "PERSISTENT")

    _assert_twin_gate_precedes_page(query)


@_RECORDING_STORES
def test_by_scope_drops_erased_rows_before_the_page_cut(
    store_class: type[_QueryRecordingStore],
) -> None:
    """Fails if the blank row of an erased memory can take a by-scope page slot."""
    query, _params = _recording_read(store_class, "fetch_memories_by_scope", "PERSISTENT")

    assert EPISODE_NOT_ERASED in query
    assert query.index(EPISODE_NOT_ERASED) < query.index("ORDER BY")


@_RECORDING_STORES
@pytest.mark.parametrize(
    ("method", "argument"),
    [("fetch_memories_by_scope", "PERSISTENT"), ("fetch_memories_by_type", "FACT")],
)
def test_list_reads_exclude_non_memory_rows(
    method: str, argument: str, store_class: type[_QueryRecordingStore]
) -> None:
    """Fails if structure rows or legacy raw-capture copies can be listed as memories."""
    query, _params = _recording_read(store_class, method, argument)

    _assert_memory_only_precedes_page(query)


@_RECORDING_STORES
def test_by_type_reads_memories_only_without_a_copy_check(
    store_class: type[_QueryRecordingStore],
) -> None:
    """By-type lists :Entity rows, so it has no twin gate and no queue-twin copy check."""
    query, _params = _recording_read(store_class, "fetch_memories_by_type", "FACT")

    # `MEMORY_RETURN_FIELDS` projects the property, so the check is over the filter region.
    assert "resolved_episode_uuid" not in query[: query.index("RETURN ")]
    assert "_projection_twins" not in query


@_RECORDING_STORES
@pytest.mark.parametrize(
    ("namespace", "expected_silo"),
    [(" ns1 ", "ns1"), (None, None), ("   ", None)],
    ids=["scoped", "omitted", "blank"],
)
def test_by_scope_params_carry_the_twin_fragment_scope(
    namespace: str | None, expected_silo: str | None, store_class: type[_QueryRecordingStore]
) -> None:
    """Fails if the twin fragment loses its tenant params or the scope is applied unscoped."""
    query, params = _recording_read(
        store_class, "fetch_memories_by_scope", "PERSISTENT", namespace=namespace
    )

    for key, value in tenant_scope_params(expected_silo).items():
        assert key in params
        assert params[key] == value
    assert params["scope"] == "PERSISTENT"
    assert params["limit"] == 10
    if expected_silo is None:
        assert tenant_scope_cypher("n") not in query
        # The twin fragment still binds the (null) scope, so it stays a no-op, not an error.
        assert tenant_scope_cypher("_q") in query
    else:
        assert tenant_scope_cypher("n") in query


@_RECORDING_STORES
def test_by_type_params_stay_unscoped_without_a_namespace(
    store_class: type[_QueryRecordingStore],
) -> None:
    """Fails if the unfixed by-type read starts requiring tenant scope params."""
    _query, params = _recording_read(store_class, "fetch_memories_by_type", "FACT")

    assert params == {"memory_type": "FACT", "limit": 10}
    for key in tenant_scope_params(None):
        assert key not in params


@_RECORDING_STORES
def test_by_type_params_scope_when_a_namespace_is_given(
    store_class: type[_QueryRecordingStore],
) -> None:
    """Fails if a scoped by-type read stops binding the shared tenant params."""
    query, params = _recording_read(
        store_class, "fetch_memories_by_type", "FACT", namespace=" ns1 "
    )

    assert params["memory_type"] == "FACT"
    assert params["limit"] == 10
    for key, value in tenant_scope_params("ns1").items():
        assert params[key] == value
    assert tenant_scope_cypher("n") in query


def test_twin_drop_helper_pieces() -> None:
    """Fails if the aggregate twin gate drifts away from the queue-twin erasure projection."""
    drop = startup_queue_twin_drop_cypher()

    assert "WITH n, max(CASE WHEN _qerased THEN 1 ELSE 0 END) AS _erased_twins" in drop
    assert (
        "max(CASE WHEN coalesce(_q.is_evidence_projection, false) THEN 1 ELSE 0 END) "
        "AS _projection_twins"
    ) in drop
    assert "WHERE _erased_twins = 0 AND _projection_twins = 0" in drop
    assert "NOT EXISTS" not in drop


def test_projection_name_rule_matches_the_name_menhir_writes() -> None:
    """Fails if captured messages are renamed and the lists stop recognising unlinked copies."""
    adapter = MagicMock()
    turn_uuid = "11111111-2222-3333-4444-555555555555"
    project_admitted_turn(
        adapter, turn_evidence_uuid=turn_uuid, session_id="s", user_id="u", namespace="ns1"
    )
    name = adapter.create_evidence_projection.call_args.kwargs["name"]

    assert name == f"{EVIDENCE_PROJECTION_NAME_PREFIX}{turn_uuid}"
    assert f"size(n.name) = {len(name)}" in startup_queue_twin_drop_cypher()


def test_twin_erasure_helper_shape_is_unchanged() -> None:
    """Fails if the projection the twin gate aggregates over loses its ``_qerased`` column."""
    erasure = startup_queue_twin_erasure_cypher()

    assert "_qerased" in erasure
    assert erasure.endswith("AS _qerased")
    assert "NOT EXISTS" not in erasure


def test_flagged_pin_twin_exclusion_keeps_its_own_shape() -> None:
    """The bootstrap-pin read keeps the queue-twin exception; it lists flagged projections."""
    exclusion = _flagged_twin_exclusion_cypher()

    assert "_erased_twins = 0" in exclusion
    assert "_projection_twins" not in exclusion
