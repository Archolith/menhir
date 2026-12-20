"""Verifier sync through production recall, across a Menhir restart (#1226)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.verifier_repository import legacy_verifier_key_for
from menhir.services.verifier_sync import VerifierContext, sync_verifiers
from tests.e2e._harness.providers import deterministic_provider, local_provider_environment

pytestmark = [pytest.mark.online, pytest.mark.timeout(120)]

A, B = "verifier-east", "verifier-west"
KEYS = {A: "MENHIR_TEST_EAST_PORT", B: "MENHIR_TEST_WEST_PORT"}
QUERY = "harbor deployment settings"


def _bind(repo: Any, silo: str) -> str:
    return repo.upsert_verifier(
        kind="env_key", params={"key": KEYS[silo], "as": "int"},
        register_subject="gateway", register_counter="port", namespace=silo,
    )


def _adopt_legacy(store: FalkorLiteRepository, repo: Any) -> None:
    params = {"key": KEYS[A], "as": "int"}
    store.execute(
        "CREATE (:Verifier {uuid:'old-binding', verifier_key:$key, kind:'env_key',"
        " params_json:$params, register_subject:'gateway', register_counter:'port',"
        " namespace:$ns, last_value:7000.0, last_display:'7000', last_probe_status:'refreshed'})",
        {"key": legacy_verifier_key_for(A, "env_key", params, "gateway", "port"),
         "params": json.dumps(params), "ns": A},
    )
    assert _bind(repo, A) == "old-binding"
    # Check before sync can overwrite the migrated observation.
    assert store.execute(
        "MATCH (v:Entity {uuid:'old-binding', is_verifier:true})"
        " RETURN v.last_value AS val, v.last_display AS display, v.last_probe_status AS status"
    ) == [{"val": 7000.0, "display": "7000", "status": "refreshed"}]


def _sync(built: Any, repo: Any) -> dict[str, dict[str, Any]]:
    rows = sync_verifiers(repo=repo, graph_adapter=built.graph_adapter, context=VerifierContext())
    assert len(rows) == 2 and all(row["status"] == "refreshed" for row in rows), rows
    return {row["verifier"]: row for row in rows}


async def _recall(built: Any, beliefs: dict[str, str], ids: dict[str, str]) -> dict[str, Any]:
    snapshots = {}
    for silo, other, port in ((A, B, 8090), (B, A, 9000)):
        result = await built.recall_service.recall(QUERY, namespace=silo)
        assert result.search_error is None, result.search_error
        found = {item.uuid: item for item in result.results}
        assert beliefs[other] not in found
        item = found[beliefs[silo]]
        (evidence,) = item.verifier_evidence
        assert evidence.verifier_uuid == ids[silo]
        assert (evidence.register_subject, evidence.register_counter) == ("gateway", "port")
        assert (evidence.value, evidence.display) == (port, str(port))
        assert evidence.last_probe_status == "refreshed"
        assert evidence.last_verified_at and evidence.last_probe_at
        assert item.needs_review is (silo == A)
        assert item.review_reason == ("verifier value changed to 8090" if silo == A else None)
        assert bool(item.review_flagged_at) is (silo == A)
        snapshots[silo] = (evidence, item.review_flagged_at)
    return snapshots


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
async def test_verifier_sync_recall_after_restart(
    engine: str, request: pytest.FixtureRequest, tmp_path: Path,
    isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if engine == "neo4j":
        # Copy only the guarded test connection settings. Each runtime owns a fresh
        # driver, leaving the worker's shared Neo4j service and cleanup driver alone.
        template = request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")

    @asynccontextmanager
    async def runtime() -> AsyncIterator[Any]:
        store = replace(template) if engine == "neo4j" else FalkorLiteRepository(tmp_path / "verifiers.rdb")
        try:
            built = build_memory_services(settings, graph_repository=store)
            try:
                await prepare_memory_runtime(built, schema_only=True)
                yield built
            finally:
                try:
                    await built.ingest_service.shutdown()
                finally:
                    await built.graphiti_client.close()
        finally:
            store.close()

    with deterministic_provider() as url:
        for key, value in local_provider_environment(url).items():
            monkeypatch.setenv(key, value)
        settings = replace(
            MemorySettings.from_env(), canonical_self_binding_mode="off", inferred_self_mode="off",
        )
        monkeypatch.setenv(KEYS[A], "8080")
        monkeypatch.setenv(KEYS[B], "9000")
        async with runtime() as built:
            repo = build_graph_backend(built.neo4j).verifiers()
            if engine == "falkor":
                pid = built.neo4j._get_db().client.pid
                _adopt_legacy(built.neo4j, repo)
            ids = {s: _bind(repo, s) for s in KEYS}
            assert ids[A] != ids[B]
            initial = _sync(built, repo)
            beliefs = {}
            for silo, port in ((A, 8080), (B, 9000)):
                assert initial[ids[silo]]["value"] == port
                uuid = built.graph_adapter.create_candidate(
                    content=f"Harbor deployment settings use port {port}.",
                    source="painscan", cluster_id=silo, label=QUERY, namespace=silo,
                )["uuid"]
                approved = await built.candidate_service.approve(uuid, namespace=silo)
                assert approved["status"] == "approved"
                beliefs[silo] = uuid
                register = built.graph_adapter.fetch_counter(subject="gateway", counter="port", namespace=silo)
                assert register and register["value"] == initial[ids[silo]]["value"]
                assert repo.link_reference(belief_uuid=uuid, register_uuid=register["uuid"])
                if silo == B:
                    assert not repo.link_reference(belief_uuid=beliefs[A], register_uuid=register["uuid"])

            monkeypatch.setenv(KEYS[A], "8090")
            changed = _sync(built, repo)
            assert changed[ids[A]]["beliefs_flagged"] == 1
            assert changed[ids[B]]["beliefs_flagged"] == 0
            before = await _recall(built, beliefs, ids)

        async with runtime() as reopened:
            if engine == "falkor":
                assert reopened.neo4j._get_db().client.pid != pid
            # Read before re-binding or syncing could repair missing evidence.
            assert await _recall(reopened, beliefs, ids) == before
            repo = build_graph_backend(reopened.neo4j).verifiers()
            assert {s: _bind(repo, s) for s in KEYS} == ids
            again = _sync(reopened, repo)
            for vid in ids.values():
                assert again[vid]["changed"] is False
                assert again[vid]["beliefs_flagged"] == 0
