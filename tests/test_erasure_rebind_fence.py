"""Offline checks: no :AssertionRebind row is created while a namespace erase holds the fence (P).

Property P for the merge rebind: `rebind_assertions` creates no :AssertionRebind node and moves no
assertion while ANY namespace it would touch is under an erasure fence, or a retried namespace erase
finds a rebind node its first attempt did not list and refuses for good. This file checks (R1) the
single statement's shape and order, (R2) the refusal mapping (``AssertionRebindFenced`` raised from a
fake ``_execute`` result, its message free of ids/content, 0-rebound distinct from refused), (R3)
``handle_merge`` writes no ScalarReconcile receipt after a refusal and does not retire views before it,
and (R4) ``_replay_merge_chain`` records the fenced op in ``errored`` with ONE traceback-free log line
and the next pass completes it. The online counterparts are in
``test_erasure_rebind_fence_online.py``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.scalar_state_service import ScalarStateService
from tests._erasure_fence_fakes import OpenGate

pytestmark = pytest.mark.unit


class _Stub:
    def __init__(self, rows: list[list[dict[str, Any]]] | None = None) -> None:
        self.rows = list(rows or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        return self.rows.pop(0) if self.rows else []


def _flat(query: str) -> str:
    return " ".join(query.split())


def _query(rows: list[list[dict[str, Any]]] | None = None) -> tuple[str, dict[str, Any]]:
    stub = _Stub(rows if rows is not None else [[]])
    TypedAssertionRepository(stub).rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1")
    query, params = stub.calls[0]
    return _flat(query), params


# ------------------------------------------------------------------ R1: the statement shape


def test_rebind_locks_every_fence_before_it_matches_the_assertions_again() -> None:
    query, params = _query()
    lock = query.index("MERGE (f:EvidenceNamespaceFence {namespace_key: lock_key})")
    rematch = query.index("MATCH (a1:TypedAssertion {subject_uuid: $absorbed})")
    assert lock < rematch
    # exactly one fence write; the lock is a write (lock_nonce), not a bare read
    assert query.count("MERGE (f:EvidenceNamespaceFence") == 1
    assert "f.lock_nonce = $rebind_nonce" in query[lock:rematch]
    # the lock keys are taken in SORTED order, before the lock
    assert query.index("WITH lock_key ORDER BY lock_key") < lock
    # one statement, no subquery and no second execute
    assert "CALL {" not in query
    assert query.endswith("RETURN size(moved) AS rebound, source_keys, refused_keys")
    assert params["rebind_nonce"]


def test_rebind_locks_nothing_when_there_is_no_assertion_to_move() -> None:
    # no candidate => no lock key, so no fence is MERGEd, and the guard drops the empty row
    query, _ = _query()
    lock = query.index("MERGE (f:EvidenceNamespaceFence")
    assert query.index("UNWIND chosen_keys AS lock_key") < lock
    assert lock < query.index("WHERE size(locked_fences) > 0")


def test_rebind_writes_only_when_nothing_is_closed_or_unlocked() -> None:
    query, _ = _query()
    idle = "coalesce(size(g.erasing_ops), 0) = 0"
    assert f"[g IN locked_fences WHERE {idle} | g.namespace_key] AS open_keys" in query
    assert f"size([g IN locked_fences WHERE NOT ({idle}) | g.namespace_key]) AS closed" in query
    assert "IN open_keys | c.assertion_id]) AS refused_keys" in query
    # all-or-nothing: the gate on the refusal count comes before the only journal write
    gate = "CASE WHEN refused_keys = 0 AND size(fresh) > 0 THEN fresh ELSE [null] END AS movable"
    assert query.index(gate) < query.index("MERGE (r:AssertionRebind {")


def test_rebind_keeps_the_counting_and_head_moves() -> None:
    query, _ = _query()
    assert "MERGE (r:AssertionRebind {rebind_key: $op + '::' + a.assertion_id})" in query
    assert "SET a.subject_uuid = $survivor" in query
    assert "a.count_status = 'uncertain'" in query and "'merged'" in query
    assert "a.count_attempts = 0" in query and "a.projection_pending = true" in query
    assert "MATCH (h:TypedAssertionHead {source_key: sk})" in query
    assert "MERGE (s)-[:HAS_ASSERTION]->(m)" in query


def test_a_move_reopens_only_this_ops_receipt_for_this_namespace() -> None:
    stub = _Stub([[]])
    repo = TypedAssertionRepository(stub)
    repo.rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1", namespace="tenant-a")
    repo.record_reconcile_receipt(
        operation_id="op-1", operation_kind="ENTITY_MERGE", namespace="tenant-a")
    (rebind, rebind_params), (_, receipt_params) = stub.calls
    assert rebind_params["receipt_key"] == receipt_params["receipt_key"]
    query = _flat(rebind)
    assert "WHERE $namespace IS NULL OR rc.receipt_key = $receipt_key" in query
    assert "WHEN rc IS NULL OR size(moved) = 0 THEN []" in query


def test_rebind_namespace_scope_only_changes_the_candidate_filter() -> None:
    query, params = _query()
    assert params["namespace"] is None
    assert "namespace = $namespace" not in query
    stub = _Stub([[]])
    TypedAssertionRepository(stub).rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1", namespace="tenant-a")
    query_scoped, params_scoped = _flat(stub.calls[0][0]), stub.calls[0][1]
    assert "a0.namespace = $namespace" in query_scoped
    assert "a1.namespace = $namespace" in query_scoped
    assert params_scoped["namespace"] == "tenant-a"


# ------------------------------------------------------------------ R2: the refusal mapping


def test_a_refused_rebind_raises_and_a_zero_rebound_does_not() -> None:
    # a refused key count > 0 raises; both rows are the SAME shape otherwise
    stub = _Stub([[{"rebound": 0, "source_keys": [], "refused_keys": 2}]])
    with pytest.raises(AssertionRebindFenced):
        TypedAssertionRepository(stub).rebind_assertions(
            absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1")
    # 0 rebound with nothing refused is a plain empty result, NOT a refusal
    assert TypedAssertionRepository(_Stub([[{"rebound": 0, "source_keys": [], "refused_keys": 0}]])
                                    ).rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1") == {
            "rebound": 0, "source_keys": []}
    # a row missing the flag counts as not refused (back-compat with callers that never set it)
    assert TypedAssertionRepository(_Stub([[{"rebound": 3, "source_keys": ["sk"]}]])
                                    ).rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1") == {
            "rebound": 3, "source_keys": ["sk"]}
    # no row at all => nothing to move (the statement locked nothing)
    assert TypedAssertionRepository(_Stub([[]])).rebind_assertions(
        absorbed_uuid="ent-a", survivor_uuid="ent-b", merge_op_id="op-1") == {
            "rebound": 0, "source_keys": []}


def test_fenced_message_names_no_ids_or_content() -> None:
    stub = _Stub([[{"rebound": 0, "source_keys": ["secret-src"], "refused_keys": 1}]])
    with pytest.raises(AssertionRebindFenced) as raised:
        TypedAssertionRepository(stub).rebind_assertions(
            absorbed_uuid="secret-absorbed", survivor_uuid="secret-survivor", merge_op_id="secret-op")
    text = str(raised.value)
    for leak in ("secret-absorbed", "secret-survivor", "secret-op", "secret-src"):
        assert leak not in text
    assert text == (
        "a namespace being rebound is closed by an erase or was not locked; nothing was rebound")


def test_self_merge_noops_before_any_fence_write() -> None:
    stub = _Stub([[{"rebound": 9, "refused_keys": 9}]])
    assert TypedAssertionRepository(stub).rebind_assertions(
        absorbed_uuid="x", survivor_uuid="x", merge_op_id="op") == {"rebound": 0, "source_keys": []}
    assert stub.calls == []          # never executes, so never locks a fence


# ------------------------------------------------------------------ R3: handle_merge ordering


class _FencedAssertions:
    """Minimal assertion source whose ``rebind_assertions`` refuses while ``fenced`` is set."""

    def __init__(self) -> None:
        self.fenced = True
        self.receipts: set[tuple[str, str, str | None]] = set()
        self.rebind_calls = 0

    def rebind_assertions(self, *, absorbed_uuid, survivor_uuid, merge_op_id, namespace=None):
        self.rebind_calls += 1
        if self.fenced:
            raise AssertionRebindFenced
        return {"rebound": 0, "source_keys": []}

    def namespaces_for_operation(self, *, merge_op_id, absorbed_uuid=None):
        return []

    def record_reconcile_receipt(self, *, operation_id, operation_kind, merge_op_id=None,
                                 namespace=None):
        self.receipts.add((operation_id, operation_kind, namespace))


class _RecordingViews(OpenGate):
    """Records which Views were retired."""

    def __init__(self, assertions: _FencedAssertions) -> None:
        self._assertions = assertions
        self.retired: list[str] = []

    def _note(self, key: str) -> None:
        self.retired.append(key)

    def list_scalar_state_views(self, *, subject_uuid, namespace=None):
        return [{"view_key": "s-absorbed"}]

    def retire_scalar_state(self, *, view_key):
        self._note(view_key)
        return True

    def list_scalar_history_views(self, *, subject_uuid, namespace=None):
        return [{"view_key": "h-absorbed"}]

    def retire_scalar_history(self, *, view_key):
        self._note(view_key)
        return True


def test_merge_refusal_writes_no_receipt_and_retires_no_view() -> None:
    assertions = _FencedAssertions()
    views = _RecordingViews(assertions)
    svc = ScalarStateService(assertions, views, scalar_history_enabled=True)

    with pytest.raises(AssertionRebindFenced):
        svc.handle_merge(absorbed_uuid="absorbed", survivor_uuid="survivor", merge_op_id="op1")

    assert assertions.receipts == set()          # no ScalarReconcile receipt on refusal
    assert views.retired == []                   # rebind is FIRST, so nothing is retired on refusal
    assert assertions.rebind_calls == 1


def test_merge_retires_views_after_a_successful_rebind() -> None:
    assertions = _FencedAssertions()
    assertions.fenced = False
    views = _RecordingViews(assertions)
    svc = ScalarStateService(assertions, views, scalar_history_enabled=True)
    svc.rebuild_scalar_projections = lambda *a, **k: {"complete": True}   # type: ignore[method-assign]

    result = svc.handle_merge(absorbed_uuid="absorbed", survivor_uuid="survivor", merge_op_id="op1")
    assert views.retired == ["s-absorbed", "h-absorbed"]
    assert result["retired_absorbed"] == 1 and result["retired_history"] == 1
    assert ("op1", "ENTITY_MERGE", None) in assertions.receipts


# ------------------------------------------------------------------ R4: merge-chain replay


class _ReplayAssertions:
    """Stateful fake: rebind refuses until ``fenced`` clears, then writes a receipt."""

    def __init__(self) -> None:
        self.fenced = True
        self.receipts: set[tuple[str, str, str | None]] = set()

    def rebind_assertions(self, *, absorbed_uuid, survivor_uuid, merge_op_id, namespace=None):
        if self.fenced:
            raise AssertionRebindFenced
        return {"rebound": 0, "source_keys": []}

    def record_reconcile_receipt(self, *, operation_id, operation_kind, merge_op_id=None,
                                 namespace=None):
        self.receipts.add((operation_id, operation_kind, namespace))

    def reconcile_complete(self, operation_id, *, operation_kind=None, namespace=None,
                           any_namespace=False):
        for (o, k, ns) in self.receipts:
            if o != operation_id:
                continue
            if operation_kind is not None and k != operation_kind:
                continue
            if any_namespace or ns == namespace:
                return True
        return False

    def namespaces_for_operation(self, *, merge_op_id, absorbed_uuid=None):
        return [None]


class _EmptyViews(OpenGate):
    def list_scalar_state_views(self, *, subject_uuid, namespace=None):
        return []

    def retire_scalar_state(self, *, view_key):
        return False


def _replay_service(assertions: _ReplayAssertions) -> ScalarStateService:
    svc = ScalarStateService(assertions, _EmptyViews())
    svc.rebuild_scalar_projections = lambda *a, **k: {"complete": True}   # type: ignore[method-assign]
    return svc


def test_replay_records_the_fenced_op_in_errored_with_one_traceback_free_line(caplog) -> None:
    assertions = _ReplayAssertions()
    svc = _replay_service(assertions)
    merges = [{"op_id": "op1", "absorbed_uuid": "entA", "survivor_uuid": "entB"}]

    with caplog.at_level(logging.WARNING, logger="menhir.services.scalar_state_service"):
        out = svc.repair_incomplete_reconciliations(committed_merges=merges)

    assert out["errored_merge_op_ids"] == ["op1"]
    assert out["merge_op_ids"] == []
    assert assertions.receipts == set()
    records = [r for r in caplog.records if r.name == "menhir.services.scalar_state_service"]
    assert len(records) == 1                       # exactly ONE line for the fenced op
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None                 # no traceback, no exc_info
    assert "op1" in record.getMessage()

    # the next pass, once the fence opens, completes it
    assertions.fenced = False
    out2 = svc.repair_incomplete_reconciliations(committed_merges=merges)
    assert out2["merge_op_ids"] == ["op1"] and out2["errored_merge_op_ids"] == []
    assert assertions.receipts == {("op1", "ENTITY_MERGE", None)}
