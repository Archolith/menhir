"""Paid ``ingest-migrate`` across disposable Neo4j and FalkorDBLite graphs (#109).

The provider-free replay parity lives in ``test_worker_replay_backend_parity.py``. This is its
paid sibling: a capture under one chat model is migrated under another, so every chat request
is re-paid against the deterministic provider while the held embeddings are served. It proves
the paid path runs with an embedded endpoint in either graph position, preflights the captured
timestamps before writing, and leaves the source untouched.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path

import pytest

from menhir.cli.ingest_replay import semantic_rows
from menhir.config import MemorySettings
from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime
from menhir.domain import IngestStatus, new_session
from menhir.infrastructure.episode_lifecycle import _EpisodeGraphTime
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from tests.e2e._harness.providers import deterministic_provider, local_provider_environment

pytestmark = [pytest.mark.online, pytest.mark.asyncio, pytest.mark.timeout(180)]

#: A priced chat model different from the capture's ``deterministic-chat``. The request digest
#: covers the model, so every captured chat attempt misses and is re-paid; the deterministic
#: provider answers it unchanged, and the held embeddings (same embed model) are still served.
_PAID_CHAT_MODEL = "gpt-6-luna"


@asynccontextmanager
async def _runtime(settings: MemorySettings, repository: Neo4jRepository | FalkorLiteRepository):
    built = build_memory_services(settings, graph_repository=repository)
    try:
        await prepare_memory_runtime(built, schema_only=True)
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
async def test_paid_migrate_runs_with_an_embedded_endpoint_in_either_position(
    source_engine: str,
    test_neo4j_repo: Neo4jRepository,
    isolated_telemetry_db: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    embedded = FalkorLiteRepository(tmp_path / "migrate-parity.rdb")
    source, target = (
        (test_neo4j_repo, embedded) if source_engine == "neo4j" else (embedded, test_neo4j_repo)
    )
    namespace = "migrate-parity"

    # Portable stamps before capture hashes the source inputs: Neo4j's native clock can produce
    # nanoseconds, which Falkor's microsecond instant contract intentionally rejects.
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

    from typer.testing import CliRunner

    from menhir.cli import app
    from menhir.domain.ingest_manifest import Snapshot

    runner = CliRunner()
    falkor_endpoint = f"falkor:{embedded.path.as_posix()}"
    try:
        # The provider stays up through apply: a migration pays it for the changed chat model.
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
                    session=new_session("migrate-user", session_id="migrate-parity"),
                    source="test",
                    namespace=namespace,
                    occurred_at="2026-01-04T05:06:07.123456Z",
                )
                assert queued.status is IngestStatus.QUEUED
                await source_worker._process_pending_episode(queued.episode_id)
                ready = await source_worker.wait_for_episode_processing(queued.episode_id, timeout_s=20)
                assert ready is not None and ready["processing_state"] == "READY", ready

            frozen = tmp_path / "source-observations.sqlite"
            _freeze_observations(isolated_telemetry_db, frozen)
            source_rows = semantic_rows(source, namespace, migrate=True)

            for key, value in (
                ("NEO4J_USER", test_neo4j_repo.user),
                ("NEO4J_PASSWORD", test_neo4j_repo.password),
                ("NEO4J_DATABASE", test_neo4j_repo.database),
                ("MENHIR_CANONICAL_SELF_BINDING_MODE", "off"),
                ("MENHIR_INFERRED_SELF_MODE", "off"),
                # The migration runs under a different, priced chat model.
                ("LOCAL_LLM_CHAT_MODEL", _PAID_CHAT_MODEL),
            ):
                monkeypatch.setenv(key, value)

            if source_engine == "falkor":
                embedded.snapshot_store_identity()
                embedded.close()
                source_locator, target_locator = falkor_endpoint, test_neo4j_repo.uri
                before_source = embedded.path.read_bytes()
            else:
                initialized = await asyncio.to_thread(
                    runner.invoke, app, ["ingest-replay-init", str(embedded.path)]
                )
                assert initialized.exit_code == 0, (initialized.output, initialized.exception)
                source_locator, target_locator = test_neo4j_repo.uri, falkor_endpoint
                before_target = embedded.path.read_bytes()

            contract = tmp_path / "contract.json"
            contract.write_text(Snapshot(
                manifest_schema_version=1,
                generation="migrate-cli-parity",
                dataset_sha256="a" * 64,
                namespaces=[namespace],
                menhir_version="test",
                graphiti_version="test",
                graph_schema_version="test",
                stages={},
            ).model_dump_json(), encoding="utf-8")
            exported = await asyncio.to_thread(runner.invoke, app, [
                "ingest-export", str(contract), source_locator, "--offline-snapshot",
            ])
            assert exported.exit_code == 0, (exported.output, exported.exception)
            manifest = tmp_path / "snapshot.json"
            manifest.write_text(exported.stdout, encoding="utf-8")

            command = [
                "ingest-migrate", str(manifest), source_locator, target_locator,
                "--namespace", namespace, "--max-spend", "1.0",
                "--sidecar", str(frozen), "--run-db", str(tmp_path / "run.sqlite"),
                "--journal-db", str(tmp_path / "runs.db"), "--offline-snapshot",
            ]
            planned = await asyncio.to_thread(runner.invoke, app, command)
            assert planned.exit_code == 0, (planned.output, planned.exception)
            plan = json.loads(planned.stdout)
            assert plan["episodes"] == 1
            assert "estimate" in plan and plan["build"]["mode"] == "migrate"
            if source_engine == "neo4j":
                # The dry run reads a private copy; the embedded target is untouched.
                assert embedded.path.read_bytes() == before_target
            approval = plan["approval_sha"]

            applied = await asyncio.to_thread(
                runner.invoke, app, [*command, "--apply", "--approval-sha", approval]
            )
            assert applied.exit_code == 0, (applied.output, applied.exception)
            result = json.loads(applied.stdout)
            assert result["state"] == "APPLIED", result
            # The changed chat model was re-paid; the held embeddings were served.
            assert result["spent_usd"] > 0
            assert result["max_spend_usd"] == 1.0
            assert set(result["outcomes"]) <= {"reused", "partial", "paid", "unchanged"}
            # Paying for the changed chat model leaves the source-identical state, so live
            # post-extraction correlation search runs on the target engine's native BM25
            # (Lucene vs RediSearch) rather than replaying the source's rankings. Every
            # Graphiti node and extracted/mention edge still matches across engines.
            assert namespace in result["left_source_identical"]
            assert isinstance(result["semantic_digest_equal"], bool)

            if source_engine == "falkor":
                # The embedded source is read through a private copy and never written.
                assert embedded.path.read_bytes() == before_source
            else:
                # The embedded target received the migrated graph and was saved.
                assert embedded.path.read_bytes() != before_target

            target_rows = semantic_rows(target, namespace, migrate=True)
            assert target_rows["nodes"] == source_rows["nodes"]
            assert [
                edge for edge in target_rows["edges"] if '"source": "correlation-detected"' not in edge
            ] == [
                edge for edge in source_rows["edges"] if '"source": "correlation-detected"' not in edge
            ]
    finally:
        embedded.close()
