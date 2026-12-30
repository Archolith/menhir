"""An approved candidate is retrievable through production recall on both engines (#1225).

Approval goes through ``CandidateService`` (which embeds the name) and retrieval through
``RecallService.recall``, on the runtime ``build_memory_services`` wires for each engine. Only the
model provider is a local deterministic stub.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime
from menhir.infrastructure.falkor import FalkorLiteRepository
from tests.e2e._harness.providers import (
    deterministic_provider,
    local_provider_environment,
)

pytestmark = [pytest.mark.online, pytest.mark.timeout(120)]

AWS = "AKIAIOSFODNN7EXAMPLE"
SILO = "candidate-recall-a"
OTHER_SILO = "candidate-recall-b"
#: Shares a word with the candidate, so full-text search can find it.
LEXICAL_QUERY = "harbor deploy friction"
#: Shares no word with the candidate, so only the name vector can find it.
VECTOR_ONLY_QUERY = "zebra quartz"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "candidate-recall.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.mark.asyncio
async def test_approved_candidate_is_recalled_only_in_its_silo(
    store: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with deterministic_provider() as provider_url:
        for key, value in local_provider_environment(provider_url).items():
            monkeypatch.setenv(key, value)
        settings = replace(
            MemorySettings.from_env(),
            canonical_self_binding_mode="off",
            inferred_self_mode="off",
        )
        built = build_memory_services(settings, graph_repository=store)
        try:
            await prepare_memory_runtime(built, schema_only=True)

            async def recall(
                query: str, namespace: str, *, require_vector: bool = False
            ) -> dict[str, Any]:
                result = await built.recall_service.recall(query, namespace=namespace)
                assert result.search_error is None, (query, namespace, result.search_error)
                if require_vector:
                    # A keyword-only fallback (KeywordOnlyEntityHits or the embed breaker)
                    # surfaces as a "keyword-only" note: the name-vector lane did not run.
                    assert "keyword-only" not in (result.note or ""), (query, namespace, result.note)
                return {item.uuid: item for item in result.results}

            uuid = built.graph_adapter.create_candidate(
                content=f"Harbor deploy stalls on {AWS} every release.",
                source="painscan",
                cluster_id="candidate-recall",
                label=f"harbor deploy friction {AWS}",
                namespace=SILO,
            )["uuid"]

            for query in (LEXICAL_QUERY, VECTOR_ONLY_QUERY):
                assert uuid not in await recall(query, SILO), "an unapproved candidate was recalled"

            assert (await built.candidate_service.approve(uuid, namespace=OTHER_SILO))["status"] == "not_found"
            approved = await built.candidate_service.approve(uuid, namespace=SILO)
            assert approved["status"] == "approved"
            assert approved["name_embedded"] is True

            for query in (LEXICAL_QUERY, VECTOR_ONLY_QUERY):
                found = await recall(query, SILO, require_vector=query == VECTOR_ONLY_QUERY)
                assert uuid in found, f"approved candidate not recalled for {query!r}"
                item = found[uuid]
                assert item.scope == "PERSISTENT"
                assert "harbor deploy friction" in item.name
                assert "Harbor deploy stalls" in (item.content or "")
                assert AWS not in f"{item.name} {item.content}"
                assert uuid not in await recall(query, OTHER_SILO)
        finally:
            try:
                await built.ingest_service.shutdown()
            finally:
                await built.graphiti_client.close()


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_namespace_promotes_unscoped(store: Any, blank: str) -> None:
    """A blank or whitespace namespace is "not scoped" on both engines, as in fetch, list and reject."""
    from menhir.infrastructure.graph_backend import build_graph_backend

    candidates = build_graph_backend(store).candidates()
    uuid = candidates.create_candidate(
        content="c", source="painscan", cluster_id="blank-ns", label="l", namespace=SILO
    )["uuid"]
    assert candidates.fetch_candidate(uuid, namespace=blank) is not None
    assert candidates.promote_candidate(uuid, namespace=blank) is True


@pytest.mark.asyncio
async def test_preference_refresh_approval_and_rejection(store: Any) -> None:
    from types import SimpleNamespace

    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
    from menhir.infrastructure.preference_scopes import preference_scopes

    candidate = dict(content="Use examples", source="scan", cluster_id="1", label="examples")
    sources = [{"project": name, "sessions": 1, "inferred": False} for name in ("alpha", "beta")]
    graph = MemoryGraphAdapter(store)
    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=graph), None)
    for project in ("alpha", "beta"):
        store.execute(
            "CREATE (:Entity {structure_role: 'project', structure_project: $name, structure_project_id: $name})",
            {"name": project},
        )
    uuid = (await runtime.create_candidate(**candidate, namespace="one"))["uuid"]
    payload = dict(candidate, applies_to="unknown", source_projects=sources, update_only=True)
    assert (await runtime.create_candidate(**payload, namespace="two"))["skipped"]
    refresh = await runtime.create_candidate(**payload, namespace="one")
    assert refresh["uuid"] == uuid and not refresh["created"]
    assert graph.list_candidates(namespace="one")[0]["preference"]["applies_to"] == "general"
    assert not preference_scopes(graph, [uuid], namespace="one", project=None)
    assert not graph.promote_candidate(uuid, namespace="one")
    assert not graph.reject_candidate(uuid, namespace="one")
    handle = graph.list_candidates(namespace="one")[0]["review_id"]
    assert graph.promote_candidate(handle, namespace="one")
    assert preference_scopes(graph, [uuid], namespace="one", project=None)[uuid]["applies_here"]
    assert (await runtime.create_candidate(**payload, namespace="one"))["skipped"]
    rejected = (await runtime.create_candidate(**candidate, namespace="two"))["uuid"]
    assert graph.reject_candidate(rejected, namespace="two")
    assert (await runtime.create_candidate(**payload, namespace="two"))["skipped"]
    assert not graph.list_candidates(namespace="two")

    quote = "Only in alpha, use examples."
    initial = await runtime.create_candidate(
        **candidate, namespace="three", applies_to="project", explicit=True, project="alpha",
        user_statement=quote, source_projects=sources[:1],
    )
    replay = dict(candidate, namespace="three", applies_to="project", explicit=True,
                  project="alpha", user_statement=quote, source_projects=sources[:1])
    assert not (await runtime.create_candidate(**replay)).get("preference_conflict")
    mismatch = await runtime.create_candidate(**dict(replay, content="Never use examples"))
    assert mismatch["preference_conflict"]
    assert graph.fetch_candidate(initial["uuid"], namespace="three")["content"] == candidate["content"]
    updated = await runtime.create_candidate(**payload, namespace="three", expected_revision=initial["uuid"])
    assert not updated.get("skipped")
    pending = graph.list_candidates(namespace="three")[0]["preference"]
    assert pending["source_projects"] == sources
    assert pending["explicit"] and pending["project"] == "alpha" and pending["user_statement"] == quote
    assert updated["explicit_retained"]
    old = graph.list_candidates(namespace="three")[0]["review_id"]
    correction = dict(payload, applies_to="project", project="beta", explicit=True,
                      content="Use examples\nReferenced file/location: guide.md.",
                      user_statement="Only in beta, Use examples", namespace="three",
                      expected_revision=updated["candidate_revision"])
    changed = await runtime.create_candidate(**correction)
    assert not changed.get("preference_conflict")
    stale = await runtime.create_candidate(**dict(correction, project="alpha"))
    assert stale["preference_conflict"]
    assert not graph.promote_candidate(old, namespace="three")
    assert not graph.reject_candidate(old, namespace="three")
    current = graph.list_candidates(namespace="three")[0]
    assert current["content"] == correction["content"] and current["preference"]["project"] == "beta"
    assert graph.fetch_candidate(current["review_id"], namespace="three")
    assert graph.promote_candidate(current["review_id"], namespace="three")
    scope = preference_scopes(graph, [updated["uuid"]], namespace="three", project="beta")
    assert scope[updated["uuid"]]["applies_here"]
