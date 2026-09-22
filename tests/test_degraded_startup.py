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
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from menhir.config import MemorySettings
from menhir.core import build_memory_services
from menhir.core import runtime_preflight as preflight_mod
from menhir.core.backend_runtime import RuntimeProvider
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
        monkeypatch.setattr("menhir.core.bootstrap.Neo4jRepository", lambda **kwargs: object())

        caps = _caps(graphiti_llm_ready=False, embedder_ready=False, reranker_ready=False)
        built = build_memory_services(settings=MemorySettings(), capabilities=caps)

        assert isinstance(built.graphiti_client, UnavailableGraphitiClient)
        assert isinstance(built.llm, UnavailableLLMAdapter)
        assert built.ingest_service.enrichment_enabled() is False
        assert built.capabilities is caps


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
            monkeypatch.setattr(runtime_mod, "collect_runtime_capabilities", lambda *args, **kwargs: caps)
            monkeypatch.setattr(runtime_mod, "build_memory_services", lambda *args, **kwargs: built)
            monkeypatch.setattr(runtime_mod, "prepare_memory_runtime", _fake_prepare)
            monkeypatch.setattr(runtime_mod, "new_session", lambda user_id: session)
            start_scheduler = AsyncMock()
            monkeypatch.setattr(runtime_mod, "_start_scheduler", start_scheduler)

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
            monkeypatch.setattr(runtime_mod, "collect_runtime_capabilities", lambda *args, **kwargs: caps)
            monkeypatch.setattr(runtime_mod, "build_memory_services", lambda *args, **kwargs: built)
            monkeypatch.setattr(runtime_mod, "prepare_memory_runtime", _fake_prepare)
            monkeypatch.setattr(runtime_mod, "new_session", lambda user_id: session)
            start_scheduler = AsyncMock()
            monkeypatch.setattr(runtime_mod, "_start_scheduler", start_scheduler)

            resolved_built, resolved_session = await runtime_mod._initialize_services()

            orphan_task = runtime_mod._state.orphan_recovery_task
            if orphan_task is not None:
                await orphan_task

            assert resolved_built is built
            assert resolved_session is session
            assert start_scheduler.await_count == 1
        finally:
            runtime_mod._state.clear_all()


# ---------------------------------------------------------------------------
# Online degraded-startup integration coverage
# ---------------------------------------------------------------------------


_MODEL_ENDPOINT = "http://127.0.0.1:1/v1/model"
_EMBED_ENDPOINT = "http://127.0.0.1:1/v1/embed"


def _degraded_settings(test_neo4j_repo: Any) -> MemorySettings:
    return MemorySettings(
        neo4j_uri=test_neo4j_repo.uri,
        neo4j_database=test_neo4j_repo.database,
        neo4j_user=test_neo4j_repo.user,
        neo4j_password=test_neo4j_repo.password,
        local_llm_base_url=_MODEL_ENDPOINT,
        local_llm_chat_model="unreachable-chat",
        local_llm_embed_base_url=_EMBED_ENDPOINT,
        local_llm_embed_model="unreachable-embed",
        graphiti_provider="local",
        graphiti_embed_provider="local",
        graphiti_reranker_provider="local",
        benchmark_mode=True,
    )


def _configure_model_endpoint_probes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    embedder_ready: bool = False,
) -> list[str]:
    probed: list[str] = []

    def _probe(*, base_url: str, **_kwargs: Any) -> bool:
        probed.append(base_url)
        return embedder_ready and base_url == _EMBED_ENDPOINT

    monkeypatch.setattr(preflight_mod, "venv_guard_applies", lambda: False)
    monkeypatch.setattr(preflight_mod, "check_llama_connectivity", _probe)
    return probed


@pytest.mark.online
def test_server_starts_when_llm_endpoints_down(
    test_neo4j_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from menhir.api.server import create_app

    settings = _degraded_settings(test_neo4j_repo)
    probed = _configure_model_endpoint_probes(monkeypatch)
    runtime_mod._state.clear_all()

    try:
        with TestClient(create_app(settings=settings)) as client:
            response = client.get("/api/ready")

            assert response.status_code == 200
            assert response.json()["status"] == "degraded"
            assert response.json()["startup_mode"] == "degraded_queue_only"
            assert set(probed) == {
                _MODEL_ENDPOINT,
                _EMBED_ENDPOINT,
            }

            capabilities = runtime_mod._state.capabilities
            assert capabilities is not None
            assert capabilities.startup_mode == "degraded_queue_only"
            assert capabilities.neo4j_ready is True
            assert capabilities.graphiti_llm_ready is False
            assert capabilities.embedder_ready is False
            assert capabilities.queue_writes_ready is True
            assert capabilities.enrichment_ready is False
            assert runtime_mod._state.built is not None
            assert runtime_mod._state.session is not None
    finally:
        runtime_mod._state.clear_all()


@pytest.mark.online
@pytest.mark.asyncio
async def test_reads_work_in_degraded_mode(
    test_neo4j_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _degraded_settings(test_neo4j_repo)
    probed = _configure_model_endpoint_probes(monkeypatch, embedder_ready=True)
    namespace = f"degraded-read-{uuid4().hex}"
    memory_uuid = str(uuid4())
    runtime_mod._state.clear_all()

    try:
        built, session = await runtime_mod._initialize_services(settings)
        capabilities = runtime_mod._state.capabilities
        assert capabilities is not None
        assert set(probed) == {
            _MODEL_ENDPOINT,
            _EMBED_ENDPOINT,
        }
        assert capabilities.startup_mode == "degraded_reads_only"
        assert capabilities.graphiti_llm_ready is False
        assert capabilities.embedder_ready is True
        assert capabilities.reads_ready is True

        built.graph_adapter.create_pending_episode(
            episode_uuid=memory_uuid,
            name="persisted-before-model-outage",
            content="Persisted memory remains readable while model endpoints are down.",
            session_id=session.session_id,
            user_id=session.user_id,
            source="degraded-startup-test",
            source_confidence=0.7,
            namespace=namespace,
        )
        stored = test_neo4j_repo.execute(
            "MATCH (n:Episodic {uuid: $uuid}) "
            "SET n.processing_state = 'READY', n.processing_stage = 'ready', "
            "n.scope = 'PERSISTENT' "
            "RETURN n.uuid AS uuid, n.processing_state AS state, n.content AS content",
            params={"uuid": memory_uuid},
        )
        assert stored == [{
            "uuid": memory_uuid,
            "state": "READY",
            "content": "Persisted memory remains readable while model endpoints are down.",
        }]

        backend = RuntimeProvider(built, session)
        rows = await backend.fetch_recent_memories(limit=10, namespace=namespace)
        row = next(item for item in rows if item["uuid"] == memory_uuid)
        assert row["content"] == stored[0]["content"]
        assert row["processing_state"] == "READY"
    finally:
        await runtime_mod.stop_runtime()
        runtime_mod._state.clear_all()


@pytest.mark.online
@pytest.mark.asyncio
async def test_writes_queue_in_degraded_mode(
    test_neo4j_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _degraded_settings(test_neo4j_repo)
    _configure_model_endpoint_probes(monkeypatch)
    namespace = f"degraded-write-{uuid4().hex}"
    content = "This write must remain durable until enrichment returns."
    runtime_mod._state.clear_all()

    try:
        built, session = await runtime_mod._initialize_services(settings)
        capabilities = runtime_mod._state.capabilities
        assert capabilities is not None
        assert capabilities.startup_mode == "degraded_queue_only"
        assert capabilities.queue_writes_ready is True
        assert capabilities.enrichment_ready is False
        assert built.ingest_service.enrichment_enabled() is False

        result = await RuntimeProvider(built, session).queue_episode(
            content,
            user_id=session.user_id,
            session_id=session.session_id,
            source="degraded-startup-test",
            namespace=namespace,
        )

        assert result["status"] == "queued"
        assert result["nodes_touched"] == 1
        assert result["episode_id"]
        stored = test_neo4j_repo.execute(
            "MATCH (n:Episodic {uuid: $uuid}) "
            "RETURN n.content AS content, n.namespace AS namespace, "
            "n.processing_state AS state, n.processing_stage AS stage, "
            "n.processing_attempts AS attempts, n.processing_owner AS owner",
            params={"uuid": result["episode_id"]},
        )
        assert stored == [{
            "content": content,
            "namespace": namespace,
            "state": "PENDING",
            "stage": "queued",
            "attempts": 0,
            "owner": None,
        }]
    finally:
        await runtime_mod.stop_runtime()
        runtime_mod._state.clear_all()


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
        phase_one_schema_ready=lambda **_: next(readiness),  # bootstrap, then exact post-check
        bootstrap_phase_one=lambda: SimpleNamespace(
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
