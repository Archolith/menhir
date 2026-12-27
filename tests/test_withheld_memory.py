"""ADR 0028 (#884): offline tests for erase-withheld memory reads.

A memory covered by an erase (a finished :ErasureMarker or an active namespace fence)
must not surface its text on any single-memory read path. These tests drive each path
with a fake store or fake backend, so only the withholding contract is under test:
the fetch projection and keep list, the detail resource messages, the recall re-read
skip, the delete_memories preview, the ownership guard, and the list-query gate order
on both Cypher dialects.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.withheld_memory import fetch_memory_row
from menhir.mcp.contracts import BaseJsonResource
from menhir.mcp.resources import MemoryByUuidResource
from menhir.mcp.tools.ingest.delete_memories import DeleteMemoriesTool
from menhir.mcp.tools.recall.read_flagged_memories import ReadFlaggedMemoriesTool
from menhir.mcp.tools.recall.recall_context_memories import RecallContextMemoriesTool

pytestmark = [pytest.mark.unit]

_NODE_UUID = "11111111-1111-4111-8111-111111111111"
_OTHER_UUID = "22222222-2222-4222-8222-222222222222"

_WITHHELD_MESSAGES = {
    "erase_in_progress": "This memory's text is withheld while an erase is unfinished in its namespace.",
    "erased": "This memory's text is withheld because the memory was erased or is being erased.",
}

# A full MEMORY_RETURN_FIELDS-shaped row plus an unknown field a later projection may add.
_FULL_ROW: dict[str, Any] = {
    "labels": ["Entity"],
    "uuid": _NODE_UUID,
    "name": "Project alpha",
    "type": "FACT",
    "scope": "PERSISTENT",
    "content": "secret content",
    "summary": "secret summary",
    "status": "ACTIVE",
    "artifact_status": None,
    "superseded_by": None,
    "source": "user",
    "sources": ["user"],
    "source_confidence": 0.9,
    "user_flagged": True,
    "bootstrap_scope": "general",
    "session_id": "session-1",
    "user_id": "user-1",
    "created_at": "2026-01-01T00:00:00Z",
    "last_accessed": "2026-01-02T00:00:00Z",
    "freshness": "ACTIVE",
    "processing_state": "READY",
    "withheld": None,
    "brand_new_field": "must not leak",
}

_HIDDEN_TEXT = ("secret content", "secret summary", "Project alpha", "must not leak")


# ---------------------------------------------------------------------------
# fetch_memory_row: one execute call, fail-closed keep list
# ---------------------------------------------------------------------------


class _RowStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return self.rows


def test_fetch_memory_row_uses_one_execute_call_and_returns_an_unaffected_row_unchanged() -> None:
    """Fails if an unaffected row is withheld or the read costs more than one graph call."""
    row = dict(_FULL_ROW)
    store = _RowStore([dict(row)])

    result = fetch_memory_row(store, _NODE_UUID, None)

    assert len(store.calls) == 1
    assert result == row
    assert result is not None and result["content"] == "secret content"
    assert result["withheld"] is None


@pytest.mark.parametrize("reason", ["erased", "erase_in_progress"])
def test_fetch_memory_row_withholds_text_and_drops_unknown_fields(reason: str) -> None:
    """Fails if text or a field outside the keep list survives an erase, for either reason."""
    row = {**_FULL_ROW, "withheld": reason}
    store = _RowStore([dict(row)])

    result = fetch_memory_row(store, _NODE_UUID, "tenant-a")

    assert len(store.calls) == 1
    assert result is not None
    assert set(result) == set(row), "every projected key stays present"
    assert result["withheld"] == reason
    for kept in (
        "uuid", "labels", "type", "scope", "status", "created_at",
        "user_flagged", "bootstrap_scope", "processing_state",
    ):
        assert result[kept] == row[kept]
    for hidden in ("name", "content", "summary", "source", "brand_new_field"):
        assert result[hidden] is None


def test_fetch_memory_row_returns_none_when_no_row_matches() -> None:
    """Fails if a missing node is reported as an empty dict instead of None."""
    store = _RowStore([])

    assert fetch_memory_row(store, _NODE_UUID, None) is None
    assert len(store.calls) == 1


# ---------------------------------------------------------------------------
# resource: withheld detail output and its messages
# ---------------------------------------------------------------------------


class _ResourceBackend:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.fetch_episode_processing = AsyncMock(
            side_effect=AssertionError("a withheld READY row must not be looked up again")
        )

    async def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return self.row


def _detail_payload(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    backend = _ResourceBackend(row)
    monkeypatch.setattr(BaseJsonResource, "get_backend", lambda _self: backend)
    monkeypatch.setattr(BaseJsonResource, "pinned_namespace", lambda _self: None)
    payload = asyncio.run(MemoryByUuidResource().build_payload(_NODE_UUID))
    return payload, backend


@pytest.mark.parametrize("reason", ["erased", "erase_in_progress"])
def test_detail_output_reports_withheld_and_its_exact_message(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails if a withheld detail row hides the reason or words the message differently."""
    row = {**_FULL_ROW, "withheld": reason, "processing_state": "READY",
           "processing_substage": None, "name": None, "content": None, "summary": None}

    payload, backend = _detail_payload(monkeypatch, row)

    assert payload["found"] is True
    assert payload["memory"]["withheld"] == reason
    assert payload["memory"]["withheld_message"] == _WITHHELD_MESSAGES[reason]
    backend.fetch_episode_processing.assert_not_awaited()


def test_detail_output_of_a_live_row_carries_neither_withheld_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a non-withheld detail row is annotated as withheld."""
    payload, backend = _detail_payload(monkeypatch, dict(_FULL_ROW))

    memory = payload["memory"]
    assert "withheld" not in memory
    assert "withheld_message" not in memory
    assert memory["content"] == "secret content"
    backend.fetch_episode_processing.assert_not_awaited()


# ---------------------------------------------------------------------------
# recall_context_memories: a withheld re-read row is dropped from the output
# ---------------------------------------------------------------------------


def _recall_backend(
    results: list[dict[str, Any]], rereads: dict[str, dict[str, Any]]
) -> SimpleNamespace:
    backend = SimpleNamespace()
    backend.fetch_flagged_memories = AsyncMock(return_value=[])
    backend.fetch_flagged_memory_bootstrap_version = AsyncMock(return_value="v1")
    backend.recall = AsyncMock(return_value={"results": results})
    backend.fetch_memory_by_uuid = AsyncMock(
        side_effect=lambda node_uuid, namespace=None: rereads.get(node_uuid)
    )
    backend.fetch_recent_memories = AsyncMock(return_value=[])
    backend.list_todos = AsyncMock(return_value=[])
    backend.get_namespace_status = AsyncMock(return_value={"known": True, "namespace": "tenant-a"})
    return backend


@pytest.mark.parametrize("namespace", ["", "tenant-a"])
def test_recall_context_drops_a_hit_whose_reread_row_is_withheld(namespace: str) -> None:
    """Fails if a scored hit that an erase now withholds still reaches the output."""
    reader = f"withheld-reader-{namespace or 'unscoped'}"
    backend = _recall_backend(
        results=[
            {
                "uuid": _NODE_UUID, "name": "Withheld hit name",
                "content": "withheld hit content", "scope": "PERSISTENT", "memory_type": "FACT",
            },
            {
                "uuid": _OTHER_UUID, "name": "Visible hit name",
                "content": "visible hit content", "scope": "PERSISTENT", "memory_type": "FACT",
            },
        ],
        rereads={
            _NODE_UUID: {"uuid": _NODE_UUID, "user_flagged": False, "withheld": "erased"},
            _OTHER_UUID: {"uuid": _OTHER_UUID, "user_flagged": False, "withheld": None},
        },
    )
    with (
        patch.object(ReadFlaggedMemoriesTool, "get_backend", return_value=backend),
        patch.object(RecallContextMemoriesTool, "get_backend", return_value=backend),
    ):
        asyncio.run(ReadFlaggedMemoriesTool().endpoint(reader_id=reader, namespace=namespace))
        raw = asyncio.run(
            RecallContextMemoriesTool().endpoint(
                reader_id=reader, query="synthetic", namespace=namespace, recent_limit=0,
            )
        )

    payload = json.loads(raw)
    assert payload["relevant_count"] == 1
    assert [item["uuid"] for item in payload["relevant"]] == [_OTHER_UUID]
    assert "withheld hit content" not in raw
    assert "Withheld hit name" not in raw
    assert "visible hit content" in raw


# ---------------------------------------------------------------------------
# delete_memories: preview and erase of a withheld row
# ---------------------------------------------------------------------------


class _DeleteBackend:
    """Fake backend keyed by namespace: ``None`` is the unscoped ownership lookup."""

    def __init__(self, rows_by_namespace: dict[str | None, dict[str, Any] | None]) -> None:
        self.rows_by_namespace = rows_by_namespace
        self.erased: list[tuple[str, str | None]] = []

    async def fetch_memory_by_uuid(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, Any] | None:
        return self.rows_by_namespace.get(namespace)

    async def erase_memory(self, node_uuid: str, namespace: str | None = None) -> dict[str, Any]:
        self.erased.append((node_uuid, namespace))
        return {"reason": "erased", "purged": {}}


def _call_delete(
    monkeypatch: pytest.MonkeyPatch, backend: _DeleteBackend, **kwargs: Any
) -> dict[str, Any]:
    monkeypatch.setattr(DeleteMemoriesTool, "get_backend", lambda self: backend)
    return json.loads(asyncio.run(DeleteMemoriesTool().endpoint(**kwargs)))


def _withheld_owner_row(reason: str = "erased") -> dict[str, Any]:
    # A withheld row keeps its identity fields; the text is filled in here so a preview
    # that echoes any row field is caught rather than merely lacking data.
    return {
        "uuid": _NODE_UUID,
        "namespace": "default",
        "withheld": reason,
        "content": "hidden content alpha",
        "name": "hidden name beta",
        "summary": "hidden summary gamma",
    }


def test_dry_run_previews_a_withheld_row_without_echoing_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if the preview hides that the row was found or leaks its withheld text."""
    backend = _DeleteBackend({None: _withheld_owner_row()})

    payload = _call_delete(monkeypatch, backend, node_uuids=[_NODE_UUID])

    assert payload["dry_run"] is True
    result = payload["results"][0]
    assert result["found_as"] == "memory"
    assert result["reason"] == "would_erase"
    rendered = json.dumps(payload)
    for hidden in ("hidden content alpha", "hidden name beta", "hidden summary gamma"):
        assert hidden not in rendered
    assert backend.erased == []


def test_real_run_still_erases_a_withheld_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if the withholding preview shape stops dry_run=False from calling erase."""
    backend = _DeleteBackend({"tenant-a": _withheld_owner_row("erase_in_progress")})

    payload = _call_delete(
        monkeypatch, backend, node_uuids=[_NODE_UUID], namespace="tenant-a", dry_run=False
    )

    assert backend.erased == [(_NODE_UUID, "tenant-a")]
    assert payload["results"][0]["reason"] == "erased"
    assert payload["results"][0]["id"] == _NODE_UUID


def test_withheld_row_outside_the_namespace_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a withheld row seen only unscoped is treated as absent and erased anyway."""
    backend = _DeleteBackend({None: _withheld_owner_row()})

    payload = _call_delete(
        monkeypatch, backend, node_uuids=[_NODE_UUID], namespace="tenant-a", dry_run=False
    )

    result = payload["results"][0]
    assert result["reason"] == "outside_namespace"
    assert "outside namespace tenant-a" in result["message"]
    assert backend.erased == []
    assert "hidden content alpha" not in json.dumps(payload)


# ---------------------------------------------------------------------------
# list reads: the erase gate must precede ORDER BY and LIMIT on both dialects
# ---------------------------------------------------------------------------


class _QueryRecordingStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _FalkorQueryRecordingStore(_QueryRecordingStore):
    cypher_engine = "falkor"


@pytest.mark.parametrize(
    ("method", "argument"),
    [("fetch_memories_by_scope", "PERSISTENT"), ("fetch_memories_by_type", "FACT")],
)
@pytest.mark.parametrize(
    "store_class", [_QueryRecordingStore, _FalkorQueryRecordingStore], ids=["neo4j", "falkor"]
)
def test_erasure_gate_precedes_order_and_limit(
    method: str, argument: str, store_class: type[_QueryRecordingStore]
) -> None:
    """Fails if erased rows can consume a page slot before the gate drops them."""
    store = store_class()
    repository = MemoryQueryRepository(store)

    assert getattr(repository, method)(argument, limit=10, namespace="ns1") == []

    assert len(store.calls) == 1
    query = store.calls[0][0]
    gate_marker = query.index(":ErasureMarker")
    gate_filter = query.index("_episode_marker IS NULL AND _episode_fence IS NULL")
    order_by = query.index("ORDER BY")
    limit = query.index("LIMIT $limit")
    assert gate_marker < gate_filter < order_by < limit
    if store_class is _FalkorQueryRecordingStore:
        assert "datetime(" not in query, "Falkor rendered a Neo4j-only construct"
    else:
        assert "datetime(" in query, "Neo4j lost its native timestamp rendering"
