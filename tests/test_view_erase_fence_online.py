"""ADR 0028 step 3 counterexamples for View writers on both engines: no View text derived from rows
read before an erase is written after that erase starts, and a refused write stays repeatable.

Real adapter, real ``ScalarStateService`` and real ``ErasureCoordinator``. A hook on the adapter's
View writer puts the erase between the row read and the View write.
"""

from __future__ import annotations

import contextlib
import sqlite3
import uuid as uuidlib
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.erasure_fence import (
    ERASURE_MARKER_LABEL,
    ErasureFenceRepository,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import NEW_TEXT, CopyFenced
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from tests.erasure_retry_claim import claim_for_retry
from tests.test_typed_assertion_erase_online import _assertion, _pending_receipts, _turn

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "view-erase.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def case(store: Any, tmp_path: Path) -> SimpleNamespace:
    adapter = MemoryGraphAdapter(store)
    db = tmp_path / "erase.db"
    eraser = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return SimpleNamespace(
        store=store, ns=f"vw-{uuidlib.uuid4().hex[:8]}", adapter=adapter, eraser=eraser)


def _sources(case: SimpleNamespace) -> tuple[str, str, str]:
    """One scalar slot with two stored sources and no View yet: 37 (older) and 40 (newer).

    Returns ``(subject_uuid, newer_turn, older_turn)``.
    """
    subject = str(uuidlib.uuid4())
    case.store.execute(
        "CREATE (:Entity {uuid: $u, name: 'my coins', group_id: $ns, namespace: $ns})",
        params={"u": subject, "ns": case.ns})
    turns = (_turn(case, "I own 37 coins."), _turn(case, "I own 40 coins."))
    for turn, value, day in zip(turns, (37, 40), ("2026-07-10", "2026-07-20")):
        case.adapter.record_typed_assertion(
            replace(_assertion(turn, subject, case.ns), value=value,
                    stated_span=f"I own {value} coins", valid_at=f"{day}T00:00:00+00:00"),
            read_epoch=case.adapter.read_gate_fence(case.ns).epoch)
    return subject, turns[1], turns[0]


def _rebuild(case: SimpleNamespace, subject: str) -> dict[str, Any]:
    return case.adapter.scalar_state_service().rebuild_scalar_projections(
        subject, namespace=case.ns)


def _values(case: SimpleNamespace, subject: str, *, current: bool = True) -> list[int]:
    where = "WHERE coalesce(n.view_current, true) " if current else ""
    rows = case.store.execute(
        "MATCH (n:Entity {view_kind: 'scalar_state', view_subject_uuid: $u}) "
        f"{where}RETURN n.ss_value AS value",
        params={"u": subject})
    # A blanked View keeps no ss_value, so its rows have nothing to read.
    return [int(float(r["value"])) for r in rows if r["value"] is not None]


def _views(case: SimpleNamespace) -> list[tuple[str, str, str, str]]:
    """Every View node of the namespace with what a write could change."""
    rows = case.store.execute(
        "MATCH (n) WHERE n.is_view = true AND n.namespace = $ns "
        "RETURN n.uuid AS uuid, coalesce(n.content, n.view_summary, n.summary) AS text, "
        "n.episode_uuids AS eps, "
        "n.last_accessed AS accessed",
        params={"ns": case.ns})
    return sorted(
        (str(r["uuid"]), str(r["text"]), str(r["eps"]), str(r["accessed"])) for r in rows)


def _before_first_call(case: SimpleNamespace, name: str, hook: Callable[[], None]) -> None:
    original = getattr(case.adapter, name)
    pending = [hook]

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        if pending:
            pending.pop()()
        return original(*args, **kwargs)

    setattr(case.adapter, name, wrapped)


def _erase_leaving_receipt(case: SimpleNamespace, turn: str) -> None:
    """A memory erase that releases its fence and stops before it rebuilds."""
    original = case.adapter.repair_erased_projections

    def crash(**_: Any) -> None:
        raise SagaOwnershipLost("stopped before the rebuild")

    case.adapter.repair_erased_projections = crash
    with pytest.raises(SagaOwnershipLost):
        case.eraser.erase_memory(turn)
    case.adapter.repair_erased_projections = original
    assert _pending_receipts(case) != []


# ------------------------------------------------------------------ erases inside the window
def test_an_erase_sealed_between_the_row_read_and_the_write_refuses_it(case) -> None:
    subject, erased, _ = _sources(case)
    _rebuild(case, subject)
    _erase_leaving_receipt(case, erased)
    fence = ErasureFenceRepository(case.store)
    _before_first_call(case, "record_scalar_state",
                       lambda: fence.seal_namespace("op-window", case.ns))
    try:
        assert case.adapter.repair_erased_projections() == {"repaired": 0, "failed": 0}
        assert _values(case, subject) == []
        assert _pending_receipts(case) != []
    finally:
        fence.release("op-window")

    assert case.adapter.repair_erased_projections()["repaired"] >= 1
    assert _values(case, subject) == [37]
    assert _pending_receipts(case) == []


def test_an_erase_that_finishes_inside_the_window_refuses_by_epoch(case) -> None:
    subject, erased, _ = _sources(case)

    def erase() -> None:
        assert case.eraser.erase_memory(erased)["reason"] == ERASED

    _before_first_call(case, "record_scalar_state", erase)

    with pytest.raises(CopyFenced) as refused:
        _rebuild(case, subject)

    assert refused.value.reason == "epoch_moved"
    assert 40 not in _values(case, subject, current=False)
    _rebuild(case, subject)
    assert _values(case, subject) == [37]
    assert 40 not in _values(case, subject, current=False)


# ------------------------------------------------------------------ each write statement
def _counter(case: SimpleNamespace, value: int, epoch: Any, eps: list[str]) -> Any:
    return case.adapter.record_counter(
        subject="user", counter="coins", value=value, namespace=case.ns,
        episode_uuids=eps, read_epoch=epoch)


def _state(case: SimpleNamespace, value: int, epoch: Any, eps: list[str]) -> Any:
    return case.adapter.record_scalar_state(
        subject="my coins", subject_uuid=f"s-{case.ns}", attribute="owned", scope="",
        value_kind="count", unit="", value=value, namespace=case.ns,
        valid_at="2026-07-20T00:00:00+00:00", episode_uuids=eps, read_epoch=epoch)


@pytest.mark.parametrize(
    ("write", "with_evidence", "second_value"),
    [
        pytest.param(_counter, False, 3, id="touch"),
        pytest.param(_counter, True, 3, id="union-provenance"),
        pytest.param(_state, True, 3, id="replace-provenance"),
        pytest.param(_counter, False, 4, id="create-and-supersede"),
    ],
)
def test_each_write_statement_is_refused_while_listed_and_after_the_epoch_moved(
    case, write, with_evidence, second_value
) -> None:
    eps = [_turn(case, "I own 3 coins.")] if with_evidence else []
    if write is _state:  # a scalar View needs its subject node
        case.store.execute(
            "CREATE (:Entity {uuid: $u, name: 'my coins', group_id: $ns, namespace: $ns})",
            params={"u": f"s-{case.ns}", "ns": case.ns})
    old = case.adapter.read_gate_fence(case.ns).epoch
    write(case, 3, old, eps)
    before = _views(case)
    fence = ErasureFenceRepository(case.store)
    fence.seal_namespace("op-closed", case.ns)
    try:
        for epoch in (case.adapter.read_gate_fence(case.ns).epoch, NEW_TEXT):
            with pytest.raises(CopyFenced) as refused:
                write(case, second_value, epoch, eps)
            assert refused.value.reason == "erasing_ops"
    finally:
        fence.release("op-closed")

    with pytest.raises(CopyFenced) as refused:
        write(case, second_value, old, eps)

    assert refused.value.reason == "epoch_moved"
    assert _views(case) == before


def test_new_text_is_refused_while_listed_and_written_after_the_release(case) -> None:
    fence = ErasureFenceRepository(case.store)
    fence.seal_namespace("op-closed", case.ns)
    try:
        with pytest.raises(CopyFenced):
            _counter(case, 3, NEW_TEXT, [])
        assert _views(case) == []
    finally:
        fence.release("op-closed")

    assert _counter(case, 3, NEW_TEXT, [])["created"] is True


def test_direct_writer_calls_in_a_closed_namespace_are_refused(case) -> None:
    fence = ErasureFenceRepository(case.store)
    fence.seal_namespace("op-closed", case.ns)
    try:
        epoch = case.adapter.read_gate_fence(case.ns).epoch
        with pytest.raises(CopyFenced):
            case.adapter.record_timeline(
                subject="user", namespace=case.ns, read_epoch=epoch,
                entries=[{"when": "2026-07-01T00:00:00+00:00", "what": "woke at 07:30"}])
        with pytest.raises(CopyFenced):
            case.adapter.record_metric(
                subject="svc", counter="fails", value=1, receipt_op_id="r1",
                namespace=case.ns, read_epoch=NEW_TEXT)
        with pytest.raises(CopyFenced):
            _state(case, 3, epoch, [])
        assert _views(case) == []
    finally:
        fence.release("op-closed")


# ------------------------------------------------------------------ two erases, and markers
def test_a_sealed_failed_namespace_erase_holds_back_the_rebuild_of_an_earlier_one(
    case, monkeypatch
) -> None:
    subject, erased, _ = _sources(case)
    _rebuild(case, subject)
    _erase_leaving_receipt(case, erased)
    journal = case.eraser.journal
    with contextlib.closing(sqlite3.connect(journal.db_path)) as conn:
        first = {r[0] for r in conn.execute("SELECT op_id FROM graph_operations")}

    def fail(*_: Any, **__: Any) -> int:
        raise RuntimeError("stopped before the delete")

    with monkeypatch.context() as patched:
        patched.setattr(case.adapter, "delete_namespace", fail)
        with pytest.raises(RuntimeError):
            case.eraser.erase_namespace(case.ns)
    assert case.adapter.read_gate_fence(case.ns).erasing_ops == 1

    assert case.adapter.repair_erased_projections() == {"repaired": 0, "failed": 0}
    out = case.adapter.scalar_state_service().repair_pending_deletions(namespaces=[case.ns])
    assert out["repaired"] == [] and out["refused"] != []
    assert _values(case, subject) == []

    with contextlib.closing(sqlite3.connect(journal.db_path)) as conn:
        [op_id] = {r[0] for r in conn.execute("SELECT op_id FROM graph_operations")} - first
    claim_for_retry(journal)
    row = journal.get(op_id)
    assert case.eraser.replay_prepared_row(row, owner_token=row["owner_token"])[0] == "REPLAYED"

    assert case.adapter.read_gate_fence(case.ns).erasing_ops == 0
    # The first erase's receipt is not the replayed one's to finish: the scheduled job takes it.
    case.adapter.repair_erased_projections()
    assert _values(case, subject) == []
    assert _pending_receipts(case) == []


def test_a_finalized_tombstone_does_not_block_a_rebuild_from_the_survivors(case) -> None:
    subject, erased, _ = _sources(case)
    _rebuild(case, subject)
    assert case.eraser.erase_memory(erased)["reason"] == ERASED
    markers = case.store.execute(
        f"MATCH (m:{ERASURE_MARKER_LABEL} {{subject_uuid: $u}}) RETURN count(m) AS n",
        params={"u": erased})
    assert int(markers[0]["n"]) > 0

    _rebuild(case, subject)

    assert _values(case, subject) == [37]
    views = case.store.execute(
        "MATCH (n:Entity {view_subject_uuid: $u}) "
        "RETURN coalesce(n.content, n.view_summary, n.summary) AS text", params={"u": subject})
    assert views and all("40" not in str(r["text"]) for r in views)


def test_both_scalar_kinds_are_rebuilt_once_after_their_newest_source_is_erased(case) -> None:
    """The blanked version neither blocks the older value nor comes back, and a repeat is a no-op."""
    subject, erased, _ = _sources(case)
    # The text each kind shows for the (older, newer) source: a history lists dates, not values.
    kinds = {"scalar_state": ("37", "40"), "scalar_history": ("2026-07-10", "2026-07-20")}

    def rebuild() -> None:
        result = case.adapter.scalar_state_service(
            scalar_history_enabled=True
        ).rebuild_scalar_projections(subject, namespace=case.ns, history_enabled=True)
        assert result["complete"] is True, result

    def versions(kind: str) -> dict[str, dict[str, Any]]:
        rows = case.store.execute(
            "MATCH (n:Entity {view_kind: $k, view_subject_uuid: $u}) RETURN properties(n) AS p",
            params={"k": kind, "u": subject})
        return {str(r["p"]["uuid"]): dict(r["p"]) for r in rows}

    rebuild()
    before = {kind: versions(kind) for kind in kinds}
    for kind, (_, newer) in kinds.items():
        assert len(before[kind]) == 1
        assert all(newer in str(p["content"]) for p in before[kind].values())

    assert case.eraser.erase_memory(erased)["reason"] == ERASED
    rebuild()

    after = {kind: versions(kind) for kind in kinds}
    for kind, (older, newer) in kinds.items():
        current = [p for p in after[kind].values() if p["view_current"]]
        assert len(current) == 1, after[kind]
        assert current[0]["uuid"] not in before[kind]
        assert older in str(current[0]["content"]) and newer not in str(current[0]["content"])
        for old in before[kind]:
            blanked = after[kind][old]
            assert (blanked["name"], blanked["summary"], blanked["content"]) == ("", "", "")
            assert not {"view_payload", "view_value", "ss_value", "view_sig"} & set(blanked)

    rebuild()
    for kind in kinds:
        assert set(versions(kind)) == set(after[kind])


# ------------------------------------------------------------------ the scalar job
def test_a_closed_namespace_does_not_fill_the_scalar_jobs_page(case) -> None:
    closed_subject, closed_erased, _ = _sources(case)
    _rebuild(case, closed_subject)
    _erase_leaving_receipt(case, closed_erased)

    other = SimpleNamespace(**{**vars(case), "ns": f"{case.ns}-open"})
    open_subject, open_erased, _ = _sources(other)
    _rebuild(other, open_subject)
    _erase_leaving_receipt(other, open_erased)

    fence = ErasureFenceRepository(case.store)
    fence.seal_namespace("op-closed", case.ns)
    try:
        out = case.adapter.scalar_state_service().activate_due_assertions(
            namespaces=[case.ns, other.ns], limit=1)
        assert len(out["repaired"]) == 1
        assert _values(other, open_subject) == [37]
        assert _values(case, closed_subject) == []
        assert _pending_receipts(case) != []
    finally:
        fence.release("op-closed")
