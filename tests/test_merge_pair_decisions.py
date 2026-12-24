"""The durable pair-decision store (``merge_pair_decisions``).

Offline. A real ``MergePairDecisionStore`` over a ``tmp_path`` database (the telemetry sidecar is
redirected to ``tmp_path`` autouse by conftest). Proves the store holds uuids/enum/ids/timestamps
only (I6), is last-write-wins per order-independent pair, and answers the lineage question (I3).
"""

from __future__ import annotations

import sqlite3

import pytest

from menhir.infrastructure.merge_pair_decisions import (
    APPROVED,
    KEEP_SEPARATE,
    MergePairDecisionStore,
)
from menhir.services.merge_coordinator import pair_key

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path) -> MergePairDecisionStore:
    return MergePairDecisionStore(db_path=tmp_path / "decisions.db")


def test_record_returns_a_fresh_decision_id_and_get_reads_it_back(store) -> None:
    decision_id = store.record("A", "B", KEEP_SEPARATE)
    assert decision_id
    row = store.get("A", "B")
    assert row is not None
    assert row["decision"] == KEEP_SEPARATE
    assert row["decision_id"] == decision_id
    assert row["pair_key"] == pair_key("A", "B")


def test_pair_key_is_order_independent(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    # (B, A) addresses the SAME row.
    assert store.get("B", "A")["decision"] == KEEP_SEPARATE
    assert store.get("A", "B")["pair_key"] == store.get("B", "A")["pair_key"]


def test_last_write_wins_per_pair_and_issues_a_new_decision_id(store) -> None:
    first = store.record("A", "B", KEEP_SEPARATE)
    second = store.record("A", "B", APPROVED)
    assert second != first
    row = store.get("A", "B")
    assert row["decision"] == APPROVED and row["decision_id"] == second


def test_get_returns_none_for_an_unknown_pair(store) -> None:
    assert store.get("X", "Y") is None


def test_clear_removes_only_the_direct_pair(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    store.record("A", "C", KEEP_SEPARATE)
    assert store.clear("A", "B") is True
    assert store.get("A", "B") is None
    assert store.get("A", "C") is not None
    assert store.clear("A", "B") is False


# --------------------------------------------------------------------------- lineage read (I3)

def test_kept_separate_between_finds_a_cross_lineage_row(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    # survivor tree {A}, absorbed tree {X, B}: the (A, B) row crosses.
    hits = store.kept_separate_between(["A"], ["X", "B"])
    assert [h["pair_key"] for h in hits] == [pair_key("A", "B")]


def test_kept_separate_between_is_direction_independent(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    assert store.kept_separate_between(["A"], ["B"])
    assert store.kept_separate_between(["B"], ["A"])
    assert store.kept_separate_between(["X", "A"], ["B"])
    assert store.kept_separate_between(["A"], ["B", "Y"])


def test_kept_separate_between_ignores_approved_and_same_side_rows(store) -> None:
    store.record("A", "B", APPROVED)
    store.record("C", "D", KEEP_SEPARATE)
    # approved is not a keep_separate; C and D both sit inside the LEFT side, so neither crosses.
    assert store.kept_separate_between(["A", "C", "D"], ["B"]) == []


def test_kept_separate_between_handles_a_long_lineage_beyond_the_parameter_limit(store) -> None:
    """A deep chain must not exceed SQLite's bind-parameter ceiling (chunked SQL)."""
    store.record("A", "B", KEEP_SEPARATE)
    left = ["A"] + [f"l{i}" for i in range(1500)]
    right = ["B"] + [f"r{i}" for i in range(1500)]
    hits = store.kept_separate_between(left, right)
    assert [h["pair_key"] for h in hits] == [pair_key("A", "B")]


def test_kept_separate_between_empty_side_is_no_hit(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    assert store.kept_separate_between([], ["A", "B"]) == []


def test_kept_separate_pairs_reads_only_the_named_keys(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    store.record("C", "D", KEEP_SEPARATE)
    store.record("E", "F", APPROVED)
    keys = [pair_key("A", "B"), pair_key("C", "D"), pair_key("E", "F"), pair_key("G", "H")]
    got = {r["pair_key"] for r in store.kept_separate_pairs(keys)}
    assert got == {pair_key("A", "B"), pair_key("C", "D")}


# --------------------------------------------------------------------------- schema (I6)

def test_table_holds_only_uuids_enum_ids_and_timestamps(store) -> None:
    store.record("A", "B", KEEP_SEPARATE)
    with sqlite3.connect(store.db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(merge_pair_decisions)")}
    assert cols == {"pair_key", "uuid_a", "uuid_b", "decision", "decision_id", "decided_at"}
    # No free-text column exists to hold a name or a reason.
    assert not ({"name", "reason", "context", "text"} & cols)


def test_both_uuid_columns_are_indexed(store) -> None:
    store._ensure_ready()
    with sqlite3.connect(store.db_path) as conn:
        indexed = {r[1] for r in conn.execute("PRAGMA index_list(merge_pair_decisions)")}
    # Two named indexes exist (names are stable).
    assert {"idx_merge_pair_decisions_a", "idx_merge_pair_decisions_b"} <= indexed
