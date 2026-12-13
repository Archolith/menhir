"""Wiring tests for the personal-memory runtime seam.

Covers the maintenance scheduler registration/forwarding and the core runtime
threading of the scalar/counting lane settings into the scheduler. Uses generic synthetic
assertions; no benchmark ids, answers, or fixture-specific wording.
"""

from __future__ import annotations

import asyncio
from itertools import product
from types import SimpleNamespace

import pytest

from menhir.config.settings_model import MemorySettings
from menhir.services.maintenance_scheduler import MaintenanceScheduler


class _Ingest:
    def get_queue_depth(self):
        return 0


def _llm(system: str, user: str) -> str:
    return "[]"


def _common():
    return dict(ingest_service=_Ingest(), graph_adapter=object())


def _capture_consolidate(monkeypatch) -> dict:
    captured: dict[str, object] = {}

    async def _fake_consolidate(*_args, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr("menhir.services.maintenance_scheduler_jobs.consolidate_personal_memory", _fake_consolidate)
    return captured


# --------------------------------------------------------------------------- scheduler registration


def test_default_scheduler_registers_no_personal_memory_job() -> None:
    scheduler = MaintenanceScheduler(**_common())
    assert "consolidate_personal_memory" not in scheduler._jobs
    assert scheduler.scalar_state_enabled is False
    assert scheduler.scalar_state_perceiver_version == "v1"


def test_neither_path_registers_when_llm_is_none() -> None:
    scheduler = MaintenanceScheduler(
        **_common(),
        scalar_state_enabled=True,
        personal_memory_llm=None,
    )
    assert "consolidate_personal_memory" not in scheduler._jobs


def test_scalar_only_registers_and_forwards_scalar_on(monkeypatch) -> None:
    captured = _capture_consolidate(monkeypatch)
    scheduler = MaintenanceScheduler(
        **_common(),
        scalar_state_enabled=True,
        scalar_state_perceiver_version="v2",
        personal_memory_llm=_llm,
    )
    assert "consolidate_personal_memory" in scheduler._jobs
    asyncio.run(scheduler._make_consolidate_personal_memory())
    assert captured["enable_scalar_state"] is True
    assert captured["scalar_state_perceiver_version"] == "v2"


# --------------------------------------------------------------------------- core runtime wiring


def test_runtime_threads_scalar_settings_when_scalar_on(monkeypatch) -> None:
    import menhir.core.runtime as runtime

    captured: dict[str, object] = {}

    class _FakeScheduler:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def start(self):
            return None

        def status_snapshot(self):
            return {"running": True}

    monkeypatch.setattr("menhir.core.runtime_scheduler.MaintenanceScheduler", _FakeScheduler)
    _fake_state = SimpleNamespace(scheduler=None)
    monkeypatch.setattr("menhir.core.runtime_init._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler.make_view_embedder", lambda settings: None)
    monkeypatch.setattr("menhir.core.runtime_scheduler.view_embedder_version", lambda settings: "test")
    monkeypatch.setattr(
        "menhir.infrastructure.sync_llm.make_sync_chat",
        lambda *a, **k: _llm,
    )
    settings = MemorySettings(
        personal_memory_scalar_state_enabled=True,
        personal_memory_scalar_state_perceiver_version="v2",
        verifier_sync_enabled=False,
        structure_watcher_enabled=False,
        personal_memory_consolidation_audit_enabled=False,
        personal_memory_recall_audit_enabled=False,
    )
    built = SimpleNamespace(
        settings=settings,
        ingest_service=object(),
        graph_adapter=SimpleNamespace(neo4j=None),
        lifecycle_service=None,
    )

    async def _run():
        return await runtime._start_scheduler(built)

    asyncio.run(_run())
    assert captured["scalar_state_enabled"] is True
    assert captured["scalar_state_perceiver_version"] == "v2"
    assert captured["personal_memory_llm"] is not None


def test_runtime_off_path_does_not_create_sync_chat_for_these_paths(monkeypatch) -> None:
    import menhir.core.runtime as runtime

    calls: list[dict] = []
    captured: dict[str, object] = {}

    def _fake_make_sync_chat(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    class _FakeScheduler:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def start(self):
            return None

        def status_snapshot(self):
            return {"running": True}

    monkeypatch.setattr("menhir.infrastructure.sync_llm.make_sync_chat", _fake_make_sync_chat)
    monkeypatch.setattr("menhir.core.runtime_scheduler.MaintenanceScheduler", _FakeScheduler)
    _fake_state = SimpleNamespace(scheduler=None)
    monkeypatch.setattr("menhir.core.runtime_init._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler.make_view_embedder", lambda settings: None)
    monkeypatch.setattr("menhir.core.runtime_scheduler.view_embedder_version", lambda settings: "test")
    settings = MemorySettings(
        personal_memory_scalar_state_enabled=False,
        personal_memory_counting_enabled=False,
        verifier_sync_enabled=False,
        structure_watcher_enabled=False,
        personal_memory_consolidation_audit_enabled=False,
        personal_memory_recall_audit_enabled=False,
    )
    built = SimpleNamespace(
        settings=settings,
        ingest_service=object(),
        graph_adapter=SimpleNamespace(neo4j=None),
        lifecycle_service=None,
    )

    async def _run():
        return await runtime._start_scheduler(built)

    asyncio.run(_run())
    assert calls == []
    assert captured["scalar_state_enabled"] is False
    assert captured["personal_memory_llm"] is None


@pytest.mark.parametrize(("counting", "scalar"), list(product((False, True), repeat=2)))
def test_runtime_registers_only_requested_personal_memory_lanes(
    monkeypatch, counting: bool, scalar: bool,
) -> None:
    import menhir.core.runtime as runtime

    chat_requests: list[object] = []

    def _make_chat(settings, **kwargs):
        chat_requests.append((settings, kwargs))
        return _llm

    async def _start_without_lease(_scheduler):
        return True

    monkeypatch.setattr("menhir.infrastructure.sync_llm.make_sync_chat", _make_chat)
    monkeypatch.setattr(MaintenanceScheduler, "start", _start_without_lease)
    monkeypatch.setattr(MaintenanceScheduler, "status_snapshot", lambda self: {"running": True})
    _fake_state = SimpleNamespace(scheduler=None)
    monkeypatch.setattr("menhir.core.runtime_init._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler.make_view_embedder", lambda settings: None)
    monkeypatch.setattr("menhir.core.runtime_scheduler.view_embedder_version", lambda settings: "test")
    captured = _capture_consolidate(monkeypatch)
    settings = MemorySettings(
        personal_memory_scalar_state_enabled=scalar,
        personal_memory_counting_enabled=counting,
        verifier_sync_enabled=False,
        structure_watcher_enabled=False,
        artifact_reconcile_mode="off",
        personal_memory_consolidation_audit_enabled=False,
        personal_memory_recall_audit_enabled=False,
    )
    built = SimpleNamespace(
        settings=settings,
        ingest_service=_Ingest(),
        graph_adapter=SimpleNamespace(neo4j=None),
        lifecycle_service=None,
    )

    scheduler = asyncio.run(runtime._start_scheduler(built))
    requested = counting or scalar
    assert len(chat_requests) == int(requested)
    assert ("consolidate_personal_memory" in scheduler._jobs) is requested
    if requested:
        asyncio.run(scheduler._make_consolidate_personal_memory())
        assert captured["enable_counting"] is counting
        assert captured["enable_scalar_state"] is scalar


def test_scalar_only_without_chat_provider_does_not_register_job(monkeypatch) -> None:
    import menhir.core.runtime as runtime

    async def _start_without_lease(_scheduler):
        return True

    monkeypatch.setattr("menhir.infrastructure.sync_llm.make_sync_chat", lambda *a, **k: None)
    monkeypatch.setattr(MaintenanceScheduler, "start", _start_without_lease)
    monkeypatch.setattr(MaintenanceScheduler, "status_snapshot", lambda self: {"running": True})
    _fake_state = SimpleNamespace(scheduler=None)
    monkeypatch.setattr("menhir.core.runtime_init._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler._state", _fake_state)
    monkeypatch.setattr("menhir.core.runtime_scheduler.make_view_embedder", lambda settings: None)
    monkeypatch.setattr("menhir.core.runtime_scheduler.view_embedder_version", lambda settings: "test")
    settings = MemorySettings(
        personal_memory_scalar_state_enabled=True,
        verifier_sync_enabled=False,
        structure_watcher_enabled=False,
        artifact_reconcile_mode="off",
    )
    built = SimpleNamespace(
        settings=settings,
        ingest_service=_Ingest(),
        graph_adapter=SimpleNamespace(neo4j=None),
        lifecycle_service=None,
    )

    scheduler = asyncio.run(runtime._start_scheduler(built))
    assert "consolidate_personal_memory" not in scheduler._jobs
