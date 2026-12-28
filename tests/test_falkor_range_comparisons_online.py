"""Online FalkorDB behaviour tests for range-indexed date and text comparisons.

These run against a real embedded FalkorDB file. With a range index on a text or date property,
bare ``<`` / ``>`` comparisons returned extra rows or missed mixed-case rows; the tested functions
compare those properties as text. Every test installs the real startup indexes first and then
drives the source function directly.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor_instant import encode_instant

pytestmark = pytest.mark.online

_TIMELINE_NS = "range-timeline"
_ORPHAN_NS = "range-orphan"
_SESSION_NS = "range-session"
_SESSION_ID = "range-session-id"
_NEIGHBOR_NS = "range-neighbor"
_NEIGHBOR_SESSION = "range-neighbor-session"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from tests._falkor_indexes import build_installed_indexes

    repository = FalkorLiteRepository(
        tmp_path / "range_comparisons.rdb",
        database="menhir_falkor_range_comparisons_test",
    )
    try:
        build_installed_indexes(repository)
        yield repository
    finally:
        repository.close(force=True)


def _row_uuids(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["uuid"]) for row in rows]


def _seed_timeline_episode(
    repo: Any, uuid: str, *, valid_at: str, created_at: str
) -> None:
    repo.execute(
        """
        CREATE (n:Episodic {
            uuid: $uuid, valid_at: $valid_at, created_at: $created_at,
            content: $content, source: 'chat', session_id: 'range-timeline-session',
            scope: 'PERSISTENT', freshness: 'ACTIVE', processing_state: 'READY',
            namespace: $ns, group_id: $ns
        })
        CREATE (q:Episodic {
            uuid: $queue_uuid, resolved_episode_uuid: $uuid,
            content: $content, source: 'chat', session_id: 'range-timeline-session',
            scope: 'PERSISTENT', freshness: 'ACTIVE', processing_state: 'READY',
            namespace: $ns, group_id: $ns
        })
        """,
        params={
            "uuid": uuid,
            "queue_uuid": f"queue:{uuid}",
            "valid_at": valid_at,
            "created_at": created_at,
            "content": f"episode {uuid}",
            "ns": _TIMELINE_NS,
        },
    )


def _seed_orphan_episode(repo: Any, uuid: str, *, created_at: str) -> None:
    repo.execute(
        """
        CREATE (n:Episodic {
            uuid: $uuid, created_at: $created_at, content: '',
            session_id: 'range-orphan-session', scope: 'SESSION',
            processing_state: 'READY', user_flagged: false,
            namespace: $ns, group_id: $ns
        })
        """,
        params={"uuid": uuid, "created_at": created_at, "ns": _ORPHAN_NS},
    )


def _seed_session_entity(repo: Any, uuid: str, *, created_at: str) -> None:
    repo.execute(
        """
        CREATE (n:Entity {
            uuid: $uuid, name: $name, content: 'session entity',
            type: 'session', sharpness: 0.5, user_flagged: false,
            session_id: $session_id, scope: 'SESSION', created_at: $created_at,
            namespace: $ns, group_id: $ns
        })
        """,
        params={
            "uuid": uuid,
            "name": f"session {uuid}",
            "session_id": _SESSION_ID,
            "created_at": created_at,
            "ns": _SESSION_NS,
        },
    )


def _seed_neighbor_episode(repo: Any, uuid: str, *, created_at: str) -> None:
    repo.execute(
        """
        CREATE (n:Episodic {
            uuid: $uuid, created_at: $created_at, content: $content,
            session_id: $session_id, scope: 'SESSION', processing_state: 'READY',
            namespace: $ns, group_id: $ns
        })
        """,
        params={
            "uuid": uuid,
            "created_at": created_at,
            "content": f"turn {uuid}",
            "session_id": _NEIGHBOR_SESSION,
            "ns": _NEIGHBOR_NS,
        },
    )


def test_timeline_page_falkor_window_and_cursors(repo: Any) -> None:
    """Window bounds and after/before cursors follow canonical order across mixed-case ties."""
    from menhir.infrastructure.falkor_backend.queries import timeline_page_falkor

    early_uuid = "F0E1D2C3-B4A5-4968-8776-655443322110"
    window_from_uuid = "d1C2B3A4-F5E6-4D7C-8B9A-0F1E2D3C4B5A"
    tie_a_uuid = "A1B2C3D4-E5F6-4A7B-8C9D-0E1F2A3B4C5D"
    tie_c_uuid = "C3D4E5F6-A1B2-4C3D-8E9F-0A1B2C3D4E5F"
    tie_lower_a_uuid = "a4B5C6D7-E8F9-4A5B-8C6D-0E1F2A3B4C5D"
    tie_lower_b_uuid = "b2C3D4E5-F6A1-4B2C-8D3E-0A1B2C3D4E5F"
    window_to_uuid = "E6F7A8B9-C0D1-4E2F-8A3B-4C5D6E7F8A9B"
    late_uuid = "c7B8A9D0-E1F2-4C3D-8B4A-5F6E7D8C9B0A"

    early_at = datetime(2026, 2, 20, 1, 0, tzinfo=UTC)
    window_from_at = datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
    mid_at = datetime(2026, 3, 2, 10, 0, tzinfo=UTC)
    window_to_at = datetime(2026, 3, 3, 12, 0, tzinfo=UTC)
    late_at = datetime(2026, 3, 4, 14, 0, tzinfo=UTC)
    mid_created_at = mid_at + timedelta(hours=1)

    episodes = (
        (early_uuid, early_at, early_at + timedelta(hours=1)),
        (window_from_uuid, window_from_at, window_from_at + timedelta(hours=1)),
        (tie_a_uuid, mid_at, mid_created_at),
        (tie_c_uuid, mid_at, mid_created_at),
        (tie_lower_a_uuid, mid_at, mid_created_at),
        (tie_lower_b_uuid, mid_at, mid_created_at),
        (window_to_uuid, window_to_at, window_to_at + timedelta(hours=1)),
        (late_uuid, late_at, late_at + timedelta(hours=1)),
    )
    for uuid, valid_at, created_at in episodes:
        _seed_timeline_episode(
            repo,
            uuid,
            valid_at=encode_instant(valid_at),
            created_at=encode_instant(created_at),
        )

    window = timeline_page_falkor(
        repo,
        namespace=_TIMELINE_NS,
        window_from=encode_instant(window_from_at),
        window_to=encode_instant(window_to_at),
        limit=50,
    )
    assert _row_uuids(window) == [
        window_from_uuid,
        tie_a_uuid,
        tie_c_uuid,
        tie_lower_a_uuid,
        tie_lower_b_uuid,
        window_to_uuid,
    ]

    cursor = (encode_instant(mid_at), encode_instant(mid_created_at), tie_c_uuid)
    after = timeline_page_falkor(repo, namespace=_TIMELINE_NS, after=cursor, limit=50)
    assert _row_uuids(after) == [
        tie_lower_a_uuid,
        tie_lower_b_uuid,
        window_to_uuid,
        late_uuid,
    ]

    before = timeline_page_falkor(repo, namespace=_TIMELINE_NS, before=cursor, limit=50)
    assert _row_uuids(before) == [early_uuid, window_from_uuid, tie_a_uuid]


def test_orphan_episode_cleanup_falkor_uses_created_at_as_text(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview and real cleanup keep a fresh empty episode and the exact cutoff row."""
    from menhir.infrastructure.falkor_backend import lifecycle_and_repairs

    now = datetime.now(UTC)
    boundary = now - timedelta(days=7)
    cutoff = encode_instant(boundary)
    monkeypatch.setattr(lifecycle_and_repairs, "falkor_cutoff", lambda **_: cutoff)

    old_uuid = "A0B1C2D3-E4F5-4678-89AB-CDEF01234567"
    young_uuid = "b0C1D2E3-F4A5-4678-89AB-CDEF01234568"
    exact_uuid = "C0D1E2F3-A4B5-4678-89AB-CDEF01234569"
    for uuid, created_at in (
        (old_uuid, boundary - timedelta(days=3)),
        (young_uuid, now - timedelta(minutes=5)),
        (exact_uuid, boundary),
    ):
        _seed_orphan_episode(repo, uuid, created_at=encode_instant(created_at))

    maintenance = lifecycle_and_repairs.FalkorEpisodeMaintenanceRepository(repo)
    assert maintenance.fetch_orphan_episode_uuids() == [old_uuid]
    assert maintenance.cleanup_orphan_episodes() == 1

    remaining = {
        str(row["uuid"])
        for row in repo.execute("MATCH (n:Episodic) RETURN n.uuid AS uuid")
    }
    assert remaining == {young_uuid, exact_uuid}
    assert maintenance.fetch_orphan_episode_uuids() == []


def test_fetch_session_entities_falkor_cutoff(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only session entities strictly older than the cutoff return, in created_at order."""
    from menhir.infrastructure.falkor_backend import (
        _consolidation_cypher_session as session_queries,
    )

    boundary = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    cutoff = encode_instant(boundary)
    monkeypatch.setattr(session_queries, "falkor_cutoff", lambda **_: cutoff)

    old_mixed_uuid = "A1b2C3d4-E5F6-4a7B-8c9D-0E1f2A3b4C5d"
    old_upper_uuid = "B2C3D4E5-F6A7-4B8C-9D0E-1F2A3B4C5D6E"
    exact_uuid = "c3D4E5F6-A7B8-4C9D-8E0F-1A2B3C4D5E6F"
    newer_uuid = "d4E5F6A7-B8C9-4D0E-9F1A-2B3C4D5E6F70"
    _seed_session_entity(
        repo, old_mixed_uuid, created_at=encode_instant(boundary - timedelta(days=2))
    )
    _seed_session_entity(
        repo, old_upper_uuid, created_at=encode_instant(boundary - timedelta(minutes=45))
    )
    _seed_session_entity(repo, exact_uuid, created_at=encode_instant(boundary))
    _seed_session_entity(
        repo, newer_uuid, created_at=encode_instant(boundary + timedelta(minutes=15))
    )

    rows = session_queries.fetch_session_entities_falkor(repo, max_age_hours=48)
    assert _row_uuids(rows) == [old_mixed_uuid, old_upper_uuid]
    assert {str(row["namespace"]) for row in rows} == {_SESSION_NS}


def test_get_session_episode_neighbors_falkor_pages_before_and_after_anchor(
    repo: Any,
) -> None:
    """Neighbour paging splits equal timestamps by mixed-case uuid on both sides of the anchor."""
    from menhir.infrastructure.falkor_backend.queries import (
        get_session_episode_neighbors_falkor,
    )

    earlier_b_uuid = "B0000000-0000-4000-8000-000000000001"
    earlier_lower_a_uuid = "a0000000-0000-4000-8000-000000000002"
    same_a_uuid = "A1000000-0000-4000-8000-000000000003"
    same_b_uuid = "B2000000-0000-4000-8000-000000000004"
    anchor_uuid = "C3000000-0000-4000-8000-000000000005"
    same_d_uuid = "D4000000-0000-4000-8000-000000000006"
    same_lower_a_uuid = "a5000000-0000-4000-8000-000000000007"
    same_lower_b_uuid = "b6000000-0000-4000-8000-000000000008"
    later_e_uuid = "E7000000-0000-4000-8000-000000000009"
    later_lower_f_uuid = "f8000000-0000-4000-8000-00000000000A"

    earlier_at = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
    anchor_at = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
    later_at = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    episodes = (
        (earlier_b_uuid, earlier_at),
        (earlier_lower_a_uuid, earlier_at),
        (same_a_uuid, anchor_at),
        (same_b_uuid, anchor_at),
        (anchor_uuid, anchor_at),
        (same_d_uuid, anchor_at),
        (same_lower_a_uuid, anchor_at),
        (same_lower_b_uuid, anchor_at),
        (later_e_uuid, later_at),
        (later_lower_f_uuid, later_at),
    )
    for uuid, created_at in episodes:
        _seed_neighbor_episode(repo, uuid, created_at=encode_instant(created_at))

    near_rows = get_session_episode_neighbors_falkor(
        repo, _NEIGHBOR_SESSION, anchor_uuid, window=2, namespace=_NEIGHBOR_NS
    )
    assert _row_uuids(near_rows) == [
        same_a_uuid,
        same_b_uuid,
        same_d_uuid,
        same_lower_a_uuid,
    ]

    wide_rows = get_session_episode_neighbors_falkor(
        repo, _NEIGHBOR_SESSION, anchor_uuid, window=5, namespace=_NEIGHBOR_NS
    )
    assert _row_uuids(wide_rows) == [
        earlier_b_uuid,
        earlier_lower_a_uuid,
        same_a_uuid,
        same_b_uuid,
        same_d_uuid,
        same_lower_a_uuid,
        same_lower_b_uuid,
        later_e_uuid,
        later_lower_f_uuid,
    ]


def _seed_conflict_candidate(repo: Any, uuid: str, *, namespace: str) -> None:
    repo.execute(
        """
        CREATE (n:Entity {
            uuid: $uuid, name: $name, content: $content, summary: $summary,
            scope: 'PERSISTENT', freshness: 'ACTIVE',
            namespace: $ns, group_id: $ns
        })
        """,
        params={
            "uuid": uuid,
            "name": f"conflict {uuid}",
            "content": f"body {uuid}",
            "summary": f"summary {uuid}",
            "ns": namespace,
        },
    )


def _seed_repair_receipt(
    repo: Any,
    repair_key: str,
    *,
    status: str = "pending",
    last_error: str = "boom",
    view_key: str = "",
) -> None:
    repo.execute(
        """
        CREATE (r:ViewProjectionRepair {
            repair_key: $key, status: $status, last_error: $last_error,
            view_kind: 'timeline', view_key: $view_key
        })
        """,
        params={
            "key": repair_key,
            "status": status,
            "last_error": last_error,
            "view_key": view_key,
        },
    )


def _seed_erased_view_head(repo: Any, uuid: str) -> None:
    repo.execute(
        """
        CREATE (v:Entity {
            uuid: $uuid, name: $name, content: $content,
            is_view: true, view_kind: 'timeline',
            view_current: false, qs_current: false,
            retired: true, retired_reason: 'contributing_evidence_erased'
        })
        """,
        params={"uuid": uuid, "name": f"view {uuid}", "content": f"view {uuid}"},
    )


def _seed_todo(repo: Any, uuid: str, *, namespace: str, created_at: str) -> None:
    repo.execute(
        """
        CREATE (n:Todo {
            uuid: $uuid, content: $content, status: 'open',
            created_at: $created_at, namespace: $ns
        })
        """,
        params={
            "uuid": uuid,
            "content": f"todo {uuid}",
            "created_at": created_at,
            "ns": namespace,
        },
    )


def _seed_turn_evidence(repo: Any, turn_id: str, *, namespace: str, recorded_at: str) -> None:
    repo.execute(
        """
        CREATE (t:TurnEvidence {
            turn_id: $turn_id, role: 'user', declarant: 'user',
            text: $text, recorded_at: $recorded_at, namespace: $ns
        })
        """,
        params={
            "turn_id": turn_id,
            "text": f"turn {turn_id}",
            "recorded_at": recorded_at,
            "ns": namespace,
        },
    )


def _seed_counting_watermark(
    repo: Any, namespace: str, *, cursor_at: str, cursor_uuid: str, perceiver_version: str
) -> None:
    repo.execute(
        """
        MERGE (w:CountingConsolidationWatermark {group_id: $ns})
        SET w.cursor_at = $cursor_at, w.cursor_uuid = $cursor_uuid,
            w.perceiver_version = $pv
        """,
        params={
            "ns": namespace,
            "cursor_at": cursor_at,
            "cursor_uuid": cursor_uuid,
            "pv": perceiver_version,
        },
    )


def test_find_conflict_scan_candidates_pages_mixed_case_uuids(repo: Any) -> None:
    """Small-limit cursor paging over mixed-case uuids visits every candidate exactly once."""
    from menhir.infrastructure.falkor_backend import FalkorBackend

    namespace = "range-conflict"
    uuids = [
        "A1b2C3d4-E5F6-4A7b-8C9d-0E1f2A3b4C5d",
        "a2C3d4E5-F6A7-4B8c-9D0e-1F2a3B4c5D6e",
        "B3c4D5e6-F7A8-4C9d-8E1f-2A3b4C5d6E7f",
        "b4D5e6F7-A8B9-4D0e-9F2a-3B4c5D6e7F80",
        "C5e6F7a8-B9C0-4E1f-8A3b-4C5d6E7f8A90",
    ]
    for uuid in uuids:
        _seed_conflict_candidate(repo, uuid, namespace=namespace)

    backend = FalkorBackend(repo)
    seen: list[str] = []
    cursor: str | None = None
    while len(seen) <= len(uuids):
        page = backend.find_conflict_scan_candidates(
            limit=2, cursor=cursor, namespace=namespace
        )
        if not page:
            break
        assert len(page) <= 2
        seen.extend(_row_uuids(page))
        cursor = str(page[-1]["uuid"])

    assert sorted(seen) == sorted(uuids)
    assert len(seen) == len(uuids)


def test_erase_receipt_key_paging_loop_visits_each_key_once(repo: Any) -> None:
    """The erase paging loops over mixed-case keys visit every row exactly once in small pages."""
    from menhir.infrastructure.view_erase_cleanup import list_all_receipt_keys
    from menhir.services.view_erase_cleanup import run_view_erase_cleanup

    repair_keys = [
        "Repair-Key-A1b2",
        "repair-key-b2c3",
        "Repair-Key-C3d4",
    ]
    for repair_key in repair_keys:
        _seed_repair_receipt(repo, repair_key, view_key=repair_key)
    _seed_repair_receipt(repo, "Repair-Key-Z9z9", status="claimed", last_error="", view_key="")

    keys = list_all_receipt_keys(repo, 2)
    assert sorted(keys) == sorted(repair_keys)
    assert len(keys) == len(repair_keys)

    head_uuids = ["View-A1b2C3", "view-b2C3d4", "View-C3d4E5"]
    for uuid in head_uuids:
        _seed_erased_view_head(repo, uuid)

    report = run_view_erase_cleanup(repo, page_size=2)
    assert report.views == len(head_uuids)
    assert report.receipts == len(repair_keys)


def _mixed_case_keys(count: int) -> list[str]:
    """Distinct keys whose letters alternate between upper and lower case."""
    digests = [hashlib.sha256(str(i).encode()).hexdigest()[:24] for i in range(count)]
    return [
        "".join(ch.upper() if (i + j) % 2 else ch for j, ch in enumerate(digest))
        for i, digest in enumerate(digests)
    ]


@pytest.mark.parametrize("kind", ["memory", "turn_evidence"])
def test_namespace_listing_pages_reach_every_mixed_case_id(repo: Any, kind: str) -> None:
    """A record the listing skips would never be offered for deletion."""
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    namespace = "range-listing"
    label, id_property = {
        "memory": ("Episodic", "uuid"), "turn_evidence": ("TurnEvidence", "turn_id"),
    }[kind]
    ids = _mixed_case_keys(120)
    repo.execute(
        f"UNWIND $ids AS id CREATE (n:{label} {{{id_property}: id, namespace: $ns, "
        "group_id: $ns, created_at: $at, recorded_at: $at, content: 'c', text: 'c'})",
        params={"ids": ids, "ns": namespace, "at": encode_instant(datetime(2026, 12, 1, tzinfo=UTC))},
    )

    adapter = MemoryGraphAdapter(neo4j=repo)
    seen: list[str] = []
    after = ""
    while len(seen) <= len(ids):
        page = adapter.list_namespace_records(namespace, kind=kind, limit=10, after_id=after)
        if not page:
            break
        seen.extend(row["id"] for row in page)
        after = seen[-1]

    assert sorted(seen) == sorted(ids)


def test_namespace_erase_records_every_mixed_case_retry_key(
    repo: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry key the erase skips would let the erased content be stored again."""
    from menhir.domain.erased_keys import INGEST_KEY, TURN_KEY, erased_record_key
    from menhir.infrastructure import erased_key_records
    from tests.test_erased_key_records_online import _Rig

    monkeypatch.setattr(erased_key_records, "BATCH_SIZE", 10)
    rig = _Rig(repo, tmp_path)
    keys = _mixed_case_keys(120)
    for label, id_property, key_property in (
        ("Episodic", "uuid", "ingest_key"), ("TurnEvidence", "turn_id", "turn_key"),
    ):
        repo.execute(
            f"UNWIND $keys AS key CREATE (n:{label} {{{id_property}: 'id-' + key, "
            f"{key_property}: key, namespace: $ns, group_id: $ns, content: 'c', text: 'c', "
            "processing_state: 'DONE'})",
            params={"keys": keys, "ns": rig.ns},
        )

    rig.coord.erase_namespace(rig.ns)

    expected = [erased_record_key(kind, key) for kind in (INGEST_KEY, TURN_KEY) for key in keys]
    assert rig.record_keys() == sorted(expected)


def test_close_stale_todos_falkor_cutoff_is_text(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The to-do age cutoff closes the row exactly on it and keeps a newer open to-do."""
    from menhir.infrastructure.falkor_backend import (
        todos_and_artifacts_todo_read as todo_read,
    )
    from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
        FalkorTodoRepository,
    )

    namespace = "range-todo"
    cutoff_at = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    cutoff = encode_instant(cutoff_at)
    monkeypatch.setattr(todo_read, "encode_instant", lambda _value: cutoff)

    old_uuid = "Todo-A1b2C3d4-E5F6-4A7b-8C9d"
    exact_uuid = "todo-b2C3d4E5-F6A7-4B8c-9D0e"
    young_uuid = "Todo-C3d4E5f6-A7B8-4C9d-8E0f"
    for uuid, created_at in (
        (old_uuid, cutoff_at - timedelta(days=3)),
        (exact_uuid, cutoff_at),
        (young_uuid, cutoff_at + timedelta(days=2)),
    ):
        _seed_todo(repo, uuid, namespace=namespace, created_at=encode_instant(created_at))

    todos = FalkorTodoRepository(repo)
    result = todos.close_stale_todos(older_than_days=30, dry_run=False, namespace=namespace)
    assert result["preview"] == [old_uuid, exact_uuid]
    assert result["preview_count"] == 2
    assert result["closed_count"] == 2

    remaining = {
        str(row["uuid"])
        for row in repo.execute(
            "MATCH (n:Todo) WHERE n.status = 'open' RETURN n.uuid AS uuid"
        )
    }
    assert remaining == {young_uuid}


def test_turn_evidence_cursors_compare_recorded_at_and_turn_id_as_text(repo: Any) -> None:
    """Scalar and scalar-gated counting cursors split equal instants by mixed-case turn_id."""
    from menhir.infrastructure.falkor_backend.misc import FalkorPersonalMemoryRepository
    from menhir.infrastructure.falkor_backend.turn_evidence import (
        FalkorTurnEvidenceRepository,
    )

    namespace = "range-turn-evidence"
    scalar_pv = "perceiver-scalar"
    counting_pv = "perceiver-counting"

    early_at = datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
    mid_at = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    late_at = datetime(2026, 6, 1, 10, 0, tzinfo=UTC)

    early_upper = "Early-Turn-Alpha"
    early_lower = "early-turn-beta"
    mid_first = "mid-turn-A1"
    mid_bound = "mid-turn-B2"
    mid_beyond = "mid-turn-a3"
    late_turn = "Late-Turn-Zed"

    for turn_id, at in (
        (early_upper, early_at),
        (early_lower, early_at),
        (mid_first, mid_at),
        (mid_bound, mid_at),
        (mid_beyond, mid_at),
        (late_turn, late_at),
    ):
        _seed_turn_evidence(repo, turn_id, namespace=namespace, recorded_at=encode_instant(at))

    FalkorPersonalMemoryRepository(repo).advance_scalar_cursor(
        namespace,
        cursor_at=encode_instant(mid_at),
        cursor_uuid=mid_bound,
        perceiver_version=scalar_pv,
        at=encode_instant(late_at),
    )
    _seed_counting_watermark(
        repo,
        namespace,
        cursor_at=encode_instant(early_at),
        cursor_uuid=early_upper,
        perceiver_version=counting_pv,
    )

    turns = FalkorTurnEvidenceRepository(repo)

    scalar_page = turns.load_next_scalar_evidence_batch(
        namespace, perceiver_version=scalar_pv, limit=50
    )
    assert _row_uuids(scalar_page) == [mid_beyond, late_turn]
    assert turns.list_scalar_dirty_evidence_namespaces(
        perceiver_version=scalar_pv, limit=10
    ) == [namespace]

    counting_page = turns.load_next_counting_evidence_batch(
        namespace,
        perceiver_version=counting_pv,
        scalar_perceiver_version=scalar_pv,
        limit=50,
    )
    assert _row_uuids(counting_page) == [early_lower, mid_first, mid_bound]
    assert turns.list_counting_dirty_evidence_namespaces(
        perceiver_version=counting_pv, scalar_perceiver_version=scalar_pv, limit=10
    ) == [namespace]


@pytest.mark.asyncio
async def test_previous_episodes_stop_at_the_reference_time(repo: Any) -> None:
    """Graphiti picks an ingest's context with this call, so a later episode must not appear."""
    from graphiti_core.utils.maintenance.graph_data_operations import retrieve_episodes

    reference = datetime(2026, 12, 10, 12, tzinfo=UTC)
    offsets = {"prev-2": -2, "prev-1": -1, "at-reference": 0, "later-1": 1, "later-2": 2}
    for uuid, days in offsets.items():
        repo.execute(
            """
            CREATE (:Episodic {
                uuid: $uuid, name: $uuid, content: $uuid, source: 'message',
                source_description: 'range test', entity_edges: [],
                valid_at: $at, created_at: $at, group_id: $ns, namespace: $ns
            })
            """,
            params={"uuid": uuid, "at": reference + timedelta(days=days), "ns": "range-previous"},
        )

    driver = repo.graphiti_driver()
    await repo.graphiti_schema_settled()
    episodes = await retrieve_episodes(
        driver, reference, last_n=10, group_ids=["range-previous"]
    )

    assert [episode.uuid for episode in episodes] == ["prev-2", "prev-1", "at-reference"]
