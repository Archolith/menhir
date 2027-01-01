"""Erase-covered counters are withheld from the Views read (ADR 0028).

Offline: a fake store captures the statement, so only the withholding contract is under test --
the erase gate must be applied to the positively matched ``n`` in the SAME statement that reads
the row, before ORDER BY and the page limit, so a covered row can neither be read nor consume a
page slot. ``list_counters`` and ``history`` are the two reads behind GET /views.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.view_repository import ViewRepository

pytestmark = [pytest.mark.unit]

_MARKER_LOOKUP = "OPTIONAL MATCH (_r6_marker:ErasureMarker "
_FENCE_LOOKUP = "OPTIONAL MATCH (_r6_fence:EvidenceNamespaceFence)"
_CLEAR_FILTER = "_r6_marker IS NULL AND _r6_fence IS NULL AND withheld_view_sources = 0"
# What the clear filter keeps: the gate drops every binding but the positively matched row.
_GATE_BINDINGS = "WITH n, _r6_marker, _r6_fence, withheld_view_sources"


class _QueryRecordingStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


def _list_counters(repo: ViewRepository) -> list[dict[str, Any]]:
    return repo.list_counters(namespace="ns1", limit=5)


def _list_counters_unscoped(repo: ViewRepository) -> list[dict[str, Any]]:
    return repo.list_counters(limit=5)


def _history(repo: ViewRepository) -> list[dict[str, Any]]:
    return repo.history(subject="user", counter="widgets", namespace="ns1")


def _history_unscoped(repo: ViewRepository) -> list[dict[str, Any]]:
    return repo.history(subject="user", counter="widgets")


_READS = pytest.mark.parametrize(
    ("read", "expected_params"),
    [
        (_list_counters, {"ns": "ns1", "limit": 5}),
        (_list_counters_unscoped, {"ns": "", "limit": 5}),
        (_history, None),
        (_history_unscoped, None),
    ],
    ids=["list_counters-scoped", "list_counters-unscoped", "history-scoped", "history-unscoped"],
)


@_READS
def test_the_erase_gate_precedes_order_and_limit(read, expected_params) -> None:
    """Fails if a covered counter can be read, or can take a page slot before it is dropped."""
    store = _QueryRecordingStore()

    assert read(ViewRepository(store)) == []

    assert len(store.calls) == 1, "one statement, so the gate guards the very read that returns text"
    query = store.calls[0][0]
    match = query.index("MATCH (n:Entity")
    marker = query.index(_MARKER_LOOKUP)
    fence = query.index(_FENCE_LOOKUP)
    clear = query.index(_CLEAR_FILTER)
    # The gate looks the marker and the namespace fence up for the POSITIVELY matched `n` only.
    assert match < marker < clear and match < fence < clear
    assert query.index("{subject_uuid: n.uuid}") < clear
    assert query.index("coalesce(n.namespace, n.group_id, '')") < clear
    assert _GATE_BINDINGS in query
    assert query.count(_CLEAR_FILTER) == 1
    # The gate is a clause of its own ahead of ordering, the page limit and the projection.
    return_at = query.index("RETURN n.")
    assert clear < return_at
    assert clear < query.index("ORDER BY")
    if expected_params is not None:
        assert clear < query.index("LIMIT $limit")


@_READS
def test_the_gate_keeps_the_read_columns_order_and_parameters(read, expected_params) -> None:
    """Fails if the fence changes the projection, the ordering or the parameters of the read."""
    store = _QueryRecordingStore()

    read(ViewRepository(store))

    query, params = store.calls[0]
    if expected_params is not None:
        assert params == expected_params
        assert "RETURN n.view_subject AS subject, n.qs_counter AS counter" in query
        assert "ORDER BY n.view_value DESC LIMIT $limit" in query
    else:
        assert set(params) == {"k"} and "widgets" in params["k"]
        assert "RETURN n.view_value AS value, coalesce(n.view_current, true) AS current" in query
        assert "ORDER BY n.valid_at DESC" in query and "LIMIT" not in query
