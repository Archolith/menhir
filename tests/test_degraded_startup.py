"""Tests for capability-aware startup, degraded bootstrap, and sentinel classes.

Covers Phase 8 requirements:
- RuntimeCapabilities derived properties and startup modes
- UnavailableGraphitiClient / UnavailableLLMAdapter sentinel behavior
- build_memory_services conditional construction with capabilities
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from menhir.config import MemorySettings
from menhir.core import build_memory_services
from menhir.core.bootstrap import (
    UnavailableGraphitiClient,
    UnavailableLLMAdapter,
)
from menhir.core import runtime as runtime_mod
from menhir.core.runtime_preflight import RuntimeCapabilities


# ---------------------------------------------------------------------------
# RuntimeCapabilities derived properties
# ---------------------------------------------------------------------------


def _caps(**overrides: Any) -> RuntimeCapabilities:
    defaults = dict(
        venv_ready=True,
        graphiti_dependency_ready=True,
        neo4j_ready=True,
        graphiti_llm_ready=True,
        embedder_ready=True,
        reranker_ready=True,
        failures=(),
    )
    defaults.update(overrides)
    return RuntimeCapabilities(**defaults)


class TestRuntimeCapabilities:
    @pytest.mark.unit
    def test_full_mode_when_all_ready(self):
        caps = _caps()
        assert caps.startup_mode == "full"
        assert caps.reads_ready is True
        assert caps.queue_writes_ready is True
        assert caps.enrichment_ready is True

    @pytest.mark.unit
    def test_degraded_reads_only_when_llm_down(self):
        caps = _caps(graphiti_llm_ready=False)
        assert caps.startup_mode == "degraded_reads_only"
        assert caps.reads_ready is True
        assert caps.enrichment_ready is False
        assert caps.llm_ready is False

    @pytest.mark.unit
    def test_degraded_queue_only_when_embedder_down(self):
        caps = _caps(graphiti_llm_ready=False, embedder_ready=False)
        assert caps.startup_mode == "degraded_queue_only"
        assert caps.reads_ready is False
        assert caps.queue_writes_ready is True
        assert caps.enrichment_ready is False

    @pytest.mark.unit
    def test_unavailable_when_neo4j_down(self):
        caps = _caps(neo4j_ready=False, graphiti_llm_ready=False, embedder_ready=False)
        assert caps.startup_mode == "unavailable"
        assert caps.queue_writes_ready is False

    @pytest.mark.unit
    def test_graphiti_ready_requires_neo4j_and_embedder(self):
        assert _caps().graphiti_ready is True
        assert _caps(embedder_ready=False).graphiti_ready is False
        assert _caps(neo4j_ready=False).graphiti_ready is False

    @pytest.mark.unit
    def test_llm_ready_aliases_graphiti_llm_ready(self):
        assert _caps(graphiti_llm_ready=True).llm_ready is True
        assert _caps(graphiti_llm_ready=False).llm_ready is False

    @pytest.mark.unit
    def test_failures_tuple_propagated(self):
        caps = _caps(failures=("Neo4j down", "LLM unreachable"))
        assert len(caps.failures) == 2
        assert caps.is_strictly_startable is False

    @pytest.mark.unit
    def test_no_failures_is_strictly_startable(self):
        caps = _caps()
        assert caps.is_strictly_startable is True


# ---------------------------------------------------------------------------
# UnavailableGraphitiClient sentinel
# ---------------------------------------------------------------------------


class TestUnavailableGraphitiClient:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_add_episode(self):
        client = UnavailableGraphitiClient("test reason")
        with pytest.raises(RuntimeError, match="test reason"):
            await client.add_episode(name="test")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_search(self):
        client = UnavailableGraphitiClient("unavailable")
        with pytest.raises(RuntimeError, match="unavailable"):
            await client.search("query")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_search_scored(self):
        client = UnavailableGraphitiClient("down")
        with pytest.raises(RuntimeError, match="down"):
            await client.search_scored("query")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_build_indices(self):
        client = UnavailableGraphitiClient("reason")
        with pytest.raises(RuntimeError, match="reason"):
            await client.build_indices_and_constraints()

    @pytest.mark.unit
    def test_circuit_breaker_returns_safe_defaults(self):
        client = UnavailableGraphitiClient("reason")
        snapshots = client.circuit_breaker_snapshots()
        assert snapshots["llm"]["state"] == "unavailable"
        assert snapshots["embed"]["state"] == "unavailable"
        assert snapshots["reranker"]["state"] == "unavailable"

    @pytest.mark.unit
    def test_embedding_cache_returns_zeros(self):
        client = UnavailableGraphitiClient("reason")
        stats = client.embedding_cache_stats()
        assert stats == {"hits": 0, "misses": 0, "size": 0}

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_close_is_noop(self):
        client = UnavailableGraphitiClient("reason")
        result = await client.close()
        assert result is None

    @pytest.mark.unit
    def test_sentinel_attributes_are_safe_defaults(self):
        client = UnavailableGraphitiClient("reason")
        assert client.llm_client_ref is None
        assert client.embedder_ref is None
        assert client.reranker_ref is None


# ---------------------------------------------------------------------------
# UnavailableLLMAdapter sentinel
# ---------------------------------------------------------------------------


class TestUnavailableLLMAdapter:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_compress(self):
        adapter = UnavailableLLMAdapter("llm down")
        with pytest.raises(RuntimeError, match="llm down"):
            await adapter.compress_content("text")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_merge(self):
        adapter = UnavailableLLMAdapter("llm down")
        with pytest.raises(RuntimeError, match="llm down"):
            await adapter.merge_content("a", "b")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_confirm_contradiction(self):
        adapter = UnavailableLLMAdapter("offline")
        with pytest.raises(RuntimeError, match="offline"):
            await adapter.confirm_contradiction(name_a="a", content_a="c", name_b="b", content_b="d")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_raises_on_repair_edge_facts(self):
        adapter = UnavailableLLMAdapter("offline")
        with pytest.raises(RuntimeError, match="offline"):
            await adapter.repair_edge_facts("content", [])

    @pytest.mark.unit
    def test_safe_model_name_defaults(self):
        adapter = UnavailableLLMAdapter("reason")
        assert adapter.chat_model_name() == ""
        assert adapter.embed_model_name() == ""

    @pytest.mark.unit
    def test_safe_attribute_defaults(self):
        adapter = UnavailableLLMAdapter("reason")
        assert adapter.base_url == ""
        assert adapter.api_key == ""
        assert adapter.chat_model == ""
        assert adapter.embed_model == ""
        assert adapter.backend is None


# ---------------------------------------------------------------------------
# build_memory_services capability-aware construction
# ---------------------------------------------------------------------------


class TestBuildMemoryServicesCapabilities:
    @pytest.mark.unit
    def test_queue_only_capabilities_produce_sentinels(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("menhir.core.bootstrap.open_graph_store", lambda *args, **kwargs: object())

        caps = _caps(graphiti_llm_ready=False, embedder_ready=False, reranker_ready=False)
        built = build_memory_services(settings=MemorySettings(), capabilities=caps)

        assert isinstance(built.graphiti_client, UnavailableGraphitiClient)
        assert isinstance(built.llm, UnavailableLLMAdapter)
        assert built.ingest_service.enrichment_enabled() is False
        assert built.capabilities is caps

    @pytest.mark.asyncio
    @pytest.mark.parametrize("registered", [False, True])
    async def test_runtime_scheduler_only_binds_explicit_projection_registrations(
        self, monkeypatch: pytest.MonkeyPatch, registered: bool,
    ) -> None:
        from menhir.core import runtime as runtime_mod
        from menhir.infrastructure import projection_lifecycle_repository
        from menhir.services.projection_reconciliation import ProjectionWorkerRegistration
        from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

        graph = object()
        queues = []

        def bind_queue(neo4j, *, commit_timeout_s):
            queues.append((neo4j, commit_timeout_s))
            return object()

        def materialize(_tx, _token):
            return "hash"

        registrations = (
            (ProjectionWorkerRegistration(SCALAR_STATE_PROJECTION, materialize),)
            if registered else ()
        )
        monkeypatch.setattr("menhir.core.bootstrap.open_graph_store", lambda *args, **kwargs: graph)
        monkeypatch.setattr(projection_lifecycle_repository, "ProjectionLifecycleRepository", bind_queue)
        monkeypatch.setattr(runtime_mod._state, "scheduler", None)
        monkeypatch.setattr(runtime_mod.MaintenanceScheduler, "start", AsyncMock())
        monkeypatch.setattr(runtime_mod.MaintenanceScheduler, "status_snapshot", lambda _self: {"running": True})

        built = build_memory_services(
            settings=MemorySettings(artifact_reconcile_mode="off", structure_watcher_enabled=False),
            capabilities=_caps(graphiti_llm_ready=False, embedder_ready=False, reranker_ready=False),
            projection_registrations=registrations,
        )
        scheduler = await runtime_mod._start_scheduler(built)

        names = [name for lane in scheduler._projection_lanes for name in lane._jobs]
        expected = [f"reconcile_projection:{SCALAR_STATE_PROJECTION.definition_id}"] if registered else []
        assert names == expected
        assert queues == ([(graph, 30.0)] if registered else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prepare_fails", [False, True])
    async def test_runtime_scheduler_publishes_definitions_before_any_lane_exists(
        self, monkeypatch: pytest.MonkeyPatch, prepare_fails: bool,
    ) -> None:
        # #725: publication runs before a worker is built, and a failure there (a semantic hash
        # changed without a version bump) stops scheduler start. The retained-work policy does
        # not run at start (#1145): an upgraded definition's lane gets a resolver for it, and
        # every publication report is recorded for operators (#1154).
        from menhir.core import runtime as runtime_mod
        from menhir.domain.projection_lifecycle import ProjectionLifecycleCorruptionError
        from menhir.infrastructure import projection_lifecycle_repository
        from menhir.services import projection_reconciliation, projection_upgrade
        from menhir.services.projection_reconciliation import ProjectionWorkerRegistration
        from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

        events = []
        recorded = []

        class Queue:
            def record_preparation_report(self, report, *, host):
                recorded.append((report["definition_id"], report["state"], host))

        queue = Queue()

        def publish(seen_queue, registrations):
            events.append(("publish", seen_queue, tuple(registrations)))
            if prepare_fails:
                raise ProjectionLifecycleCorruptionError("hash changed without a version bump")
            return (
                projection_upgrade.ProjectionUpgradeReport(
                    SCALAR_STATE_PROJECTION.definition_id, 2, True, state=projection_upgrade.RUNNING,
                ),
            )

        real_reconciler = projection_reconciliation.ProjectionReconciler

        def reconciler(*args, **kwargs):
            events.append(("worker",))
            return real_reconciler(*args, **kwargs)

        start = AsyncMock(side_effect=lambda *_a, **_kw: events.append(("start",)))
        registration = ProjectionWorkerRegistration(
            SCALAR_STATE_PROJECTION, lambda _tx, _token: "hash", semantic_hash="h1",
        )
        monkeypatch.setattr("menhir.core.bootstrap.open_graph_store", lambda *_a, **_kw: object())
        monkeypatch.setattr(
            projection_lifecycle_repository, "ProjectionLifecycleRepository", lambda *_a, **_kw: queue,
        )
        monkeypatch.setattr(projection_upgrade, "publish_projection_definitions", publish)
        monkeypatch.setattr(runtime_mod.socket, "gethostname", lambda: "host-a")
        monkeypatch.setattr(projection_reconciliation, "ProjectionReconciler", reconciler)
        monkeypatch.setattr(runtime_mod._state, "scheduler", None)
        monkeypatch.setattr(runtime_mod.MaintenanceScheduler, "start", start)
        monkeypatch.setattr(runtime_mod.MaintenanceScheduler, "status_snapshot", lambda _self: {"running": True})

        built = build_memory_services(
            settings=MemorySettings(artifact_reconcile_mode="off", structure_watcher_enabled=False),
            capabilities=_caps(graphiti_llm_ready=False, embedder_ready=False, reranker_ready=False),
            projection_registrations=(registration,),
        )
        if prepare_fails:
            with pytest.raises(ProjectionLifecycleCorruptionError):
                await runtime_mod._start_scheduler(built)
            assert events == [("publish", queue, (registration,))] and recorded == []
            return
        scheduler = await runtime_mod._start_scheduler(built)
        assert events == [("publish", queue, (registration,)), ("worker",), ("start",)]
        assert recorded == [(SCALAR_STATE_PROJECTION.definition_id, "running", "host-a")]
        (resolver,) = scheduler.projection_retained
        assert (resolver.definition_id, resolver.done) == (SCALAR_STATE_PROJECTION.definition_id, False)

    def test_read_only_build_rejects_projection_workers(self) -> None:
        from menhir.services.projection_reconciliation import ProjectionWorkerRegistration
        from menhir.services.scalar_projection_definition import SCALAR_STATE_PROJECTION

        registration = ProjectionWorkerRegistration(SCALAR_STATE_PROJECTION, lambda _tx, _token: "hash")
        with pytest.raises(ValueError, match="require a writable runtime"):
            build_memory_services(read_only=True, projection_registrations=(registration,))


# ---------------------------------------------------------------------------
# runtime._initialize_services degraded boot behavior
# ---------------------------------------------------------------------------


class TestInitializeServicesDegradedMode:
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_initialize_services_allows_partial_capabilities(self, monkeypatch: pytest.MonkeyPatch) -> None:
        caps = _caps(graphiti_llm_ready=False, embedder_ready=True)
        settings = MemorySettings()
        session = SimpleNamespace(session_id="session-test")
        calls: list[str] = []

        built = SimpleNamespace(
            settings=settings,
            ingest_service=SimpleNamespace(
                resume_pending_episodes=AsyncMock(side_effect=lambda: calls.append("resume"))
            ),
            lifecycle_service=SimpleNamespace(
                recover_orphans=AsyncMock(side_effect=lambda: calls.append("orphans") or SimpleNamespace(promoted=0, deleted=0))
            ),
        )

        async def _fake_prepare(_built: object) -> dict[str, object]:
            calls.append("prepare")
            return {"graphiti": "ok"}

        try:
            runtime_mod._state.clear_all()
            monkeypatch.setattr(runtime_mod.MemorySettings, "from_env", classmethod(lambda cls: settings))
            monkeypatch.setattr("menhir.core.runtime_init.collect_runtime_capabilities", lambda *args, **kwargs: caps)
            monkeypatch.setattr("menhir.core.runtime_init.build_memory_services", lambda *args, **kwargs: built)
            monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", _fake_prepare)
            monkeypatch.setattr("menhir.core.runtime_init.new_session", lambda user_id: session)
            start_scheduler = AsyncMock()
            monkeypatch.setattr("menhir.core.runtime_init._start_scheduler", start_scheduler)

            resolved_built, resolved_session = await runtime_mod._initialize_services()

            # orphan recovery runs as a background task — drain it before asserting
            orphan_task = runtime_mod._state.orphan_recovery_task
            if orphan_task is not None:
                await orphan_task

            assert resolved_built is built
            assert resolved_session is session
            assert runtime_mod._state.built is built
            assert runtime_mod._state.session is session
            assert runtime_mod._state.capabilities is caps
            assert start_scheduler.await_count == 0
            assert calls == ["prepare", "resume", "orphans"]
        finally:
            runtime_mod._state.clear_all()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_initialize_services_starts_internal_scheduler_for_direct_provider_when_enrichment_ready(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Bug AR-01 regression: a direct OpenAI Graphiti config does not use the external
        # yawn.scheduler process (uses_scheduler=False), but it IS enrichment-ready and therefore
        # still needs the in-process maintenance scheduler (stale-lease recovery, retry, conflict
        # work, structure refresh). It must start regardless of model-endpoint ownership.
        caps = _caps()
        settings = MemorySettings(
            graphiti_provider="openai",
            graphiti_embed_provider="openai",
            graphiti_reranker_provider="openai",
        )
        session = SimpleNamespace(session_id="session-openai")

        built = SimpleNamespace(
            settings=settings,
            ingest_service=SimpleNamespace(resume_pending_episodes=AsyncMock()),
            lifecycle_service=SimpleNamespace(
                recover_orphans=AsyncMock(return_value=SimpleNamespace(promoted=0, deleted=0))
            ),
        )

        async def _fake_prepare(_built: object) -> dict[str, object]:
            return {"graphiti": "ok"}

        try:
            runtime_mod._state.clear_all()
            monkeypatch.setattr(runtime_mod.MemorySettings, "from_env", classmethod(lambda cls: settings))
            monkeypatch.setattr("menhir.core.runtime_init.collect_runtime_capabilities", lambda *args, **kwargs: caps)
            monkeypatch.setattr("menhir.core.runtime_init.build_memory_services", lambda *args, **kwargs: built)
            monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", _fake_prepare)
            monkeypatch.setattr("menhir.core.runtime_init.new_session", lambda user_id: session)
            start_scheduler = AsyncMock()
            monkeypatch.setattr("menhir.core.runtime_init._start_scheduler", start_scheduler)

            resolved_built, resolved_session = await runtime_mod._initialize_services()

            orphan_task = runtime_mod._state.orphan_recovery_task
            if orphan_task is not None:
                await orphan_task

            assert resolved_built is built
            assert resolved_session is session
            assert start_scheduler.await_count == 1
        finally:
            runtime_mod._state.clear_all()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_scheduler_start_failure_does_not_cache_runtime_and_allows_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # #1452: a _start_scheduler failure must clean up and leave _state.built/session unset
        # so the next _get_services() retries init instead of returning a cached runtime with no
        # scheduler.
        caps = _caps()
        settings = MemorySettings(
            graphiti_provider="openai",
            graphiti_embed_provider="openai",
            graphiti_reranker_provider="openai",
        )
        attempts = 0
        cleaned: list[object] = []

        def _build(*_a, **_k):
            nonlocal attempts
            attempts += 1
            return SimpleNamespace(
                attempt=attempts,
                settings=settings,
                ingest_service=SimpleNamespace(resume_pending_episodes=AsyncMock()),
                lifecycle_service=SimpleNamespace(
                    recover_orphans=AsyncMock(return_value=SimpleNamespace(promoted=0, deleted=0))
                ),
            )

        async def _fake_prepare(_built: object) -> dict[str, object]:
            return {"graphiti": "ok"}

        async def _fake_cleanup(b: object) -> None:
            cleaned.append(b)

        scheduler_calls = 0

        async def _flaky_start_scheduler(_built: object) -> None:
            nonlocal scheduler_calls
            scheduler_calls += 1
            if scheduler_calls == 1:
                raise RuntimeError("scheduler start exploded")

        try:
            runtime_mod._state.clear_all()
            monkeypatch.setattr(runtime_mod.MemorySettings, "from_env", classmethod(lambda cls: settings))
            monkeypatch.setattr("menhir.core.runtime_init.collect_runtime_capabilities", lambda *a, **k: caps)
            monkeypatch.setattr("menhir.core.runtime_init.build_memory_services", _build)
            monkeypatch.setattr("menhir.core.runtime_init.prepare_memory_runtime", _fake_prepare)
            monkeypatch.setattr("menhir.core.runtime_init._cleanup_built_artifacts", _fake_cleanup)
            monkeypatch.setattr(
                "menhir.core.runtime_init.new_session",
                lambda _u: SimpleNamespace(session_id=f"s-{attempts}"),
            )
            monkeypatch.setattr("menhir.core.runtime_init._start_scheduler", _flaky_start_scheduler)

            with pytest.raises(RuntimeError, match="scheduler start exploded"):
                await runtime_mod._get_services()

            assert runtime_mod._state.built is None
            assert runtime_mod._state.session is None
            assert len(cleaned) == 1 and cleaned[0].attempt == 1

            resolved_built, resolved_session = await runtime_mod._get_services()
            orphan_task = runtime_mod._state.orphan_recovery_task
            if orphan_task is not None:
                await orphan_task

            assert resolved_built.attempt == 2
            assert resolved_session.session_id == "s-2"
            assert scheduler_calls == 2
        finally:
            runtime_mod._state.clear_all()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_start_scheduler_disables_only_verifier_sync_when_verifiers_unavailable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = MemorySettings(verifier_sync_enabled=True, artifact_reconcile_mode="off")
        backend = SimpleNamespace(
            verifiers=lambda: (_ for _ in ()).throw(RuntimeError("verifiers broken")),
        )
        built = SimpleNamespace(
            settings=settings,
            ingest_service=SimpleNamespace(),
            graph_adapter=SimpleNamespace(backend=backend),
            lifecycle_service=None,
            graphiti_client=None,
            projection_registrations=(),
        )
        captured: dict[str, object] = {}

        class _FakeScheduler:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def start(self) -> None:
                pass

            def status_snapshot(self) -> dict[str, object]:
                return {"maintenance_running": True}

        try:
            runtime_mod._state.clear_all()
            monkeypatch.setattr("menhir.core.runtime_scheduler.MaintenanceScheduler", _FakeScheduler)
            monkeypatch.setattr(
                "menhir.core.runtime_scheduler._run_initial_structure_scan", AsyncMock()
            )
            scheduler = await runtime_mod._start_scheduler(built)
            assert isinstance(scheduler, _FakeScheduler)
            assert captured["verifier_sync_enabled"] is False
            assert captured["verifier_repo"] is None
            assert captured["verifier_context"] is None
        finally:
            runtime_mod._state.clear_all()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_start_scheduler_stops_scheduler_when_post_start_snapshot_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = MemorySettings(artifact_reconcile_mode="off")
        built = SimpleNamespace(
            settings=settings,
            ingest_service=SimpleNamespace(),
            graph_adapter=SimpleNamespace(backend=None),
            lifecycle_service=None,
            graphiti_client=None,
            projection_registrations=(),
        )
        events: list[str] = []

        class _FailingSnapshotScheduler:
            def __init__(self, **_kwargs):
                pass

            async def start(self) -> None:
                events.append("start")

            def status_snapshot(self) -> dict[str, object]:
                events.append("snapshot")
                raise RuntimeError("sqlite lease read failed")

            async def stop(self) -> None:
                events.append("stop")

        try:
            runtime_mod._state.clear_all()
            monkeypatch.setattr(
                "menhir.core.runtime_scheduler.MaintenanceScheduler",
                _FailingSnapshotScheduler,
            )
            with pytest.raises(RuntimeError, match="sqlite lease read failed"):
                await runtime_mod._start_scheduler(built)

            assert events == ["start", "snapshot", "stop"]
            assert runtime_mod._state.scheduler is None
            assert not hasattr(built, "scheduler")
        finally:
            runtime_mod._state.clear_all()


# ---------------------------------------------------------------------------
# Online degraded-startup integration placeholders
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_server_starts_when_llm_endpoints_down() -> None:
    pytest.skip("TODO: degraded startup integration coverage for server boot without LLM endpoints.")


@pytest.mark.online
def test_reads_work_in_degraded_mode() -> None:
    pytest.skip("TODO: degraded-read integration coverage with Neo4j/embedder up and LLM down.")


@pytest.mark.online
def test_writes_queue_in_degraded_mode() -> None:
    pytest.skip("TODO: degraded queue-write integration coverage with Neo4j up and enrichment unavailable.")


# ---------------------------------------------------------------------------
# Edge-count sync degradation (prepare_memory_runtime)
# ---------------------------------------------------------------------------
#
# sync_edge_counts is a full-graph recount in ONE transaction, so a single damaged record
# fails the whole statement. It feeds decay-protection thresholds only and is not needed to
# serve reads, so a failure must degrade like the Graphiti/LLM sentinels above rather than
# abort startup -- trading a degraded feature for a total outage is the wrong trade.


def _artifacts_with_edge_sync(side_effect=None, value=7):
    """Minimal BuildArtifacts stand-in: prepare_memory_runtime only touches capabilities and
    graph_adapter on the path under test."""
    readiness = iter([False, True])
    adapter = SimpleNamespace(
        retire_obsolete_indexes=lambda: [],
        ensure_vector_indexes=lambda: {},
        ensure_evidence_lifecycle_schema=lambda: {},
        phase_one_schema_ready=lambda **_: next(readiness),  # bootstrap, then exact post-check
        bootstrap_phase_one=lambda **_: SimpleNamespace(
            success=True, queries_executed=1, failures=[]
        ),
        sync_edge_counts=(
            (lambda: (_ for _ in ()).throw(side_effect)) if side_effect else (lambda: value)
        ),
    )
    return SimpleNamespace(
        # graphiti_ready is a DERIVED property on RuntimeCapabilities, not a constructor arg.
        # prepare_memory_runtime reads it with getattr, so a namespace both works and avoids
        # coupling this test to how the real capability is computed. False skips the Graphiti
        # branch, which is not what is under test here.
        capabilities=SimpleNamespace(graphiti_ready=False),
        graph_adapter=adapter,
        graphiti_client=None,
    )


@pytest.mark.asyncio
async def test_edge_count_sync_failure_does_not_abort_startup():
    """The regression this guards: an unhandled exception here refused to boot the server."""
    from menhir.core.bootstrap import prepare_memory_runtime

    result = await prepare_memory_runtime(
        _artifacts_with_edge_sync(side_effect=RuntimeError("corrupt property chain"))
    )

    assert result["edge_count_sync"] == 0
    assert "corrupt property chain" in str(result["edge_count_sync_error"])


@pytest.mark.asyncio
async def test_edge_count_sync_failure_is_reported_not_swallowed():
    """Degrading silently would be its own bug: the operator must be able to tell stale counts
    from a real zero. The error field is how startup says which one happened."""
    from menhir.core.bootstrap import prepare_memory_runtime

    degraded = await prepare_memory_runtime(
        _artifacts_with_edge_sync(side_effect=RuntimeError("neo4j down"))
    )
    genuine_zero = await prepare_memory_runtime(_artifacts_with_edge_sync(value=0))

    assert degraded["edge_count_sync"] == genuine_zero["edge_count_sync"] == 0
    assert degraded["edge_count_sync_error"] is not None
    assert genuine_zero["edge_count_sync_error"] is None, (
        "a successful sync must not report an error, or the field cannot distinguish them"
    )


@pytest.mark.asyncio
async def test_successful_edge_count_sync_is_passed_through():
    from menhir.core.bootstrap import prepare_memory_runtime

    result = await prepare_memory_runtime(_artifacts_with_edge_sync(value=42))
    assert result["edge_count_sync"] == 42
    assert result["edge_count_sync_error"] is None


@pytest.mark.asyncio
async def test_a_failing_edge_count_sync_still_reports_schema_bootstrap():
    """Degradation must be scoped to the failing step -- the rest of the startup report stays
    truthful, or an operator reading it cannot trust any of it."""
    from menhir.core.bootstrap import prepare_memory_runtime

    result = await prepare_memory_runtime(
        _artifacts_with_edge_sync(side_effect=RuntimeError("boom"))
    )
    assert result["schema"]["status"] == "ok"
    assert result["schema"]["skipped"] is False


@pytest.mark.asyncio
async def test_an_offline_replay_skips_the_edge_count_recount():
    """#469: a replay or migration must not write edge counts into its target. ``edge_count`` is
    a node attribute Graphiti shows in candidates, so a resumed run would see what a fresh one
    never does (a resumed migration's output then failed to replay)."""
    from menhir.core.bootstrap import prepare_memory_runtime

    result = await prepare_memory_runtime(
        _artifacts_with_edge_sync(side_effect=AssertionError("must not recount")),
        sync_edge_counts=False,
    )

    assert result["edge_count_sync"] == 0 and result["edge_count_sync_error"] is None


@pytest.mark.asyncio
async def test_failing_receipt_clearing_does_not_abort_startup(caplog) -> None:
    """#895: old leftovers must not keep the server down, and the log must not quote the error."""
    from unittest.mock import Mock

    from menhir.core.bootstrap import prepare_memory_runtime

    artifacts = _artifacts_with_edge_sync(value=42)
    backend = Mock(graphiti_schema_settled=AsyncMock())
    backend.clear_old_repair_receipts.side_effect = RuntimeError("private words")
    artifacts.graph_adapter.backend = backend

    result = await prepare_memory_runtime(artifacts)

    backend.clear_old_repair_receipts.assert_called_once_with()
    assert result["edge_count_sync"] == 42
    assert "Clearing old View repair receipts failed, continuing: RuntimeError" in caplog.text
    assert "private words" not in caplog.text


@pytest.mark.asyncio
async def test_receipt_clearing_a_backend_lacks_stops_startup() -> None:
    """#1158: a missing backend operation is surfaced, not logged as a passing failure."""
    from unittest.mock import Mock

    from menhir.core.bootstrap import prepare_memory_runtime
    from menhir.infrastructure.graph_backend import GraphOperationNotImplemented

    artifacts = _artifacts_with_edge_sync(value=42)
    backend = Mock(graphiti_schema_settled=AsyncMock())
    backend.clear_old_repair_receipts.side_effect = GraphOperationNotImplemented(
        "synthetic", "clear_old_repair_receipts"
    )
    artifacts.graph_adapter.backend = backend

    with pytest.raises(GraphOperationNotImplemented, match="synthetic.*clear_old_repair_receipts"):
        await prepare_memory_runtime(artifacts)


@pytest.mark.asyncio
async def test_replay_schema_only_omits_backend_maintenance_and_recount() -> None:
    from unittest.mock import Mock

    from menhir.core.bootstrap import prepare_memory_runtime

    artifacts = _artifacts_with_edge_sync()
    artifacts.graph_adapter.backend = Mock(graphiti_schema_settled=AsyncMock())
    artifacts.graph_adapter.sync_edge_counts = Mock()
    result = await prepare_memory_runtime(artifacts, schema_only=True)

    assert result["schema"]["status"] == "ok"
    assert result["edge_count_sync"] == 0
    artifacts.graph_adapter.backend.prepare_runtime.assert_not_called()
    artifacts.graph_adapter.sync_edge_counts.assert_not_called()


def test_the_replay_cli_bootstraps_in_schema_only_mode():
    import importlib
    import inspect

    ingest_replay = importlib.import_module("menhir.cli.ingest_replay")
    assert "prepare_memory_runtime(artifacts, schema_only=True)" in inspect.getsource(
        ingest_replay._run
    )


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("client_available", [True, False])
async def test_startup_settles_graphiti_indexes_before_checking_and_writing(
    client_available: bool,
) -> None:
    from menhir.core.bootstrap import prepare_memory_runtime

    events: list[str] = []
    artifacts = _artifacts_with_edge_sync()

    async def graphiti_indexes(**_kwargs: object) -> None:
        events.append("graphiti")

    def ready(**_kwargs: object) -> bool:
        events.append("check")
        return True

    def sync() -> int:
        events.append("write")
        return 7

    artifacts.graphiti_client = SimpleNamespace(
        available=client_available, build_indices_and_constraints=graphiti_indexes
    )
    # Without a usable client only the backend can say when the driver has stopped sending.
    artifacts.graph_adapter.backend = SimpleNamespace(
        graphiti_schema_settled=graphiti_indexes,
        prepare_runtime=lambda: None,
        clear_old_repair_receipts=lambda: 0,
    )
    artifacts.graph_adapter.phase_one_schema_ready = ready
    artifacts.graph_adapter.sync_edge_counts = sync

    await prepare_memory_runtime(artifacts)

    assert events == ["graphiti", "check", "write"]
