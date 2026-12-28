"""Online: a merge undo moves nothing while an erase holds the fence (both engines).

``restore_rebound_assertions`` moves claims from the merge survivor back to the absorbed entity, so
an undo between an erase's seal and its graph delete could carry a claim out of what is being
erased. Covers the refusal (direct, service, repair pass, real coordinator), the orphan records of
erased claims, the stored-spelling scope, and (Neo4j only) an undo that waits on the fence lock.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.typed_assertion import AssertionRebindFenced
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.scalar_state_service import ScalarStateService
from tests import test_scalar_split_live as live
from tests.test_scalar_split_live import (
    _claim,
    _claim_row,
    _entity,
    _head,
    _owners,
    _rebinds,
    _view,
)

pytestmark = pytest.mark.online

# fixtures, bound by assignment so a parameter of the same name is not an F811 redefinition
adapter, store, tag = live.adapter, live.store, live.tag

_EMPTY = {"restored": 0, "source_keys": [], "from_uuids": []}
_RACE_WAIT_S = 10.0


class _Merged:
    """Entity ``a`` merged into ``b``: ``a``'s claims rebound, ``b`` holding one claim of its own."""

    def __init__(self, store: Any, tag: str, ns: str, *, claims: int = 1) -> None:
        self.store, self.tag, self.ns = store, tag, ns
        self.a, self.b = f"{tag}-a", f"{tag}-b"
        self.m, self.undo = f"{tag}-m", f"{tag}-un"
        self.repo = build_graph_backend(store).typed_assertions()
        _entity(store, tag, self.a, ns)
        _entity(store, tag, self.b, ns)
        _claim(store, tag, aid=f"{tag}-own", subject=self.b, source_key=f"{tag}-k-own", ns=ns,
               attribute="sold", value=7)
        self.aids = [f"{tag}-{i}" for i in range(claims)]
        for i, aid in enumerate(self.aids):
            _claim(store, tag, aid=aid, subject=self.a, source_key=f"{tag}-k{i}", ns=ns,
                   attribute=("owned", "read")[i], value=5 + i)

    def rebind(self, namespace: str | None) -> None:
        self.repo.rebind_assertions(
            absorbed_uuid=self.a, survivor_uuid=self.b, merge_op_id=self.m, namespace=namespace)
        # the merge deleted the absorbed entity, and its edges with it
        self.store.execute(
            "MATCH (:Entity {uuid: $a})-[e:HAS_ASSERTION]->() DELETE e", params={"a": self.a})

    def restore(self, namespace: str | None) -> dict[str, Any]:
        return self.repo.restore_rebound_assertions(merge_op_id=self.m, namespace=namespace)

    def unmerge(self, service: ScalarStateService) -> dict[str, Any]:
        return service.handle_unmerge(
            survivor_uuid=self.b, absorbed_uuid=self.a, merge_op_id=self.m,
            unmerge_op_id=self.undo, namespace=self.ns)

    def repair(self, service: ScalarStateService) -> dict[str, Any]:
        return service.repair_incomplete_reconciliations(committed_unmerges=[{
            "op_id": self.undo, "merge_op_id": self.m,
            "absorbed_uuid": self.a, "survivor_uuid": self.b}])

    def complete(self) -> bool:
        return self.repo.reconcile_complete(
            self.undo, operation_kind="ENTITY_UNMERGE", namespace=self.ns)

    def state(self) -> dict[str, Any]:
        """Claims, heads, owner edges and rebind records of this merge."""
        rows = self.store.execute(
            "MATCH (x:TypedAssertion) WHERE x.test_tag = $t "
            "OPTIONAL MATCH (h:TypedAssertionHead {source_key: x.source_key}) "
            "RETURN x.assertion_id AS id, properties(x) AS props, h.subject_uuid AS head",
            params={"t": self.tag})
        records = self.store.execute(
            "MATCH (r:AssertionRebind {merge_op_id: $m}) RETURN properties(r) AS props",
            params={"m": self.m})
        return {
            "claims": {
                row["id"]: (dict(row["props"]), row["head"], _owners(self.store, row["id"]))
                for row in rows
            },
            "records": sorted((dict(r["props"]) for r in records), key=repr),
        }

    def assert_returned(self, *aids: str) -> None:
        for aid in aids:
            assert _claim_row(self.store, aid)["subject"] == self.a
            assert _owners(self.store, aid) == [self.a]
            assert _head(self.store, f"{self.tag}-k{aid.rsplit('-', 1)[1]}") == self.a


@pytest.fixture(autouse=True)
def _op_cleanup(store: Any, tag: str) -> Iterator[None]:
    yield
    # records and receipts with a blank or missing namespace are reachable only by op id
    store.execute(
        "MATCH (n) WHERE n.merge_op_id STARTS WITH $t OR n.operation_id STARTS WITH $t "
        "DETACH DELETE n", params={"t": tag})


def _merged(store: Any, tag: str, *, claims: int = 1) -> _Merged:
    merged = _Merged(store, tag, f"{tag}-n", claims=claims)
    merged.rebind(merged.ns)
    return merged


def _fence(store: Any, ns: str, ops: list[str]) -> None:
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $k}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0 SET f.erasing_ops = $ops",
        params={"k": ns, "ops": ops})


def _fence_ops(store: Any, ns: str) -> list[str]:
    rows = store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) RETURN f.erasing_ops AS ops",
        params={"k": ns})
    return list(rows[0]["ops"] or []) if rows else []


def _erase_claim(store: Any, aid: str) -> None:
    store.execute("MATCH (x:TypedAssertion {assertion_id: $i}) DETACH DELETE x", params={"i": aid})


def _service(merged: _Merged, adapter: Any) -> ScalarStateService:
    return ScalarStateService(merged.repo, adapter)


def _coordinator(adapter: Any, db: Path) -> ErasureCoordinator:
    McpTelemetryStore(db_path=db)._ensure_ready()
    return ErasureCoordinator(
        graph_adapter=adapter, journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db))


# ------------------------------------------------------------------ inside a real erase


@pytest.mark.parametrize("undo", [False, True], ids=["control", "undo-in-window"])
def test_an_undo_between_seal_and_delete_is_refused(
    store: Any, adapter: Any, tag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    undo: bool,
) -> None:
    merged = _merged(store, tag)
    coordinator = _coordinator(adapter, tmp_path / "erase.db")
    seen: dict[str, Any] = {}
    real = MemoryQueryRepository.delete_memory_with_scalar_cascade

    def at_delete(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not seen:
            seen["sealed"] = bool(_fence_ops(store, merged.ns))
            if undo:
                try:
                    seen["restored"] = merged.restore(merged.ns)
                except AssertionRebindFenced:
                    seen["refused"] = True
        return real(self, *args, **kwargs)

    monkeypatch.setattr(MemoryQueryRepository, "delete_memory_with_scalar_cascade", at_delete)

    outcome = coordinator.erase_memory(merged.b)

    assert seen == ({"sealed": True, "refused": True} if undo else {"sealed": True})
    assert outcome["reason"] == "erased", outcome
    assert store.execute(
        "MATCH (x:TypedAssertion {assertion_id: $i}) RETURN x.assertion_id AS id",
        params={"i": merged.aids[0]}) == []


def test_the_repair_pass_completes_an_undo_that_a_real_erase_refused(
    store: Any, adapter: Any, tag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged = _merged(store, tag)
    service = _service(merged, adapter)
    service.rebuild_scalar_projections(merged.b, namespace=merged.ns, history_enabled=True)
    assert _view(adapter, merged.b, merged.ns, "owned")["value"] == "5"
    coordinator = _coordinator(adapter, tmp_path / "erase.db")
    refused: list[bool] = []
    real = MemoryQueryRepository.delete_memory_with_scalar_cascade

    def at_delete(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not refused:
            with pytest.raises(AssertionRebindFenced):
                merged.unmerge(service)
            refused.append(True)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(MemoryQueryRepository, "delete_memory_with_scalar_cascade", at_delete)
    outcome = coordinator.erase_memory(merged.b)
    assert refused and outcome["reason"] == "erased", outcome
    assert _fence_ops(store, merged.ns) == [] and not merged.complete()

    repaired = merged.repair(service)

    assert repaired["errored_unmerge_op_ids"] == []
    assert repaired["unmerge_op_ids"] == [merged.undo]
    assert merged.complete() and _rebinds(store, merged.m) == 0
    assert store.execute(
        "MATCH (x:TypedAssertion {assertion_id: $i}) RETURN x.assertion_id AS id",
        params={"i": merged.aids[0]}) == []
    for subject in (merged.a, merged.b):
        assert adapter.list_scalar_state_views(subject_uuid=subject, namespace=merged.ns) == []
        assert adapter.list_scalar_history_views(subject_uuid=subject, namespace=merged.ns) == []


def test_a_failed_erase_that_holds_the_fence_keeps_refusing(
    store: Any, adapter: Any, tag: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged = _merged(store, tag)
    coordinator = _coordinator(adapter, tmp_path / "erase.db")

    def boom(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("delete boom")

    monkeypatch.setattr(MemoryQueryRepository, "delete_memory_with_scalar_cascade", boom)
    with pytest.raises(RuntimeError, match="delete boom"):
        coordinator.erase_memory(merged.b)
    assert _fence_ops(store, merged.ns)
    before = merged.state()

    with pytest.raises(AssertionRebindFenced):
        merged.restore(merged.ns)

    assert merged.state() == before


# ------------------------------------------------------------------ closed fences


@pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "unscoped"])
def test_a_closed_fence_refuses_and_changes_nothing(store: Any, tag: str, scoped: bool) -> None:
    merged = _merged(store, tag, claims=2)
    _fence(store, merged.ns, ["op-erase"])
    before = merged.state()

    with pytest.raises(AssertionRebindFenced):
        merged.restore(merged.ns if scoped else None)

    assert merged.state() == before
    assert len(before["records"]) == 2


def test_an_unscoped_undo_with_one_namespace_closed_moves_nothing_in_either(
    store: Any, tag: str,
) -> None:
    merged = _Merged(store, tag, f"{tag}-n")
    other = f"{tag}-other"
    _claim(store, tag, aid=f"{tag}-1", subject=merged.a, source_key=f"{tag}-k1", ns=other)
    merged.rebind(None)
    _fence(store, merged.ns, ["op-erase"])
    _fence(store, other, [])
    before = merged.state()

    with pytest.raises(AssertionRebindFenced):
        merged.restore(None)

    assert merged.state() == before
    assert len(before["records"]) == 2


def test_the_namespace_of_the_claim_is_checked_as_well_as_the_records(
    store: Any, tag: str,
) -> None:
    merged = _merged(store, tag)
    other = f"{tag}-other"
    store.execute(
        "MATCH (x:TypedAssertion {assertion_id: $i}) SET x.namespace = $o, x.group_id = $o",
        params={"i": merged.aids[0], "o": other})
    _fence(store, other, ["op-erase"])
    before = merged.state()

    with pytest.raises(AssertionRebindFenced):
        merged.restore(merged.ns)

    assert merged.state() == before
    _fence(store, other, [])
    assert merged.restore(merged.ns)["restored"] == 1


# ------------------------------------------------------------------ service and repair pass


def test_a_refused_unmerge_is_completed_by_the_repair_pass_after_release(
    store: Any, adapter: Any, tag: str, caplog: pytest.LogCaptureFixture,
) -> None:
    merged = _merged(store, tag, claims=2)
    service = _service(merged, adapter)
    _fence(store, merged.ns, ["op-erase"])

    with pytest.raises(AssertionRebindFenced):
        merged.unmerge(service)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="menhir.services.scalar_state_service"):
        refused = merged.repair(service)

    assert refused["errored_unmerge_op_ids"] == [merged.undo]
    assert refused["unmerge_op_ids"] == []
    lines = [r for r in caplog.records if "fenced on unmerge" in r.getMessage()]
    assert len(lines) == 1 and lines[0].exc_info is None
    assert not merged.complete() and _rebinds(store, merged.m) == 2

    _fence(store, merged.ns, [])
    repaired = merged.repair(service)

    assert repaired["unmerge_op_ids"] == [merged.undo]
    merged.assert_returned(*merged.aids)
    assert merged.complete() and _rebinds(store, merged.m) == 0
    assert _view(adapter, merged.a, merged.ns, "owned")["value"] == "5"
    assert _view(adapter, merged.a, merged.ns, "read")["value"] == "6"
    assert _view(adapter, merged.b, merged.ns, "sold")["value"] == "7"


def test_an_erase_that_closes_after_the_restore_leaves_no_receipt_until_retried(
    store: Any, adapter: Any, tag: str,
) -> None:
    merged = _merged(store, tag)
    service = _service(merged, adapter)
    real = merged.repo.restore_rebound_assertions

    def restore_then_close(**kwargs: Any) -> dict[str, Any]:
        out = real(**kwargs)
        _fence(store, merged.ns, ["op-erase"])
        return out

    merged.repo.restore_rebound_assertions = restore_then_close
    with pytest.raises(CopyFenced):
        merged.unmerge(service)
    assert not merged.complete() and _rebinds(store, merged.m) == 0

    merged.repo.restore_rebound_assertions = real
    _fence(store, merged.ns, [])
    repaired = merged.repair(service)

    assert repaired["unmerge_op_ids"] == [merged.undo]
    assert merged.complete()
    merged.assert_returned(*merged.aids)
    assert _view(adapter, merged.a, merged.ns, "owned")["value"] == "5"
    assert _view(adapter, merged.b, merged.ns, "sold")["value"] == "7"


# ------------------------------------------------------------------ erased claims


@pytest.mark.parametrize("erased", [1, 2], ids=["one-erased", "all-erased"])
def test_the_undo_drops_the_record_of_an_erased_claim(
    store: Any, adapter: Any, tag: str, erased: int,
) -> None:
    merged = _merged(store, tag, claims=2)
    for aid in merged.aids[:erased]:
        _erase_claim(store, aid)

    out = merged.unmerge(_service(merged, adapter))

    assert out["restored"] == 2 - erased
    assert _rebinds(store, merged.m) == 0
    assert merged.complete()
    merged.assert_returned(*merged.aids[erased:])
    for i in range(erased):  # nothing to restore, so the erased claim's head stays where it was
        assert _head(store, f"{tag}-k{i}") == merged.b


def test_an_orphan_record_waits_while_its_namespace_is_closed(store: Any, tag: str) -> None:
    merged = _merged(store, tag)
    _erase_claim(store, merged.aids[0])
    _fence(store, merged.ns, ["op-erase"])

    with pytest.raises(AssertionRebindFenced):
        merged.restore(merged.ns)
    assert _rebinds(store, merged.m) == 1

    _fence(store, merged.ns, [])
    assert merged.restore(merged.ns) == _EMPTY
    assert _rebinds(store, merged.m) == 0


# ------------------------------------------------------------------ scope and empty calls


def test_a_scoped_undo_of_blank_namespace_records_behaves_as_before(store: Any, tag: str) -> None:
    merged = _Merged(store, tag, "")
    merged.rebind("")

    assert merged.restore("default") == _EMPTY           # the scope is the stored spelling
    assert merged.restore("")["restored"] == 1

    merged.assert_returned(*merged.aids)
    assert _rebinds(store, merged.m) == 0


def test_an_undo_of_null_namespace_records_behaves_as_before(store: Any, tag: str) -> None:
    merged = _Merged(store, tag, "")
    store.execute(
        "MATCH (x:TypedAssertion) WHERE x.test_tag = $t SET x.namespace = null", params={"t": tag})
    merged.rebind(None)

    assert merged.restore("default") == _EMPTY           # a scoped undo leaves null records alone
    assert _rebinds(store, merged.m) == 1
    assert merged.restore(None)["restored"] == 1

    merged.assert_returned(*merged.aids)
    assert _rebinds(store, merged.m) == 0


@pytest.mark.parametrize("scoped", [True, False], ids=["scoped", "unscoped"])
def test_no_records_creates_no_fence_node(store: Any, tag: str, scoped: bool) -> None:
    repo = build_graph_backend(store).typed_assertions()
    count = "MATCH (f:EvidenceNamespaceFence) RETURN count(f) AS c"
    before = int(store.execute(count)[0]["c"])

    out = repo.restore_rebound_assertions(
        merge_op_id=f"{tag}-m", namespace=f"{tag}-n" if scoped else None)

    assert out == _EMPTY
    assert int(store.execute(count)[0]["c"]) == before


# ------------------------------------------------------------------ a real race (Neo4j)


def _blocked_query_seen(driver: Any, database: str, marker: str) -> bool:
    """True once a transaction whose query contains ``marker`` reports ``Blocked by``."""
    deadline = time.monotonic() + _RACE_WAIT_S
    with driver.session(database=database) as monitor:
        while time.monotonic() < deadline:
            rows = monitor.run(
                "SHOW TRANSACTIONS YIELD status, currentQuery RETURN status, currentQuery"
            ).data()
            if any(
                str(row["status"]).startswith("Blocked by") and marker in str(row["currentQuery"])
                for row in rows
            ):
                return True
            time.sleep(0.05)
    return False


@pytest.mark.parametrize("store", ["neo4j"], indirect=True)
def test_an_undo_that_waited_on_the_fence_while_a_seal_committed_refuses(
    store: Any, tag: str,
) -> None:
    neo4j = pytest.importorskip("neo4j")
    merged = _merged(store, tag)
    _fence(store, merged.ns, [])                          # idle when the undo first reads it
    before = merged.state()
    database = os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j")
    driver = neo4j.GraphDatabase.driver(
        os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        auth=(
            os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
            os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        ),
    )
    outcome: dict[str, Any] = {}

    def undo() -> None:
        try:
            outcome["rows"] = merged.restore(merged.ns)
        except AssertionRebindFenced as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=undo)
    session = driver.session(database=database)
    tx = session.begin_transaction()
    try:
        tx.run(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $k}) "
            "SET f.lock_nonce = 'race-a', f.erasing_ops = ['op-race']", k=merged.ns,
        ).consume()
        thread.start()
        assert _blocked_query_seen(driver, database, "FOREACH (r IN records | DELETE r)"), (
            "the undo never blocked on the fence lock"
        )
        tx.commit()
    finally:
        thread.join(timeout=_RACE_WAIT_S)
        session.close()
        driver.close()

    assert not thread.is_alive(), "the undo did not finish"
    assert isinstance(outcome.get("error"), AssertionRebindFenced), outcome
    assert merged.state() == before
