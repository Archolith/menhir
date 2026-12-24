"""The paged and exact pending_actions reads used by the merge-proposal inbox.

``fetch_pending_page`` is a keyset read (stable ``created_at, node_uuid`` order) so a caller can
page past a permanent backlog; ``fetch_pair_actions`` is an exact ``(node_uuid, action, source_uuid)``
lookup so one pair is never hidden behind a scan cap. Offline over a redirected telemetry DB.
"""

from __future__ import annotations

import sqlite3

import pytest

from menhir.infrastructure.pending_actions import PendingActionStore

pytestmark = pytest.mark.unit


def _store(tmp_path) -> PendingActionStore:
    PendingActionStore._initialized_paths.clear()
    return PendingActionStore(db_path=tmp_path / "t.db")


def _insert_raw(store: PendingActionStore, rows: list[tuple[str, str, str, str]]) -> None:
    """Insert ``(node_uuid, source_uuid, created_at, action)`` rows directly, for fixed order."""
    store._ensure_ready()
    with sqlite3.connect(store.db_path) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO pending_actions "
            "(node_uuid, action, context, source_uuid, attempts, created_at) "
            "VALUES (?, ?, NULL, ?, 0, ?)",
            [(node, action, source, created) for node, source, created, action in rows],
        )
        conn.commit()


_ACTION = "merge_proposal"


def test_page_returns_rows_in_stable_order(tmp_path) -> None:
    s = _store(tmp_path)
    _insert_raw(s, [
        ("n-b", "s-b", "2026-01-01T00:00:00Z", _ACTION),
        ("n-a", "s-a", "2026-01-01T00:00:00Z", _ACTION),  # same created_at, lower uuid
        ("n-c", "s-c", "2026-01-02T00:00:00Z", _ACTION),
    ])

    rows = s.fetch_pending_page(_ACTION, limit=10)

    assert [r["node_uuid"] for r in rows] == ["n-a", "n-b", "n-c"]


def test_page_cursor_never_skips_or_repeats(tmp_path) -> None:
    s = _store(tmp_path)
    _insert_raw(s, [
        (f"n-{i}", f"s-{i}", "2026-01-01T00:00:00Z", _ACTION) for i in range(5)
    ])

    page1 = s.fetch_pending_page(_ACTION, limit=2)
    assert [r["node_uuid"] for r in page1] == ["n-0", "n-1"]
    cursor = (page1[-1]["created_at"], page1[-1]["node_uuid"])
    page2 = s.fetch_pending_page(_ACTION, after=cursor, limit=2)
    assert [r["node_uuid"] for r in page2] == ["n-2", "n-3"]
    cursor = (page2[-1]["created_at"], page2[-1]["node_uuid"])
    page3 = s.fetch_pending_page(_ACTION, after=cursor, limit=2)
    assert [r["node_uuid"] for r in page3] == ["n-4"]

    seen = [r["node_uuid"] for r in page1 + page2 + page3]
    assert seen == [f"n-{i}" for i in range(5)], "no skips and no repeats across pages"


def test_page_filters_by_action(tmp_path) -> None:
    s = _store(tmp_path)
    _insert_raw(s, [
        ("n-1", "s-1", "2026-01-01T00:00:00Z", _ACTION),
        ("n-2", "s-2", "2026-01-01T00:00:00Z", "compress"),
    ])

    rows = s.fetch_pending_page(_ACTION, limit=10)

    assert [r["node_uuid"] for r in rows] == ["n-1"]


def test_page_hides_rows_at_the_attempt_cap(tmp_path) -> None:
    s = _store(tmp_path)
    for _ in range(11):
        s.upsert("n-1", _ACTION)  # attempts climbs past the default max_attempts of 10
    _insert_raw(s, [("n-ok", "s-ok", "2026-01-01T00:00:00Z", _ACTION)])

    rows = s.fetch_pending_page(_ACTION, limit=10)

    assert [r["node_uuid"] for r in rows] == ["n-ok"]


def test_pair_lookup_matches_exactly(tmp_path) -> None:
    s = _store(tmp_path)
    s.record_proposals(_ACTION, [("abs", "surv", "{}")])

    assert s.fetch_pair_actions("abs", _ACTION, "surv")
    # The other direction does not match the stored (node, source) sense.
    assert s.fetch_pair_actions("surv", _ACTION, "abs") == []


def test_pair_lookup_is_not_capped_by_attempts(tmp_path) -> None:
    """Unlike ``fetch_pending``, the exact pair read does not hide a high-attempt row."""
    s = _store(tmp_path)
    for _ in range(11):
        s.upsert("abs", _ACTION)
    s._ensure_ready()
    with sqlite3.connect(s.db_path) as conn:
        conn.execute(
            "UPDATE pending_actions SET source_uuid = 'surv' WHERE node_uuid = 'abs'"
        )
        conn.commit()

    assert s.fetch_pair_actions("abs", _ACTION, "surv")
