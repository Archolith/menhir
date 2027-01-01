"""Every registered tool, resource and route is read by the erasure read-path test, or says why not.

``test_erasure_read_paths_online.py`` proves only the readers in its tables. A new read surface
must be added there, or listed here with the reason it cannot return an erased memory's text.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from menhir.api.routes import router
from menhir.mcp.resources import RESOURCE_TYPES
from menhir.mcp.tools import ALL_TOOLS
from tests._erasure_read_paths import settle_recall
from tests._erasure_read_paths_readers import MCP_READERS
from tests._erasure_read_paths_resources import RESOURCE_READERS
from tests._erasure_read_paths_rest import REST_READERS
from tests._erasure_read_paths_tables import NOT_APPLICABLE, READER_TABLES

pytestmark = [pytest.mark.unit]

_WRITE = "Changes data; stored text its reply could echo is what the database scan looks for."
_SETTINGS = "Reports counts or settings, never memory text."
_CODE = "Reads the code index, not memories."
_BY_ID = "Opens one todo or artifact by id; the setup writes none."
_CANDIDATES = "An erase does not follow an approved suggestion yet (#1974)."

#: Extra reader: the same tool with invalidated facts included.
_VARIANTS = {"recall_memories_invalidated"}

_TOOLS_NOT_READ: dict[str, str] = {
    **dict.fromkeys((
        "acknowledge_warning", "add_candidate", "add_memory", "add_memory_and_track",
        "add_preference", "add_todo", "close_memory", "close_stale_todos", "close_todo",
        "delete_memory", "delete_namespace", "flag_memory", "force_reenrich",
        "force_release_enrichment_lease", "force_scheduler_takeover", "host_repository",
        "ingest_document", "ingest_project", "link_artifacts", "link_memory_to_todo",
        "mint_client", "pause_scheduler", "promote_memory", "recover_orphans",
        "relocate_artifact_source", "reopen_todo", "repair_stale_enrichment",
        "requeue_conflicts_for_llm_review", "resolve_conflict", "resolve_todo", "restore_memory",
        "resume_scheduler", "retire_memory", "review_merge", "review_split", "revoke_client",
        "run_llm_conflict_review", "scan_for_conflicts", "supersede_artifact", "supersede_todo",
        "transition_artifact", "unflag_memory", "unhost_repository",
    ), _WRITE),
    **dict.fromkeys(("get_client_context", "get_memory_stats", "list_clients"), _SETTINGS),
    **dict.fromkeys((
        "audit_artifact_corpus", "get_beacon_evidence", "list_hosted_repositories",
        "query_structure",
    ), _CODE),
    **dict.fromkeys(("get_artifact", "get_artifact_relationships", "get_todo"), _BY_ID),
    **dict.fromkeys(("list_candidates", "review_candidate"), _CANDIDATES),
}

_ROUTES_READ: dict[str, str] = {
    "POST /api/recall": "recall",
    "POST /api/recall/history": "recall_history",
    "POST /api/recall/timeline": "recall_timeline",
    "POST /api/entities/profile": "entity_profile",
    "POST /api/entities/list": "list_entities",
    "GET /api/scalar-authority/{view_uuid}/contributors": "scalar_authority_contributors",
    "GET /api/scalar-views/{view_uuid}/items": "scalar_view_items",
    "GET /api/bootstrap/flagged": "bootstrap_flagged",
    "POST /api/bootstrap/context": "bootstrap_context",
    "POST /api/context": "context",
    "GET /api/tool-events/dirty": "tool_events_dirty",
    "GET /api/tool-events/stale": "tool_events_stale",
    "GET /api/tool-events/stale-verifications": "stale_verifications",
    "GET /api/stats": "stats",
    "GET /api/phase3/status": "phase3_status",
    "GET /api/views": "views",
}

_ROUTES_NOT_READ: dict[str, str] = {
    **dict.fromkeys((
        "POST /api/memory", "POST /api/turn-evidence", "POST /api/episode-admission",
        "POST /api/tool-events", "POST /api/tool-events/stale-verifications",
        "DELETE /api/memory/{uuid}", "DELETE /api/namespace/{namespace}",
        "POST /api/memory/{uuid}/flag", "POST /api/memory/{uuid}/unflag", "POST /api/phase3/run",
        "POST /api/phase3/reset", "POST /api/admin/clients",
        "POST /api/admin/clients/{client_id}/revoke",
    ), _WRITE),
    **dict.fromkeys(
        ("GET /api/health", "GET /api/ready", "GET /api/admin/clients"), _SETTINGS
    ),
    "POST /api/internal/backend/{operation}": "Runs the backend methods the MCP readers call.",
}


def _assert_covered(registered: set[str], read: set[str], not_read: set[str]) -> None:
    assert not registered - read - not_read, "add a reader, or a reason it needs none"
    assert not (read | not_read) - registered, "listed here but no longer registered"
    assert not read & not_read, "has a reader and a reason for having none"


def test_every_tool_is_read_or_excused() -> None:
    _assert_covered(
        {tool.name for tool in ALL_TOOLS}, set(MCP_READERS) - _VARIANTS, set(_TOOLS_NOT_READ)
    )


def test_every_resource_is_read() -> None:
    _assert_covered({resource.uri for resource in RESOURCE_TYPES}, set(RESOURCE_READERS), set())


def test_every_route_is_read_or_excused() -> None:
    registered = {
        f"{method} {route.path}"
        for route in router.routes
        for method in route.methods - {"HEAD"}
    }
    _assert_covered(registered, set(_ROUTES_READ), set(_ROUTES_NOT_READ))
    assert set(_ROUTES_READ.values()) == set(REST_READERS)


def test_not_applicable_names_only_readers() -> None:
    readers = {f"{prefix}{name}" for prefix, table in READER_TABLES for name in table}
    assert set(NOT_APPLICABLE) <= readers


async def test_settling_recall_ends_when_a_finished_task_is_still_listed() -> None:
    class Pending(set):
        reads = 0

        def __iter__(self):
            self.reads += 1
            assert self.reads < 10, "settle_recall never let the event loop run"
            return super().__iter__()

    task = asyncio.create_task(asyncio.sleep(0))
    pending = Pending({task})
    await task
    task.add_done_callback(pending.discard)
    recall = SimpleNamespace(_rehydration_tasks=pending)

    await settle_recall(
        SimpleNamespace(ctx=SimpleNamespace(built=SimpleNamespace(recall_service=recall)))
    )

    assert not pending
