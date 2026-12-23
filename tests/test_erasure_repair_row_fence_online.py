"""Online: no repair row is created while a namespace erase holds the fence (property P).

Both engines (Neo4j through ``test_neo4j_repo``, FalkorDBLite per test) with the real statements.
T2 the activation claim; T3 the ingest-apply receipt producer; T6 (Neo4j only) a real race: a
transaction that holds the fence lock and appends an op to ``erasing_ops`` while the claim waits.
Marked ``online``: CI runs them. Every node carries the rig's test tag; namespaces are per test.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import (
    _delete_selected,
    _probe_identities,
)
from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
    FalkorViewProjectionRepairRepository,
)
from menhir.infrastructure.namespace_erase_members import ErasureMembersChangedError
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.infrastructure.view_projection_repair import (
    ScalarReceiptsFenced,
    ViewProjectionRepairRepository,
)
from tests.test_erasure_attempt_guard_online import _Rig, engine  # noqa: F401  (fixture)
from tests.test_erasure_attempt_guard_online import rig as guard_rig  # noqa: F401  (fixture)

pytestmark = pytest.mark.online

AS_OF = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
_DUE = datetime(2026, 1, 1, tzinfo=timezone.utc)
_RECORDED = datetime(2025, 1, 1, tzinfo=timezone.utc)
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


def _instant(rig: _Rig, value: datetime) -> Any:
    """The stored form of an instant: encoded text on FalkorDB, a datetime on Neo4j."""
    return encode_instant(value) if rig.engine == "falkor" else value


def _seed_due(rig: _Rig, namespace: str, name: str, valid_at: datetime = _DUE) -> str:
    assertion_id = f"{rig.tag}-{name}"
    rig.repo.execute(
        "CREATE (:TypedAssertion {assertion_id: $id, namespace: $ns, group_id: $ns, "
        "subject_uuid: $subject, valid_at: $valid_at, recorded_at: $recorded_at, "
        "activation_pending: true, test_tag: $tag})",
        params={
            "id": assertion_id, "ns": namespace, "subject": f"{assertion_id}-subj", "tag": rig.tag,
            "valid_at": _instant(rig, valid_at), "recorded_at": _instant(rig, _RECORDED),
        },
    )
    return assertion_id


def _set_erasing(rig: _Rig, namespace: str, ops: list[str]) -> None:
    rig.repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $k}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0 SET f.erasing_ops = $ops",
        params={"k": namespace, "ops": ops},
    )


def _pending(rig: _Rig, assertion_id: str) -> bool:
    rows = rig.repo.execute(
        "MATCH (a:TypedAssertion {assertion_id: $id}) RETURN a.activation_pending AS pending",
        params={"id": assertion_id},
    )
    return bool(rows[0]["pending"])


def _scalar_repairs(rig: _Rig, namespace: str) -> int:
    rows = rig.repo.execute(
        "MATCH (r:ScalarProjectionRepair) WHERE r.namespace = $ns RETURN count(r) AS c",
        params={"ns": namespace},
    )
    return int(rows[0]["c"])


def _view_repairs(rig: _Rig, namespace: str) -> int:
    rows = rig.repo.execute(
        "MATCH (r:ViewProjectionRepair) WHERE r.namespace = $ns RETURN count(r) AS c",
        params={"ns": namespace},
    )
    return int(rows[0]["c"])


def _claim(rig: _Rig, **kwargs: Any) -> list[dict[str, Any]]:
    return TypedAssertionRepository(rig.repo).claim_due_scalar_activations(
        as_of=AS_OF.isoformat(), namespaces=[rig.ns, rig.open_ns], **kwargs
    )


def _producer(rig: _Rig) -> Any:
    if rig.engine == "falkor":
        return FalkorViewProjectionRepairRepository(rig.repo)
    return ViewProjectionRepairRepository(rig.repo)


def _target(namespace: str, subject: str) -> dict[str, str]:
    return {"kind": "scalar_state", "namespace": namespace, "subject_uuid": subject}


# ------------------------------------------------------------------ T2: the activation claim


def test_the_claim_takes_only_the_open_namespace_until_the_fence_is_released(rig: _Rig) -> None:
    closed_id = _seed_due(rig, rig.ns, "closed")
    open_id = _seed_due(rig, rig.open_ns, "open")
    _set_erasing(rig, rig.ns, ["op-erase"])

    claimed = _claim(rig, limit=10)

    assert [row["operation_id"] for row in claimed] == [open_id]
    assert _scalar_repairs(rig, rig.ns) == 0
    assert _pending(rig, closed_id) and not _pending(rig, open_id)

    _set_erasing(rig, rig.ns, [])
    second = _claim(rig, limit=10)
    assert [row["operation_id"] for row in second] == [closed_id]
    assert _scalar_repairs(rig, rig.ns) == 1 and not _pending(rig, closed_id)


def test_a_closed_namespace_due_first_does_not_use_up_the_limit(rig: _Rig) -> None:
    _seed_due(rig, rig.ns, "closed", valid_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    open_id = _seed_due(rig, rig.open_ns, "open")
    _set_erasing(rig, rig.ns, ["op-erase"])

    claimed = _claim(rig, limit=1)

    assert [row["operation_id"] for row in claimed] == [open_id]
    assert _scalar_repairs(rig, rig.ns) == 0


# ------------------------------------------------------------------ T3: the receipt producer


def test_the_producer_creates_nothing_in_a_closed_namespace_and_is_idempotent_after(rig: _Rig) -> None:
    producer = _producer(rig)
    op = f"{rig.tag}-op"
    _set_erasing(rig, rig.ns, ["op-erase"])

    with pytest.raises(ScalarReceiptsFenced):
        producer.produce_scalar_rebuild_receipts(operation_id=op, targets=[_target(rig.ns, "s1")])
    assert _view_repairs(rig, rig.ns) == 0

    _set_erasing(rig, rig.ns, [])
    assert producer.produce_scalar_rebuild_receipts(operation_id=op, targets=[_target(rig.ns, "s1")]) == 1
    assert _view_repairs(rig, rig.ns) == 1
    assert producer.produce_scalar_rebuild_receipts(operation_id=op, targets=[_target(rig.ns, "s1")]) == 0
    assert _view_repairs(rig, rig.ns) == 1


def test_a_batch_with_one_closed_namespace_creates_nothing_on_neo4j(rig: _Rig) -> None:
    if rig.engine != "neo4j":
        pytest.skip("the batch statement is Neo4j only; FalkorDB runs one statement per target")
    producer = _producer(rig)
    op = f"{rig.tag}-op"
    _set_erasing(rig, rig.ns, ["op-erase"])

    with pytest.raises(ScalarReceiptsFenced):
        producer.produce_scalar_rebuild_receipts(
            operation_id=op, targets=[_target(rig.open_ns, "s1"), _target(rig.ns, "s2")]
        )
    assert _view_repairs(rig, rig.open_ns) == 0 and _view_repairs(rig, rig.ns) == 0


# ------------------------------------------------------------------ T6: a real race (Neo4j)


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


def test_a_claim_that_waited_on_the_fence_creates_nothing_once_an_erase_commits(
    test_neo4j_repo: Any, request: Any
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
    assertion_id = _seed_due(rig, rig.ns, "raced")
    _set_erasing(rig, rig.ns, [])  # idle when the claim first reads it
    outcome: dict[str, Any] = {}

    def claimer() -> None:
        try:
            outcome["rows"] = TypedAssertionRepository(rig.repo).claim_due_scalar_activations(
                as_of=AS_OF.isoformat(), namespaces=[rig.ns], limit=10
            )
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
            outcome["error"] = exc

    thread = threading.Thread(target=claimer)
    session = driver.session(database=database)
    tx = session.begin_transaction()
    try:
        # Transaction A locks the fence and appends an op, uncommitted.
        tx.run(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "SET f.lock_nonce = 'race-a', f.erasing_ops = ['op-race']",
            k=rig.ns,
        ).consume()
        thread.start()
        assert _blocked_query_seen(driver, database, "TIME_ACTIVATION"), (
            "the claim never blocked on the fence lock"
        )
        tx.commit()
    finally:
        thread.join(timeout=_RACE_WAIT_S)
        session.close()
        driver.close()
    assert not thread.is_alive(), "the claim did not finish"
    assert "error" not in outcome, outcome.get("error")
    assert outcome["rows"] == []
    assert _scalar_repairs(rig, rig.ns) == 0
    assert _pending(rig, assertion_id)


def test_a_producer_that_waited_on_the_fence_creates_nothing_once_an_erase_commits(rig: _Rig) -> None:
    if rig.engine != "neo4j":
        pytest.skip("a waiting transaction is Neo4j only; FalkorDB runs one write at a time")
    neo4j = pytest.importorskip("neo4j")
    database = os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j")
    driver = neo4j.GraphDatabase.driver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        auth=(
            os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
            os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        ),
    )
    _set_erasing(rig, rig.ns, [])  # idle when the producer first reads it
    outcome: dict[str, Any] = {}

    def produce() -> None:
        try:
            outcome["created"] = _producer(rig).produce_scalar_rebuild_receipts(
                operation_id=f"{rig.tag}-op",
                targets=[_target(rig.open_ns, "s1"), _target(rig.ns, "s2")],
            )
        except Exception as exc:  # noqa: BLE001 - surfaced by the assertions below
            outcome["error"] = exc

    thread = threading.Thread(target=produce)
    session = driver.session(database=database)
    tx = session.begin_transaction()
    try:
        tx.run(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "SET f.lock_nonce = 'race-a', f.erasing_ops = ['op-race']",
            k=rig.ns,
        ).consume()
        thread.start()
        assert _blocked_query_seen(driver, database, "MERGE (rr:ViewProjectionRepair"), (
            "the producer never blocked on the fence lock"
        )
        tx.commit()
    finally:
        thread.join(timeout=_RACE_WAIT_S)
        session.close()
        driver.close()
    assert not thread.is_alive(), "the producer did not finish"
    assert isinstance(outcome.get("error"), ScalarReceiptsFenced), outcome
    assert _view_repairs(rig, rig.ns) == 0 and _view_repairs(rig, rig.open_ns) == 0


def test_a_duplicate_row_does_not_hide_a_missing_node_on_falkordb(rig: _Rig) -> None:
    if rig.engine != "falkor":
        pytest.skip("the member-listed turn delete is FalkorDB only")
    rig.repo.execute(
        "UNWIND ['t1', 't2'] AS t CREATE (:TurnEvidence {turn_id: t, namespace: $ns, test_tag: $tag})",
        params={"ns": rig.ns, "tag": rig.tag},
    )
    found = rig.repo.execute(
        "MATCH (t:TurnEvidence {test_tag: $tag}) RETURN id(t) AS id", params={"tag": rig.tag}
    )
    rows = _probe_identities(rig.repo, "TurnEvidence", [row["id"] for row in found])
    rig.repo.execute("MATCH (t:TurnEvidence) WHERE id(t) = $i DELETE t", params={"i": rows[1]["id"]})
    with pytest.raises(ErasureMembersChangedError):
        _delete_selected(rig.repo, "TurnEvidence", [rows[0], rows[0], rows[1]])
