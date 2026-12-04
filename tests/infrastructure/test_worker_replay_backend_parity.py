"""Exercise captured worker replay across disposable Neo4j and FalkorDBLite graphs."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from menhir.cli.ingest_replay import semantic_digest
from menhir.config import MemorySettings
from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime
from menhir.domain import IngestStatus, new_session
from menhir.infrastructure.episode_lifecycle import _EpisodeGraphTime
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.services import graphiti_replay as replay
from tests.e2e._harness.providers import deterministic_provider, local_provider_environment

pytestmark = [pytest.mark.online, pytest.mark.asyncio, pytest.mark.timeout(120)]


@asynccontextmanager
async def _runtime(settings: MemorySettings, repository: Neo4jRepository | FalkorLiteRepository):
    built = build_memory_services(settings, graph_repository=repository)
    try:
        await prepare_memory_runtime(built, sync_edge_counts=False)
        yield built.ingest_service
    finally:
        try:
            await built.ingest_service.shutdown()
        finally:
            await built.graphiti_client.close()


def _freeze_observations(source: Path, target: Path) -> None:
    TELEMETRY_WRITER.drain(10.0)
    with closing(sqlite3.connect(source)) as reader, closing(sqlite3.connect(target)) as frozen:
        reader.backup(frozen)


@pytest.mark.parametrize("source_engine", ["neo4j", "falkor"])
async def test_captured_worker_replay_resumes_across_backends_without_provider_calls(
    source_engine: str,
    test_neo4j_repo: Neo4jRepository,
    isolated_telemetry_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    embedded = FalkorLiteRepository(tmp_path / "worker-replay.rdb")
    source, target = (
        (test_neo4j_repo, embedded) if source_engine == "neo4j" else (embedded, test_neo4j_repo)
    )
    namespace = "worker-replay-parity"
    provider_calls: list[str] = []
    denied_calls: list[str] = []
    replaying = False
    original_async_send = httpx.AsyncClient.send
    original_sync_send = httpx.Client.send

    def allow_request(request: httpx.Request) -> None:
        if replaying or request.url.host != "127.0.0.1":
            denied_calls.append(request.url.path)
            raise AssertionError("provider request outside deterministic capture")
        provider_calls.append(request.url.path)

    async def async_send(
        client: httpx.AsyncClient, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        allow_request(request)
        return await original_async_send(client, request, *args, **kwargs)

    def sync_send(
        client: httpx.Client, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        allow_request(request)
        return original_sync_send(client, request, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", async_send)
    monkeypatch.setattr(httpx.Client, "send", sync_send)

    # Generate portable stamps before capture hashes the source inputs. Neo4j's native clock
    # can produce nanoseconds, which Falkor's microsecond instant contract intentionally rejects.
    clock = _EpisodeGraphTime._clock_expression
    monkeypatch.setattr(
        _EpisodeGraphTime,
        "_clock_expression",
        property(
            lambda repo: "datetime({epochMillis: timestamp()})"
            if repo.neo4j is test_neo4j_repo
            else clock.fget(repo)
        ),
    )

    try:
        with deterministic_provider() as provider_url:
            for key, value in local_provider_environment(provider_url).items():
                monkeypatch.setenv(key, value)
            settings = replace(
                MemorySettings.from_env(),
                canonical_self_binding_mode="off",
                inferred_self_mode="off",
                graphiti_replay_capture=True,
            )
            async with _runtime(settings, source) as source_worker:
                queued = await source_worker.queue_episode_for_enrichment(
                    episode="The Atlas Lantern service uses Stripe.",
                    session=new_session("replay-user", session_id="worker-replay-parity"),
                    source="test",
                    namespace=namespace,
                    occurred_at="2026-01-04T05:06:07.123456Z",
                )
                assert queued.status is IngestStatus.QUEUED
                await source_worker._process_pending_episode(queued.episode_id)
                ready = await source_worker.wait_for_episode_processing(queued.episode_id, timeout_s=20)
                assert ready is not None and ready["processing_state"] == "READY", ready

            backend = build_graph_backend(source)
            [published] = backend.replay_published_sources(namespace)
            queue = dict(published["queue"])
            twin = dict(published["twin"])
            assert queue["uuid"] == queued.episode_id
            assert twin["ingest_graphiti_output_sha256"]
            captured = replay.SourceEpisode(
                namespace=namespace,
                queue_uuid=queue["uuid"],
                twin_uuid=twin["uuid"],
                queue=queue,
                twin_row={**twin, "namespace": namespace, "episode_id": queue["uuid"]},
                store_id="worker-parity-source",
                seq=int(twin["ingest_graphiti_publish_seq"]),
                turn_evidence=backend.replay_admitted_turns(queue["uuid"]),
                access=replay.source_access_probe(source, queue["uuid"], twin["uuid"]),
            )
            frozen = tmp_path / "source-observations.sqlite"
            _freeze_observations(isolated_telemetry_db, frozen)
            source_digest = semantic_digest(source, namespace)
            assert "/v1/chat/completions" in provider_calls
            assert not denied_calls

        # Stop the capture provider. The target worker must serve the captured calls offline.
        replaying = True
        async with _runtime(settings, target) as target_worker:
            target_graph = target_worker.graph_adapter
            target_backend = target_graph.backend
            # Simulate an interruption after the queue was seeded, before Graphiti ran.
            replay.seed_target(target_graph, captured)
            assert target_backend.read_replay_output(captured.queue_uuid, captured.twin_uuid) == (None, "PENDING")

            result = await replay.replay_episode(
                captured, worker=target_worker, target_graph=target_graph, source_sidecar=frozen
            )
            assert not denied_calls, denied_calls
            assert (result.outcome, result.misses, result.network_calls) == (replay.UNCHANGED, 0, 0), result
            assert target_backend.read_replay_output(captured.queue_uuid, captured.twin_uuid) == (
                twin["ingest_graphiti_output_sha256"],
                "READY",
            )
            assert target_backend.replay_target_has_twin(captured.twin_uuid, migrated=False)
            assert semantic_digest(target, namespace) == source_digest
    finally:
        embedded.close()
