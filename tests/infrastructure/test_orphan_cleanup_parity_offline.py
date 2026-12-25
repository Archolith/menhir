"""Offline parity checks for orphan-episode cleanup safeguards (#1255).

Both engines must enforce the seven-day eligibility floor inside the backend
(a caller-supplied ``min_age_days=0`` must not widen the sweep), never delete an
episode carrying an :ErasureMarker or still carrying text, delete nothing on a
dry run, and journal the actually-deleted uuids captured from the mutation.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from menhir.infrastructure.episode_maintenance import (
    _ORPHAN_EPISODE_MIN_AGE_DAYS,
    EpisodeMaintenanceRepository,
)
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorEpisodeMaintenanceRepository,
)

pytestmark = pytest.mark.unit


class _StubNeo4j:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._responses = list(responses or [[]])

    def _orphan_read_rows(self) -> list[dict[str, Any]]:
        """The eligible rows the sweep reads to record departures before deleting them.

        Keyed off the uuids the queued delete response reports, so the recorded uuids and the
        deleted ones agree; a queued response naming none still leaves one eligible row, so the
        mutation is issued.
        """
        pending = self._responses[0] if self._responses else []
        deleted = pending[0].get("deleted_uuids") if pending else None
        return [{"uuid": uuid, "fence_key": "default"} for uuid in (deleted or ["ep-1"])]

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        # ``cleanup_orphan_episodes`` reads the eligible rows with their fence key and records
        # them before deleting. Answer that read without recording it, so calls[0] stays the
        # mutation.
        if "AS fence_key" in query:
            return self._orphan_read_rows()
        self.calls.append((query, dict(params or {})))
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


class _StubFalkor:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._responses = list(responses or [[]])

    def _queued_delete_uuids(self) -> list[str] | None:
        """The uuids the queued orphan-delete response will report, if that is what is queued."""
        pending = self._responses[0] if self._responses else []
        if pending and "deleted_uuids" in pending[0]:
            return [str(uuid) for uuid in pending[0].get("deleted_uuids") or []]
        return None

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict[str, Any]]:
        # ``cleanup_orphan_episodes`` reads the eligible rows with their fence key and records
        # them before deleting. Answer that read without recording it, so calls[0] stays the
        # mutation. ``fetch_orphan_episode_uuids`` issues the same read with no delete queued,
        # and is recorded as usual.
        delete_uuids = self._queued_delete_uuids()
        if delete_uuids is not None and "AS fence_key" in query:
            return [{"uuid": uuid, "fence_key": "default"} for uuid in (delete_uuids or ["ep-1"])]
        self.calls.append((query, dict(params or {})))
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _neo(responses: list[list[dict[str, Any]]] | None = None) -> tuple[EpisodeMaintenanceRepository, _StubNeo4j]:
    repo = EpisodeMaintenanceRepository()
    stub = _StubNeo4j(responses)
    repo.neo4j = stub
    return repo, stub


def _falkor(responses: list[list[dict[str, Any]]] | None = None) -> tuple[FalkorEpisodeMaintenanceRepository, _StubFalkor]:
    stub = _StubFalkor(responses)
    return FalkorEpisodeMaintenanceRepository(stub), stub


def test_neo4j_floor_is_clamped_and_marker_excluded() -> None:
    repo, stub = _neo()

    repo.cleanup_orphan_episodes(None, min_age_days=0)

    query, _ = stub.calls[0]
    assert f"duration({{days: {_ORPHAN_EPISODE_MIN_AGE_DAYS}}})" in query
    assert "ErasureMarker" in query


def test_neo4j_journal_reports_actual_bound(caplog: pytest.LogCaptureFixture) -> None:
    repo, _stub = _neo([[{"deleted": 1, "deleted_uuids": ["ep-1"]}]])

    with caplog.at_level(logging.INFO, logger="menhir.infrastructure.episode_maintenance"):
        assert repo.cleanup_orphan_episodes(None, min_age_days=30) == 1

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "older than 30 days" in logged
    assert "ep-1" in logged


def test_falkor_floor_is_clamped_in_the_backend() -> None:
    repo, stub = _falkor()

    repo.fetch_orphan_episode_uuids(min_age_days=0)

    _, params = stub.calls[0]
    cutoff = datetime.fromisoformat(params["cutoff"])
    expected = datetime.now(UTC) - timedelta(days=_ORPHAN_EPISODE_MIN_AGE_DAYS)
    assert abs((cutoff - expected).total_seconds()) < 60

    repo2, stub2 = _falkor()
    repo2.fetch_orphan_episode_uuids(min_age_days=30)
    cutoff30 = datetime.fromisoformat(stub2.calls[0][1]["cutoff"])
    expected30 = datetime.now(UTC) - timedelta(days=30)
    assert abs((cutoff30 - expected30).total_seconds()) < 60


def test_falkor_predicate_excludes_marked_and_text_bearing_rows() -> None:
    repo, stub = _falkor()

    repo.fetch_orphan_episode_uuids()

    query, _ = stub.calls[0]
    assert "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid})" in query
    assert "markers = 0" in query
    assert "coalesce(trim(n.content), '') = ''" in query
    assert "coalesce(n.user_flagged, false) = false" in query


def test_falkor_delete_captures_uuids_from_the_mutation_and_journals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repo, stub = _falkor([[{"deleted_uuids": ["ep-a", "ep-b"], "deleted": 2}]])

    with caplog.at_level(
        logging.INFO,
        logger="menhir.infrastructure.falkor_backend.lifecycle_and_repairs",
    ):
        result = repo.cleanup_orphan_episodes(min_age_days=0)

    assert result == 2
    query, params = stub.calls[0]
    # Only rows whose departure was recorded may be deleted (#895).
    assert "n.uuid IN $recorded_uuids" in query
    assert params["recorded_uuids"] == ["ep-a", "ep-b"]
    assert "collect(n.uuid) AS deleted_uuids" in query
    assert "FOREACH (d IN doomed | DETACH DELETE d)" in query
    assert query.index("collect(n.uuid)") < query.index("DETACH DELETE")
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "ep-a" in logged and "ep-b" in logged
    assert "older than 7 days" in logged


def test_falkor_dry_run_deletes_nothing_and_defaults_match_neo4j() -> None:
    repo, stub = _falkor([[{"uuid": "ep-1"}, {"uuid": "ep-2"}]])

    assert repo.cleanup_orphan_episodes(dry_run=True) == 2

    query, _ = stub.calls[0]
    assert "DETACH DELETE" not in query
    assert "RETURN n.uuid AS uuid" in query
