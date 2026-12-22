"""Offline checks: no repair row is created while a namespace erase holds the fence (property P).

T1 the activation claim statement (lock, then closed check, then re-MATCH); T4 the ingest-apply
service turns the producer's refusal into ``ApplyRefused`` and stays resumable; T5 the Falkor
member-listed delete treats a short count as a failure; plus the two receipt producers' statements.
The online counterparts are in ``test_erasure_repair_row_fence_online.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import _delete_selected
from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
    FalkorViewProjectionRepairRepository,
)
from menhir.infrastructure.namespace_erase_members import ErasureMembersChangedError
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.infrastructure.view_projection_repair import (
    ScalarReceiptsFenced,
    ViewProjectionRepairRepository,
)
from menhir.services import ingest_apply_projections as proj
from menhir.services.ingest_apply import ApplyRefused
from tests.test_ingest_apply_projections import Env

pytestmark = pytest.mark.unit


class _Stub:
    def __init__(self, rows: list[list[dict[str, Any]]] | None = None) -> None:
        self.rows = list(rows or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        return self.rows.pop(0) if self.rows else []


def _flat(query: str) -> str:
    return " ".join(query.split())


# ------------------------------------------------------------------ T1: the activation claim


def _claim_query() -> tuple[str, dict[str, Any]]:
    stub = _Stub([[]])
    TypedAssertionRepository(stub).claim_due_scalar_activations(
        as_of="2026-07-22T12:00:00+00:00", namespaces=["ns-a"], limit=5
    )
    query, params = stub.calls[0]
    return _flat(query), params


def test_claim_locks_every_fence_before_it_matches_the_assertions_again() -> None:
    query, params = _claim_query()
    lock = query.index("MERGE (f:EvidenceNamespaceFence {namespace_key: lock_key})")
    rematch = query.index("MATCH (a:TypedAssertion {assertion_id: chosen_id})")
    assert lock < rematch
    assert query.count("MERGE (f:EvidenceNamespaceFence") == 1
    assert set(params) == {"as_of", "namespaces", "limit"}
    # writing the fence is what takes its lock; without this the claim would only read it
    assert "f.lock_nonce = $as_of" in query[lock:rematch]
    # the lock keys are taken in sorted order
    assert "WITH chosen_ids, lock_key ORDER BY lock_key" in query
    assert query.index("ORDER BY lock_key") < lock


def test_claim_judges_closed_on_the_locked_fence_after_all_locks() -> None:
    query, _ = _claim_query()
    lock = query.index("MERGE (f:EvidenceNamespaceFence")
    aggregate = query.index("WITH chosen_ids, collect(f) AS locked_fences")
    closed_check = query.index("[g IN locked_fences WHERE coalesce(size(g.erasing_ops), 0) = 0")
    rematch = query.index("MATCH (a:TypedAssertion {assertion_id: chosen_id})")
    assert lock < aggregate < closed_check < rematch
    assert "IN open_keys" in query[rematch:]


def test_claim_prefilters_closed_namespaces_before_the_limit() -> None:
    query, _ = _claim_query()
    limit = query.index("LIMIT $limit")
    assert query.index("OPTIONAL MATCH (pre:EvidenceNamespaceFence)") < limit
    assert query.index("coalesce(size(pre.erasing_ops), 0) = 0") < limit
    assert query.count("LIMIT $limit") == 1


def test_claim_checks_every_due_condition_again_after_the_lock() -> None:
    query, _ = _claim_query()
    after_lock = query[query.index("MATCH (a:TypedAssertion {assertion_id: chosen_id})"):]
    for condition in (
        "NOT coalesce(a.superseded, false)",
        "NOT coalesce(a.binding_pending, false)",
        "a.valid_at <= datetime($as_of)",
        "coalesce(a.activation_pending, a.valid_at > a.recorded_at)",
        "IN $namespaces",
    ):
        assert condition in after_lock, condition
    assert after_lock.index("IN open_keys") < after_lock.index("SET a.activation_pending = false")
    assert after_lock.index("SET a.activation_pending = false") < after_lock.index("MERGE (rr:ScalarProjectionRepair")


# ------------------------------------------------------------------ producers' statements


def test_neo4j_producer_locks_sorted_keys_then_creates_only_when_open() -> None:
    stub = _Stub([[{"closed": False, "created": 2}]])
    targets = [
        {"kind": "scalar_state", "namespace": "ns-b", "subject_uuid": "s1"},
        {"kind": "scalar_state", "namespace": "ns-a", "subject_uuid": "s2"},
        {"kind": "scalar_history", "namespace": "ns-a", "subject_uuid": "s2"},
    ]
    assert ViewProjectionRepairRepository(stub).produce_scalar_rebuild_receipts(
        operation_id="op-1", targets=targets
    ) == 2
    query, params = stub.calls[0]
    flat = _flat(query)
    assert params["fence_keys"] == ["ns-a", "ns-b"]
    lock = flat.index("MERGE (f:EvidenceNamespaceFence")
    closed = flat.index("AS closed")
    create = flat.index("MERGE (rr:ViewProjectionRepair")
    assert lock < closed < create
    assert "CASE WHEN NOT closed AND row IS NOT NULL" in flat


def test_neo4j_producer_raises_when_the_batch_is_closed_and_message_has_no_keys() -> None:
    stub = _Stub([[{"closed": True, "created": 0}]])
    with pytest.raises(ScalarReceiptsFenced) as raised:
        ViewProjectionRepairRepository(stub).produce_scalar_rebuild_receipts(
            operation_id="op-1",
            targets=[{"kind": "scalar_state", "namespace": "secret-ns", "subject_uuid": "s1"}],
        )
    assert "secret-ns" not in str(raised.value)


def test_a_missing_closed_key_or_row_counts_as_open() -> None:
    target = {"kind": "scalar_state", "namespace": "ns-a", "subject_uuid": "s1"}
    assert ViewProjectionRepairRepository(_Stub([[{"created": 1}]])).produce_scalar_rebuild_receipts(
        operation_id="op-1", targets=[target]
    ) == 1
    assert ViewProjectionRepairRepository(_Stub([[]])).produce_scalar_rebuild_receipts(
        operation_id="op-1", targets=[target]
    ) == 0
    falkor = FalkorViewProjectionRepairRepository(_Stub([[{"created": True}]]))
    assert falkor.produce_scalar_rebuild_receipts(operation_id="op-1", targets=[target]) == 1


def test_falkor_producer_locks_the_fence_in_the_same_statement_and_raises_when_closed() -> None:
    stub = _Stub([[{"closed": True, "created": False}]])
    target = {"kind": "scalar_state", "namespace": "ns-a", "subject_uuid": "s1"}
    with pytest.raises(ScalarReceiptsFenced):
        FalkorViewProjectionRepairRepository(stub).produce_scalar_rebuild_receipts(
            operation_id="op-1", targets=[target]
        )
    query, params = stub.calls[0]
    flat = _flat(query)
    assert params["fence_key"] == "ns-a"
    assert flat.index("MERGE (f:EvidenceNamespaceFence") < flat.index("coalesce(size(f.erasing_ops), 0) > 0 AS closed")
    assert flat.index("AS closed") < flat.index("MERGE (r:ViewProjectionRepair")
    assert "FOREACH (_ IN CASE WHEN closed THEN [] ELSE [1] END | MERGE (r:ViewProjectionRepair" in flat
    assert "datetime()" not in flat


# ------------------------------------------------------------------ T4: the service


class _FencedRepairs:
    """Wraps the in-memory repairs fake; the producer refuses while ``closed`` is set."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.closed = True

    def produce_scalar_rebuild_receipts(self, *, operation_id: str, targets: list[dict[str, str]]) -> int:
        if self.closed:
            raise ScalarReceiptsFenced
        return self.inner.produce_scalar_rebuild_receipts(operation_id=operation_id, targets=targets)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def test_a_closed_namespace_refuses_the_run_and_leaves_it_resumable(tmp_path: Path) -> None:
    env = Env(tmp_path, [("a", "s1"), ("b", "s2")], ["a", "b"])
    sha = env.dry()["manifest_sha256"]
    fenced = _FencedRepairs(env.repairs)
    env.repairs = fenced  # type: ignore[assignment]

    with pytest.raises(ApplyRefused, match="erase is in progress") as raised:
        env.apply(sha)
    assert "run the same command again" in str(raised.value)
    row = env.store.get(sha)
    assert row is not None
    assert row["state"] == "INCOMPLETE" and row["owner_token"] is None
    assert not row.get("receipts_produced")
    assert env.service.calls == []

    fenced.closed = False  # the erase finished: the same command resumes and is idempotent
    assert env.apply(sha, owner="owner-2").state == "APPLIED"
    assert env.apply(sha, owner="owner-3").state == "APPLIED"
    assert proj.STAGE == "projections"


def test_a_rerun_after_the_erase_removed_a_target_asks_for_a_new_dry_run(tmp_path: Path) -> None:
    env = Env(tmp_path, [("a", "s1"), ("b", "s2")], ["a", "b"])
    sha = env.dry()["manifest_sha256"]
    fenced = _FencedRepairs(env.repairs)
    env.repairs = fenced  # type: ignore[assignment]
    with pytest.raises(ApplyRefused, match="erase is in progress"):
        env.apply(sha)

    fenced.inner.subjects.remove(("a", "s1"))  # what the erase did
    fenced.closed = False
    with pytest.raises(ApplyRefused, match="gone from the graph .*re-run the dry run") as raised:
        env.apply(sha, owner="owner-2")

    assert "s1" not in str(raised.value)
    assert fenced.inner.receipts == {} and env.service.calls == []
    row = env.store.get(sha)
    assert row is not None and row["owner_token"] is None
    new_sha = env.dry()["manifest_sha256"]
    assert new_sha != sha
    assert env.apply(new_sha, owner="owner-3").state == "APPLIED"


def test_a_rerun_ignores_subjects_that_appeared_since_the_approval(tmp_path: Path) -> None:
    env = Env(tmp_path, [("a", "s1")], ["a"])
    sha = env.dry()["manifest_sha256"]
    fenced = _FencedRepairs(env.repairs)
    env.repairs = fenced  # type: ignore[assignment]
    with pytest.raises(ApplyRefused, match="erase is in progress"):
        env.apply(sha)

    fenced.inner.subjects.append(("a", "s-new"))
    fenced.closed = False
    assert env.apply(sha, owner="owner-2").state == "APPLIED"
    assert {r["target"]["subject_uuid"] for r in fenced.inner.receipts.values()} == {"s1"}


def test_a_resume_with_every_receipt_present_does_not_call_the_producer(tmp_path: Path) -> None:
    env = Env(tmp_path, [("a", "s1"), ("b", "s2")], ["a", "b"])
    sha = env.dry()["manifest_sha256"]
    assert env.apply(sha, max_rebuilds=1).stopped == "rebuild_budget"
    env.repairs = _FencedRepairs(env.repairs)  # type: ignore[assignment]  # closes after the scope check
    assert env.apply(sha, owner="owner-2").state == "APPLIED"


# ------------------------------------------------------------------ T5: the short count


def _delete(deleted: int | None, rows: list[dict[str, Any]]) -> int:
    stub = _Stub([[] if deleted is None else [{"deleted": deleted}]])
    return _delete_selected(stub, "TurnEvidence", rows)  # type: ignore[arg-type]


def test_delete_selected_raises_on_a_short_count_and_not_on_an_equal_one() -> None:
    rows = [{"id": 1, "identity": "a"}, {"id": 2, "identity": "b"}]
    assert _delete(2, rows) == 2
    with pytest.raises(ErasureMembersChangedError):
        _delete(1, rows)
    with pytest.raises(ErasureMembersChangedError):
        _delete(None, rows)


def test_duplicate_ids_do_not_count_as_missing() -> None:
    rows = [{"id": 1, "identity": "a"}, {"id": 1, "identity": "a"}, {"id": 2, "identity": "b"}]
    assert _delete(2, rows) == 2
    assert _delete(0, []) == 0
