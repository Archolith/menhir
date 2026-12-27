"""Scope qualifications survive each presentation boundary, including compact recall."""

from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest

from menhir.core.backend_runtime_data_ops_recall import _without_empty_changes
from menhir.domain.recall import RecallResult, ScoredMemory, SourceMemory
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.mcp.formatters_memory import _compact_memory_item, _compact_scored_item
from menhir.mcp.local_profile import loopback_tool_allowlist
from menhir.mcp.tool_profiles import production_tool_tiers, resolve
from menhir.mcp.tools.recall.recall_memories import _compact_sources
from menhir.services.context_builder import _deduplicate, _preference_label
from menhir.services.recall_service import RecallService


@pytest.mark.asyncio
async def test_one_lookup_labels_entity_and_source_without_changing_ranking(monkeypatch):
    scope = {"applies_to": "project", "projects": ["apple"], "applies_here": False}
    graph = Mock()
    graph.preference_scopes.return_value = {"node": scope, "episode": scope}
    service = RecallService(Mock(), graph, Mock())
    scored = ScoredMemory(
        "node", "Example rule", "Use spaces", "PERSISTENT", "PREFERENCE", 0.9,
        RelevanceBreakdown(.9, 0, 0, 0, 0, 0, "knowledge", 0, 0, 0, 0),
    )
    other = replace(scored, uuid="other")
    source = SourceMemory("episode", "Use spaces", None, .9, "mcp")

    async def hits(*args, **kwargs):
        return RecallResult("spaces", "knowledge", [scored, other], 2, 2, source_memories=(source,))

    monkeypatch.setattr("menhir.services.recall_service.run_recall", hits)
    result = await service.recall("spaces", namespace="team", file_context_project="pear")
    graph.preference_scopes.assert_called_once_with(
        ["node", "other", "episode"], namespace="team", project="pear",
    )
    first, second = result.results
    assert second is other
    assert _deduplicate(result.results) == [first, second]
    for compact in (True, False):
        assert _compact_scored_item(first, compact=compact)["preference_scope"] == scope
    assert "context only" in _preference_label(first)
    assert "apple" in _preference_label(result.source_memories[0])
    wire = _without_empty_changes(asdict(result), "results", "source_memories")
    assert "preference_scope" not in wire["results"][1]
    assert _compact_memory_item(wire["results"][0], tag="relevant")["preference_scope"] == scope
    assert _compact_sources(wire["source_memories"], 1)["source_memories"][0]["preference_scope"] == scope


def test_default_visibility_preserves_older_client_grants():
    assert "add_preference" in loopback_tool_allowlist(None)
    previous = resolve(
        profiles=["core"], maximum_tier="agent", policy_catalog=9, tool_tiers=production_tool_tiers(),
    )
    assert "add_preference" not in previous.allowed


@pytest.mark.asyncio
async def test_lookup_outage_keeps_source_but_does_not_imply_a_rule():
    graph = Mock()
    graph.preference_scopes.side_effect = TimeoutError("internal diagnostics")
    service = RecallService(Mock(), graph, Mock())
    source = SourceMemory("episode", "Use spaces", None, .9, "mcp")
    hits = RecallResult("spaces", "knowledge", [], 0, 0, note="Earlier note.", source_memories=(source,))
    from menhir.services.preference_recall import label_preferences

    result = await label_preferences(service.graph_adapter, hits, "team", None)
    assert result.note.startswith("Earlier note. Preference scope unavailable")
    assert "internal diagnostics" not in result.note
    assert "context only" in _preference_label(result.source_memories[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", [False, True])
async def test_recent_startup_never_assumes_a_project(outage):
    from types import SimpleNamespace

    from menhir.core.backend_runtime import RuntimeProvider

    graph = Mock()
    graph.fetch_recent_memories.return_value = [{"uuid": "p", "content": "Use spaces"}]
    if outage:
        graph.preference_scopes.side_effect = TimeoutError("internal")
    else:
        graph.preference_scopes.return_value = {
            "p": {"applies_to": "project", "projects": ["alpha"], "applies_here": False}
        }
    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=graph), None)
    rows = await runtime.fetch_recent_memories(namespace="team")
    graph.preference_scopes.assert_called_once_with(["p"], namespace="team", project=None)
    scope = _compact_memory_item(rows[0], tag="recent")["preference_scope"]
    assert scope["applies_here"] is False
    assert scope["applies_to"] == ("unknown" if outage else "project")
