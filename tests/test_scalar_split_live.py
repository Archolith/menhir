"""Live: ENTITY_SPLIT / ENTITY_SPLIT_UNDO scalar reconciliation (unit 5a) on both engines.

Every node is invented, carries a per-test ``test_tag`` and lives in a per-test namespace removed
on teardown. Neo4j through ``test_neo4j_repo``; FalkorDBLite through a per-test repository.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.scalar_state_service import ScalarStateService

pytestmark = pytest.mark.online

_VALID = "2026-07-01T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "scalar-split.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Any) -> Iterator[str]:
    value = f"split5a-{uuidlib.uuid4().hex[:10]}"
    try:
        yield value
    finally:
        store.execute(
            "MATCH (n) WHERE n.test_tag = $t OR n.namespace STARTS WITH $t "
            "OR n.group_id STARTS WITH $t OR n.namespace_key STARTS WITH $t DETACH DELETE n",
            params={"t": value},
        )


@pytest.fixture
def adapter(store: Any) -> Any:
    a = MemoryGraphAdapter(neo4j=store)
    a.activate_scalar_state()
    return a


def _entity(store: Any, tag: str, uuid: str, ns: str, *, split_by_op: str | None = None) -> None:
    extra = {"split_by_op": split_by_op} if split_by_op is not None else {}
    store.execute(
        "CREATE (n:Entity {uuid: $u, name: $u, namespace: $ns, group_id: $ns, test_tag: $tag}) "
        "SET n += $extra",
        params={"u": uuid, "ns": ns, "tag": tag, "extra": extra},
    )


def _claim(
    store: Any, tag: str, *, aid: str, subject: str, source_key: str, ns: str,
    attribute: str = "owned", value: int = 5, operation: str = "absolute",
    owner: str | None = "same", count_status: str | None = None,
    count_target_id: str | None = None, count_attempts: int = 0,
) -> None:
    ep = f"{tag}-ep-{aid}"
    turn = f"{tag}-turn-{aid}"
    instant = dialect_for(store).instant_parameter("valid")
    store.execute(
        """
        CREATE (t:TurnEvidence {
            turn_id: $turn, namespace: $ns,
            evidence_finalized: true, evidence_generation: 0, test_tag: $tag
        })
        CREATE (e:Episodic {uuid: $ep, namespace: $ns, group_id: $ns, test_tag: $tag})
        CREATE (e)-[:ADMITTED_ON]->(t)
        CREATE (a:TypedAssertion {
            assertion_id: $id, subject_uuid: $subj, subject_display: $subj,
            attribute: $attr, scope: '', value_kind: 'count', unit: '',
            operation: $op, value: $value, value_json: $value_json,
            stated_span: 'claim', span_start: 0, span_end: 1,
            valid_at: """ + instant + ", learned_at: " + instant + """,
            evidence_tier: 'user', perceiver_version: 'v1', episode_uuid: $ep,
            namespace: $ns, group_id: $ns, test_tag: $tag,
            superseded: false, binding_pending: false,
            source_key: $sk, claim_key: 'ck-' + $sk,
            count_status: $status, count_target_id: $target,
            count_attempts: $attempts, projection_pending: false,
            count_object: 'model kit', count_item: '', count_action: ''
        })
        MERGE (h:TypedAssertionHead {source_key: $sk})
        ON CREATE SET h.subject_uuid = $subj, h.namespace = $ns,
                      h.group_id = $ns, h.test_tag = $tag
        """,
        params={
            "id": aid, "subj": subject, "attr": attribute, "value": value, "op": operation,
            "value_json": str(value), "valid": _VALID, "ep": ep, "turn": turn, "ns": ns,
            "tag": tag, "sk": source_key, "status": count_status, "target": count_target_id,
            "attempts": count_attempts,
        },
    )
    owner_uuid = subject if owner == "same" else owner
    if owner_uuid:
        store.execute(
            "MATCH (e:Entity {uuid: $u}), (a:TypedAssertion {assertion_id: $id}) "
            "CREATE (e)-[:HAS_ASSERTION]->(a)",
            params={"u": owner_uuid, "id": aid},
        )


def _claim_row(store: Any, aid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) RETURN a.subject_uuid AS subject, "
        "a.count_status AS status, a.count_attempts AS attempts, "
        "a.count_decided_at AS decided, a.projection_pending AS pending",
        params={"id": aid},
    )
    return dict(rows[0])


def _head(store: Any, source_key: str) -> str:
    rows = store.execute(
        "MATCH (h:TypedAssertionHead {source_key: $sk}) RETURN h.subject_uuid AS s",
        params={"sk": source_key},
    )
    return str(rows[0]["s"])


def _owners(store: Any, aid: str) -> list[str]:
    rows = store.execute(
        "MATCH (e:Entity)-[:HAS_ASSERTION]->(a:TypedAssertion {assertion_id: $id}) "
        "RETURN collect(e.uuid) AS owners",
        params={"id": aid},
    )
    return sorted(rows[0]["owners"] or []) if rows else []


def _rebinds(store: Any, op: str) -> int:
    rows = store.execute(
        "MATCH (r:AssertionRebind {merge_op_id: $op}) RETURN count(r) AS c", params={"op": op})
    return int(rows[0]["c"] or 0)


def _receipt(store: Any, op: str, kind: str) -> str | None:
    rows = store.execute(
        "MATCH (rc:ScalarReconcile {operation_id: $op, operation_kind: $kind}) "
        "RETURN rc.status AS status LIMIT 1",
        params={"op": op, "kind": kind},
    )
    return str(rows[0]["status"]) if rows else None


def _svc(store: Any, adapter: Any, *, history: bool = False) -> ScalarStateService:
    return ScalarStateService(
        build_graph_backend(store).typed_assertions(), adapter,
        scalar_history_enabled=history)


def _view(adapter: Any, subject: str, ns: str, attribute: str) -> dict[str, Any] | None:
    return adapter.fetch_current_scalar_view_for_slot(
        subject_uuid=subject, attribute=attribute, scope="", value_kind="count",
        unit="", namespace=ns)


def test_a_live_split_moves_subset_and_both_entities_views_are_right(store, adapter, tag):
    ns = f"{tag}-a"
    o, n, s = f"{tag}-o", f"{tag}-n", f"{tag}-s"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-m", subject=o, source_key=f"{tag}-k1", ns=ns,
           attribute="owned", value=5)
    _claim(store, tag, aid=f"{tag}-keep", subject=o, source_key=f"{tag}-k2", ns=ns,
           attribute="sold", value=7)
    svc = _svc(store, adapter)
    svc.rebuild_scalar_projections(o, namespace=ns, history_enabled=False)
    out = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert out["status"] == "complete" and out["rebound"] == 1
    assert _claim_row(store, f"{tag}-m")["subject"] == n
    assert _claim_row(store, f"{tag}-keep")["subject"] == o
    assert _head(store, f"{tag}-k1") == n and _head(store, f"{tag}-k2") == o
    assert _owners(store, f"{tag}-m") == [n]
    assert _owners(store, f"{tag}-keep") == [o]
    assert _rebinds(store, s) == 1
    assert _receipt(store, s, "ENTITY_SPLIT") == "complete"
    assert _view(adapter, n, ns, "owned")["value"] == "5"
    assert _view(adapter, n, ns, "sold") is None
    assert _view(adapter, o, ns, "sold")["value"] == "7"
    assert _view(adapter, o, ns, "owned") is None


def test_b_live_missing_or_other_target_moves_nothing_and_writes_no_receipt(store, tag):
    ns = f"{tag}-b"
    o, n, s, other = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-other"
    _entity(store, tag, o, ns)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns)
    svc = _svc(store, None)
    missing = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert missing["status"] == "target_missing" and missing["rebound"] == 0
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _rebinds(store, s) == 0 and _receipt(store, s, "ENTITY_SPLIT") is None

    _entity(store, tag, n, ns, split_by_op=other)
    other_out = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert other_out["status"] == "target_missing"
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _rebinds(store, s) == 0 and _receipt(store, s, "ENTITY_SPLIT") is None


def test_c_live_closed_fence_refuses_and_writes_nothing(store, adapter, tag):
    ns = f"{tag}-c"
    o, n, s = f"{tag}-o", f"{tag}-n", f"{tag}-s"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns)
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0 SET f.erasing_ops = ['erase-c']",
        params={"ns": ns},
    )
    svc = _svc(store, adapter)
    with pytest.raises(AssertionRebindFenced):
        svc.handle_split(
            original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"],
            namespace=ns)
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _head(store, f"{tag}-k1") == o and _owners(store, f"{tag}-a1") == [o]
    assert _rebinds(store, s) == 0 and _receipt(store, s, "ENTITY_SPLIT") is None


def test_d_live_rebuild_failure_leaves_no_receipt_and_retry_moves_nothing(store, adapter, tag):
    ns = f"{tag}-d"
    o, n, s = f"{tag}-o", f"{tag}-n", f"{tag}-s"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns)
    svc = _svc(store, adapter)
    real = svc.rebuild_scalar_projections

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("rebuild boom")

    svc.rebuild_scalar_projections = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        svc.handle_split(
            original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"],
            namespace=ns)
    assert _claim_row(store, f"{tag}-a1")["subject"] == n
    assert _receipt(store, s, "ENTITY_SPLIT") is None
    svc.rebuild_scalar_projections = real  # type: ignore[method-assign]
    again = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert again["status"] == "complete" and again["rebound"] == 0
    assert _rebinds(store, s) == 1 and _receipt(store, s, "ENTITY_SPLIT") == "complete"


def test_e_live_merged_away_original_claims_still_move_to_new_entity(store, adapter, tag):
    ns = f"{tag}-e"
    o, n, x, s = f"{tag}-o", f"{tag}-n", f"{tag}-x", f"{tag}-s"
    _entity(store, tag, x, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, owner=None)
    svc = _svc(store, adapter)
    out = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert out["status"] == "complete" and out["rebound"] == 1
    assert _claim_row(store, f"{tag}-a1")["subject"] == n
    assert _head(store, f"{tag}-k1") == n and _owners(store, f"{tag}-a1") == [n]


def test_f_live_claim_already_on_x_is_stranded_and_writes_no_receipt(store, adapter, tag):
    ns = f"{tag}-f"
    o, n, x, s = f"{tag}-o", f"{tag}-n", f"{tag}-x", f"{tag}-s"
    _entity(store, tag, o, ns)
    _entity(store, tag, x, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=x, source_key=f"{tag}-k1", ns=ns)
    svc = _svc(store, adapter)
    out = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert out["status"] == "partial" and out["stranded"] == 1 and out["rebound"] == 0
    assert _claim_row(store, f"{tag}-a1")["subject"] == x
    assert _receipt(store, s, "ENTITY_SPLIT") is None
    assert TypedAssertionRepository(store).split_claim_state(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"],
        namespace=ns)["stranded"] == 1


def test_g_live_undo_restores_claims_and_retires_new_views(store, adapter, tag):
    ns = f"{tag}-g"
    o, n, s, u = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-u"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, value=5)
    svc = _svc(store, adapter, history=True)
    svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert _view(adapter, n, ns, "owned")["value"] == "5"
    # the committed undo deletes N (and its edges) before the scalar step runs
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    out = svc.handle_split_undo(
        original_uuid=o, new_uuid=n, split_op_id=s, undo_op_id=u, namespace=ns)
    assert out["absorbed_uuid"] == n and out["survivor_uuid"] == o
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _head(store, f"{tag}-k1") == o and _owners(store, f"{tag}-a1") == [o]
    assert _view(adapter, n, ns, "owned") is None
    history = store.execute(
        "MATCH (v:Entity {view_kind: 'scalar_history', view_subject_uuid: $u}) "
        "WHERE coalesce(v.view_current, true) AND coalesce(v.namespace, v.group_id) = $ns "
        "RETURN count(v) AS c",
        params={"u": n, "ns": ns},
    )
    assert int(history[0]["c"] or 0) == 0
    assert _view(adapter, o, ns, "owned")["value"] == "5"
    assert _receipt(store, u, "ENTITY_SPLIT_UNDO") == "complete"
    assert _rebinds(store, s) == 1                       # S rows stay as evidence


def test_h_live_undo_leaves_claim_returned_to_older_owner_a(store, adapter, tag):
    ns = f"{tag}-h"
    o, n, s, u, a = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-u", f"{tag}-older"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _entity(store, tag, a, ns)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns)
    _claim(store, tag, aid=f"{tag}-a2", subject=o, source_key=f"{tag}-k2", ns=ns)
    svc = _svc(store, adapter)
    svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s,
        source_keys=[f"{tag}-k1", f"{tag}-k2"], namespace=ns)
    store.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) "
        "SET a.subject_uuid = $older "
        "WITH a MATCH (n:Entity {uuid: $n})-[r:HAS_ASSERTION]->(a) DELETE r "
        "WITH a MATCH (older:Entity {uuid: $older}) CREATE (older)-[:HAS_ASSERTION]->(a)",
        params={"id": f"{tag}-a2", "older": a, "n": n},
    )
    store.execute(
        "MATCH (h:TypedAssertionHead {source_key: $sk}) SET h.subject_uuid = $older",
        params={"sk": f"{tag}-k2", "older": a},
    )
    svc.handle_split_undo(
        original_uuid=o, new_uuid=n, split_op_id=s, undo_op_id=u, namespace=ns)
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _claim_row(store, f"{tag}-a2")["subject"] == a
    assert _owners(store, f"{tag}-a2") == [a] and _head(store, f"{tag}-k2") == a
    assert _receipt(store, u, "ENTITY_SPLIT_UNDO") == "complete"


def test_i_live_newer_claim_with_same_source_key_on_n_returns_to_o_on_undo(store, adapter, tag):
    ns = f"{tag}-i"
    o, n, s, u = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-u"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, value=5)
    svc = _svc(store, adapter)
    svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    _claim(store, tag, aid=f"{tag}-a2", subject=n, source_key=f"{tag}-k1", ns=ns, value=6)
    # the committed undo deletes N (and its edges) before the scalar step runs
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    svc.handle_split_undo(
        original_uuid=o, new_uuid=n, split_op_id=s, undo_op_id=u, namespace=ns)
    assert _claim_row(store, f"{tag}-a2")["subject"] == o
    assert _head(store, f"{tag}-k1") == o and _owners(store, f"{tag}-a2") == [o]


def test_j_live_namespaced_split_leaves_other_tenant_claims_untouched(store, adapter, tag):
    ns_a, ns_b = f"{tag}-ja", f"{tag}-jb"
    o, n, s = f"{tag}-o", f"{tag}-n", f"{tag}-s"
    _entity(store, tag, o, ns_a)
    _entity(store, tag, n, ns_a, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a", subject=o, source_key=f"{tag}-k1", ns=ns_a)
    _claim(store, tag, aid=f"{tag}-b", subject=o, source_key=f"{tag}-k1", ns=ns_b)
    svc = _svc(store, adapter)
    out = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"],
        namespace=ns_a)
    assert out["status"] == "complete"
    assert _claim_row(store, f"{tag}-a")["subject"] == n
    assert _claim_row(store, f"{tag}-b")["subject"] == o
    assert _owners(store, f"{tag}-b") == [o]
    assert _rebinds(store, s) == 1


def test_k_live_counted_repeat_left_on_original_is_rearmed(store, adapter, tag):
    ns = f"{tag}-k"
    o, n, s = f"{tag}-o", f"{tag}-n", f"{tag}-s"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-m", subject=o, source_key=f"{tag}-k1", ns=ns,
           operation="occurrence", count_status="counted", count_attempts=3)
    _claim(store, tag, aid=f"{tag}-t", subject=o, source_key=f"{tag}-k2", ns=ns,
           operation="occurrence", count_status="repeat",
           count_target_id=f"{tag}-m", count_attempts=4)
    svc = _svc(store, adapter)
    svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    moved = _claim_row(store, f"{tag}-m")
    assert moved["subject"] == n and moved["status"] == "counted" and moved["attempts"] == 0
    assert moved["decided"] is None and moved["pending"] is True
    repeat = _claim_row(store, f"{tag}-t")
    assert repeat["subject"] == o and repeat["status"] == "repeat" and repeat["attempts"] == 0
    assert repeat["decided"] is None and repeat["pending"] is True


def test_l_live_rebind_default_kind_reopens_only_entity_merge_receipt(store, tag):
    ns = f"{tag}-l"
    a, b, op = f"{tag}-a", f"{tag}-b", f"{tag}-op"
    _entity(store, tag, a, ns)
    _entity(store, tag, b, ns)
    _claim(store, tag, aid=f"{tag}-a1", subject=a, source_key=f"{tag}-k1", ns=ns)
    repo = TypedAssertionRepository(store)
    repo.record_reconcile_receipt(operation_id=op, operation_kind="ENTITY_MERGE", namespace=ns)
    repo.record_reconcile_receipt(operation_id=op, operation_kind="ENTITY_SPLIT", namespace=ns)
    out = repo.rebind_assertions(absorbed_uuid=a, survivor_uuid=b, merge_op_id=op, namespace=ns)
    assert out["rebound"] == 1
    assert _receipt(store, op, "ENTITY_MERGE") == "pending"
    assert _receipt(store, op, "ENTITY_SPLIT") == "complete"


# --------------------------------------------------------------------------- unit 5b


def _clear_receipts(store, *op_ids: str) -> None:
    """Drop the receipts so the next repair pass re-attempts these ops."""
    for op_id in op_ids:
        store.execute(
            "MATCH (rc:ScalarReconcile {operation_id: $op}) DETACH DELETE rc",
            params={"op": op_id},
        )


def test_5b_b_live_stale_split_list_after_a_committed_undo_moves_nothing_to_new(
    store, adapter, tag
):
    """Counterexample 10: a stale split list must not move a claim onto a deleted N."""
    ns = f"{tag}-5b-b"
    o, n, s, u = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-u"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, value=5)
    svc = _svc(store, adapter)
    first = svc.handle_split(
        original_uuid=o, new_uuid=n, split_op_id=s, source_keys=[f"{tag}-k1"], namespace=ns)
    assert first["status"] == "complete"
    assert _claim_row(store, f"{tag}-a1")["subject"] == n
    # the committed undo's statement deleted N; its scalar step returned the claim to O
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    undone = svc.handle_split_undo(
        original_uuid=o, new_uuid=n, split_op_id=s, undo_op_id=u, namespace=ns)
    assert undone["history_errored"] is False
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    _clear_receipts(store, s, u)

    out = svc.repair_incomplete_reconciliations(
        committed_splits=[{"op_id": s, "original_uuid": o, "new_uuid": n,
                           "source_keys": [f"{tag}-k1"]}],
        committed_split_undos=[{"op_id": u, "split_op_id": s,
                                "original_uuid": o, "new_uuid": n}],
        allowed_namespaces={ns})

    assert out["split_op_ids"] == [] and out["incomplete_split_op_ids"] == [s]
    assert out["split_undo_op_ids"] == [u] and out["incomplete_split_undo_op_ids"] == []
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _owners(store, f"{tag}-a1") == [o]
    assert _head(store, f"{tag}-k1") == o
    assert _receipt(store, s, "ENTITY_SPLIT") is None
    assert _receipt(store, u, "ENTITY_SPLIT_UNDO") == "complete"


def test_5b_c_live_split_then_merge_of_original_in_one_pass_routes_both_ways(
    store, adapter, tag
):
    ns = f"{tag}-5b-c"
    o, n, x, s, m = f"{tag}-o", f"{tag}-n", f"{tag}-x", f"{tag}-s", f"{tag}-m"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _entity(store, tag, x, ns)
    _claim(store, tag, aid=f"{tag}-moved", subject=o, source_key=f"{tag}-k1", ns=ns,
           attribute="owned", value=5)
    _claim(store, tag, aid=f"{tag}-rest", subject=o, source_key=f"{tag}-k2", ns=ns,
           attribute="sold", value=7)
    # the committed merge's statement absorbed O into X
    store.execute("MATCH (x:Entity {uuid: $o}) DETACH DELETE x", params={"o": o})
    svc = _svc(store, adapter)

    out = svc.repair_incomplete_reconciliations(
        committed_splits=[{"op_id": s, "original_uuid": o, "new_uuid": n,
                           "source_keys": [f"{tag}-k1"]}],
        committed_merges=[{"op_id": m, "absorbed_uuid": o, "survivor_uuid": x}],
        allowed_namespaces={ns})

    assert out["split_op_ids"] == [s] and out["incomplete_split_op_ids"] == []
    assert out["merge_op_ids"] == [m] and out["repaired"] == 2
    assert _claim_row(store, f"{tag}-moved")["subject"] == n
    assert _claim_row(store, f"{tag}-rest")["subject"] == x
    assert _owners(store, f"{tag}-moved") == [n]
    assert _owners(store, f"{tag}-rest") == [x]
    assert _head(store, f"{tag}-k1") == n and _head(store, f"{tag}-k2") == x
    assert _receipt(store, s, "ENTITY_SPLIT") == "complete"
    assert _receipt(store, m, "ENTITY_MERGE") == "complete"


def test_5b_d_live_failed_undo_then_unmerge_leaves_a_claims_with_a_after_retry(
    store, adapter, tag
):
    ns = f"{tag}-5b-d"
    a, o, n = f"{tag}-a", f"{tag}-o", f"{tag}-n"
    s, u, m, un = f"{tag}-s", f"{tag}-u", f"{tag}-m", f"{tag}-un"
    _entity(store, tag, a, ns)
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-aA", subject=a, source_key=f"{tag}-kA", ns=ns)
    _claim(store, tag, aid=f"{tag}-aO", subject=o, source_key=f"{tag}-kO", ns=ns)
    svc = _svc(store, adapter)
    svc.handle_merge(absorbed_uuid=a, survivor_uuid=o, merge_op_id=m, namespace=ns)
    store.execute("MATCH (x:Entity {uuid: $a}) DETACH DELETE x", params={"a": a})
    svc.handle_split(original_uuid=o, new_uuid=n, split_op_id=s,
                     source_keys=[f"{tag}-kO"], namespace=ns)
    assert _claim_row(store, f"{tag}-aO")["subject"] == n
    # the committed undo's statement deleted N (its scalar hook has not run); the committed
    # unmerge's statement re-created A from the merge snapshot.
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    _entity(store, tag, a, ns)

    undo_rows = [{"op_id": u, "split_op_id": s, "original_uuid": o, "new_uuid": n}]
    unmerge_rows = [{"op_id": un, "merge_op_id": m, "absorbed_uuid": a, "survivor_uuid": o}]
    real_undo = svc.handle_split_undo

    def _boom(**_kwargs):
        raise RuntimeError("scalar split undo boom")

    svc.handle_split_undo = _boom
    try:
        first = svc.repair_incomplete_reconciliations(
            committed_split_undos=undo_rows, committed_unmerges=unmerge_rows,
            allowed_namespaces={ns})
    finally:
        svc.handle_split_undo = real_undo
    assert first["incomplete_split_undo_op_ids"] == [u] and first["split_undo_op_ids"] == []
    assert first["unmerge_op_ids"] == [un] and first["errored_unmerge_op_ids"] == []
    assert _receipt(store, un, "ENTITY_UNMERGE") == "complete"
    assert _claim_row(store, f"{tag}-aA")["subject"] == a
    assert _claim_row(store, f"{tag}-aO")["subject"] == n

    second = svc.repair_incomplete_reconciliations(
        committed_split_undos=undo_rows, committed_unmerges=unmerge_rows,
        allowed_namespaces={ns})
    assert second["split_undo_op_ids"] == [u] and second["incomplete_split_undo_op_ids"] == []
    assert second["unmerge_op_ids"] == [] and second["errored_unmerge_op_ids"] == []
    assert _claim_row(store, f"{tag}-aA")["subject"] == a
    assert _owners(store, f"{tag}-aA") == [a] and _head(store, f"{tag}-kA") == a
    assert _claim_row(store, f"{tag}-aO")["subject"] == o
    assert _owners(store, f"{tag}-aO") == [o] and _head(store, f"{tag}-kO") == o
    assert _receipt(store, u, "ENTITY_SPLIT_UNDO") == "complete"


def test_5b_f_live_committed_undo_finished_by_next_pass_and_orphan_pass_is_clean(
    store, adapter, tag
):
    ns = f"{tag}-5b-f"
    o, n, s, u = f"{tag}-o", f"{tag}-n", f"{tag}-s", f"{tag}-u"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, value=5)
    svc = _svc(store, adapter)
    svc.handle_split(original_uuid=o, new_uuid=n, split_op_id=s,
                     source_keys=[f"{tag}-k1"], namespace=ns)
    assert _claim_row(store, f"{tag}-a1")["subject"] == n
    # the committed undo's statement deleted N, then CRASHED before its scalar step
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    assert [w["subject_uuid"] for w in adapter.orphaned_assertions(namespaces=[ns], limit=10)] == [n]

    out = svc.repair_incomplete_reconciliations(
        committed_split_undos=[{"op_id": u, "split_op_id": s,
                                "original_uuid": o, "new_uuid": n}],
        allowed_namespaces={ns})

    assert out["split_undo_op_ids"] == [u] and out["incomplete_split_undo_op_ids"] == []
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _owners(store, f"{tag}-a1") == [o] and _head(store, f"{tag}-k1") == o
    assert _receipt(store, u, "ENTITY_SPLIT_UNDO") == "complete"
    after = svc.repair_orphaned_assertions(committed_merges=[], allowed_namespaces={ns})
    assert after == {"orphans": 0, "repaired": [], "unresolved": [], "errored": [],
                     "replayed_op_ids": []}


def test_5b_g_live_new_merged_away_before_split_reconciled_completes_once_restored(
    store, adapter, tag
):
    ns = f"{tag}-5b-g"
    o, n, y = f"{tag}-o", f"{tag}-n", f"{tag}-y"
    s, m, un = f"{tag}-s", f"{tag}-m", f"{tag}-un"
    _entity(store, tag, o, ns)
    _entity(store, tag, n, ns, split_by_op=s)
    _entity(store, tag, y, ns)
    _claim(store, tag, aid=f"{tag}-a1", subject=o, source_key=f"{tag}-k1", ns=ns, value=5)
    # the committed merge's statement absorbed N into Y before S was reconciled
    store.execute("MATCH (x:Entity {uuid: $n}) DETACH DELETE x", params={"n": n})
    svc = _svc(store, adapter)
    splits = [{"op_id": s, "original_uuid": o, "new_uuid": n, "source_keys": [f"{tag}-k1"]}]

    first = svc.repair_incomplete_reconciliations(
        committed_splits=splits, allowed_namespaces={ns})

    assert first["split_op_ids"] == [] and first["incomplete_split_op_ids"] == [s]
    assert _receipt(store, s, "ENTITY_SPLIT") is None
    assert _claim_row(store, f"{tag}-a1")["subject"] == o
    assert _owners(store, f"{tag}-a1") == [o]

    # the unmerge restored N (with its split_by_op) and reconciled; the next pass completes S
    _entity(store, tag, n, ns, split_by_op=s)
    restored = svc.handle_unmerge(
        survivor_uuid=y, absorbed_uuid=n, merge_op_id=m, unmerge_op_id=un, namespace=ns)
    assert restored["history_errored"] is False
    second = svc.repair_incomplete_reconciliations(
        committed_splits=splits, allowed_namespaces={ns})

    assert second["split_op_ids"] == [s] and second["incomplete_split_op_ids"] == []
    assert _claim_row(store, f"{tag}-a1")["subject"] == n
    assert _owners(store, f"{tag}-a1") == [n] and _head(store, f"{tag}-k1") == n
    assert _receipt(store, s, "ENTITY_SPLIT") == "complete"
