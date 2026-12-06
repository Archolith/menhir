"""Live proof of ``menhir ingest-replay`` (#469 Phase 4b): SOURCE and TARGET are two Neo4j instances.

Needs MENHIR_TEST_NEO4J_URI (source, via ``test_neo4j_repo``) and MENHIR_TEST_REPLAY_TARGET_URI.
A deterministic loopback provider answers capture; the replay must reach it zero times.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import importlib

cli = importlib.import_module("menhir.cli.ingest_replay")
from menhir.config import MemorySettings
from menhir.domain.session import new_session
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.services import graphiti_replay as svc
from tests.e2e._harness.providers import DeterministicProviderHandler, local_provider_environment

pytestmark = [pytest.mark.online]

NS = "replay-live"


class _Counting(DeterministicProviderHandler):
    hits: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        _Counting.hits.append(self.path)
        super().do_POST()


@pytest.fixture
def provider() -> Iterator[str]:
    _Counting.hits = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Counting)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


@pytest.fixture
def target() -> Iterator[Neo4jRepository]:
    uri = os.getenv("MENHIR_TEST_REPLAY_TARGET_URI")
    if not uri:
        pytest.skip("MENHIR_TEST_REPLAY_TARGET_URI is not set")
    src_uri = os.getenv("MENHIR_TEST_NEO4J_URI", "")
    assert uri != src_uri and uri.rsplit(":", 1)[-1] not in ("7687", "7688")
    repo = Neo4jRepository(
        uri=uri, database=os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j"),
        user=os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
        password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
    )
    repo.execute("MATCH (n) DETACH DELETE n")
    yield repo
    repo.execute("MATCH (n) DETACH DELETE n")
    repo.close()


def _settings(base_url: str, uri: str, monkeypatch: pytest.MonkeyPatch, **over: Any) -> MemorySettings:
    for key, value in local_provider_environment(base_url).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "true")
    return dataclasses.replace(
        MemorySettings.from_env(), neo4j_uri=uri, canonical_self_binding_mode="off",
        inferred_self_mode="off", **over,
    )


async def _capture(services: Any, texts: list[str]) -> list[str]:
    """Queue and process each text to READY, in order, on the SOURCE worker."""
    from menhir.core.bootstrap import build_memory_services  # noqa: F401

    ingest = services.ingest_service
    session = new_session("replay-user")
    done: list[str] = []
    for text in texts:
        queued = await ingest.queue_episode_for_enrichment(
            episode=text, session=session, source="test", namespace=NS
        )
        await ingest._process_pending_episode(queued.episode_id)  # no-op if the loop claimed it
        for _ in range(240):  # the background loop may own the claim: wait for READY, in order
            rows = ingest.graph_adapter.neo4j.execute(
                "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS s",
                params={"u": queued.episode_id},
            )
            if rows[0]["s"] == "READY":
                break
            await asyncio.sleep(0.25)
        else:
            raise AssertionError(f"episode {queued.episode_id} never reached READY")
        done.append(queued.episode_id)
    return done


TEXTS = ["Alice works at Acme Corp.", "Alice met Bob at Acme Corp."]


class Env:
    """A captured SOURCE namespace plus a TARGET worker built over the other instance."""

    def __init__(self, source: Neo4jRepository, target: Neo4jRepository, base_url: str,
                 monkeypatch: pytest.MonkeyPatch, sidecar: Path) -> None:
        from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

        self.source, self.target, self.sidecar = source, target, sidecar
        self.src_settings = _settings(base_url, os.environ["MENHIR_TEST_NEO4J_URI"], monkeypatch)
        self.tgt_settings = dataclasses.replace(
            self.src_settings, neo4j_uri=os.environ["MENHIR_TEST_REPLAY_TARGET_URI"]
        )
        self.src_services = build_memory_services(self.src_settings)
        self.tgt_services = build_memory_services(self.tgt_settings)
        self.worker = self.tgt_services.ingest_service
        self.loop = asyncio.new_event_loop()
        self.loop.run_until_complete(prepare_memory_runtime(self.src_services))
        self.loop.run_until_complete(prepare_memory_runtime(self.tgt_services))

    def capture(self, texts: list[str] = TEXTS) -> None:
        self.loop.run_until_complete(_capture(self.src_services, texts))
        # The replay reads a frozen copy, as the CLI's --sidecar is not the live telemetry DB.
        import sqlite3

        frozen = self.sidecar.with_name("source_sidecar.db")
        src, dst = sqlite3.connect(str(self.sidecar)), sqlite3.connect(str(frozen))
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        self.sidecar = frozen

    def episodes(self) -> list[svc.SourceEpisode]:
        out = []
        backend = build_graph_backend(self.source)
        for r in backend.replay_published_sources(NS):
            twin, queue = dict(r["twin"]), dict(r["queue"])
            out.append(svc.SourceEpisode(
                namespace=NS, queue_uuid=queue["uuid"], twin_uuid=twin["uuid"], queue=queue,
                twin_row={**twin, "namespace": NS, "episode_id": queue["uuid"]},
                store_id="src-store", seq=int(twin["ingest_graphiti_publish_seq"]),
                turn_evidence=backend.replay_admitted_turns(queue["uuid"]),
                access=svc.source_access_probe(self.source, queue["uuid"], twin["uuid"]),
            ))
        return out

    def replay(self, episode: svc.SourceEpisode, mode: str = "verify") -> svc.ReplayResult:
        return self.loop.run_until_complete(svc.replay_episode(
            episode, worker=self.worker, target_graph=self.worker.graph_adapter,
            source_sidecar=self.sidecar, mode=mode,
        ))

    def twins(self, graph: Neo4jRepository | None = None) -> list[dict[str, Any]]:
        rows = (graph or self.target).execute(
            "MATCH (t:Episodic) WHERE t.ingest_graphiti_publish_seq IS NOT NULL "
            "RETURN t ORDER BY t.ingest_graphiti_publish_seq"
        )
        return [dict(r["t"]) for r in rows]

    def wipe_target(self) -> None:
        self.target.execute("MATCH (n) DETACH DELETE n")

    def sidecar_sha(self) -> str:
        return hashlib.sha256(Path(self.sidecar).read_bytes()).hexdigest()


def _entries(eps: list[svc.SourceEpisode]) -> list[svc.PlanEntry]:
    return [svc.PlanEntry(NS, e.queue_uuid, e.twin_uuid, int(e.seq or 0), None) for e in eps]


@pytest.fixture
def env(test_neo4j_repo: Neo4jRepository, target: Neo4jRepository, provider: str,
        monkeypatch: pytest.MonkeyPatch, isolated_telemetry_db: Path) -> Iterator[Env]:
    e = Env(test_neo4j_repo, target, provider, monkeypatch, isolated_telemetry_db)
    try:
        e.capture()
        _Counting.hits.clear()
        yield e
    finally:
        try:
            for services in (e.tgt_services, e.src_services):
                e.loop.run_until_complete(services.ingest_service.shutdown())
                e.loop.run_until_complete(services.graphiti_client.close())
        finally:
            e.loop.close()
            e.tgt_services.neo4j.close()
            e.src_services.neo4j.close()


def test_unchanged_replay_makes_zero_http_calls_and_matches_the_source(env: Env) -> None:
    eps = env.episodes()
    assert len(eps) == 2
    for ep in eps:
        res = env.replay(ep)
        assert (res.outcome, res.misses, res.network_calls) == (svc.UNCHANGED, 0, 0), res
    assert _Counting.hits == []  # the HTTP layer saw nothing
    assert cli.semantic_digest(env.source, NS) == cli.semantic_digest(env.target, NS)
    for src_twin, tgt_twin in zip(env.twins(env.source), env.twins(), strict=True):
        assert tgt_twin["uuid"] == src_twin["uuid"]
        assert tgt_twin["ingest_graphiti_output_sha256"] == src_twin["ingest_graphiti_output_sha256"]


def test_public_replay_command_applies_into_the_approved_store(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from menhir.cli import app
    from menhir.domain.ingest_manifest import Snapshot

    for key, value in (
        ("NEO4J_USER", os.environ.get("MENHIR_TEST_NEO4J_USER", "neo4j")),
        ("NEO4J_PASSWORD", os.environ.get("MENHIR_TEST_NEO4J_PASSWORD", "testpassword")),
        ("NEO4J_DATABASE", os.environ.get("MENHIR_TEST_NEO4J_DATABASE", "neo4j")),
        ("MENHIR_CANONICAL_SELF_BINDING_MODE", "off"),
        ("MENHIR_INFERRED_SELF_MODE", "off"),
    ):
        monkeypatch.setenv(key, value)

    snapshot = Snapshot(
        manifest_schema_version=1,
        generation="replay-cli-proof",
        dataset_sha256="a" * 64,
        namespaces=[NS],
        menhir_version="fixture",
        graphiti_version="fixture",
        graph_schema_version="fixture",
        stages={},
    )
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(snapshot.model_dump_json(), encoding="utf-8")
    source_uri = os.environ["MENHIR_TEST_NEO4J_URI"]
    target_uri = os.environ["MENHIR_TEST_REPLAY_TARGET_URI"]
    runner = CliRunner()
    exported = runner.invoke(app, ["ingest-export", str(contract_path), source_uri])
    assert exported.exit_code == 0, (exported.output, exported.exception)
    source_path = tmp_path / "snapshot.json"
    source_path.write_text(exported.stdout, encoding="utf-8")
    journal = tmp_path / "run.db"
    command = [
        "ingest-replay", str(source_path), source_uri, target_uri,
        "--namespace", NS, "--journal-db", str(journal),
    ]

    planned = runner.invoke(app, command)
    assert planned.exit_code == 0, (planned.output, planned.exception)
    approval = json.loads(planned.stdout)["approval_sha"]
    assert env.twins() == [] and not journal.exists()
    source_sidecar_hash = env.sidecar_sha()
    apply_args = [
        *command, "--apply", "--approval-sha", approval,
        "--offline-snapshot", "--sidecar", str(env.sidecar),
    ]
    applied = runner.invoke(app, apply_args)

    assert applied.exit_code == 0, (applied.output, applied.exception)
    assert json.loads(applied.stdout)["state"] == "APPLIED"
    assert _Counting.hits == [] and env.sidecar_sha() == source_sidecar_hash
    assert cli.semantic_digest(env.source, NS) == cli.semantic_digest(env.target, NS)

    repeated = runner.invoke(app, apply_args)
    assert repeated.exit_code == 2
    assert "this run is already applied" in repeated.stderr
    assert _Counting.hits == []


def test_a_flipped_candidate_summary_differs_and_publishes_nothing(env: Env) -> None:
    first, second = env.episodes()
    assert env.replay(first).outcome == svc.UNCHANGED
    env.target.execute("MATCH (n:Entity) SET n.summary = n.summary + ' (changed)'")
    res = env.replay(second)
    assert res.outcome == svc.DIFFERS and (res.reason or "").startswith("candidates")
    assert [t["uuid"] for t in env.twins()] == [first.twin_uuid]  # the second publish rolled back
    queue = env.target.execute(
        "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS s",
        params={"u": second.queue_uuid},
    )
    assert queue[0]["s"] == "FAILED"
    assert _Counting.hits == []


def test_a_removed_payload_is_unavailable(env: Env) -> None:
    import sqlite3

    conn = sqlite3.connect(str(env.sidecar))
    try:
        conn.execute("DELETE FROM graphiti_observations")
        conn.commit()
    finally:
        conn.close()
    res = env.replay(env.episodes()[0])
    assert res.outcome == svc.UNAVAILABLE
    assert env.twins() == [] and _Counting.hits == []


def test_an_episode_erased_between_dry_run_and_apply_is_refused(env: Env) -> None:
    eps = env.episodes()
    build = svc.current_build()
    planned = svc.approval_sha(
        store_id="s", scope=[NS], entries=_entries(eps), build=build, target_id="t"
    )
    # An erase tombstones the twin: its receipt (and publish_seq) go, the substage is flipped.
    env.source.execute(
        "MATCH (t:Episodic {uuid: $t}) REMOVE t.ingest_graphiti_publish_seq "
        "SET t.processing_substage = 'deleted_by_user'", params={"t": eps[1].twin_uuid},
    )
    live = env.episodes()
    assert len(live) == 1
    again = svc.approval_sha(
        store_id="s", scope=[NS], entries=_entries(live), build=build, target_id="t"
    )
    assert again != planned  # apply recomputes the plan: the approval no longer matches
    assert build_graph_backend(env.source).count_replay_erased_twins(NS) == 1
    # An episode erased after planning is refused when it comes up: the access probe is live.
    res = env.replay(eps[1])
    assert res.outcome == svc.UNAVAILABLE and "erased" in (res.reason or "")
    assert env.twins() == [] and _Counting.hits == []


def test_two_replays_leave_the_source_untouched_and_target_receipts_are_references(env: Env) -> None:
    import sqlite3

    def staged() -> int:
        conn = sqlite3.connect(str(env.sidecar))
        try:
            return int(conn.execute("SELECT count(*) FROM graphiti_observations").fetchone()[0])
        finally:
            conn.close()

    before = (env.sidecar_sha(), staged(), cli.semantic_digest(env.source, NS))
    for _ in range(2):
        for ep in env.episodes():
            assert env.replay(ep).outcome == svc.UNCHANGED
        refs, sources = env.twins(), env.twins(env.source)
        assert [t["ingest_graphiti_observation_sha256"] for t in refs] == [
            t["ingest_graphiti_observation_sha256"] for t in sources
        ]
        assert all(t["ingest_graphiti_replayed_from"] == t["uuid"] for t in refs)
        assert all(t.get("ingest_graphiti_observation_store_id") for t in refs)
        env.wipe_target()
    assert (env.sidecar_sha(), staged(), cli.semantic_digest(env.source, NS)) == before
    assert _Counting.hits == []


def test_a_crashed_run_resumes_without_duplicating_a_twin(env: Env) -> None:
    eps = env.episodes()
    by_queue = {e.queue_uuid: e for e in eps}
    outcomes: list[tuple[str, str]] = []

    def has_twin(twin_uuid: str) -> bool:
        rows = env.target.execute(
            "MATCH (t:Episodic {uuid: $u}) WHERE t.ingest_graphiti_replayed_from IS NOT NULL "
            "RETURN count(t) AS n", params={"u": twin_uuid},
        )
        return bool(rows[0]["n"])

    async def run_episode(entry: svc.PlanEntry) -> svc.ReplayResult:
        return await svc.replay_episode(
            by_queue[entry.queue_uuid], worker=env.worker, target_graph=env.worker.graph_adapter,
            source_sidecar=env.sidecar,
        )

    async def crash_on_second(entry: svc.PlanEntry) -> svc.ReplayResult:
        if entry.queue_uuid == eps[1].queue_uuid:
            svc.seed_target(env.worker.graph_adapter, by_queue[entry.queue_uuid])  # half done
            raise RuntimeError("simulated crash")
        return await run_episode(entry)

    def go(fn: Any) -> dict[str, Any]:
        return env.loop.run_until_complete(svc.apply_replay(
            _entries(eps), run_episode=fn, target_has_twin=has_twin,
            record=lambda e, o, r: outcomes.append((e.queue_uuid, o)), heartbeat=lambda: None,
            semantic_digest_matches=lambda ns: cli.semantic_digest(env.source, ns)
            == cli.semantic_digest(env.target, ns),
        ))

    with pytest.raises(RuntimeError):
        go(crash_on_second)
    assert len(env.twins()) == 1
    result = go(run_episode)
    assert result["state"] == "APPLIED", result
    assert [t["uuid"] for t in env.twins()] == [e.twin_uuid for e in eps]  # one twin each
    queues = env.target.execute(
        "MATCH (q:Episodic) WHERE q.resolved_episode_uuid IS NOT NULL RETURN count(q) AS n"
    )
    assert queues[0]["n"] == 2
    assert [o for q, o in outcomes if q == eps[0].queue_uuid] == [svc.UNCHANGED]  # not run twice
    assert _Counting.hits == []


def test_a_different_build_is_refused(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    eps = env.episodes()
    planned = svc.approval_sha(
        store_id="s", scope=[NS], entries=_entries(eps), build=svc.current_build(), target_id="t"
    )
    monkeypatch.setattr(svc, "_version", lambda name: "0.0.0-other")
    assert svc.approval_sha(
        store_id="s", scope=[NS], entries=_entries(eps), build=svc.current_build(), target_id="t"
    ) != planned
    res = env.replay(eps[0])
    assert (res.outcome, res.reason) == (svc.DIFFERS, "contract")
    assert env.twins() == [] and _Counting.hits == []


