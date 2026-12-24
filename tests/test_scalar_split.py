"""Offline: ENTITY_SPLIT / ENTITY_SPLIT_UNDO scalar reconciliation (unit 5a).

Fakes model the durable claim ownership, :AssertionRebind rows, :ScalarReconcile receipts and
Views so handler orchestration, receipts, statuses, kind validation, ValueError and empty keys are
exercised without Neo4j. Graph-statement behaviour is covered in tests/test_scalar_split_live.py.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.infrastructure.publish_fence import GateFence
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.scalar_state_service import ScalarStateService

pytestmark = pytest.mark.unit


def _row(
    assertion_id: str, subject_uuid: str, attribute: str, value: int, valid_at: str, *,
    source_key: str, namespace: str = "ns", operation: str = "absolute", **extra: Any,
) -> dict[str, Any]:
    row = {
        "assertion_id": assertion_id, "subject_uuid": subject_uuid,
        "subject_display": subject_uuid, "attribute": attribute, "scope": "",
        "value_kind": "count", "unit": "", "operation": operation, "value": value,
        "valid_at": valid_at, "learned_at": valid_at, "evidence_tier": "user",
        "episode_uuid": f"ep-{assertion_id}", "binding_pending": False, "superseded": False,
        "claim_key": f"ck-{assertion_id}", "source_key": source_key, "namespace": namespace,
        "count_status": None, "count_attempts": 0, "count_decided_at": None,
        "projection_pending": False, "count_target_id": None, "count_reason": None,
        "count_merge_op_id": None, "count_object": "model kit", "count_item": "",
        "count_action": "", "importance": "",
    }
    row.update(extra)
    return row


class _SplitAssertions:
    """Stateful in-memory assertions, heads, owner edges, rebinds, receipts and entities."""

    def __init__(
        self, rows: list[dict[str, Any]], *, entities: dict[str, str | None] | None = None,
        blocked: set[str] | None = None,
    ) -> None:
        self.rows = [dict(r) for r in rows]
        self.heads = {r["source_key"]: r["subject_uuid"] for r in self.rows if r.get("source_key")}
        self.entities = {
            u: {"uuid": u, "split_by_op": op} for u, op in (entities or {}).items()
        }
        self.owner_edges = {(r["subject_uuid"], r["assertion_id"]) for r in self.rows}
        self.rebinds: list[dict[str, Any]] = []
        self.receipts: dict[tuple[str, str, str | None], str] = {}
        self.blocked = set(blocked or ())
        self.restore_calls = 0

    def materializable_assertions_for_entity(self, subject_uuid, *, namespace=None):
        return [dict(r) for r in self.rows
                if r["subject_uuid"] == subject_uuid
                and not r.get("binding_pending") and not r.get("superseded")
                and (namespace is None or r.get("namespace") == namespace)]

    def _in_ns(self, row: dict[str, Any], namespace: str | None) -> bool:
        return namespace is None or row.get("namespace") == namespace

    def _move_edge(self, aid: str, old: str, new: str) -> None:
        self.owner_edges.discard((old, aid))
        self.owner_edges.add((new, aid))

    def _rearm_repeats(self, moved: list[dict[str, Any]]) -> None:
        for m in moved:
            for t in self.rows:
                if (t.get("count_status") in ("repeat", "same_event")
                        and t.get("count_target_id") == m["assertion_id"]
                        and t["subject_uuid"] != m["subject_uuid"]
                        and (t.get("namespace") or "") == (m.get("namespace") or "")):
                    t["count_attempts"] = 0
                    t["count_decided_at"] = None
                    t["projection_pending"] = True

    def _reopen_receipts(self, operation_id: str, operation_kind: str,
                         namespace: str | None) -> None:
        for key in list(self.receipts):
            op, kind, ns = key
            if op == operation_id and kind == operation_kind and (namespace is None or ns == namespace):
                self.receipts[key] = "pending"

    def rebind_assertions(self, *, absorbed_uuid, survivor_uuid, merge_op_id,
                          namespace=None, operation_kind="ENTITY_MERGE"):
        if operation_kind not in TypedAssertionRepository.RECONCILE_KINDS:
            raise ValueError("bad operation_kind")
        candidates = [r for r in self.rows
                      if r["subject_uuid"] == absorbed_uuid and self._in_ns(r, namespace)]
        if any(r.get("namespace") in self.blocked for r in candidates):
            raise AssertionRebindFenced
        moved = []
        for r in candidates:
            key = f"{merge_op_id}::{r['assertion_id']}"
            if not any(rb["rebind_key"] == key for rb in self.rebinds):
                self.rebinds.append({
                    "rebind_key": key, "merge_op_id": merge_op_id,
                    "assertion_id": r["assertion_id"], "from": absorbed_uuid,
                    "to": survivor_uuid, "source_key": r["source_key"],
                    "namespace": r.get("namespace"),
                })
            r["subject_uuid"] = survivor_uuid
            self._move_edge(r["assertion_id"], absorbed_uuid, survivor_uuid)
            self.heads[r["source_key"]] = survivor_uuid
            if r.get("operation") == "occurrence" and r.get("count_status") is not None:
                r["count_attempts"] = 0
                r["count_decided_at"] = None
                r["projection_pending"] = True
                r["count_merge_op_id"] = merge_op_id
                if r["count_status"] == "counted":
                    r["count_status"] = "uncertain"
                    r["count_reason"] = "merged"
                    r["count_target_id"] = None
            moved.append(r)
        self._rearm_repeats(moved)
        if moved:
            self._reopen_receipts(merge_op_id, operation_kind, namespace)
        return {"rebound": len(moved), "source_keys": [r["source_key"] for r in moved]}

    def rebind_split_assertions(self, *, original_uuid, new_uuid, split_op_id,
                                source_keys, namespace=None):
        if not original_uuid.strip() or not new_uuid.strip() or not split_op_id.strip():
            raise ValueError("blank ids")
        keys = [str(k).strip() for k in source_keys if str(k).strip()]
        if not keys:
            return {"rebound": 0, "source_keys": []}
        target = self.entities.get(new_uuid)
        if target is None or target.get("split_by_op") != split_op_id:
            return {"rebound": 0, "source_keys": []}
        candidates = [r for r in self.rows
                      if r["subject_uuid"] == original_uuid
                      and r["source_key"] in keys and self._in_ns(r, namespace)]
        if namespace is not None and namespace in self.blocked:
            raise AssertionRebindFenced
        if namespace is None and any(r.get("namespace") in self.blocked for r in candidates):
            raise AssertionRebindFenced
        moved = []
        for r in candidates:
            key = f"{split_op_id}::{r['assertion_id']}"
            if not any(rb["rebind_key"] == key for rb in self.rebinds):
                self.rebinds.append({
                    "rebind_key": key, "merge_op_id": split_op_id,
                    "assertion_id": r["assertion_id"], "from": original_uuid,
                    "to": new_uuid, "source_key": r["source_key"],
                    "namespace": r.get("namespace"),
                })
            r["subject_uuid"] = new_uuid
            self._move_edge(r["assertion_id"], original_uuid, new_uuid)
            self.heads[r["source_key"]] = new_uuid
            if r.get("operation") == "occurrence" and r.get("count_status") is not None:
                r["count_attempts"] = 0
                r["count_decided_at"] = None
                r["projection_pending"] = True
            moved.append(r)
        self._rearm_repeats(moved)
        if moved:
            self._reopen_receipts(split_op_id, "ENTITY_SPLIT", namespace)
        return {"rebound": len(moved), "source_keys": [r["source_key"] for r in moved]}

    def split_claim_state(self, *, original_uuid, new_uuid, split_op_id, source_keys,
                          namespace=None):
        target = self.entities.get(new_uuid)
        target_present = target is not None and target.get("split_by_op") == split_op_id
        keys = {str(k).strip() for k in source_keys if str(k).strip()}
        rebind_keys = {rb["rebind_key"] for rb in self.rebinds}
        stranded = sum(
            1 for r in self.rows
            if not r.get("superseded")
            and r["source_key"] in keys
            and r["subject_uuid"] != new_uuid
            and self._in_ns(r, namespace)
            and f"{split_op_id}::{r['assertion_id']}" not in rebind_keys
        )
        return {"target_present": target_present, "stranded": stranded}

    def split_rebound_source_keys(self, split_op_id):
        return sorted({rb["source_key"] for rb in self.rebinds
                       if rb["merge_op_id"] == split_op_id})

    def record_reconcile_receipt(self, *, operation_id, operation_kind, merge_op_id=None,
                                 namespace=None):
        if operation_kind not in TypedAssertionRepository.RECONCILE_KINDS:
            raise ValueError("bad operation_kind")
        self.receipts[(operation_id, operation_kind, namespace)] = "complete"

    def record_reconcile_intent(self, *, operation_id, operation_kind, merge_op_id=None,
                                namespace=None):
        key = (operation_id, operation_kind, namespace)
        if self.receipts.get(key) != "complete":
            self.receipts[key] = "pending"

    def reconcile_complete(self, operation_id, *, operation_kind=None, namespace=None,
                           any_namespace=False):
        for (op, kind, ns), status in self.receipts.items():
            if op != operation_id or status != "complete":
                continue
            if operation_kind is not None and kind != operation_kind:
                continue
            if any_namespace or ns == namespace:
                return True
        return False

    def restore_rebound_assertions(self, *, merge_op_id, namespace=None):
        self.restore_calls += 1
        raise AssertionError("restore_rebound_assertions must not run for splits")


class _StatefulViews:
    def __init__(self) -> None:
        self.current: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    def read_gate_fence(self, namespace):
        return GateFence(epoch=0)

    def record_scalar_state(self, **kw):
        slot = (kw["subject_uuid"], kw["attribute"], kw["scope"], kw["value_kind"], kw["unit"])
        vk = "::".join(slot)
        self.current[slot] = {
            "subject_uuid": kw["subject_uuid"], "view_key": vk,
            "attribute": kw["attribute"], "scope": kw["scope"],
            "value_kind": kw["value_kind"], "unit": kw["unit"], "value": kw["value"],
        }
        return {"view_key": vk}

    def list_scalar_state_views(self, *, subject_uuid, namespace=None):
        return [dict(v) for v in self.current.values() if v["subject_uuid"] == subject_uuid]

    def retire_scalar_state(self, *, view_key):
        for slot, v in list(self.current.items()):
            if v["view_key"] == view_key:
                del self.current[slot]
                return True
        return False

    def value_for(self, subject_uuid, attribute):
        for (su, at, *_r), v in self.current.items():
            if su == subject_uuid and at == attribute:
                return v["value"]
        return None


def _svc(rows, *, entities=None, blocked=None):
    assertions = _SplitAssertions(rows, entities=entities, blocked=blocked)
    views = _StatefulViews()
    return ScalarStateService(assertions, views), assertions, views


def _row_by_id(assertions: _SplitAssertions, aid: str) -> dict[str, Any]:
    return next(r for r in assertions.rows if r["assertion_id"] == aid)


TS = "2026-07-01T00:00:00+00:00"


def test_a_offline_split_moves_subset_and_both_views_are_rebuilt():
    rows = [
        _row("aMove", "O", "owned", 5, TS, source_key="k-move"),
        _row("aKeep", "O", "sold", 7, TS, source_key="k-keep"),
    ]
    svc, assertions, views = _svc(rows, entities={"N": "S"})
    out = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k-move"],
        namespace="ns")
    assert out["status"] == "complete" and out["rebound"] == 1
    assert _row_by_id(assertions, "aMove")["subject_uuid"] == "N"
    assert _row_by_id(assertions, "aKeep")["subject_uuid"] == "O"
    assert assertions.heads["k-move"] == "N" and assertions.heads["k-keep"] == "O"
    assert ("N", "aMove") in assertions.owner_edges
    assert ("O", "aMove") not in assertions.owner_edges and ("O", "aKeep") in assertions.owner_edges
    assert views.value_for("N", "owned") == 5 and views.value_for("N", "sold") is None
    assert views.value_for("O", "sold") == 7 and views.value_for("O", "owned") is None
    assert assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")


@pytest.mark.parametrize("entities", [{}, {"N": "other-op"}])
def test_b_offline_missing_target_or_other_split_moves_nothing_and_no_receipt(entities):
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    svc, assertions, views = _svc(rows, entities=entities)
    svc.rebuild_scalar_projections = lambda *a, **k: (_ for _ in ()).throw(  # type: ignore[method-assign]
        AssertionError("target missing must not rebuild"))
    out = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    assert out["status"] == "target_missing" and out["rebound"] == 0
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "O"
    assert assertions.heads["k1"] == "O" and ("O", "a1") in assertions.owner_edges
    assert assertions.rebinds == []
    assert not assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")
    assert views.value_for("O", "owned") is None


def test_c_offline_closed_fence_refuses_and_writes_nothing():
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    svc, assertions, views = _svc(rows, entities={"N": "S"}, blocked={"ns"})
    with pytest.raises(AssertionRebindFenced):
        svc.handle_split(
            original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"],
            namespace="ns")
    assert assertions.rebinds == [] and assertions.receipts == {}
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "O"
    assert assertions.heads["k1"] == "O"
    assert assertions.owner_edges == {("O", "a1")}
    assert views.value_for("O", "owned") is None


def test_d_offline_rebuild_failure_leaves_no_receipt_and_retry_moves_nothing():
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    svc, assertions, _views = _svc(rows, entities={"N": "S"})
    real_rebuild = svc.rebuild_scalar_projections

    def boom(*args, **kwargs):
        raise RuntimeError("rebuild boom")

    svc.rebuild_scalar_projections = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        svc.handle_split(
            original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"],
            namespace="ns")
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "N"
    assert not assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")

    svc.rebuild_scalar_projections = real_rebuild  # type: ignore[method-assign]
    again = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    assert again["status"] == "complete" and again["rebound"] == 0
    assert len(assertions.rebinds) == 1
    assert assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")


def test_e_offline_original_entity_gone_claims_still_move():
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    svc, assertions, views = _svc(rows, entities={"N": "S"})   # O Entity absent
    out = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    assert out["status"] == "complete" and out["rebound"] == 1
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "N"
    assert assertions.heads["k1"] == "N"
    assert ("N", "a1") in assertions.owner_edges and ("O", "a1") not in assertions.owner_edges
    assert views.value_for("N", "owned") == 5
    assert assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")


def test_f_offline_claims_already_taken_by_x_are_stranded_and_no_receipt():
    rows = [_row("a1", "X", "owned", 5, TS, source_key="k1")]
    assertions = _SplitAssertions(rows, entities={"N": "S"})
    assertions.owner_edges = {("X", "a1")}
    views = _StatefulViews()
    svc = ScalarStateService(assertions, views)
    out = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    assert out["status"] == "partial" and out["stranded"] == 1 and out["rebound"] == 0
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "X"
    assert ("X", "a1") in assertions.owner_edges
    assert not assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns")


def test_g_offline_split_undo_moves_n_claims_back_and_retires_n_views():
    rows = [
        _row("a1", "O", "owned", 5, TS, source_key="k1"),
        _row("a2", "O", "sold", 8, TS, source_key="k2"),
    ]
    svc, assertions, views = _svc(rows, entities={"N": "S"})
    svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"],
        namespace="ns")
    assert views.value_for("N", "owned") == 5 and views.value_for("O", "owned") is None
    out = svc.handle_split_undo(
        original_uuid="O", new_uuid="N", split_op_id="S", undo_op_id="U", namespace="ns")
    assert out["absorbed_uuid"] == "N" and out["survivor_uuid"] == "O"
    assert out["merge_op_id"] == "U"
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "O"
    assert _row_by_id(assertions, "a2")["subject_uuid"] == "O"
    assert assertions.heads["k1"] == "O" and assertions.heads["k2"] == "O"
    assert ("O", "a1") in assertions.owner_edges and ("N", "a1") not in assertions.owner_edges
    assert views.value_for("N", "owned") is None
    assert views.value_for("O", "owned") == 5 and views.value_for("O", "sold") == 8
    assert assertions.reconcile_complete("U", operation_kind="ENTITY_SPLIT_UNDO", namespace="ns")
    assert assertions.restore_calls == 0
    assert any(rb["merge_op_id"] == "S" for rb in assertions.rebinds)   # S rows survive


def test_h_offline_split_undo_leaves_claim_returned_to_older_owner_a():
    rows = [
        _row("a1", "O", "owned", 5, TS, source_key="k1"),
        _row("a2", "O", "sold", 8, TS, source_key="k2"),
    ]
    svc, assertions, _views = _svc(rows, entities={"N": "S"})
    svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1", "k2"],
        namespace="ns")
    # An unmerge gives a2 back to an older owner A before the split undo runs.
    r = _row_by_id(assertions, "a2")
    r["subject_uuid"] = "A"
    assertions._move_edge("a2", "N", "A")
    assertions.heads["k2"] = "A"

    svc.handle_split_undo(
        original_uuid="O", new_uuid="N", split_op_id="S", undo_op_id="U", namespace="ns")
    assert _row_by_id(assertions, "a1")["subject_uuid"] == "O"
    assert _row_by_id(assertions, "a2")["subject_uuid"] == "A"
    assert ("A", "a2") in assertions.owner_edges and ("N", "a2") not in assertions.owner_edges
    assert assertions.heads["k2"] == "A"
    assert assertions.reconcile_complete("U", operation_kind="ENTITY_SPLIT_UNDO", namespace="ns")


def test_i_offline_newer_version_claim_on_n_returns_to_o_on_undo():
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    svc, assertions, _views = _svc(rows, entities={"N": "S"})
    svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    new_row = _row("a2", "N", "owned", 6, TS, source_key="k1")
    assertions.rows.append(new_row)
    assertions.owner_edges.add(("N", "a2"))
    svc.handle_split_undo(
        original_uuid="O", new_uuid="N", split_op_id="S", undo_op_id="U", namespace="ns")
    assert _row_by_id(assertions, "a2")["subject_uuid"] == "O"
    assert assertions.heads["k1"] == "O"
    assert ("O", "a2") in assertions.owner_edges and ("N", "a2") not in assertions.owner_edges


def test_j_offline_split_is_namespace_scoped():
    rows = [
        _row("aA", "O", "owned", 5, TS, source_key="k1", namespace="ns-a"),
        _row("aB", "O", "owned", 7, TS, source_key="k1", namespace="ns-b"),
    ]
    svc, assertions, _views = _svc(rows, entities={"N": "S"})
    out = svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"],
        namespace="ns-a")
    assert out["status"] == "complete"
    assert _row_by_id(assertions, "aA")["subject_uuid"] == "N"
    assert _row_by_id(assertions, "aB")["subject_uuid"] == "O"
    assert assertions.heads["k1"] == "N"
    assert [rb["namespace"] for rb in assertions.rebinds] == ["ns-a"]
    assert assertions.reconcile_complete("S", operation_kind="ENTITY_SPLIT", namespace="ns-a")


def test_k_offline_counted_repeat_on_other_subject_is_rearmed_when_target_moves():
    rows = [
        _row("m1", "O", "model_kit_count", 1, TS, source_key="k1", operation="occurrence",
             count_status="counted", count_attempts=3),
        _row("t1", "O", "model_kit_count", 1, TS, source_key="k-keep", operation="occurrence",
             count_status="repeat", count_target_id="m1", count_attempts=4),
    ]
    svc, assertions, _views = _svc(rows, entities={"N": "S"})
    svc.handle_split(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    moved = _row_by_id(assertions, "m1")
    assert moved["subject_uuid"] == "N" and moved["count_status"] == "counted"
    assert moved["count_attempts"] == 0 and moved["count_decided_at"] is None
    assert moved["projection_pending"] is True
    repeat = _row_by_id(assertions, "t1")
    assert repeat["subject_uuid"] == "O" and repeat["count_status"] == "repeat"
    assert repeat["count_attempts"] == 0 and repeat["count_decided_at"] is None
    assert repeat["projection_pending"] is True


class _StubExecute:
    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query, params=None, **kwargs):
        self.calls.append((query, params or {}))
        return self.rows.pop(0) if self.rows else []


def test_l_offline_rebind_default_kind_reopens_only_entity_merge_receipt():
    rows = [_row("a1", "O", "owned", 5, TS, source_key="k1")]
    assertions = _SplitAssertions(rows)
    assertions.record_reconcile_receipt(
        operation_id="op1", operation_kind="ENTITY_MERGE", namespace="ns")
    assertions.record_reconcile_receipt(
        operation_id="op1", operation_kind="ENTITY_SPLIT", namespace="ns")
    assertions.rebind_assertions(
        absorbed_uuid="O", survivor_uuid="N", merge_op_id="op1", namespace="ns")
    assert not assertions.reconcile_complete(
        "op1", operation_kind="ENTITY_MERGE", namespace="ns")
    assert assertions.reconcile_complete("op1", operation_kind="ENTITY_SPLIT", namespace="ns")

    stub = _StubExecute()
    repo = TypedAssertionRepository(stub)
    repo.rebind_assertions(absorbed_uuid="O", survivor_uuid="N", merge_op_id="op1")
    query, params = stub.calls[0]
    assert params["operation_kind"] == "ENTITY_MERGE"
    assert "operation_kind: $operation_kind" in query
    assert params["receipt_key"] == repo._receipt_key("op1", "ENTITY_MERGE", None)
    with pytest.raises(ValueError):
        repo.rebind_assertions(
            absorbed_uuid="O", survivor_uuid="N", merge_op_id="op1", operation_kind="BOGUS")
    for kind in ("ENTITY_SPLIT", "ENTITY_SPLIT_UNDO"):
        assert kind in repo.RECONCILE_KINDS


def test_rebind_split_validation_empty_keys_and_statement_shape():
    stub = _StubExecute([[]])
    repo = TypedAssertionRepository(stub)
    assert repo.rebind_split_assertions(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=[]) == {
            "rebound": 0, "source_keys": []}
    assert stub.calls == []
    with pytest.raises(ValueError):
        repo.rebind_split_assertions(
            original_uuid=" ", new_uuid="N", split_op_id="S", source_keys=["k"])
    with pytest.raises(ValueError):
        repo.rebind_split_assertions(
            original_uuid="O", new_uuid="", split_op_id="S", source_keys=["k"])
    with pytest.raises(ValueError):
        repo.rebind_split_assertions(
            original_uuid="O", new_uuid="N", split_op_id=" ", source_keys=["k"])

    repo.rebind_split_assertions(
        original_uuid="O", new_uuid="N", split_op_id="S", source_keys=["k1"], namespace="ns")
    query, params = stub.calls[-1]
    flat = " ".join(query.split())
    lock = flat.index("MERGE (f:EvidenceNamespaceFence {namespace_key: lock_key})")
    target = flat.index("MATCH (n:Entity {uuid: $new, split_by_op: $op})")
    rematch = flat.index("OPTIONAL MATCH (a1:TypedAssertion {subject_uuid: $original})")
    assert lock < target < rematch
    assert "SET n._merge_lock = true REMOVE n._merge_lock" in flat
    assert flat.count("MERGE (f:EvidenceNamespaceFence") == 1
    assert "EXISTS {" not in flat and "COUNT {" not in flat
    assert "r.merge_op_id = $op" in flat and "r.from_uuid = $original" in flat
    assert "r.to_uuid = $new" in flat
    assert "MATCH (h:TypedAssertionHead {source_key: sk})" in flat
    assert "count_target_id: m.assertion_id" in flat
    assert "SET rc.status = 'pending'" in flat
    assert params["source_keys"] == ["k1"] and params["namespace"] == "ns"
    assert params["receipt_key"] == repo._receipt_key("S", "ENTITY_SPLIT", "ns")


def test_failed_namespace_lookup_leaves_the_op_incomplete_and_never_stops_the_pass():
    svc, assertions, _views = _svc(
        [_row("a1", "O", "owned", 5, "2026-07-01T00:00:00+00:00", source_key="k1")],
        entities={"O": None, "N": "S"})

    def _boom(**_kwargs):
        raise RuntimeError("lookup boom")

    assertions.namespaces_for_split = _boom
    assertions.namespaces_for_split_undo = _boom

    out = svc.repair_incomplete_reconciliations(
        committed_splits=[{"op_id": "S", "original_uuid": "O", "new_uuid": "N",
                           "source_keys": ["k1"]}],
        committed_split_undos=[{"op_id": "U", "split_op_id": "S",
                                "original_uuid": "O", "new_uuid": "N"}])

    assert out["incomplete_split_op_ids"] == ["S"]
    assert out["incomplete_split_undo_op_ids"] == ["U"]
    assert out["repaired"] == 0
    assert assertions.receipts == {}
