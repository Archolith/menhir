"""ADR 0028 step 3 counterexamples on both engines: a typed assertion perceived from text read
before an erase must not be stored after that erase starts, and a refused reading loses nothing.

Real adapter, real scalar runner and real ``ErasureCoordinator``. Only the model is a stub: it sits
between the page load and the record, so the erase runs inside it.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.erasure_fence import ErasureFenceRepository
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced, GateFence
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)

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
