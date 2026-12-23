"""Online: no :AssertionRebind row is created while a namespace erase holds the fence (P).

Both engines (Neo4j through ``test_neo4j_repo``, FalkorDBLite per test) with the real
``rebind_assertions`` statement. A closed fence refuses the whole call (``AssertionRebindFenced``)
and leaves the graph unchanged except the fence ``lock_nonce``; an open fence moves as before; a
cross-namespace call with any closed fence moves nothing in ANY namespace; after release the same call
succeeds; and (Neo4j only) a rebind that waits on the fence lock while an erase seals creates nothing.
Marked ``online``: CI runs them. Every node carries the rig's test tag; namespaces are per test.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import pytest

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPERATIONS
from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.scalar_state_service import ScalarStateService
from tests.test_erasure_attempt_guard_online import _Rig, engine  # noqa: F401  (fixture)
from tests.test_erasure_attempt_guard_online import rig as guard_rig  # noqa: F401  (fixture)

pytestmark = pytest.mark.online

_RACE_WAIT_S = 10.0


@pytest.fixture
def rig(guard_rig: Any) -> Any:  # noqa: F811  (a real argument, so pytest sees the engine parameters)
    r = guard_rig
    r.open_ns = f"{r.ns}-open"
    yield r
    r.repo.execute(
        "MATCH (n) WHERE n.namespace = $o OR n.namespace_key = $o OR n.group_id = $o "
        "OR n.test_tag = $tag DETACH DELETE n",
        params={"o": r.open_ns, "tag": r.tag},
    )


def _seed_assertion(rig: _Rig, namespace: str, name: str, subject: str) -> str:
    assertion_id = f"{rig.tag}-{name}"
    rig.repo.execute(
        "CREATE (:TypedAssertion {assertion_id: $id, namespace: $ns, group_id: $ns, "
        "subject_uuid: $subject, operation: 'absolute', source_key: $sk, test_tag: $tag})",
        params={
            "id": assertion_id, "ns": namespace, "subject": subject, "tag": rig.tag,
            "sk": f"{rig.tag}-{name}-src",
        },
    )
    return assertion_id


def _set_erasing(rig: _Rig, namespace: str, ops: list[str]) -> None:
    rig.repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $k}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0 SET f.erasing_ops = $ops",
        params={"k": namespace, "ops": ops},
    )


def _rebind(rig: _Rig, *, namespace: str | None, op: str) -> dict[str, Any]:
    return TypedAssertionRepository(rig.repo).rebind_assertions(
        absorbed_uuid=f"{rig.tag}-absorbed", survivor_uuid=f"{rig.tag}-survivor",
        merge_op_id=op, namespace=namespace)


def _rebinds(rig: _Rig, op: str) -> int:
    rows = rig.repo.execute(
        "MATCH (r:AssertionRebind {merge_op_id: $op}) RETURN count(r) AS c", params={"op": op})
    return int(rows[0]["c"])


def _subject(rig: _Rig, assertion_id: str) -> str:
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) RETURN a.subject_uuid AS s",
        params={"id": assertion_id})
    return str(rows[0]["s"])


def _without_locked_at(value: Any) -> Any:
    """``rig.snapshot()`` without the ``locked_at`` stamp the fence lock writes."""
    if isinstance(value, tuple):
        return tuple(
            _without_locked_at(item) for item in value
            if not (isinstance(item, tuple) and len(item) == 2 and item[0] == "locked_at")
        )
    return value


# ------------------------------------------------------------------ closed / open / release


def test_a_closed_fence_refuses_and_changes_nothing_but_the_lock(rig: _Rig) -> None:
    absorbed = f"{rig.tag}-absorbed"
    _seed_assertion(rig, rig.ns, "a1", absorbed)
    _set_erasing(rig, rig.ns, ["op-erase"])
    before = _without_locked_at(rig.snapshot())

    with pytest.raises(AssertionRebindFenced):
        _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")

    assert _rebinds(rig, f"{rig.tag}-op") == 0
    assert _subject(rig, f"{rig.tag}-a1") == absorbed      # nothing moved
    # unchanged except the lock stamps: snapshot() drops lock_nonce, the helper drops locked_at
    assert _without_locked_at(rig.snapshot()) == before


def test_an_open_fence_moves_as_before_and_is_idempotent(rig: _Rig) -> None:
    absorbed = f"{rig.tag}-absorbed"
    survivor = f"{rig.tag}-survivor"
    _seed_assertion(rig, rig.ns, "a1", absorbed)
    _set_erasing(rig, rig.ns, [])                          # idle fence
    # a counted occurrence, the survivor entity and the scope head, to check the whole move
    rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) "
        "SET a.operation = $operation, a.count_status = 'counted' "
        "CREATE (:Entity {uuid: $survivor, namespace: $ns, group_id: $ns, test_tag: $tag}) "
        "CREATE (:TypedAssertionHead {source_key: a.source_key, subject_uuid: $absorbed, "
        "namespace: $ns, test_tag: $tag})",
        params={
            "id": f"{rig.tag}-a1", "operation": sorted(COUNTING_OCCURRENCE_OPERATIONS)[0],
            "survivor": survivor, "absorbed": absorbed, "ns": rig.ns, "tag": rig.tag,
        },
    )

    first = _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")
    assert first["rebound"] == 1
    assert _subject(rig, f"{rig.tag}-a1") == survivor
    assert _rebinds(rig, f"{rig.tag}-op") == 1
    moved = rig.repo.execute(
        "MATCH (:Entity {uuid: $survivor})-[:HAS_ASSERTION]->(a:TypedAssertion) "
        "MATCH (h:TypedAssertionHead {source_key: a.source_key}) "
        "RETURN a.count_status AS status, a.count_reason AS reason, "
        "a.count_merge_op_id AS op, h.subject_uuid AS head",
        params={"survivor": survivor},
    )
    assert [dict(row) for row in moved] == [
        {"status": "uncertain", "reason": "merged", "op": f"{rig.tag}-op", "head": survivor}]

    # idempotent: the same op moves nothing new and creates no second rebind row
    second = _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")
    assert second["rebound"] == 0
    assert _rebinds(rig, f"{rig.tag}-op") == 1


def test_a_cross_namespace_rebind_with_one_closed_moves_nothing_in_either(rig: _Rig) -> None:
    absorbed = f"{rig.tag}-absorbed"
    _seed_assertion(rig, rig.ns, "closed", absorbed)
    _seed_assertion(rig, rig.open_ns, "open", absorbed)
    _set_erasing(rig, rig.ns, ["op-erase"])                # one silo closed, one open
    _set_erasing(rig, rig.open_ns, [])

    # namespace=None spans both silos; the closed one refuses the WHOLE call (all-or-nothing)
    with pytest.raises(AssertionRebindFenced):
        _rebind(rig, namespace=None, op=f"{rig.tag}-op")

    assert _rebinds(rig, f"{rig.tag}-op") == 0
    assert _subject(rig, f"{rig.tag}-closed") == absorbed
    assert _subject(rig, f"{rig.tag}-open") == absorbed     # the open silo did not move either


def test_after_release_the_same_call_succeeds(rig: _Rig) -> None:
    absorbed = f"{rig.tag}-absorbed"
    survivor = f"{rig.tag}-survivor"
    _seed_assertion(rig, rig.ns, "a1", absorbed)
    _set_erasing(rig, rig.ns, ["op-erase"])

    with pytest.raises(AssertionRebindFenced):
        _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")
    assert _rebinds(rig, f"{rig.tag}-op") == 0

    _set_erasing(rig, rig.ns, [])                          # the erase finished
    out = _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")
    assert out["rebound"] == 1
    assert _subject(rig, f"{rig.tag}-a1") == survivor


def test_no_assertion_to_move_locks_no_fence(rig: _Rig) -> None:
    # nothing on the absorbed subject => the statement locks nothing and creates no fence node
    out = _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")
    assert out == {"rebound": 0, "source_keys": []}
    rows = rig.repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) RETURN count(f) AS c",
        params={"k": rig.ns})
    assert int(rows[0]["c"]) == 0
    assert _rebinds(rig, f"{rig.tag}-op") == 0


def test_a_scoped_rebind_leaves_another_silo_on_the_same_uuid_alone(rig: _Rig) -> None:
    absorbed = f"{rig.tag}-absorbed"
    _seed_assertion(rig, rig.ns, "mine", absorbed)
    _seed_assertion(rig, rig.open_ns, "other", absorbed)

    out = _rebind(rig, namespace=rig.ns, op=f"{rig.tag}-op")

    assert out["rebound"] == 1
    assert _subject(rig, f"{rig.tag}-mine") == f"{rig.tag}-survivor"
    assert _subject(rig, f"{rig.tag}-other") == absorbed
    assert _rebinds(rig, f"{rig.tag}-op") == 1


# ------------------------------------------------------------------ a receipt written before the move


def test_a_move_reopens_the_old_receipt_and_an_empty_or_refused_call_does_not(rig: _Rig) -> None:
    repo = TypedAssertionRepository(rig.repo)
    op = f"{rig.tag}-op"

    def complete(namespace: str) -> bool:
        return repo.reconcile_complete(op, operation_kind="ENTITY_MERGE", namespace=namespace)

    for namespace in (rig.ns, rig.open_ns):
        repo.record_reconcile_receipt(
            operation_id=op, operation_kind="ENTITY_MERGE", namespace=namespace)

    _rebind(rig, namespace=rig.ns, op=op)                  # nothing to move
    assert complete(rig.ns)
    _seed_assertion(rig, rig.ns, "a1", f"{rig.tag}-absorbed")
    _set_erasing(rig, rig.ns, ["op-erase"])
    with pytest.raises(AssertionRebindFenced):
        _rebind(rig, namespace=rig.ns, op=op)              # refused
    assert complete(rig.ns)
    _set_erasing(rig, rig.ns, [])
    _rebind(rig, namespace=rig.ns, op=op)                  # moved
    assert not complete(rig.ns)
    assert complete(rig.open_ns)                           # the other silo's receipt still counts
    repo.record_reconcile_receipt(
        operation_id=op, operation_kind="ENTITY_MERGE", namespace=rig.ns)
    assert complete(rig.ns)


def test_an_unscoped_move_reopens_the_receipts_of_every_namespace(rig: _Rig) -> None:
    op, absorbed = f"{rig.tag}-op", f"{rig.tag}-absorbed"
    repo = TypedAssertionRepository(rig.repo)

    def complete(namespace: str, operation_id: str) -> bool:
        return repo.reconcile_complete(
            operation_id, operation_kind="ENTITY_MERGE", namespace=namespace)

    for operation_id, namespace in ((op, rig.ns), (op, rig.open_ns), (f"{op}-other", rig.ns)):
        repo.record_reconcile_receipt(
            operation_id=operation_id, operation_kind="ENTITY_MERGE", namespace=namespace)
    _seed_assertion(rig, rig.ns, "x1", absorbed)
    _seed_assertion(rig, rig.open_ns, "x2", absorbed)

    moved = _rebind(rig, namespace=None, op=op)

    assert moved["rebound"] == 2
    assert not complete(rig.ns, op) and not complete(rig.open_ns, op)
    assert complete(rig.ns, f"{op}-other")                 # another op's receipt still counts


class _NoViews:
    def __init__(self) -> None:
        self.fail_for: str | None = None

    def list_scalar_state_views(self, *, subject_uuid: str, namespace: str | None = None) -> list:
        if subject_uuid == self.fail_for:
            raise RuntimeError("retire failed")
        return []


@pytest.mark.parametrize("failing", ["retire", "rebuild"])
def test_a_receipted_downstream_merge_that_fails_after_its_move_is_repaired_later(
    rig: _Rig, failing: str
) -> None:
    ent_a, ent_b, ent_c = (f"{rig.tag}-{name}" for name in ("entA", "entB", "entC"))
    op1, op2 = f"{rig.tag}-op1", f"{rig.tag}-op2"
    merges = [
        {"op_id": op1, "absorbed_uuid": ent_a, "survivor_uuid": ent_b},
        {"op_id": op2, "absorbed_uuid": ent_b, "survivor_uuid": ent_c},
    ]
    _seed_assertion(rig, rig.ns, "a1", ent_a)
    repo = TypedAssertionRepository(rig.repo)
    repo.record_reconcile_receipt(
        operation_id=op2, operation_kind="ENTITY_MERGE", namespace=rig.ns)
    views = _NoViews()
    service = ScalarStateService(repo, views)
    rebuilt: list[str] = []
    broken = True

    def rebuild(subject_uuid: str, **_: Any) -> dict[str, Any]:
        if broken and failing == "rebuild" and subject_uuid == ent_c:
            raise RuntimeError("rebuild failed")
        rebuilt.append(subject_uuid)
        return {"complete": True}

    service.rebuild_scalar_projections = rebuild  # type: ignore[method-assign]
    if failing == "retire":
        views.fail_for = ent_b

    first = service.repair_incomplete_reconciliations(committed_merges=merges)
    assert first["errored_merge_op_ids"] == [op2]
    assert _subject(rig, f"{rig.tag}-a1") == ent_c         # moved, but C was not rebuilt
    assert ent_c not in rebuilt

    broken = False
    views.fail_for = None
    second = service.repair_incomplete_reconciliations(committed_merges=merges)
    assert second["merge_op_ids"] == [op2]
    assert rebuilt[-1] == ent_c
    third = service.repair_incomplete_reconciliations(committed_merges=merges)
    assert third["repaired"] == 0


# ------------------------------------------------------------------ a real race (Neo4j)


def _blocked_query_seen(driver: Any, database: str, marker: str) -> bool:
    """True once a transaction whose query contains ``marker`` reports ``Blocked by``."""
    deadline = time.monotonic() + _RACE_WAIT_S
    with driver.session(database=database) as monitor:
        while time.monotonic() < deadline:
            rows = monitor.run(
                "SHOW TRANSACTIONS YIELD status, currentQuery "
                "RETURN status, currentQuery"
            ).data()
            if any(
                str(row["status"]).startswith("Blocked by")
                and marker in str(row["currentQuery"])
                for row in rows
            ):
                return True
            time.sleep(0.05)
    return False


@pytest.mark.parametrize(
    ("meanwhile", "scoped"),
    [("an-erase-seals", False), ("an-erase-seals", True), ("a-late-arrival-elsewhere", False)],
)
def test_a_rebind_that_waited_on_the_fence_creates_nothing(
    test_neo4j_repo: Any, request: Any, meanwhile: str, scoped: bool
) -> None:
    neo4j = pytest.importorskip("neo4j")
    rig = _Rig(test_neo4j_repo, "neo4j")
    rig.open_ns = f"{rig.ns}-open"
    request.addfinalizer(rig.cleanup)
    request.addfinalizer(
        lambda: rig.repo.execute(
            "MATCH (n) WHERE n.namespace = $o OR n.namespace_key = $o OR n.group_id = $o "
            "OR n.test_tag = $tag DETACH DELETE n",
            params={"o": rig.open_ns, "tag": rig.tag},
        )
    )
    database = os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j")
    driver = neo4j.GraphDatabase.driver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        auth=(
            os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
            os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        ),
    )
    absorbed = f"{rig.tag}-absorbed"
    _seed_assertion(rig, rig.ns, "raced", absorbed)
    _set_erasing(rig, rig.ns, [])                          # idle when the rebind first reads it
    outcome: dict[str, Any] = {}

    def rebinder() -> None:
        try:
            outcome["rows"] = TypedAssertionRepository(rig.repo).rebind_assertions(
                absorbed_uuid=absorbed, survivor_uuid=f"{rig.tag}-survivor",
                merge_op_id=f"{rig.tag}-op", namespace=rig.ns if scoped else None)
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
            outcome["error"] = exc

    thread = threading.Thread(target=rebinder)
    session = driver.session(database=database)
    tx = session.begin_transaction()
    try:
        # Transaction A locks the fence, uncommitted, and appends an op if it is an erase.
        tx.run(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "SET f.lock_nonce = 'race-a', f.erasing_ops = $ops",
            k=rig.ns, ops=["op-race"] if meanwhile == "an-erase-seals" else [],
        ).consume()
        thread.start()
        assert _blocked_query_seen(driver, database, "MERGE (r:AssertionRebind"), (
            "the rebind never blocked on the fence lock"
        )
        if meanwhile == "a-late-arrival-elsewhere":
            # the rebind has already chosen its locks, and this namespace is not one of them
            _seed_assertion(rig, rig.open_ns, "late", absorbed)
        tx.commit()
    finally:
        thread.join(timeout=_RACE_WAIT_S)
        session.close()
        driver.close()
    assert not thread.is_alive(), "the rebind did not finish"
    assert isinstance(outcome.get("error"), AssertionRebindFenced), outcome
    assert _rebinds(rig, f"{rig.tag}-op") == 0
    assert _subject(rig, f"{rig.tag}-raced") == absorbed
