"""Tests for MCP tool registration — replaces the old gateway dispatch tests.

After migrating to archolith-mcp-framework, the gateway.py with its hand-rolled
dispatch is gone. These tests verify that all tools are properly registered
on the MCP server and can be called directly.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.mcp import server as mcp_server
from menhir.mcp.tools.ops.recover_orphans import RecoverOrphansTool


# Registration is where several per-tool properties live (namespace threading,
# ownership guards, pinned-namespace application), and a membership-only subset
# assert cannot see any of them regress by deletion. Equality asserts both that
# nothing expected was dropped and that nothing was added without updating this list.
EXPECTED_TOOL_NAMES = frozenset({
    "acknowledge_warning",
    "add_candidate",
    "list_candidates",
    "review_candidate",
    "review_merge",
    "review_split",
    "add_memory",
    "add_preference",
    "add_memory_and_track",
    "add_todo",
    "audit_artifact_corpus",
    "build_context",
    "close_memory",
    "close_stale_todos",
    "close_todo",
    "link_memory_to_todo",
    "reopen_todo",
    "resolve_todo",
    "supersede_todo",
    "delete_memories",
    "delete_memory",
    "delete_namespace",
    "erase_status",
    "list_namespace_memories",
    "flag_memory",
    "force_reenrich",
    "force_release_enrichment_lease",
    "force_scheduler_takeover",
    "get_artifact",
    "get_artifact_relationships",
    "get_client_context",
    "get_enrichment_status",
    "get_entity_profile",
    "get_episode_trace",
    "get_scalar_view_items",
    "get_memory_stats",
    "list_entities",
    "get_provenance",
    "get_beacon_evidence",
    "get_todo",
    "host_repository",
    "list_hosted_repositories",
    "unhost_repository",
    "ingest_document",
    "ingest_project",
    "link_artifacts",
    "list_artifact_questions",
    "list_artifacts",
    "list_clients",
    "list_conflicts",
    "list_enrichment_queue",
    "list_todos",
    "mint_client",
    "pause_scheduler",
    "promote_memory",
    "restore_memory",
    "retire_memory",
    "query_structure",
    "rate_recall",
    "read_flagged_memories",
    "recall_context_memories",
    "recall_history",
    "recall_memories",
    "recall_timeline",
    "recover_orphans",
    "relocate_artifact_source",
    "repair_stale_enrichment",
    "requeue_conflicts_for_llm_review",
    "resolve_conflict",
    "resume_scheduler",
    "review_inbox",
    "revoke_client",
    "run_llm_conflict_review",
    "scan_for_conflicts",
    "supersede_artifact",
    "transition_artifact",
    "unflag_memory",
    "view_entropy",
    "watch_enrichment",
})


def test_mcp_server_lists_all_expected_tools():
    """Verify every expected tool is registered, and no extra tool is registered."""
    mcp_tools = asyncio.run(mcp_server.mcp._list_tools())
    registered_names = {t.name for t in mcp_tools}

    missing = sorted(EXPECTED_TOOL_NAMES - registered_names)
    unexpected = sorted(registered_names - EXPECTED_TOOL_NAMES)
    assert not missing, f"tool(s) dropped from registration: {missing}"
    assert not unexpected, f"tool(s) added without updating EXPECTED_TOOL_NAMES: {unexpected}"


def test_mcp_server_has_search_and_call_tools():
    """Verify search_tools and call_tool are present (from Search Transform).

    These synthetic tools are added by the Search Transform at the protocol
    level, so they appear in list_tools() but not in _list_tools().
    """
    tools = asyncio.run(mcp_server.mcp.list_tools())
    visible_names = {t.name for t in tools}

    assert "search_tools" in visible_names
    assert "call_tool" in visible_names


def test_always_visible_tools_appear_in_list_tools():
    """Pinned tools should appear in list_tools alongside search_tools/call_tool."""
    tools = asyncio.run(mcp_server.mcp.list_tools())
    visible_names = {t.name for t in tools}

    # Always-visible tools from server.py
    assert "recall_memories" in visible_names
    assert "add_memory" in visible_names
    assert "query_structure" in visible_names
    assert "read_flagged_memories" in visible_names

    # Synthetic tools
    assert "search_tools" in visible_names
    assert "call_tool" in visible_names


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_recover_orphans_tool_uses_canonical_backend_result(monkeypatch, dry_run):
    backend = SimpleNamespace(
        recover_orphans=AsyncMock(return_value={"dry_run": dry_run, "demoted": 2}),
        fetch_session_entities=AsyncMock(side_effect=AssertionError("unexpected pre-read")),
    )
    monkeypatch.setattr(RecoverOrphansTool, "get_backend", lambda self: backend)

    result = json.loads(await RecoverOrphansTool().endpoint(max_age_hours=720, dry_run=dry_run))

    assert result == {"dry_run": dry_run, "demoted": 2}
    backend.recover_orphans.assert_awaited_once_with(max_age_hours=720, dry_run=dry_run)
    backend.fetch_session_entities.assert_not_awaited()
