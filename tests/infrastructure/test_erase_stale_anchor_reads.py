"""Offline: the stale-anchor reads drop erase-covered rows before ordering and the page limit.

Three reads: ``stale_anchored_memories`` (and the stale count of ``dirty_stats``),
``list_stale_anchor_verifications`` and ``latest_stale_anchor_verifications``. A covered row must
never be returned, and on a paged read it must not take a page slot ahead of a clear row.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.tool_event_repository import ToolEventRepository

pytestmark = pytest.mark.unit

_STALE_GATE = row_erasure_gate_cypher("sem", "sem, a, f")
_RECEIPT_GATE = row_erasure_gate_cypher("v", "v", id_expr="v[$memory_uuid_key]")
_STALE = {"memory_uuid": "m1", "path": "src/foo.py", "dirty_at": "2026-07-07T00:00:00Z"}


class _RecordingStore:
    """A fake driver that keeps the query text of every read."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _FalkorRecordingStore(_RecordingStore):
    cypher_engine = "falkor"


@pytest.mark.parametrize(
    "store_class", [_RecordingStore, _FalkorRecordingStore], ids=["neo4j", "falkor"]
)
def test_stale_anchor_list_gates_before_order_and_limit(
    store_class: type[_RecordingStore],
) -> None:
    """Fails if a covered memory can take the page slot the limit keeps."""
    store = store_class()
    repository = ToolEventRepository(store)

    assert repository.stale_anchored_memories(
        project="menhir", namespace="ns1", limit=1, memory_uuids=["m1"]
    ) == []

    query, params = store.calls[0]
    assert _STALE_GATE in query
    assert query.index("$memory_uuids") < query.index(_STALE_GATE)
    assert query.index(_STALE_GATE) < query.index("ORDER BY")
    assert query.index("ORDER BY") < query.index("LIMIT $limit")
    assert params["memory_uuids"] == ["m1"]
    assert params["limit"] == 1


def test_dirty_stats_gates_the_stale_count_and_binds_the_unused_uuid_filter() -> None:
    """The counts share the stale-anchor match, so they bind its uuid filter as a no-op."""
    store = _RecordingStore()

    assert ToolEventRepository(store).dirty_stats(project="menhir", namespace="ns1") == {
        "dirty_files": 0, "stale_anchors": 0,
    }

    query, params = store.calls[0]
    assert params["memory_uuids"] is None
    assert query.count(_STALE_GATE) == 1
    assert "LIMIT" not in query.upper()


@pytest.mark.parametrize(
    "store_class", [_RecordingStore, _FalkorRecordingStore], ids=["neo4j", "falkor"]
)
def test_receipt_listing_gates_the_receipt_before_order_and_limit(
    store_class: type[_RecordingStore],
) -> None:
    store = store_class()
    repository = ToolEventRepository(store)

    assert repository.list_stale_anchor_verifications(namespace="ns1", limit=1) == []

    query, _params = store.calls[0]
    assert _RECEIPT_GATE in query
    assert query.index(_RECEIPT_GATE) < query.index("ORDER BY")
    assert query.index("ORDER BY") < query.index("LIMIT $limit")
    # The receipt holds no group_id: its fence key resolves from its own namespace property.
    assert "coalesce(v.namespace, v.group_id, '')" in query


@pytest.mark.parametrize(
    "store_class", [_RecordingStore, _FalkorRecordingStore], ids=["neo4j", "falkor"]
)
def test_latest_receipts_gate_the_receipt(store_class: type[_RecordingStore]) -> None:
    store = store_class()
    repository = ToolEventRepository(store)

    assert repository.latest_stale_anchor_verifications(stale_anchors=[_STALE]) == {}

    query, _params = store.calls[0]
    assert _RECEIPT_GATE in query
    assert query.index("$memory_uuids") < query.index(_RECEIPT_GATE)
    assert query.index(_RECEIPT_GATE) < query.index("ORDER BY")
