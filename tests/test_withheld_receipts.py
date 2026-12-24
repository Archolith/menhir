"""Offline tests for erase-withheld receipts, processing rows and read orderings.

A node covered by an erase (finished :ErasureMarker or active namespace fence) keeps its
identity but loses its text on every read. These tests drive those reads with fake stores
and fake backends: the get_provenance tool, the shared receipts fetch both backends call,
the processing-row reads, the resolve_conflict previews and the maintenance/todo queries.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.config import MemorySettings
from menhir.domain.verbatim_skip_status import effective_processing_row
from menhir.infrastructure.episode_lifecycle_processing import EpisodeProcessingMixin
from menhir.infrastructure.episode_maintenance import EpisodeMaintenanceRepository
from menhir.infrastructure.falkor_backend.reads_provenance import ReadsProvenanceMixin
from menhir.infrastructure.neo4j_backend.pending_reads import PendingReadMixin
from menhir.infrastructure.todo_repository_core import TODO_INBOUND_LINKS_CYPHER
from menhir.infrastructure.withheld_memory import fetch_receipts_row
from menhir.mcp.contracts import BaseJsonResource
from menhir.mcp.resources import MemoryByUuidResource
from menhir.mcp.tools.conflict.resolve_conflict import ResolveConflictTool
from menhir.mcp.tools.ops.get_provenance import GetProvenanceTool
from menhir.mcp.withheld import withheld_fields
from menhir.services.lifecycle_service import LifecycleService

pytestmark = [pytest.mark.unit]

_NODE_UUID = "11111111-1111-4111-8111-111111111111"
_OTHER_UUID = "22222222-2222-4222-8222-222222222222"
_PROJECTION_UUID = "33333333-3333-4333-8333-333333333333"
_GROUP_ID = "conflict-group-1"
_WITHHELD_KEYS = ("withheld", "withheld_message")

# A receipts row of a node no erase covers.
_CLEAR_RECEIPTS_ROW: dict[str, Any] = {
    "uuid": _NODE_UUID, "name": "Atlas Lantern", "view_kind": None,
    "episodes": [], "evidence": [], "anchor_paths": [], "withheld": None,
}


def _withheld_pair(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: payload[key] for key in _WITHHELD_KEYS}


# ---------------------------------------------------------------------------
# get_provenance: a withheld receipts row, as the memory detail resource shows it
# ---------------------------------------------------------------------------


def _provenance_payload(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]
) -> tuple[dict[str, Any], Any]:
    backend = SimpleNamespace(fetch_node_receipts=AsyncMock(return_value=row))
    monkeypatch.setattr(GetProvenanceTool, "get_backend", lambda _self: backend)
    raw = asyncio.run(GetProvenanceTool().endpoint(node_uuid=_NODE_UUID))
    return json.loads(raw), backend


def _detail_memory(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> dict[str, Any]:
    backend = SimpleNamespace(
        fetch_memory_by_uuid=AsyncMock(return_value=row),
        fetch_episode_processing=AsyncMock(
            side_effect=AssertionError("a withheld READY row must not be looked up again")
        ),
    )
    monkeypatch.setattr(BaseJsonResource, "get_backend", lambda _self: backend)
    monkeypatch.setattr(BaseJsonResource, "pinned_namespace", lambda _self: None)
    payload = asyncio.run(MemoryByUuidResource().build_payload(_NODE_UUID))
    assert payload["found"] is True
    backend.fetch_episode_processing.assert_not_awaited()
    return payload["memory"]


@pytest.mark.parametrize("reason", ["erased", "erase_in_progress"])
def test_withheld_receipts_report_the_shared_withheld_fields(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails if a withheld receipts row hides its reason or drifts from withheld_fields."""
    row = {**_CLEAR_RECEIPTS_ROW, "name": None, "withheld": reason}

    payload, backend = _provenance_payload(monkeypatch, row)

    assert _withheld_pair(payload) == withheld_fields(reason)
    assert payload["name"] is None
    assert payload["episodes"] == [] and payload["anchor_paths"] == []
    backend.fetch_node_receipts.assert_awaited_once_with(_NODE_UUID)
    detail = _detail_memory(
        monkeypatch,
        {"uuid": _NODE_UUID, "name": None, "withheld": reason, "processing_state": "READY"},
    )
    assert _withheld_pair(detail) == withheld_fields(reason)


def test_clear_row_carries_neither_withheld_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if a row no erase covers is annotated as withheld."""
    payload, _ = _provenance_payload(monkeypatch, dict(_CLEAR_RECEIPTS_ROW))

    assert all(key not in payload for key in _WITHHELD_KEYS)
    assert payload["name"] == "Atlas Lantern"
    detail = _detail_memory(
        monkeypatch,
        {"uuid": _NODE_UUID, "name": "Atlas Lantern", "content": "text",
         "withheld": None, "processing_state": "READY"},
    )
    assert all(key not in detail for key in _WITHHELD_KEYS)
    assert detail["content"] == "text"


# ---------------------------------------------------------------------------
# fetch_receipts_row: shared verbatim by both backends
# ---------------------------------------------------------------------------


class _RecordingStore:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return self.rows


class _Neo4jReceipts(PendingReadMixin):
    def __init__(self, store: _RecordingStore) -> None:
        self._store = store


class _FalkorReceipts(ReadsProvenanceMixin):
    def __init__(self, store: _RecordingStore) -> None:
        self._store = store


def test_fetch_receipts_row_runs_one_query_and_returns_none_when_absent() -> None:
    """Fails if an absent node costs more than one graph call or reads as an empty dict."""
    store = _RecordingStore()

    assert fetch_receipts_row(store, _NODE_UUID, None) is None
    assert len(store.calls) == 1


@pytest.mark.parametrize(
    "backend_class", [_Neo4jReceipts, _FalkorReceipts], ids=["neo4j", "falkor"]
)
def test_both_backends_send_the_shared_receipts_queries(
    backend_class: type[_Neo4jReceipts | _FalkorReceipts],
) -> None:
    """Fails if either dialect drifts from the shared receipts fetch."""
    store = _RecordingStore([{"uuid": _NODE_UUID}])
    shared = _RecordingStore([{"uuid": _NODE_UUID}])

    assert backend_class(store).fetch_node_receipts(_NODE_UUID, namespace="tenant-a") == {
        "uuid": _NODE_UUID, "episodes": [{"uuid": _NODE_UUID}]
    }
    fetch_receipts_row(shared, _NODE_UUID, "tenant-a")
    assert len(shared.calls) == 2
    assert store.calls == shared.calls


# ---------------------------------------------------------------------------
# processing rows: an erased episode's text never leaves, its state does
# ---------------------------------------------------------------------------

_SKIP_PROJECTION: dict[str, Any] = {
    "processing_state": "ENRICHING", "processing_error": "x", "processing_owner": "w",
}


def _erased_processing_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": _PROJECTION_UUID, "name": "hidden episode name",
        "content": "hidden episode content", "summary": "hidden episode summary",
        "processing_state": "ENRICHING", "processing_error": "boom",
        "resolved_episode_uuid": _PROJECTION_UUID, "erased_or_marked": True,
        "skip_projection": dict(_SKIP_PROJECTION),
    }
    row.update(overrides)
    return row


def _processing_repo(rows: list[dict[str, Any]]) -> EpisodeProcessingMixin:
    class _Repo(EpisodeProcessingMixin):
        neo4j = object()
        _execute = Mock(return_value=rows)

    return _Repo()


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_processing_read_withholds_the_text_of_an_erased_episode(batch: bool) -> None:
    """Fails if an erased/marked row surfaces text, a projection error, or a mutation."""
    row = _erased_processing_row()
    projection = row["skip_projection"]
    repo = _processing_repo([row])

    rows = (
        repo.fetch_episode_processing_batch([_PROJECTION_UUID])
        if batch
        else [repo.fetch_episode_processing(_PROJECTION_UUID)]
    )

    assert len(rows) == 1
    result = rows[0]
    for hidden in ("name", "content", "summary", "processing_error"):
        assert result[hidden] is None
    for kept in ("processing_state", "resolved_episode_uuid", "erased_or_marked"):
        assert result[kept] == row[kept]
    assert result["skip_projection"] == {**_SKIP_PROJECTION, "processing_error": None}
    assert result["skip_projection"] is not projection
    assert projection == _SKIP_PROJECTION, "the fetched projection dict must not be mutated"
    assert row["name"] == "hidden episode name", "the fetched row must not be mutated"


def test_effective_row_of_a_withheld_verbatim_skip_reports_no_error() -> None:
    """Fails if a withheld projection's error reaches a verbatim-skipped client's status."""
    row = _erased_processing_row(
        processing_state="READY", processing_substage="verbatim_skipped",
        extraction_skipped_for=_PROJECTION_UUID,
    )
    repo = _processing_repo([row])

    fetched = repo.fetch_episode_processing(_PROJECTION_UUID)
    effective = effective_processing_row(fetched)

    assert fetched is not None and fetched["processing_error"] is None
    assert effective is not None
    assert effective["processing_error"] is None
    assert effective["processing_state"] == "ENRICHING"
    assert row["skip_projection"] == _SKIP_PROJECTION


def test_processing_read_of_an_unerased_row_is_unchanged() -> None:
    """Fails if a row no erase covers loses its text or its error."""
    row = _erased_processing_row(erased_or_marked=False)
    repo = _processing_repo([row])

    result = repo.fetch_episode_processing(_PROJECTION_UUID)

    assert result == row
    assert result is not None
    assert result["name"] == "hidden episode name"
    assert result["processing_error"] == "boom"
    assert result["skip_projection"] == _SKIP_PROJECTION


# ---------------------------------------------------------------------------
# resolve_conflict: fenced members (null name/content) are found, not refused
# ---------------------------------------------------------------------------


class _ConflictBackend:
    """A backend whose one listed group has fence-blanked members, as a live read gives."""

    def __init__(self) -> None:
        self.group = {
            "group_id": _GROUP_ID,
            "members": [
                {"uuid": uuid, "name": None, "content": None, "status": "unresolved",
                 "scope": "SESSION", "node_created_at": f"2026-01-0{index}T00:00:00Z"}
                for index, uuid in enumerate((_NODE_UUID, _OTHER_UUID), start=1)
            ],
        }

    async def list_conflict_groups(self, **_: Any) -> list[dict[str, Any]]:
        return [self.group]


def _resolve_dry_run(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> tuple[dict[str, Any], str]:
    monkeypatch.setattr(ResolveConflictTool, "get_backend", lambda _self: _ConflictBackend())
    raw = asyncio.run(ResolveConflictTool().endpoint(group_id=_GROUP_ID, dry_run=True, **kwargs))
    return json.loads(raw), raw


def test_dry_run_keep_both_accepts_fence_blanked_members(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails if fenced members read as not found, or leak 'None' member text."""
    payload, raw = _resolve_dry_run(monkeypatch, action="keep_both")

    assert payload["dry_run"] is True
    assert payload["nodes_resolved"] == 2
    assert payload["group_clear_count"] == 1
    assert "None" not in raw


def test_dry_run_replace_accepts_a_fence_blanked_keep_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a replace preview refuses a keep_uuid whose member text is withheld."""
    payload, raw = _resolve_dry_run(monkeypatch, action="replace", keep_uuid=_NODE_UUID)

    assert payload["dry_run"] is True
    assert payload["keep_uuid"] == _NODE_UUID
    assert payload["would_remove_uuids"] == [_OTHER_UUID]
    assert payload["nodes_gone"] == 1
    assert "would_refuse" not in payload
    assert "None" not in raw


# ---------------------------------------------------------------------------
# maintenance and todo reads: the fence lookup precedes RETURN, ORDER BY and LIMIT
# ---------------------------------------------------------------------------

_FENCE_LOOKUP = "_episode_fence:EvidenceNamespaceFence"


def _maintenance_query(call: Any) -> str:
    repo = EpisodeMaintenanceRepository()
    repo.neo4j = _RecordingStore()
    call(repo)
    assert len(repo.neo4j.calls) == 1
    return repo.neo4j.calls[0][0]


def test_stale_enriching_read_keeps_a_fenced_row_but_withholds_its_text() -> None:
    """Fails if recovery drops a fenced row it must reset, or leaves its text readable."""
    query = _maintenance_query(lambda repo: repo.fetch_stale_enriching_episodes())

    assert (
        query.index(_FENCE_LOOKUP)
        < query.index("RETURN")
        < query.index("ORDER BY")
        < query.index("LIMIT $limit")
    )
    assert "_episode_fence IS NULL" not in query, "recovery must still return a fenced row"
    assert "CASE WHEN _erase_fenced THEN null ELSE n.name END AS name" in query
    assert (
        "CASE WHEN _erase_fenced THEN null ELSE n.processing_error END AS processing_error"
        in query
    )


def test_processing_listing_gates_before_ordering_and_limit() -> None:
    """Fails if a fenced row can take a page slot in the processing listing."""
    query = _maintenance_query(
        lambda repo: repo.list_episode_processing(processing_states=["PENDING"])
    )

    assert (
        query.index(_FENCE_LOOKUP)
        < query.index("RETURN")
        < query.index("ORDER BY")
        < query.index("LIMIT $limit")
    )
    assert "_episode_fence IS NULL" in query


def _review_listing(listed: list[str], stored: list[str]) -> tuple[dict[str, Any], Mock, Mock]:
    """Run the conflict review over one group: ``listed`` members visible, ``stored`` by id."""
    def list_conflict_groups(*, group_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        uuids = listed if group_id is None else stored
        members = [{"uuid": uuid, "status": "pending_llm_review"} for uuid in uuids]
        return [{"group_id": _GROUP_ID, "members": members}] if members else []

    adapter = Mock()
    adapter.list_conflict_groups = Mock(side_effect=list_conflict_groups)
    adapter.resolve_conflict_group = Mock(return_value={"resolved": len(stored)})
    llm = Mock()
    llm.confirm_contradiction = AsyncMock(return_value=True)
    service = LifecycleService(
        graph_adapter=adapter, graphiti_client=Mock(), llm=llm, settings=MemorySettings()
    )
    return asyncio.run(service.confirm_pending_conflicts(limit=10)), adapter, llm


def test_conflict_review_leaves_a_group_whose_other_members_are_withheld() -> None:
    """Fails if a group cut short by an erase is cleared as a false positive."""
    result, adapter, llm = _review_listing([_NODE_UUID], [_NODE_UUID, _OTHER_UUID])

    assert result["cleared"] == 0
    adapter.resolve_conflict_group.assert_not_called()
    llm.confirm_contradiction.assert_not_awaited()


def test_conflict_review_still_clears_a_group_with_one_stored_member() -> None:
    """Fails if a real single-member group is no longer cleared."""
    result, adapter, _ = _review_listing([_NODE_UUID], [_NODE_UUID])

    assert result["cleared"] == 1
    adapter.resolve_conflict_group.assert_called_once()


def test_todo_inbound_links_gate_the_memory_before_returning_it() -> None:
    """Fails if a fenced memory's name still reaches a todo's inbound links."""
    assert (
        TODO_INBOUND_LINKS_CYPHER.index(_FENCE_LOOKUP)
        < TODO_INBOUND_LINKS_CYPHER.index("RETURN")
        < TODO_INBOUND_LINKS_CYPHER.index("ORDER BY")
    )
    assert "_episode_fence IS NULL" in TODO_INBOUND_LINKS_CYPHER
