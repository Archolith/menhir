"""ADR 0028 step 3 counterexamples on both engines: a typed assertion perceived from text read
before an erase must not be stored after that erase starts, and a refused reading loses nothing.

Real adapter, real scalar runner and real ``ErasureCoordinator``. Only the model is a stub: it sits
between the page load and the record, so the erase runs inside it.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid as uuidlib
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.erasure_fence import ErasureFenceRepository
from menhir.infrastructure.erasure_fence_attempts import ErasureAttemptLostError
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced, GateFence
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)
from menhir.services.saga_writer_heartbeat import SagaOwnershipLost
from tests.erasure_retry_claim import claim_for_retry

pytestmark = pytest.mark.online

_VERSION = "0.2.0"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "typed-assertion-erase.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def case(store: Any, tmp_path: Path) -> SimpleNamespace:
    ns = f"ta-{uuidlib.uuid4().hex[:8]}"
    adapter = MemoryGraphAdapter(store)
    db = tmp_path / "erase.db"
    eraser = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return SimpleNamespace(store=store, ns=ns, adapter=adapter, eraser=eraser)


class _Llm:
    """Reads every turn as one wake time, running ``on_call`` first (between load and record)."""

    def __init__(self, on_call: Callable[[], None] | None = None) -> None:
        self.calls = 0
        self.on_call = on_call

    def __call__(self, system: str, user: str) -> str:
        self.calls += 1
        if self.on_call is not None:
            hook, self.on_call = self.on_call, None
            hook()
        # One reading per turn on the page, numbered in the order the turns appear.
        said = sorted(
            (spec for spec in (("wake", "07:30", "I wake at 07:30"),
                               ("sleep", "22:15", "I sleep at 22:15")) if spec[2] in user),
            key=lambda spec: user.index(spec[2]))
        return json.dumps([
            {"episode": i, "subject": "user", "attribute": attribute, "scope": "",
             "value_kind": "clock_time", "unit": "", "operation": "absolute", "value": value,
             "when": "2026-07-01", "stated_span": span}
            for i, (attribute, value, span) in enumerate(said)
        ])


def _turn(case: SimpleNamespace, text: str) -> str:
    return case.adapter.record_turn_evidence(text=text, role="user", namespace=case.ns)["turn_id"]


def _two_turns(case: SimpleNamespace) -> tuple[str, str]:
    return _turn(case, "I wake at 07:30 every day."), _turn(case, "I sleep at 22:15 every day.")


def _run(case: SimpleNamespace, llm: _Llm) -> dict[str, Any]:
    return run_scalar_consolidation(
        case.adapter, scalar_targets=[case.ns], namespaces=[case.ns], counting_llm=llm,
        build_episodes=lambda rows: [
            SimpleNamespace(uuid=str(r["uuid"]), content=str(r["content"])) for r in rows],
        k=1, threshold=1.0, call_budget=None, embed=None,
        config=ScalarConsolidationConfig(perceiver_version=_VERSION),
    )


def _spy(case: SimpleNamespace, name: str) -> list[Any]:
    calls: list[Any] = []
    original = getattr(case.adapter, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    setattr(case.adapter, name, wrapped)
    return calls


def _anchors(case: SimpleNamespace) -> set[str]:
    rows = case.store.execute(
        "MATCH (a:TypedAssertion {namespace: $ns}) RETURN a.episode_uuid AS anchor",
        params={"ns": case.ns})
    return {str(r["anchor"]) for r in rows}


def _assertion(anchor: str, subject: str, namespace: str | None) -> TypedAssertion:
    return TypedAssertion(
        subject_uuid=subject, subject_display="my coins", attribute="owned", scope="",
        value_kind="count", unit="", operation="absolute", value=37, stated_span="I own 37 coins",
        span_start=0, span_end=14, episode_uuid=anchor, valid_at="2026-07-20T00:00:00+00:00",
        learned_at="2026-07-20T00:00:00+00:00", evidence_tier="user", perceiver_version="v1",
        namespace=namespace)


# ------------------------------------------------------------------ the gate read
def test_gate_fence_reports_open_and_released_erases(case) -> None:
    fence = ErasureFenceRepository(case.store)
    assert case.adapter.read_gate_fence(case.ns) == GateFence(epoch=0, erasing_ops=0)

    fence.seal_namespace("op-gate", case.ns)
    sealed = case.adapter.read_gate_fence(case.ns)
    assert sealed.erasing_ops == 1

    fence.release("op-gate")
    released = case.adapter.read_gate_fence(case.ns)
    assert released.erasing_ops == 0
    assert released.epoch > 0


@pytest.mark.parametrize("namespace", [None, ""])
def test_default_namespace_assertions_use_the_default_fence(case, namespace) -> None:
    case.store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'default'}) SET f.erasure_epoch = 4")
    assert case.adapter.read_gate_fence(namespace).epoch == 4
    anchor, subject = str(uuidlib.uuid4()), f"unbound:{uuidlib.uuid4()}"

    with pytest.raises(CopyFenced) as refused:
        case.adapter.record_typed_assertion(_assertion(anchor, subject, namespace), read_epoch=0)
    assert refused.value.reason == "epoch_moved"

    stored = case.adapter.record_typed_assertion(
        _assertion(anchor, subject, namespace), read_epoch=4)
    assert stored["assertion_id"]


# ------------------------------------------------------------------ erase between load and record
def test_a_memory_erase_between_load_and_record_writes_nothing(case) -> None:
    erased, kept = _two_turns(case)
    advances = _spy(case, "advance_scalar_cursor")
    retires = _spy(case, "retire_scalar_prior_version")

    def erase() -> None:
        assert case.eraser.erase_memory(erased)["reason"] == ERASED

    out = _run(case, _Llm(erase))

    assert _anchors(case) == set()
    assert out["scalar_namespaces_erase_refused"] == 1
    assert advances == [] and retires == []

    # Nothing is lost: the next run reads the page again and stores the surviving turn.
    again = _run(case, _Llm())
    assert again["scalar_namespaces_erase_refused"] == 0
    assert erased not in _anchors(case)
    assert kept in {str(r["uuid"]) for r in case.store.execute(
        "MATCH (a:TypedAssertion {namespace: $ns}) RETURN a.episode_uuid AS uuid",
        params={"ns": case.ns})}


def test_a_namespace_erase_that_finished_between_load_and_record_writes_nothing(case) -> None:
    _two_turns(case)
    advances = _spy(case, "advance_scalar_cursor")
    retires = _spy(case, "retire_scalar_prior_version")

    def erase() -> None:
        case.eraser.erase_namespace(case.ns)
        assert case.adapter.read_gate_fence(case.ns).erasing_ops == 0  # sealed and released

    out = _run(case, _Llm(erase))

    assert _anchors(case) == set()
    assert out["scalar_namespaces_erase_refused"] == 1
    assert advances == [] and retires == []


# ------------------------------------------------------------------ marked turn
def test_a_marked_turn_is_skipped_and_the_rest_of_the_page_is_stored(case) -> None:
    marked, kept = _two_turns(case)
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": marked})
    advances = _spy(case, "advance_scalar_cursor")

    out = _run(case, _Llm())

    assert _anchors(case) == {kept}
    assert out["scalar_namespaces_erase_refused"] == 0
    assert len(advances) == 1


def test_a_marked_subject_does_not_refuse_the_reading(case) -> None:
    """The self entity is recreated under its old uuid, and its marker is permanent."""
    subject = str(uuidlib.uuid4())
    turn = _turn(case, "I own 37 coins.")
    case.store.execute("CREATE (:ErasureMarker {subject_uuid: $u})", params={"u": subject})

    stored = case.adapter.record_typed_assertion(
        _assertion(turn, subject, case.ns),
        read_epoch=case.adapter.read_gate_fence(case.ns).epoch)

    assert stored["assertion_id"]


# ------------------------------------------------------------------ pending-binding repair
def _pending_advisory(case: SimpleNamespace) -> None:
    turn = _turn(case, "I own 37 coins.")
    case.adapter.record_typed_assertion(
        _assertion(turn, f"unbound:{uuidlib.uuid4()}", case.ns),
        read_epoch=case.adapter.read_gate_fence(case.ns).epoch)
    assert len(case.adapter.pending_advisory_assertions(namespaces=[case.ns])) == 1


def _repair(case: SimpleNamespace) -> dict[str, Any]:
    from menhir.services.typed_scalar_service import TypedScalarPerceptionService

    service = TypedScalarPerceptionService(
        case.adapter, case.adapter.scalar_state_service(), perceiver_version=_VERSION)
    entity = str(uuidlib.uuid4())
    case.adapter.fetch_linked_entities_for_episode = (
        lambda _episode: [{"uuid": entity, "name": "my coins"}])
    return service.repair_pending_bindings(namespaces=[case.ns], limit=10)


def _erase_after_pending_query(case: SimpleNamespace, call: int) -> None:
    """Erase the namespace right after the ``call``-th pending query returns."""
    original = case.adapter.pending_advisory_assertions
    seen: list[int] = []

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        rows = original(*args, **kwargs)
        seen.append(1)
        if len(seen) == call:
            case.eraser.erase_namespace(case.ns)
        return rows

    case.adapter.pending_advisory_assertions = wrapped


def test_repair_does_not_recreate_an_assertion_erased_after_its_first_read(case) -> None:
    _pending_advisory(case)
    _erase_after_pending_query(case, 1)

    out = _repair(case)

    assert _anchors(case) == set()
    assert out["scanned"] == 0 and out["repaired"] == 0


def test_repair_is_refused_when_an_erase_lands_after_the_second_read(case) -> None:
    _pending_advisory(case)
    _erase_after_pending_query(case, 2)

    out = _repair(case)

    assert _anchors(case) == set()
    assert out["refused"] == 1 and out["repaired"] == 0


# ------------------------------------------------------------------ views rebuilt after the release
def _two_sources(case: SimpleNamespace) -> tuple[str, str, str]:
    """One scalar state with two sources: the newer (40) heads the View, the older (37) survives."""
    subject = str(uuidlib.uuid4())
    # Without its subject node an assertion stays unbound and never reaches a View.
    case.store.execute(
        "CREATE (:Entity {uuid: $u, name: 'my coins', group_id: $ns, namespace: $ns})",
        params={"u": subject, "ns": case.ns})
    turns = (_turn(case, "I own 37 coins."), _turn(case, "I own 40 coins."))
    for turn, value, day in zip(turns, (37, 40), ("2026-07-10", "2026-07-20")):
        recorded = case.adapter.record_typed_assertion(
            replace(_assertion(turn, subject, case.ns), value=value,
                    stated_span=f"I own {value} coins", valid_at=f"{day}T00:00:00+00:00"),
            read_epoch=case.adapter.read_gate_fence(case.ns).epoch)
        assert recorded["binding_pending"] is False
    case.adapter.scalar_state_service().rebuild_scalar_projections(subject, namespace=case.ns)
    assert _view_values(case, subject) == [40]
    return subject, turns[1], turns[0]


def _view_values(case: SimpleNamespace, subject: str) -> list[int]:
    rows = case.store.execute(
        "MATCH (n:Entity {view_kind: 'scalar_state', view_subject_uuid: $u}) "
        "WHERE coalesce(n.view_current, true) RETURN n.ss_value AS value",
        params={"u": subject})
    return [int(float(r["value"])) for r in rows]


def _pending_receipts(case: SimpleNamespace) -> list[dict[str, Any]]:
    return TypedAssertionRepository(case.store).pending_projection_repairs(namespaces=[case.ns])


def _replay(case: SimpleNamespace) -> str:
    journal = case.eraser.journal
    claim_for_retry(journal)
    with contextlib.closing(sqlite3.connect(journal.db_path)) as conn:
        [(op_id,)] = conn.execute("SELECT op_id FROM graph_operations").fetchall()
    row = journal.get(op_id)
    return case.eraser.replay_prepared_row(row, owner_token=row["owner_token"])[0]


def test_a_memory_erase_rebuilds_the_view_from_the_surviving_source(case) -> None:
    subject, erased, _ = _two_sources(case)

    assert case.eraser.erase_memory(erased)["reason"] == ERASED

    assert _view_values(case, subject) == [37]
    assert _pending_receipts(case) == []


def test_a_namespace_erase_leaves_no_current_view_and_no_pending_receipt(case) -> None:
    subject, _, _ = _two_sources(case)

    assert case.eraser.erase_namespace(case.ns)["reason"] == ERASED

    assert _view_values(case, subject) == []
    assert _pending_receipts(case) == []


def test_a_crash_between_release_and_rebuild_is_repaired_by_the_replay(case) -> None:
    subject, erased, _ = _two_sources(case)
    original = case.adapter.repair_erased_projections

    def crash(**_: Any) -> None:
        raise SagaOwnershipLost("stopped before the rebuild")

    case.adapter.repair_erased_projections = crash
    with pytest.raises(SagaOwnershipLost):
        case.eraser.erase_memory(erased)
    assert case.adapter.read_gate_fence(case.ns).erasing_ops == 0
    assert _pending_receipts(case) != []

    case.adapter.repair_erased_projections = original
    assert _replay(case) == "REPLAYED"

    assert _view_values(case, subject) == [37]
    assert _pending_receipts(case) == []


def test_an_attempt_lost_before_the_release_is_repaired_by_the_replay(case, monkeypatch) -> None:
    subject, erased, _ = _two_sources(case)

    def lost(*_: Any, **__: Any) -> bool:
        raise ErasureAttemptLostError("lost before the release")

    with monkeypatch.context() as patched:
        patched.setattr(ErasureCoordinator, "_release_attempt", lost)
        with pytest.raises(ErasureAttemptLostError):
            case.eraser.erase_memory(erased)
    assert case.adapter.read_gate_fence(case.ns).erasing_ops == 1
    assert _pending_receipts(case) != []

    assert _replay(case) == "REPLAYED"

    assert case.adapter.read_gate_fence(case.ns).erasing_ops == 0
    assert _view_values(case, subject) == [37]
    assert _pending_receipts(case) == []


def test_a_second_erase_postpones_the_rebuild_of_the_first(case) -> None:
    """A View written while the second erase runs would not be on that erase's member list."""
    subject, erased, _ = _two_sources(case)
    fence = ErasureFenceRepository(case.store)
    original = case.adapter.repair_erased_projections
    closed: list[int] = []

    def with_second_erase(**kwargs: Any) -> Any:
        fence.seal_namespace("op-second", case.ns)
        closed.append(case.adapter.read_gate_fence(case.ns).erasing_ops)
        return original(**kwargs)

    case.adapter.repair_erased_projections = with_second_erase
    try:
        assert case.eraser.erase_memory(erased)["reason"] == ERASED
        assert closed == [1]
        assert _view_values(case, subject) == []
        assert _pending_receipts(case) != []
        assert original() == {"repaired": 0, "failed": 0}  # the scheduled job waits as well
    finally:
        fence.release("op-second")

    assert original()["repaired"] >= 1
    assert _view_values(case, subject) == [37]
    assert _pending_receipts(case) == []
