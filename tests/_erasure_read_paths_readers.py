"""MCP reader table of the erasure read-path test.

The runtime is started with ``start_runtime``, so every MCP tool resolves the live backend
itself: each reader calls a tool endpoint (never an adapter or a repository) and returns the
text the tool produced. This is the MCP sibling of the REST reader table and has the same
shape: ``MCP_READERS`` maps a reader name to ``(harness, ids) -> text``.

Failures: readers call ``endpoint``, so a refusal or a crash raises. What still arrives as
*text* is caught by ``ERROR_MARKERS``: the ``Error: ...`` / ``TIMEOUT: ...`` /
``{"ok":false,...}`` replies built by ``BaseTool.error_result`` and ``track_mcp_call``, the
``"<Section>: unavailable (<ExcType>)"`` lines ``review_inbox.endpoint`` writes for a section
that raised, and the ``[background-error]`` tail ``_attach_background_warnings`` appends. A
legitimate empty or missing reply (``status: not_found`` from ``_format_episode_status``) is
not an error marker.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from uuid import uuid4

from menhir.infrastructure.telemetry import default_telemetry_db_path
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.conflict.list_conflicts import ListConflictsTool
from menhir.mcp.tools.ingest.delete_memories import DeleteMemoriesTool
from menhir.mcp.tools.ingest.flag_memory import FlagMemoryTool
from menhir.mcp.tools.ingest.list_candidates import ListCandidatesTool
from menhir.mcp.tools.ops.erase_status import EraseStatusTool
from menhir.mcp.tools.ops.get_enrichment_status import GetEnrichmentStatusTool
from menhir.mcp.tools.ops.get_episode_trace import GetEpisodeTraceTool
from menhir.mcp.tools.ops.get_provenance import GetProvenanceTool
from menhir.mcp.tools.ops.list_artifact_questions import ArtifactQuestionsTool
from menhir.mcp.tools.ops.list_artifacts import ListArtifactsTool
from menhir.mcp.tools.ops.list_enrichment_queue import ListEnrichmentQueueTool
from menhir.mcp.tools.ops.list_namespace_memories import ListNamespaceMemoriesTool
from menhir.mcp.tools.ops.list_todos import TODO_STATUSES, ListTodosTool
from menhir.mcp.tools.ops.review_inbox import ReviewInboxTool
from menhir.mcp.tools.ops.view_entropy import ViewEntropyTool
from menhir.mcp.tools.ops.watch_enrichment import WatchEnrichmentTool
from menhir.mcp.tools.recall.build_context import BuildContextTool
from menhir.mcp.tools.recall.get_entity_profile import GetEntityProfileTool
from menhir.mcp.tools.recall.get_scalar_view_items import GetScalarViewItemsTool
from menhir.mcp.tools.recall.list_entities import ListEntitiesTool
from menhir.mcp.tools.recall.read_flagged_memories import ReadFlaggedMemoriesTool
from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool
from menhir.mcp.tools.recall.recall_history import RecallHistoryTool
from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool
from menhir.mcp.tools.recall.recall_timeline import RecallTimelineTool
from tests._erasure_read_paths import RuntimeHarness
from tests._erasure_read_paths_writers import WriteIds

#: Query text of every read: it carries no canary and never names the namespace.
QUERY = "Harbor Relay green notebook shelf wake time"
#: Page size of a reader: the largest the tool accepts, so nothing is cut off.
LIMIT = 50
#: Page size of the id listings, which accept more than the recall tools.
BIG_LIMIT = 200
#: ``get_provenance`` caps each episode excerpt at this many characters.
CONTENT_CHARS = 5000
#: ``build_context`` budget, the maximum, so no packed text is dropped.
MAX_TOKENS = 10000
#: ``list_namespace_memories`` pages the three record kinds separately.
RECORD_KINDS = ("memory", "turn_evidence", "typed_assertion")

Reader = Callable[[RuntimeHarness, WriteIds], Awaitable[str]]


def _fresh(prefix: str) -> str:
    """A fresh id per call, so a repeat read is not suppressed as already served."""
    return f"{prefix}-{uuid4().hex}"


def _join(replies: list[str]) -> str:
    return "\n".join(replies)


async def _recall(harness: RuntimeHarness, include_invalidated: bool) -> str:
    return await RecallMemoriesTool().endpoint(
        query=QUERY, limit=LIMIT, source_memory_limit=LIMIT,
        include_invalidated=include_invalidated, namespace=harness.namespace,
    )


async def _recall_memories(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await _recall(harness, include_invalidated=False)


async def _recall_memories_invalidated(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await _recall(harness, include_invalidated=True)


async def _recall_context_memories(harness: RuntimeHarness, ids: WriteIds) -> str:
    # The bootstrap gate needs a flagged read for this same reader id and namespace first.
    reader_id = _fresh("erasure-reader")
    await ReadFlaggedMemoriesTool().endpoint(
        reader_id=reader_id, limit=LIMIT, namespace=harness.namespace
    )
    return await RecallContextMemoriesTool().endpoint(
        reader_id=reader_id, query=QUERY, limit=LIMIT, recent_limit=LIMIT,
        namespace=harness.namespace,
    )


async def _read_flagged_memories(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ReadFlaggedMemoriesTool().endpoint(
        reader_id=_fresh("erasure-reader"), limit=LIMIT, namespace=harness.namespace
    )


async def _build_context(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await BuildContextTool().endpoint(
        query=QUERY, max_tokens=MAX_TOKENS, session_id=_fresh("erasure-session"),
        namespace=harness.namespace,
    )


async def _recall_history(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await RecallHistoryTool().endpoint(
        query=QUERY, limit=LIMIT, namespace=harness.namespace
    )


async def _recall_timeline(harness: RuntimeHarness, ids: WriteIds) -> str:
    # The seeded read, then one thread per id: the holder and the typed subject. merged_uuid
    # was absorbed by the merge, so it no longer resolves as a subject. A view uuid only
    # filters the typed histories.
    common = {
        "limit": LIMIT, "detail": "full", "facts": True, "history_limit": LIMIT,
        "namespace": harness.namespace,
    }
    replies = [await RecallTimelineTool().endpoint(query=QUERY, **common)]
    for subject in (ids.holder_uuid, ids.subject_uuid):
        try:
            replies.append(await RecallTimelineTool().endpoint(subject=subject, **common))
        except McpToolRefusal as exc:
            if "unknown subject" not in str(exc):
                raise
            replies.append(str(exc))
    for view in ids.view_uuids:
        replies.append(await RecallTimelineTool().endpoint(query=QUERY, history_view=view, **common))
    return _join(replies)


async def _get_provenance(harness: RuntimeHarness, ids: WriteIds) -> str:
    # Views and the surviving holder. merged_uuid is gone after approve_merge and an episode
    # uuid is refused by fetch_node_receipts, so neither is a node this reader can name.
    return _join([
        await GetProvenanceTool().endpoint(
            node_uuid=node, content_chars=CONTENT_CHARS, namespace=harness.namespace
        )
        for node in (ids.holder_uuid, *ids.view_uuids)
    ])


async def _get_entity_profile(harness: RuntimeHarness, ids: WriteIds) -> str:
    replies = []
    for subject in (ids.holder_uuid, ids.subject_uuid):
        try:
            replies.append(await GetEntityProfileTool().endpoint(
                subject=subject, changes="all", namespace=harness.namespace
            ))
        except McpToolRefusal as exc:
            if "unknown subject" not in str(exc):
                raise
            replies.append(str(exc))
    return _join(replies)


async def _list_entities(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ListEntitiesTool().endpoint(limit=BIG_LIMIT, namespace=harness.namespace)


async def _get_scalar_view_items(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await GetScalarViewItemsTool().endpoint(
            view_uuid=view, offset=0, limit=LIMIT, namespace=harness.namespace
        )
        for view in ids.view_uuids
    ])


async def _list_namespace_memories(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await ListNamespaceMemoriesTool().endpoint(
            namespace=harness.namespace, kind=kind, limit=100
        )
        for kind in RECORD_KINDS
    ])


async def _get_episode_trace(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await GetEpisodeTraceTool().endpoint(
            episode_uuid=episode, limit=LIMIT, namespace=harness.namespace
        )
        for episode in (ids.episode_a, ids.episode_b, ids.twin_a, ids.twin_b)
    ])


async def _get_enrichment_status(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await GetEnrichmentStatusTool().endpoint(
            episode_uuid=episode, namespace=harness.namespace
        )
        for episode in (ids.episode_a, ids.episode_b, ids.twin_a, ids.twin_b)
    ])


async def _review_inbox(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ReviewInboxTool().endpoint(namespace=harness.namespace, per_category=25)


async def _list_conflicts(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ListConflictsTool().endpoint(
        status="all", limit=BIG_LIMIT, namespace=harness.namespace
    )


async def _view_entropy(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ViewEntropyTool().endpoint(namespace=harness.namespace, top_k=LIMIT)


async def _watch_enrichment(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await WatchEnrichmentTool().endpoint(
            episode_uuid=episode, timeout_s=1.0, poll_interval_s=0.5, namespace=harness.namespace
        )
        for episode in (ids.episode_a, ids.episode_b, ids.twin_a, ids.twin_b)
    ])


async def _list_enrichment_queue(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ListEnrichmentQueueTool().endpoint(
        state="all", limit=BIG_LIMIT, namespace=harness.namespace
    )


async def _list_todos(harness: RuntimeHarness, ids: WriteIds) -> str:
    return _join([
        await ListTodosTool().endpoint(status=status, limit=LIMIT, namespace=harness.namespace)
        for status in TODO_STATUSES
    ])


async def _list_artifacts(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ListArtifactsTool().endpoint(limit=BIG_LIMIT, namespace=harness.namespace)


async def _list_artifact_questions(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ArtifactQuestionsTool().endpoint(
        status="", limit=BIG_LIMIT, namespace=harness.namespace
    )


async def _list_candidates(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await ListCandidatesTool().endpoint(namespace=harness.namespace, limit=100)


async def _delete_memories_preview(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await DeleteMemoriesTool().endpoint(
        node_uuids=[ids.episode_a, ids.twin_a, ids.episode_b, ids.holder_uuid],
        namespace=harness.namespace, dry_run=True,
    )


async def _erase_status(harness: RuntimeHarness, ids: WriteIds) -> str:
    """The status of every journaled operation; one that is not an erase is refused."""
    with closing(sqlite3.connect(default_telemetry_db_path())) as conn:
        ops = [row[0] for row in conn.execute("SELECT op_id FROM graph_operations")]
    replies = []
    for op_id in ops:
        try:
            replies.append(await EraseStatusTool().endpoint(op_id, namespace=harness.namespace))
        except McpToolRefusal as exc:
            if exc.code != "not_found":
                raise
    return _join(replies)


MCP_READERS: dict[str, Reader] = {
    "recall_memories": _recall_memories,
    "recall_memories_invalidated": _recall_memories_invalidated,
    "recall_context_memories": _recall_context_memories,
    "read_flagged_memories": _read_flagged_memories,
    "build_context": _build_context,
    "recall_history": _recall_history,
    "recall_timeline": _recall_timeline,
    "get_provenance": _get_provenance,
    "get_entity_profile": _get_entity_profile,
    "list_entities": _list_entities,
    "get_scalar_view_items": _get_scalar_view_items,
    "list_namespace_memories": _list_namespace_memories,
    "get_episode_trace": _get_episode_trace,
    "get_enrichment_status": _get_enrichment_status,
    "review_inbox": _review_inbox,
    "list_conflicts": _list_conflicts,
    "view_entropy": _view_entropy,
    "watch_enrichment": _watch_enrichment,
    "list_enrichment_queue": _list_enrichment_queue,
    "list_todos": _list_todos,
    "list_artifacts": _list_artifacts,
    "list_artifact_questions": _list_artifact_questions,
    "list_candidates": _list_candidates,
    "delete_memories": _delete_memories_preview,
    "erase_status": _erase_status,
}

#: Readers expected to return no memory text here: run, and required to return no A canary.
NOT_APPLICABLE: dict[str, str] = {
    "get_episode_trace": (
        "GetEpisodeTraceTool renders processing state plus task/failure/lifecycle telemetry "
        "events, not memory nodes; its free-text error and details fields are not filled by this setup."
    ),
    "get_enrichment_status": (
        "GetEnrichmentStatusTool renders processing progress through _format_episode_status, "
        "not memory nodes; its free-text processing_error is not filled by this setup."
    ),
    "view_entropy": "Reports rank and size per View, by id and kind.",
    "watch_enrichment": "Renders processing progress, as get_enrichment_status does.",
    "list_enrichment_queue": (
        "Renders processing rows; their free-text error is not filled by this setup."
    ),
    "list_todos": "Lists todos; this setup writes none.",
    "list_artifacts": "Lists work artifacts; this setup writes none.",
    "list_artifact_questions": "Lists questions of work artifacts; this setup writes none.",
    "list_candidates": (
        "Lists suggestions awaiting review; this setup leaves none. The approved-suggestion "
        "case reads it while one is waiting."
    ),
    "delete_memories": "The preview names ids and namespaces, never memory text.",
    "erase_status": "Reports an erase by id, state and counts; there is none before the erase.",
}

#: Prefixes and substrings of an error reply, so a failed read is not taken for a clean one.
ERROR_MARKERS: tuple[str, ...] = (
    "Error: ",
    "TIMEOUT: ",
    '"ok":false',
    ": unavailable (",
    "[background-error] ",
)


async def flag_holder(harness: RuntimeHarness, ids: WriteIds) -> str:
    """Flag the holder node, so ``read_flagged_memories`` has a pin for its positive control.

    The pin needs ``bootstrap_scope="general"``: ``bootstrap_selection`` of an empty
    workspace allows only that scope, so a retention-only flag would never reach the pin read.
    """
    return await FlagMemoryTool().endpoint(
        node_uuid=ids.holder_uuid, bootstrap_scope="general", namespace=harness.namespace
    )
