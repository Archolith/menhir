from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from menhir.domain.models import FreshnessState
from menhir.services.recall_support import RecallSupportMixin
from tests.test_scalar_history_recall import _build_svc, _setup_search_and_metadata

pytestmark = pytest.mark.unit

# Raised through a name so traceback source lines (now logged) never contain the marker text.
MARKER = "private-fixture-marker"


def _row(source="a", target="b", weight=1.0, edge_uuid="e"):
    return dict(source=source, target=target, weight=weight, edge_uuid=edge_uuid)


def _support(**adapter_methods):
    service = RecallSupportMixin()
    service.graph_adapter = SimpleNamespace(**adapter_methods)
    service.lifecycle_service = None
    return service


@pytest.mark.asyncio
async def test_malformed_rows_do_not_abort_valid_adjacency(caplog):
    adapter_rows = [None, [MARKER], _row(target=4), {}, _row()]
    service = _support(fetch_adjacency_pairs=lambda *_: adapter_rows)
    scores, edges = await service._compute_adjacency(["a", "b"], None)
    assert scores == {"a": 1.0, "b": 1.0}
    assert edges == {("a", "b"): ["e"]}
    assert "malformed adjacency rows (count=4 missing_endpoint=2 not_a_row=2)" in caplog.text
    assert MARKER not in caplog.text


@pytest.mark.parametrize("rows", [None, {}, "not a row collection"])
@pytest.mark.asyncio
async def test_invalid_row_collection_degrades_without_crashing(rows):
    service = _support(fetch_adjacency_pairs=lambda *_: rows)
    notes = []
    assert await service._compute_adjacency(["a", "b"], None, degradation_notes=notes) == ({}, {})
    assert notes and "Graph adjacency unavailable" in notes[0]


@pytest.mark.parametrize("weight", [0, "0", "0.0", -1, "-1", True, False, "", [], "bad", float("nan"),
                                    float("inf"), float("-inf"), 10**1000])
@pytest.mark.asyncio
async def test_invalid_weight_contributes_neither_score_nor_edge(weight):
    service = _support(fetch_adjacency_pairs=lambda *_: [_row(weight=weight)])
    assert await service._compute_adjacency(["a", "b"], None) == ({}, {})


@pytest.mark.asyncio
async def test_absent_weights_and_blank_edge_ids_still_rank_but_do_not_reinforce():
    service = _support(fetch_adjacency_pairs=lambda *_: [
        _row("b", "a", None, "  "), _row("a", "c", "2.5", "named-edge"), _row("b", "b", 5, "loop"),
    ])
    scores, edges = await service._compute_adjacency(["a", "b", "c"], None)
    assert scores == {"a": 1.0, "b": 1 / 3.5, "c": 2.5 / 3.5}
    assert edges == {("a", "c"): ["named-edge"]}


@pytest.mark.asyncio
async def test_finite_weights_remain_normalized_when_ordinary_sum_overflows():
    service = _support(fetch_adjacency_pairs=lambda *_: [
        _row("a", "b", 1e308, "x"), _row("a", "c", 1e308, "y"),
    ])
    scores, edges = await service._compute_adjacency(["a", "b", "c"], None)
    assert scores == {"a": 1.0, "b": 0.5, "c": 0.5}
    assert edges == {("a", "b"): ["x"], ("a", "c"): ["y"]}


@pytest.mark.parametrize("failing", ["touch", "edge", "rehydrate"])
@pytest.mark.asyncio
async def test_recall_update_steps_are_independent_and_pending_is_not_written(failing, caplog):
    calls = []

    def touch(ids, *, namespace=None):
        calls.append(("touch", ids))
        if failing == "touch":
            raise RuntimeError(MARKER)
        return len(ids)

    def edge(ids, *, namespace=None):
        calls.append(("edge", ids))
        if failing == "edge":
            raise RuntimeError(MARKER)
        return len(ids)

    def rehydrate(uuid):
        calls.append(("rehydrate", uuid))
        if failing == "rehydrate" and uuid == "a":
            raise RuntimeError(MARKER)

    service = _support(touch_retrieved_nodes=touch, increment_edge_weights=edge)
    service.lifecycle_service = object()
    service._schedule_rehydration = rehydrate
    results = [SimpleNamespace(uuid=u, memory_type="SEMANTIC") for u in ("a", "b")]
    results.append(SimpleNamespace(uuid="pending", memory_type="EPISODIC_PENDING"))
    metadata = {r.uuid: {"freshness": FreshnessState.COMPRESSED} for r in results}
    edges = {("a", "b"): ["kept", "kept"], ("a", "pending"): ["not-kept"]}

    assert await service._post_recall_updates(results, metadata, edges, namespace=None) == (0 if failing == "touch" else 2)
    assert calls == [("touch", ["a", "b"]), ("edge", ["kept"]), ("rehydrate", "a"), ("rehydrate", "b")]
    assert "RuntimeError" in caplog.text
    assert "Traceback" in caplog.text
    assert MARKER not in caplog.text


@pytest.mark.asyncio
async def test_no_updates_are_dispatched_for_pending_only_results():
    service = _support()
    result = SimpleNamespace(uuid="waiting", memory_type="EPISODIC_PENDING")
    assert await service._post_recall_updates([result], {}, {}, namespace=None) == 0


@pytest.mark.asyncio
async def test_cancelled_update_does_not_run_later_steps():
    def cancelled(_, *, namespace=None):
        raise asyncio.CancelledError

    service = _support(touch_retrieved_nodes=cancelled)
    results = [SimpleNamespace(uuid="a", memory_type="SEMANTIC")]
    with pytest.raises(asyncio.CancelledError):
        await service._post_recall_updates(results, {}, {}, namespace=None)


@pytest.mark.asyncio
async def test_public_recall_keeps_existing_explicit_context_and_read_only_updates(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    stub_memory_graph_adapter.adjacency_pairs = [
        None,
        _row("entity-1", "entity-2", None, "ephemeral-edge"),
    ]
    svc = _build_svc(stub_graphiti_client, stub_memory_graph_adapter)

    result = await svc.recall("test query", context_node_ids=["provided-context"], update_access=False)

    assert {row.uuid for row in result.results} == {"entity-1", "entity-2"}
    assert stub_memory_graph_adapter.adjacency_calls[-1]["context_uuids"] == ["provided-context"]
    assert stub_memory_graph_adapter.touch_count == 0


@pytest.mark.asyncio
async def test_public_recall_reports_successful_touches_if_edge_reinforcement_fails(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    stub_memory_graph_adapter.adjacency_pairs = [_row("entity-1", "entity-2", 1.0, "edge")]
    edge_calls = []

    def fail_edge_write(edge_uuids, *, namespace=None):
        edge_calls.append(edge_uuids)
        raise RuntimeError("synthetic edge writer failure")

    monkeypatch.setattr(stub_memory_graph_adapter, "increment_edge_weights", fail_edge_write, raising=False)
    svc = _build_svc(stub_graphiti_client, stub_memory_graph_adapter)

    result = await svc.recall("test query")

    assert {row.uuid for row in result.results} == {"entity-1", "entity-2"}
    assert result.nodes_touched == stub_memory_graph_adapter.touch_count == 2
    assert edge_calls == [["edge"]]


@pytest.mark.asyncio
async def test_skip_reasons_are_counted_without_row_data(caplog):
    rows = [_row("a", "a", 1.0, "loop"), _row(weight=-1), _row(weight=MARKER), _row()]
    service = _support(fetch_adjacency_pairs=lambda *_: rows)
    await service._compute_adjacency(["a", "b"], None)
    assert "(count=3 bad_weight=2 self_loop=1)" in caplog.text
    assert MARKER not in caplog.text


class _DriverError(Exception):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


@pytest.mark.parametrize(("code", "logged"), [
    ("Neo.TransientError.Transaction.DeadlockDetected", "code=Neo.TransientError.Transaction.DeadlockDetected"),
    (MARKER, "code=None"),
    (42, "code=None"),
])
@pytest.mark.asyncio
async def test_write_failure_log_keeps_stack_and_status_code_but_not_messages(code, logged, caplog):
    def touch(_, *, namespace=None):
        try:
            raise OSError(MARKER)
        except OSError as cause:
            raise _DriverError(MARKER, code) from cause

    service = _support(touch_retrieved_nodes=touch)
    results = [SimpleNamespace(uuid="a", memory_type="SEMANTIC")]
    assert await service._post_recall_updates(results, {}, {}, namespace=None) == 0
    assert logged in caplog.text
    assert "Traceback" in caplog.text and "in touch" in caplog.text
    assert "_DriverError <- OSError" in caplog.text
    assert MARKER not in caplog.text
