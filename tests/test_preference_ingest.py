"""Preference transport, admission and review-tier storage contracts."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.core.backend_client_ops_candidates import BackendTemporalCandidateMixin
from menhir.core.backend_client_ops_queue import BackendQueueMemoryMixin
from menhir.core.backend_runtime import RuntimeProvider
from menhir.domain.preference import Preference, preference_key
from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorCandidateRepository
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.add_candidate import AddCandidateTool
from menhir.mcp.tools.ingest.add_preference import AddPreferenceTool
from menhir.mcp.tools.ingest.list_candidates import ListCandidatesTool
from tests._erasure_fence_fakes import admit_copies

pytestmark = pytest.mark.unit

_CANDIDATE = dict(content="Use examples", source="scan", cluster_id="1", label="examples")
_SOURCES = [
    {"project": "alpha", "sessions": 2, "inferred": False},
    {"project": "beta", "sessions": 3, "inferred": False},
    {"project": "not-indexed", "sessions": 1, "inferred": True},
]


class Bridge(BackendQueueMemoryMixin, BackendTemporalCandidateMixin):
    def __init__(self) -> None:
        self.graph = Mock()
        self.graph.neo4j.execute.return_value = [
            {"project": name, "project_id": name, "repository": f"https://git.example/{name}"}
            for name in ("alpha", "beta")
        ]
        self.graph.create_candidate.return_value = {"created": True, "uuid": "id"}
        self.ingest = AsyncMock()
        self.ingest.queue_episode_for_enrichment.return_value = {"episode_id": "episode", "status": "queued"}
        self.backend = RuntimeProvider(SimpleNamespace(graph_adapter=self.graph, ingest_service=self.ingest), None)

    async def _request(self, method, body):
        return await getattr(self.backend, method)(**body)


@pytest.mark.asyncio
async def test_preference_bridge_uses_normal_intake_and_unknown_fallback(monkeypatch) -> None:
    bridge = Bridge()
    tool = AddPreferenceTool()
    tool.get_backend = lambda: bridge
    monkeypatch.setattr(
        "menhir.mcp.tools.ingest.add_preference.get_mcp_session",
        lambda: SimpleNamespace(user_id="u", session_id="s"),
    )
    response = await tool.endpoint("Use examples", "project", project="missing", namespace="one")
    assert "episode_id=episode" in response and "Unmatched" in response
    call = bridge.ingest.queue_episode_for_enrichment.await_args
    assert call.args[0] == "Use examples"
    assert call.kwargs["preference"].applies_to == "unknown"
    assert call.kwargs["namespace"] == "one" and not call.kwargs["flagged"]
    await tool.endpoint("Use examples", "project", project="alpha", explicit=True, user_statement="Only in alpha")
    call = bridge.ingest.queue_episode_for_enrichment.await_args
    assert call.kwargs["preference"].explicit and call.kwargs["user_statement"] == "Only in alpha"


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"applies_to": "general", "explicit": True},
    {"applies_to": "situation"},
    {"applies_to": "all"},
    {"applies_to": "project", "situation": "sometimes"},
])
async def test_invalid_preference_is_refused_before_write(kwargs) -> None:
    with pytest.raises(McpToolRefusal):
        await AddPreferenceTool().endpoint("Use examples", **kwargs)


@pytest.mark.asyncio
async def test_candidate_bridge_scopes_only_on_review_node() -> None:
    bridge = Bridge()
    tool = AddCandidateTool()
    tool.get_backend = lambda: bridge
    receipt = await tool.endpoint(**_CANDIDATE, applies_to="unknown", source_projects=_SOURCES, update_only=True)
    kwargs = bridge.graph.create_candidate.call_args.kwargs
    pref = kwargs["preference"]
    assert kwargs["type"] == "PREFERENCE" and kwargs["update_only"]
    assert pref.applies_to == "general" and not pref.explicit
    assert pref.source_projects[-1]["project"] is None
    assert Preference.from_json(pref.to_json()) == pref
    assert "held for review" in receipt
    bridge.ingest.queue_episode_for_enrichment.assert_not_awaited()
    await tool.endpoint(**_CANDIDATE, source_projects=_SOURCES)
    kwargs = bridge.graph.create_candidate.call_args.kwargs
    assert "preference" not in kwargs and kwargs["type"] == "SEMANTIC"
    assert kwargs["source_projects"] == pref.source_projects
    with pytest.raises(ValueError):
        await bridge.backend.create_candidate(**_CANDIDATE, source_projects=[dict(_SOURCES[0], project_ids={})])


@pytest.mark.asyncio
async def test_candidate_review_exposes_scope_and_projects() -> None:
    tool = ListCandidatesTool()
    tool.get_backend = lambda: SimpleNamespace(list_candidates=AsyncMock(return_value=[{
        "uuid": "id", "preference": {"applies_to": "general", "source_projects": _SOURCES},
    }]))
    result = await tool.endpoint()
    assert "general (inferred)" in result and "project=beta sessions=3" in result


@pytest.mark.parametrize("repo", [CandidateRepository, FalkorCandidateRepository])
def test_candidates_store_scope_and_refresh_without_resurrection(repo) -> None:
    class Store:
        cypher_engine = "falkor" if repo is FalkorCandidateRepository else "neo4j"

        def execute(self, query, params=None):
            self.query, self.params = query, params
            return []

    store = admit_copies(Store())
    candidate = repo(store)
    pref = Preference("project", project="alpha")
    candidate.create_candidate(**_CANDIDATE, preference=pref)
    assert store.params["preference_key"] == preference_key("Use examples")
    assert store.params["preference_json"] == pref.to_json()
    assert store.params["type"] == "PREFERENCE"
    assert "n.scope = 'CANDIDATE'" in store.query
    result = candidate.create_candidate(**_CANDIDATE, preference=pref, update_only=True)
    assert result["skipped"]
    assert "MATCH (n:Entity" in store.query and "MERGE" not in store.query
    assert "n.scope = 'CANDIDATE'" in store.query and "namespace: $stamped_namespace" in store.query
    import json
    from menhir.infrastructure.candidate_repository import _with_structured

    original = Preference("project", project="alpha", explicit=True, user_statement="Only in alpha.")
    updated = Preference("general", source_projects=_SOURCES)
    candidate.create_candidate(**_CANDIDATE, preference=updated, update_only=True)
    assert "WHEN n.preference_explicit = true AND $preference_explicit = false" in store.query
    assert "AND coalesce(n.preference_explicit, false) = false" not in store.query
    assert json.loads(store.params["candidate_projects"]) == _SOURCES
    review = _with_structured({"preference_json": original.to_json(),
                               "candidate_projects": store.params["candidate_projects"]})
    assert review["preference"]["source_projects"] == _SOURCES
    assert review["preference"]["user_statement"] == "Only in alpha."
    assert review["preference"]["project"] == "alpha"
