
"""Benign synthetic C4 regression cases for pending waits and scalar-state toggles."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from menhir.domain.models import ProcessingState
from menhir.domain.namespace import EPISODE_RECALL_NAMESPACE_FIELD
from menhir.domain.query_privacy import query_ref
from menhir.domain.recall import QueryPreset
from menhir.services import recall_support_pending
from menhir.services.recall_pipeline_history import _memory_admitted
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.services.recall_support_pending import RecallPendingMixin

pytestmark = pytest.mark.unit


def _row(uuid, state=ProcessingState.PENDING):
    return {
        "uuid": uuid,
        "scope": "PERSISTENT",
        "processing_state": state,
        EPISODE_RECALL_NAMESPACE_FIELD: "garden",
        # Status reads project the recall decision; pending recall needs it to be positive.
        EPISODE_RECALL_VISIBLE_FIELD: True,
    }


def _service(rows, wait=None, batch=None):
    service = RecallPendingMixin()
    service.ingest_service = SimpleNamespace(wait_for_episode_processing=AsyncMock(side_effect=wait))
    service.graph_adapter = SimpleNamespace(
        fetch_relevant_pending_episodes=Mock(return_value=rows),
        fetch_episode_processing_batch=Mock(side_effect=batch),
        fetch_linked_entity_uuids_for_episodes=Mock(return_value={}),
    )
    return service


@pytest.mark.asyncio
async def test_vanished_episode_does_not_abort_later_waits(monkeypatch):
    ready = {**_row("ready", ProcessingState.READY), "linked_entity_uuids": ["result"]}
    service = _service([_row("gone"), _row("ready"), _row("extra")], wait=[None, ready])
    telemetry = Mock()
    monkeypatch.setattr(recall_support_pending, "record_mcp_event", telemetry)

    pending, links = await service._wait_for_pending_episodes("garden notes", 2, 1, namespace="garden")

    assert pending == [] and links == ["result"]
    assert service.graph_adapter.fetch_relevant_pending_episodes.call_args.kwargs["limit"] == 2
    assert [call.args[0] for call in service.ingest_service.wait_for_episode_processing.await_args_list] == [
        "gone", "ready"]
    service.graph_adapter.fetch_episode_processing_batch.assert_not_called()
    assert telemetry.call_args.kwargs["payload"] == {
        "query_ref": query_ref("garden notes"), "pending_count": 2, "timed_out": False,
    }


@pytest.mark.asyncio
async def test_pending_fallback_never_exceeds_its_ceiling(monkeypatch):
    rows = [_row(f"p{i}") for i in range(8)]
    service = _service(rows, wait=lambda uuid, timeout_s: _row(uuid), batch=lambda ids: [_row(i) for i in ids])
    monkeypatch.setattr(recall_support_pending, "record_mcp_event", Mock())

    pending, _ = await service._wait_for_pending_episodes("garden notes", 10, 1, namespace="garden")

    assert service.graph_adapter.fetch_relevant_pending_episodes.call_args.kwargs["limit"] == 3
    assert [row["uuid"] for row in pending] == ["p0", "p1", "p2"]


@pytest.mark.asyncio
async def test_timeout_batches_unpolled_status_once_and_telemetry_cannot_fail_wait(monkeypatch):
    seen = []
    a, b, c = [_row(uuid) for uuid in ("a", "b", "c")]
    service = _service([a, b, c], wait=[a], batch=[[c, b]])
    def failing_telemetry(**kwargs):
        seen.append(kwargs["payload"]["timed_out"])
        raise OSError("telemetry unavailable")
    monkeypatch.setattr(recall_support_pending, "record_mcp_event", failing_telemetry)

    pending, links = await service._wait_for_pending_episodes("garden notes", 4, 1, namespace="garden")

    assert pending == [a, b, c] and links == []
    assert seen == [True]
    service.graph_adapter.fetch_episode_processing_batch.assert_called_once_with(["b", "c"])
    service.ingest_service.wait_for_episode_processing.assert_awaited_once()


@pytest.mark.asyncio
async def test_zero_budget_and_only_terminal_rows_not_a_timeout(monkeypatch):
    ready = _row("ready", ProcessingState.READY)
    service = _service([ready], batch=[[ready]])
    telemetry = Mock()
    monkeypatch.setattr(recall_support_pending, "record_mcp_event", telemetry)
    assert await service._wait_for_pending_episodes("garden notes", 3, 0, namespace="garden") == ([], [])
    assert telemetry.call_args.kwargs["payload"]["timed_out"] is False
    service.ingest_service.wait_for_episode_processing.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_limit_avoids_backend_and_negative_fallback_is_empty():
    service = _service([_row("a")])
    assert await service._wait_for_pending_episodes("garden notes", 0, 1) == ([], [])
    service.graph_adapter.fetch_relevant_pending_episodes.assert_not_called()
    assert service._pending_fallback_results(
        [_row("a"), _row("b")], QueryPreset.KNOWLEDGE, -1, include_session=True, session_id=None,
    ) == []


def test_scalar_state_gate_matches_feature_without_relaxing_view_receipts():
    service = SimpleNamespace(
        scalar_view_authority_enabled=False, scalar_history_enabled=False, counting_enabled=True,
        _session_scope_admitted=RecallPendingMixin._session_scope_admitted,
    )
    base = {"scope": "PERSISTENT", "namespace": "garden"}
    view = {
        **base, "is_view": True, "view_kind": "scalar_state", "view_class": "FACT",
        "view_audience": "RECALL", "view_current": True, "view_provenance_live": True,
    }
    def admitted(row):
        return _memory_admitted(service, row, include_session=False, session_id=None, namespace="garden")
    assert admitted(base) is True
    assert admitted(view) is False
    legacy_view = {**view, "view_kind": None, "is_quantstate": True}
    assert admitted(legacy_view) is False
    service.scalar_view_authority_enabled = True
    assert admitted(legacy_view) is True
    assert admitted({**legacy_view, "namespace": None}) is False
    private_view = {**legacy_view, "scope": "SESSION", "session_id": "gardening-session"}
    assert admitted(private_view) is False
    assert _memory_admitted(
        service, private_view, include_session=True, session_id="gardening-session", namespace="garden",
    ) is True
    assert admitted(view) is True
    assert admitted({**view, "memory_retired": True}) is False
    assert admitted({**view, "is_view": False, "is_quantstate": True}) is False
    assert admitted({**view, "view_kind": "scalar_history"}) is False


def test_processing_batch_matches_single_projection_but_does_not_share_a_single_row_cap():
    from menhir.infrastructure.episode_lifecycle_processing import EpisodeProcessingMixin

    class Repo(EpisodeProcessingMixin):
        neo4j = object()
        _execute = Mock(side_effect=[[{"uuid": "a"}], [{"uuid": "a"}, {"uuid": "b"}]])

    repo = Repo()
    assert repo.fetch_episode_processing("a") == {"uuid": "a"}
    assert repo.fetch_episode_processing_batch(["a", "b"]) == [{"uuid": "a"}, {"uuid": "b"}]
    single, batch = repo._execute.call_args_list
    assert "n.uuid = $episode_uuid" in single.args[0]
    assert batch.args[0] == single.args[0].replace(
        "n.uuid = $episode_uuid", "n.uuid IN $episode_uuids").removesuffix("\nLIMIT 1")
    assert batch.kwargs["params"] == {"episode_uuids": ["a", "b"]}


@pytest.mark.parametrize("native", [False, True])
def test_candidate_projection_supplies_legacy_view_discriminator(native):
    from menhir.infrastructure.memory_queries_candidate import CandidateHydrationMixin

    repo = CandidateHydrationMixin(SimpleNamespace(execute=Mock(return_value=[])))
    repo._fetch_candidate_metadata_impl(["garden-note"], native=native)
    query = repo.neo4j.execute.call_args.args[0]
    assert "coalesce(n['is_quantstate'], false) AS is_quantstate" in query
