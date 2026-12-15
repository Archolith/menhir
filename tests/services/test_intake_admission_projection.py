"""Ingest intake projects a cited turn only after the admission link landed (audit S1-08, draft 021).

A failed link (refused cross-silo, marked, or raised) must never be followed by a projection, and a
retry must recover a PENDING projection an earlier attempt created but never enqueued, as the REST
route does. Both go through `project_admitted_turn`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from menhir.domain.session import MemorySession
from menhir.services.evidence_projection import project_admitted_turn
from menhir.services.ingest_intake import IngestIntakeMixin


class _Intake(IngestIntakeMixin):
    def __init__(self, adapter):
        self.graph_adapter = adapter
        self._enrichment_enabled = False


def _session():
    return MemorySession(session_id="session-1", user_id="user-1",
                         started_at=datetime.now(timezone.utc))


def _adapter(*, linked=True, projection="proj-1"):
    adapter = MagicMock()
    adapter.fetch_turn_evidence.return_value = None
    adapter.link_episode_admission.return_value = linked
    adapter.create_evidence_projection.return_value = projection
    adapter.find_pending_evidence_projection_uuid.return_value = None
    return adapter


async def _ingest(adapter):
    return await _Intake(adapter).queue_episode_for_enrichment(
        episode="User owns 25 postcards", session=_session(),
        source="claude-code", turn_evidence_uuid="turn-1",
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_refused_link_creates_no_projection():
    adapter = _adapter(linked=False)
    result = await _ingest(adapter)
    assert result.episode_id
    adapter.link_episode_admission.assert_called_once()
    adapter.create_evidence_projection.assert_not_called()
    adapter.find_pending_evidence_projection_uuid.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_raising_link_creates_no_projection():
    adapter = _adapter()
    adapter.link_episode_admission.side_effect = RuntimeError("neo4j down")
    result = await _ingest(adapter)
    assert result.episode_id
    adapter.create_evidence_projection.assert_not_called()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_landed_link_projects():
    adapter = _adapter(linked=True)
    await _ingest(adapter)
    adapter.create_evidence_projection.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_existing_pending_projection_is_recovered():
    adapter = _adapter(linked=True, projection=None)
    adapter.find_pending_evidence_projection_uuid.return_value = "pending-1"
    await _ingest(adapter)
    adapter.find_pending_evidence_projection_uuid.assert_called_once()
    assert adapter.find_pending_evidence_projection_uuid.call_args.kwargs[
        "turn_evidence_uuid"] == "turn-1"


@pytest.mark.unit
def test_helper_reports_created_versus_recovered():
    created = project_admitted_turn(
        _adapter(projection="p-new"), turn_evidence_uuid="t", session_id="s",
        user_id="u", namespace="ns")
    assert (created.queue_uuid, created.created) == ("p-new", True)

    adapter = _adapter(projection=None)
    adapter.find_pending_evidence_projection_uuid.return_value = "p-old"
    recovered = project_admitted_turn(
        adapter, turn_evidence_uuid="t", session_id="s", user_id="u", namespace="ns")
    assert (recovered.queue_uuid, recovered.created) == ("p-old", False)

    adapter = _adapter(projection=None)
    nothing = project_admitted_turn(
        adapter, turn_evidence_uuid="t", session_id="s", user_id="u", namespace=None)
    assert (nothing.queue_uuid, nothing.created) == (None, False)
