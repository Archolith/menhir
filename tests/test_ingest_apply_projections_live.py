"""Scalar-rebuild queue operations of ``menhir ingest-apply --stage projections``, REAL Neo4j.

Run with:  pytest --run-online tests/test_ingest_apply_projections_live.py

Every test uses its own random namespaces / operation ids so leftovers in the throwaway graph
cannot collide.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.view_projection_repair import (
    ViewProjectionRepairRepository,
    scalar_rebuild_repair_key,
)

pytestmark = [pytest.mark.online]


def _ns() -> str:
    return f"pr-{uuid4().hex[:10]}"


def _assertion(graph: Any, subject: str, namespace: str | None, group_id: str | None = None) -> None:
    graph.execute(
        "CREATE (:TypedAssertion {uuid: $u, subject_uuid: $s, namespace: $ns, group_id: $g})",
        params={"u": uuid4().hex, "s": subject, "ns": namespace, "g": group_id},
    )


def _view(
    graph: Any, subject: str, namespace: str, *, kind: str = "scalar_state",
    current: bool = True, retired: bool = False,
) -> None:
    graph.execute(
        "CREATE (:Entity {uuid: $u, view_kind: $k, view_current: $c, retired: $r, "
        "view_subject_uuid: $s, namespace: $ns})",
        params={"u": uuid4().hex, "k": kind, "c": current, "r": retired, "s": subject, "ns": namespace},
    )


def _targets(namespace: str, subjects: list[str], kind: str = "scalar_state") -> list[dict[str, str]]:
    return [{"kind": kind, "namespace": namespace, "subject_uuid": s} for s in subjects]


def _receipt(graph: Any, key: str) -> dict[str, Any]:
    rows = graph.execute(
        "MATCH (r:ViewProjectionRepair {repair_key: $k}) RETURN properties(r) AS p",
        params={"k": key},
    )
    assert len(rows) == 1
    return dict(rows[0]["p"])


def test_list_subjects_unions_assertions_and_current_views_in_scope(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, other = _ns(), _ns()
    pre = uuid4().hex[:8]
    _assertion(graph, f"{pre}-b-assert", ns)
    _assertion(graph, f"{pre}-b-assert", ns)  # duplicate assertion: still one subject
    _assertion(graph, f"{pre}-a-group", None, group_id=ns)  # silo key falls back to group_id
    _assertion(graph, "   ", ns)  # blank subject
    _assertion(graph, f"{pre}-other-ns", other)
    _view(graph, f"{pre}-c-state", ns, kind="scalar_state")
    _view(graph, f"{pre}-d-hist", ns, kind="scalar_history")
    _view(graph, f"{pre}-b-assert", ns, kind="scalar_state")  # also has an assertion
    _view(graph, f"{pre}-e-old", ns, current=False)
    _view(graph, f"{pre}-f-retired", ns, retired=True)
    _view(graph, f"{pre}-g-timeline", ns, kind="timeline")
    _view(graph, "  ", ns)  # blank view subject
    _view(graph, f"{pre}-h-other-ns", other)

    got = repo.list_scalar_rebuild_subjects([ns])
    assert [r["subject_uuid"] for r in got] == [
        f"{pre}-a-group", f"{pre}-b-assert", f"{pre}-c-state", f"{pre}-d-hist",
    ]
    assert {r["namespace"] for r in got} == {ns}

    both = repo.list_scalar_rebuild_subjects([other, ns])
    assert [(r["namespace"], r["subject_uuid"]) for r in both] == sorted(
        (r["namespace"], r["subject_uuid"]) for r in both
    )
    assert f"{pre}-other-ns" in {r["subject_uuid"] for r in both}
    assert f"{pre}-h-other-ns" in {r["subject_uuid"] for r in both}


def test_blank_namespace_maps_to_default(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    subject = f"blankns-{uuid4().hex[:8]}"
    _assertion(graph, subject, "   ")
    got = repo.list_scalar_rebuild_subjects(["default"])
    assert {"namespace": "default", "subject_uuid": subject} in got
    assert repo.list_scalar_rebuild_subjects(["   "]) == got  # blank in scope also means default


def test_produce_creates_pending_receipts_and_is_idempotent(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, op = _ns(), f"op-{uuid4().hex}"
    targets = _targets(ns, ["s1", "s2"]) + _targets(ns, ["s1"], kind="scalar_history")
    assert repo.produce_scalar_rebuild_receipts(operation_id=op, targets=targets) == 3

    receipt = _receipt(graph, scalar_rebuild_repair_key(op, targets[0]))
    assert receipt["operation_id"] == op
    assert receipt["operation_kind"] == "INGEST_APPLY_SCALAR_REBUILD"
    assert receipt["status"] == "pending"
    assert receipt["view_kind"] == "scalar_state"
    assert receipt["view_key"] == "ingest-apply:scalar_state:s1"
    assert receipt["namespace"] == ns and receipt["namespace_key"] == ns
    assert receipt["subject_uuid"] == "s1"
    assert receipt["source_family"] == "ingest_apply" and receipt["reconstructible"] is True
    assert "created_now" not in receipt
    assert repo.receipt_status_counts(op) == {"pending": 3}

    # Complete one, then produce again: nothing is created and the completed one stays complete.
    claims = repo.claim_pending(owner_id="w1", limit=1, namespaces=[ns], operation_id=op)
    assert len(claims) == 1 and repo.complete(claims[0]) is True
    assert repo.produce_scalar_rebuild_receipts(operation_id=op, targets=targets) == 0
    assert repo.receipt_status_counts(op) == {"complete": 1, "pending": 2}
    assert _receipt(graph, claims[0].repair_key)["status"] == "complete"


def test_claim_with_operation_id_only_takes_that_operations_receipts(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, op_x, op_y = _ns(), f"op-x-{uuid4().hex}", f"op-y-{uuid4().hex}"
    repo.produce_scalar_rebuild_receipts(operation_id=op_x, targets=_targets(ns, ["x1", "x2"]))
    repo.produce_scalar_rebuild_receipts(operation_id=op_y, targets=_targets(ns, ["y1"]))

    claimed = repo.claim_pending(owner_id="w1", limit=10, namespaces=[ns], operation_id=op_x)
    assert sorted(c.subject_uuid for c in claimed) == ["x1", "x2"]
    assert repo.receipt_status_counts(op_x) == {"claimed": 2}
    assert repo.receipt_status_counts(op_y) == {"pending": 1}

    again = repo.claim_pending(owner_id="w1", limit=10, namespaces=[ns], operation_id=op_x)
    assert again == []
    only_y = repo.claim_pending(owner_id="w2", limit=10, namespaces=[ns], operation_id=op_y)
    assert [c.subject_uuid for c in only_y] == ["y1"]


def test_an_unscoped_claim_never_takes_ingest_apply_receipts(test_neo4j_repo: Any) -> None:
    # The consolidation scheduler claims without an operation id (review F2).
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, op = _ns(), f"op-{uuid4().hex}"
    repo.produce_scalar_rebuild_receipts(operation_id=op, targets=_targets(ns, ["s1"]))
    erasure_key = f"erase-{uuid4().hex}"
    graph.execute(
        "CREATE (:ViewProjectionRepair {repair_key: $k, operation_id: $k, "
        "operation_kind: 'EVIDENCE_ERASURE', namespace: $ns, namespace_key: $ns, "
        "view_uuid: $v, view_kind: 'scalar_state', status: 'pending'})",
        params={"k": erasure_key, "ns": ns, "v": uuid4().hex},
    )

    claimed = repo.claim_pending(owner_id="scheduler", limit=10, namespaces=[ns])
    assert [c.repair_key for c in claimed] == [erasure_key]
    assert repo.receipt_status_counts(op) == {"pending": 1}
    own = repo.claim_pending(owner_id="ingest", limit=10, namespaces=[ns], operation_id=op)
    assert [c.subject_uuid for c in own] == ["s1"]


def test_claim_complete_round_trip_and_fence_bump_blocks_completion(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, op = _ns(), f"op-{uuid4().hex}"
    repo.produce_scalar_rebuild_receipts(operation_id=op, targets=_targets(ns, ["s1", "s2"]))

    claims = repo.claim_pending(owner_id="w1", limit=10, namespaces=[ns], operation_id=op)
    by_subject = {c.subject_uuid: c for c in claims}
    assert set(by_subject) == {"s1", "s2"}
    assert by_subject["s1"].view_kind == "scalar_state" and by_subject["s1"].namespace == ns

    # Round trip: nothing in the graph carries the synthetic view_key, so completion is allowed.
    assert repo.complete(by_subject["s1"]) is True

    # A fence generation bump between claim and complete (an erasure) refuses the completion.
    graph.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.generation = coalesce(f.generation, 0) + 1",
        params={"ns": ns},
    )
    assert repo.complete(by_subject["s2"]) is False
    assert _receipt(graph, by_subject["s2"].repair_key)["status"] == "claimed"

    # Retryable: once the lease lapses the receipt is claimable again, under the new fence.
    graph.execute(
        "MATCH (r:ViewProjectionRepair {repair_key: $k}) "
        "SET r.lease_expires_at = datetime() - duration({seconds: 5})",
        params={"k": by_subject["s2"].repair_key},
    )
    retry = repo.claim_pending(owner_id="w2", limit=10, namespaces=[ns], operation_id=op)
    assert [c.subject_uuid for c in retry] == ["s2"]
    assert retry[0].fence_generation == by_subject["s2"].fence_generation + 1
    assert repo.complete(retry[0]) is True
    assert repo.receipt_status_counts(op) == {"complete": 2}


def test_receipt_status_counts_reflect_each_status(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = ViewProjectionRepairRepository(graph)
    ns, op = _ns(), f"op-{uuid4().hex}"
    assert repo.receipt_status_counts(op) == {}
    repo.produce_scalar_rebuild_receipts(
        operation_id=op, targets=_targets(ns, ["s1", "s2", "s3", "s4"])
    )
    assert repo.receipt_status_counts(op) == {"pending": 4}

    claims = repo.claim_pending(owner_id="w1", limit=3, namespaces=[ns], operation_id=op)
    assert len(claims) == 3
    assert repo.receipt_status_counts(op) == {"claimed": 3, "pending": 1}
    assert repo.complete(claims[0]) is True
    assert repo.fail(claims[1], "boom") is True
    assert repo.receipt_status_counts(op) == {
        "complete": 1, "failed": 1, "claimed": 1, "pending": 1,
    }
