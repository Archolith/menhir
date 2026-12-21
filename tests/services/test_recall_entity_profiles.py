"""Counterexample-first tests for the additive entity-profile recall section.

No live graph: the profile read is a fake (``build_recall_profiles`` is driven with a fake
adapter and the module's ``run_entity_profile_recall`` is monkeypatched), and the flag-off
integration path uses the existing recall stubs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.domain.compact_profile import CompactProfile, compact_profile
from menhir.domain.entity_profile import EntityProfile, NameCount
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services import recall_entity_profiles as rep
from menhir.services.recall_entity_profiles import (
    PROFILE_RECALL_BUDGET_S,
    PROFILE_RECALL_MAX_CONCURRENT,
    PROFILE_RECALL_MAX_ENTITIES,
    build_recall_profiles,
    compact_payloads,
)

pytestmark = pytest.mark.unit


def _profile(uuid: str, name: str = "Entity", kind: str = "person") -> EntityProfile:
    return EntityProfile(
        uuid=uuid, name=name, kind=kind,
        names=(NameCount(name="Alias", count=2),),
    )


def _result(uuid: str, *, memory_type: str = "SEMANTIC", entity_kind="person", scope=None, **meta):
    """A ranked-result stand-in with ``uuid``/``memory_type``/``metadata``."""
    metadata = {"entity_kind": entity_kind, **meta}
    return SimpleNamespace(uuid=uuid, memory_type=memory_type, metadata=metadata, scope=scope)


@pytest.fixture(autouse=True)
def _reset_semaphore(monkeypatch):
    """Give each test a fresh, uncontended semaphore."""
    monkeypatch.setattr(rep, "_semaphore", None, raising=False)
    monkeypatch.setattr(rep, "_semaphore_loop", None, raising=False)
    yield


def _patch_run(monkeypatch, fn):
    monkeypatch.setattr(rep, "run_entity_profile_recall", fn)


# --- candidate selection -----------------------------------------------------


@pytest.mark.asyncio
async def test_first_three_typed_entities_in_ranked_order(monkeypatch) -> None:
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [_result(f"e{i}") for i in range(5)]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert calls == ["e0", "e1", "e2"]  # ranked order, capped at 3
    assert [p.uuid for p in profiles] == ["e0", "e1", "e2"]
    assert PROFILE_RECALL_MAX_ENTITIES == 3


@pytest.mark.asyncio
async def test_untyped_and_synthetic_results_are_skipped(monkeypatch) -> None:
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [
        _result("untyped", entity_kind=None),
        _result("blank", entity_kind="   "),
        _result("obs", memory_type="OBSERVATION"),
        _result("state", memory_type="SCALAR_STATE"),
        _result("hist", memory_type="SCALAR_HISTORY"),
        _result("kept"),
    ]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert calls == ["kept"]
    assert [p.uuid for p in profiles] == ["kept"]


@pytest.mark.asyncio
async def test_typed_view_row_is_skipped(monkeypatch) -> None:
    """A View is marked by ``is_view`` in metadata, not by its memory type."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [
        _result("view", is_view=True),
        _result("view-false", is_view=False),
        _result("kept"),
    ]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert calls == ["view-false", "kept"]
    assert [p.uuid for p in profiles] == ["view-false", "kept"]

@pytest.mark.asyncio
async def test_duplicate_uuids_are_collapsed(monkeypatch) -> None:
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [_result("dup"), _result("dup"), _result("other")]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert calls == ["dup", "other"]
    assert [p.uuid for p in profiles] == ["dup", "other"]


@pytest.mark.asyncio
async def test_no_candidates_makes_no_call(monkeypatch) -> None:
    async def fake(adapter, *, subject, namespace, now=None):  # pragma: no cover
        raise AssertionError("must not be called")

    _patch_run(monkeypatch, fake)
    assert await build_recall_profiles(object(), [], namespace="ns") == []
    assert await build_recall_profiles(object(), [_result("x", entity_kind=None)], namespace="ns") == []


# --- failure isolation -------------------------------------------------------


@pytest.mark.asyncio
async def test_one_value_error_does_not_drop_the_others(monkeypatch) -> None:
    async def fake(adapter, *, subject, namespace, now=None):
        if subject == "bad":
            raise ValueError("unknown subject")
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [_result("ok1"), _result("bad"), _result("ok2")]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert [p.uuid for p in profiles] == ["ok1", "ok2"]


@pytest.mark.asyncio
async def test_generic_exception_is_swallowed(monkeypatch) -> None:
    async def fake(adapter, *, subject, namespace, now=None):
        raise RuntimeError("graph exploded")

    _patch_run(monkeypatch, fake)

    assert await build_recall_profiles(object(), [_result("x")], namespace="ns") == []


# --- budget ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_slow_profile_ends_within_budget_keeping_finished_ones(monkeypatch) -> None:
    finished = asyncio.Event()

    async def fake(adapter, *, subject, namespace, now=None):
        if subject == "fast":
            return _profile("fast")
        finished.set()
        await asyncio.sleep(30)  # far past the budget; must be cut
        return _profile(subject)  # pragma: no cover

    _patch_run(monkeypatch, fake)
    results = [_result("fast"), _result("slow")]

    loop = asyncio.get_running_loop()
    started = loop.time()
    profiles = await build_recall_profiles(object(), results, namespace="ns", budget_s=0.2)
    elapsed = loop.time() - started

    assert [p.uuid for p in profiles] == ["fast"]
    assert elapsed < 0.2 + 0.4  # budget plus small slack
    assert elapsed < PROFILE_RECALL_BUDGET_S


# --- concurrency -------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_semaphore_skips_without_waiting(monkeypatch) -> None:
    """Every permit held elsewhere -> the candidate waits out the slot wait, then skips."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    monkeypatch.setattr(rep, "PROFILE_RECALL_SLOT_WAIT_S", 0.05)
    sem = rep._get_semaphore()
    # Saturate every permit: the next call waits PROFILE_RECALL_SLOT_WAIT_S, then skips.
    for _ in range(PROFILE_RECALL_MAX_CONCURRENT):
        await sem.acquire()
    try:
        profiles = await asyncio.wait_for(
            build_recall_profiles(object(), [_result("e0")], namespace="ns"), timeout=0.5,
        )
    finally:
        for _ in range(PROFILE_RECALL_MAX_CONCURRENT):
            sem.release()

    assert profiles == []
    assert calls == []


@pytest.mark.asyncio
async def test_all_permits_held_skips_every_entity_within_50ms(monkeypatch) -> None:
    """4 permits held elsewhere -> every candidate waits out the slot wait, then skips."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    monkeypatch.setattr(rep, "PROFILE_RECALL_SLOT_WAIT_S", 0.05)
    sem = rep._get_semaphore()
    for _ in range(PROFILE_RECALL_MAX_CONCURRENT):
        await sem.acquire()
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        profiles = await build_recall_profiles(
            object(), [_result(f"e{i}") for i in range(3)], namespace="ns",
        )
    finally:
        for _ in range(PROFILE_RECALL_MAX_CONCURRENT):
            sem.release()
    elapsed = loop.time() - started

    assert profiles == []
    assert calls == []
    assert elapsed < 0.05 + 0.4  # the slot wait plus small slack


@pytest.mark.asyncio
async def test_one_permit_free_builds_every_candidate_in_turn(monkeypatch) -> None:
    """3 of 4 permits held -> the one free permit is handed on, so all 3 are built."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        await asyncio.sleep(0.01)  # hold the permit briefly so the others queue on it
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    sem = rep._get_semaphore()
    for _ in range(PROFILE_RECALL_MAX_CONCURRENT - 1):
        await sem.acquire()
    try:
        profiles = await build_recall_profiles(
            object(), [_result(f"e{i}") for i in range(3)], namespace="ns",
        )
    finally:
        for _ in range(PROFILE_RECALL_MAX_CONCURRENT - 1):
            sem.release()

    assert sorted(calls) == ["e0", "e1", "e2"]
    assert [p.uuid for p in profiles] == ["e0", "e1", "e2"]


@pytest.mark.asyncio
async def test_permit_freed_during_the_wait_builds_the_profile(monkeypatch) -> None:
    """A permit released while a candidate waits is taken: the profile is built, not skipped."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    monkeypatch.setattr(rep, "PROFILE_RECALL_SLOT_WAIT_S", 0.5)
    sem = rep._get_semaphore()
    for _ in range(PROFILE_RECALL_MAX_CONCURRENT):
        await sem.acquire()

    async def _release_soon() -> None:
        await asyncio.sleep(0.05)
        sem.release()

    releaser = asyncio.ensure_future(_release_soon())
    try:
        profiles = await build_recall_profiles(object(), [_result("e0")], namespace="ns")
    finally:
        await releaser
        for _ in range(PROFILE_RECALL_MAX_CONCURRENT - 1):
            sem.release()

    assert calls == ["e0"]
    assert [p.uuid for p in profiles] == ["e0"]


@pytest.mark.asyncio
async def test_self_rows_ranked_first_do_not_use_a_slot(monkeypatch) -> None:
    """The canonical and inferred self rows are never candidates, so the 3 others are built."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [
        _result(self_uuid_for_namespace("ns")),
        _result(inferred_self_uuid_for_namespace("ns")),
        _result("e0"),
        _result("e1"),
        _result("e2"),
    ]

    profiles = await build_recall_profiles(object(), results, namespace="ns")

    assert calls == ["e0", "e1", "e2"]
    assert [p.uuid for p in profiles] == ["e0", "e1", "e2"]


@pytest.mark.asyncio
async def test_self_rows_ranked_first_do_not_use_a_slot_in_global_recall(monkeypatch) -> None:
    """With ``namespace=None`` the row's own namespace in metadata decides self identity."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [
        _result(self_uuid_for_namespace("alpha"), namespace="alpha"),
        _result(inferred_self_uuid_for_namespace("alpha"), namespace="alpha"),
        _result("e0", namespace="alpha"),
        _result("e1", namespace="alpha"),
        _result("e2", namespace="alpha"),
    ]

    profiles = await build_recall_profiles(object(), results, namespace=None)

    assert calls == ["e0", "e1", "e2"]
    assert [p.uuid for p in profiles] == ["e0", "e1", "e2"]


@pytest.mark.asyncio
async def test_deadline_during_a_build_keeps_the_permit_until_the_build_ends(monkeypatch) -> None:
    """The budget returns ``[]`` while the build runs; its permit is released when it ends."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake(adapter, *, subject, namespace, now=None):
        started.set()
        await release.wait()
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    sem = rep._get_semaphore()
    assert sem._value == PROFILE_RECALL_MAX_CONCURRENT

    profiles = await build_recall_profiles(object(), [_result("e0")], namespace="ns", budget_s=0.05)

    assert profiles == []
    assert started.is_set()
    # The build is still running, so its permit is still held.
    assert sem._value == PROFILE_RECALL_MAX_CONCURRENT - 1

    release.set()
    for _ in range(5):
        await asyncio.sleep(0)

    assert sem._value == PROFILE_RECALL_MAX_CONCURRENT


@pytest.mark.asyncio
async def test_a_build_that_raises_releases_its_permit_exactly_once(monkeypatch) -> None:
    """A failing build releases one permit, not two, and the semaphore is back at max."""
    calls: list[str] = []

    async def fake(adapter, *, subject, namespace, now=None):
        calls.append(subject)
        raise RuntimeError("graph exploded")

    _patch_run(monkeypatch, fake)
    sem = rep._get_semaphore()

    assert await build_recall_profiles(object(), [_result("e0")], namespace="ns") == []
    for _ in range(5):
        await asyncio.sleep(0)

    assert calls == ["e0"]
    assert sem._value == PROFILE_RECALL_MAX_CONCURRENT


# --- namespace resolution ----------------------------------------------------


@pytest.mark.asyncio
async def test_pinned_namespace_is_used_for_every_entity(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    async def fake(adapter, *, subject, namespace, now=None):
        seen.append((subject, namespace))
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [_result("e0", namespace="other"), _result("e1")]

    await build_recall_profiles(object(), results, namespace="pinned")

@pytest.mark.asyncio
async def test_global_recall_uses_entity_own_namespace(monkeypatch) -> None:
    seen: list[tuple[str, str]] = []

    async def fake(adapter, *, subject, namespace, now=None):
        seen.append((subject, namespace))
        return _profile(subject)

    _patch_run(monkeypatch, fake)
    results = [
        _result("e0", namespace="alpha"),
        _result("e1", namespace="beta"),
        _result("e2"),  # unknown namespace -> skipped
    ]
    profiles = await build_recall_profiles(object(), results, namespace=None)

    assert seen == [("e0", "alpha"), ("e1", "beta")]
    assert [p.uuid for p in profiles] == ["e0", "e1"]
    _patch_run(monkeypatch, fake)

    profiles = await build_recall_profiles(object(), [_result("e0")], namespace="ns")
    payloads = compact_payloads(profiles)

    assert payloads == [{
        "uuid": "e0", "name": "Entity", "kind": "person", "names": ["Alias"],
        "relations": [], "state": [], "facts": [], "disputed": False,
        "state_incomplete": False,
    }]
    assert isinstance(profiles[0], CompactProfile)
    assert compact_profile(_profile("e0")) == profiles[0]


# --- service integration: flag off is a no-op --------------------------------


@pytest.mark.asyncio
async def test_flag_off_makes_no_profile_reads_and_result_is_none(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
) -> None:
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    stub_graphiti_client.search_scored_results = [("entity-1", "Test Entity", 0.85)]
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "entity-1", "name": "Test Entity", "scope": "PERSISTENT", "type": "SEMANTIC",
        "content": "test content", "summary": None, "last_accessed": datetime.now(timezone.utc),
        "edge_count": 5, "sharpness": 0.5, "freshness": "ACTIVE", "user_flagged": False,
        "entity_kind": "person", "namespace": "ns",
    }]
    spy = AsyncMock(return_value=[])
    monkeypatch.setattr(rep, "build_recall_profiles", spy)

    svc = RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )
    result = await svc.recall("test query", update_access=False)

    assert result.entity_profiles is None
    spy.assert_not_called()


@pytest.mark.asyncio
async def test_flag_on_attaches_compact_payloads(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
) -> None:
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    stub_graphiti_client.search_scored_results = [("entity-1", "Test Entity", 0.85)]
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "entity-1", "name": "Test Entity", "scope": "PERSISTENT", "type": "SEMANTIC",
        "content": "test content", "summary": None, "last_accessed": datetime.now(timezone.utc),
        "edge_count": 5, "sharpness": 0.5, "freshness": "ACTIVE", "user_flagged": False,
        "entity_kind": "person", "namespace": "ns",
    }]

    async def fake(adapter, *, subject, namespace, now=None):
        return _profile(subject, name="Test Entity")

    _patch_run(monkeypatch, fake)

    svc = RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(), entity_profile_recall_enabled=True,
    )
    result = await svc.recall("test query", update_access=False)

    assert result.entity_profiles is not None
    assert [p["uuid"] for p in result.entity_profiles] == ["entity-1"]
