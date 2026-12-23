"""The durable split-suggestion decision store (``split_suggestion_decisions``).

Offline. A real ``SplitSuggestionDecisionStore`` over a ``tmp_path`` database (the telemetry
sidecar is redirected to ``tmp_path`` autouse by conftest). Proves the store holds uuids, a
closed-vocabulary code, an id and timestamps only, is last-write-wins per pair, answers the
"which suggestions did the operator dismiss?" read in chunks, and memoizes its schema init.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

import menhir.infrastructure.split_suggestion_decisions as split_decisions
from menhir.infrastructure.split_suggestion_decisions import (
    SAME_PERSON,
    SplitSuggestionDecisionStore,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path) -> SplitSuggestionDecisionStore:
    return SplitSuggestionDecisionStore(db_path=tmp_path / "decisions.db")


@pytest.fixture(autouse=True)
def _isolate_memo():
    """Snapshot and clear the class-level init memo so each test starts from a clean slate."""
    saved = set(SplitSuggestionDecisionStore._initialized_paths)
    SplitSuggestionDecisionStore._initialized_paths.clear()
    try:
        yield
    finally:
        SplitSuggestionDecisionStore._initialized_paths.clear()
        SplitSuggestionDecisionStore._initialized_paths.update(saved)


def _install_connect_counter(monkeypatch) -> dict:
    """Count ``connect_telemetry_db`` calls as seen from the split-suggestion module."""
    counter = {"n": 0}
    original = split_decisions.connect_telemetry_db

    def counting(db_path, *args, **kwargs):
        counter["n"] += 1
        return original(db_path, *args, **kwargs)

    monkeypatch.setattr(split_decisions, "connect_telemetry_db", counting)
    return counter


# --------------------------------------------------------------------------- round trip

def test_record_then_dismissed_then_clear_round_trip(store) -> None:
    decision_id = store.record("A", "k1")
    assert decision_id
    assert store.dismissed([("A", "k1")]) == {("A", "k1")}
    assert store.clear("A", "k1") is True
    assert store.dismissed([("A", "k1")]) == set()


def test_record_stores_the_same_person_code_and_a_fresh_decision_id(store) -> None:
    decision_id = store.record("A", "k1")
    with sqlite3.connect(store.db_path) as conn:
        row = conn.execute(
            "SELECT decision, decision_id, decided_at FROM split_suggestion_decisions "
            "WHERE entity_uuid = ? AND conflict_key = ?",
            ("A", "k1"),
        ).fetchone()
    assert row is not None
    assert row[0] == SAME_PERSON
    assert row[1] == decision_id
    assert row[2]


def test_dismissed_ignores_pairs_with_no_stored_decision(store) -> None:
    store.record("A", "k1")
    assert store.dismissed([("A", "k1"), ("A", "k2"), ("B", "k1")]) == {("A", "k1")}


def test_dismissed_of_an_empty_iterable_is_empty(store) -> None:
    store.record("A", "k1")
    assert store.dismissed([]) == set()


def test_dismissed_accepts_an_iterator(store) -> None:
    store.record("A", "k1")
    pairs = iter([("A", "k1"), ("B", "k2")])
    assert store.dismissed(pairs) == {("A", "k1")}


# --------------------------------------------------------------------------- upsert

def test_second_record_replaces_the_first_and_issues_a_new_decision_id(store) -> None:
    first = store.record("A", "k1")
    second = store.record("A", "k1")
    assert second != first
    with sqlite3.connect(store.db_path) as conn:
        rows = conn.execute(
            "SELECT decision_id FROM split_suggestion_decisions "
            "WHERE entity_uuid = ? AND conflict_key = ?",
            ("A", "k1"),
        ).fetchall()
    assert [r[0] for r in rows] == [second]
    assert store.dismissed([("A", "k1")]) == {("A", "k1")}


def test_the_same_conflict_key_under_two_entities_is_two_rows(store) -> None:
    store.record("A", "k1")
    store.record("B", "k1")
    assert store.clear("A", "k1") is True
    assert store.dismissed([("A", "k1"), ("B", "k1")]) == {("B", "k1")}


# --------------------------------------------------------------------------- clear

def test_clear_of_an_absent_pair_returns_false(store) -> None:
    assert store.clear("A", "k1") is False
    store.record("A", "k1")
    assert store.clear("A", "k1") is True
    assert store.clear("A", "k1") is False


def test_clear_removes_only_the_named_pair(store) -> None:
    store.record("A", "k1")
    store.record("A", "k2")
    assert store.clear("A", "k1") is True
    assert store.dismissed([("A", "k1"), ("A", "k2")]) == {("A", "k2")}


# --------------------------------------------------------------------------- chunking

def test_dismissed_reads_more_pairs_than_one_chunk(store) -> None:
    """A suggestion list longer than the bind-parameter chunk must still be answered."""
    total = split_decisions._SPLIT_PARAM_CHUNK * 3 + 7
    stored = [(f"e{i}", f"k{i}") for i in range(0, total, 2)]
    for entity_uuid, conflict_key in stored:
        store.record(entity_uuid, conflict_key)
    asked = [(f"e{i}", f"k{i}") for i in range(total)]
    assert store.dismissed(asked) == set(stored)


def test_dismissed_chunking_does_not_leak_other_conflict_keys(store) -> None:
    total = split_decisions._SPLIT_PARAM_CHUNK * 2 + 5
    for i in range(total):
        store.record(f"e{i}", "k1")
    asked = [(f"e{i}", "k2") for i in range(total)]
    assert store.dismissed(asked) == set()


# --------------------------------------------------------------------------- persistence

def test_decisions_persist_across_reopen(tmp_path) -> None:
    db = tmp_path / "reopen.db"
    first = SplitSuggestionDecisionStore(db_path=db)
    decision_id = first.record("A", "k1")
    # A fresh store object against the same file (and a cleared memo, so the DDL re-runs).
    SplitSuggestionDecisionStore._initialized_paths.clear()
    reopened = SplitSuggestionDecisionStore(db_path=db)
    assert reopened.dismissed([("A", "k1")]) == {("A", "k1")}
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT decision_id FROM split_suggestion_decisions "
            "WHERE entity_uuid = ? AND conflict_key = ?",
            ("A", "k1"),
        ).fetchone()
    assert row is not None and row[0] == decision_id


# --------------------------------------------------------------------------- schema

def test_table_holds_only_uuids_code_ids_and_timestamps(store) -> None:
    store.record("A", "k1")
    with sqlite3.connect(store.db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(split_suggestion_decisions)")}
    assert cols == {"entity_uuid", "conflict_key", "decision", "decision_id", "decided_at"}
    # No free-text column exists to hold a name or a reason.
    assert not ({"name", "reason", "context", "text"} & cols)


def test_the_primary_key_is_the_entity_and_conflict_key_pair(store) -> None:
    store.record("A", "k1")
    with sqlite3.connect(store.db_path) as conn:
        pk = [
            r[1]
            for r in sorted(
                (r for r in conn.execute("PRAGMA table_info(split_suggestion_decisions)") if r[5]),
                key=lambda r: r[5],
            )
        ]
    assert pk == ["entity_uuid", "conflict_key"]


# --------------------------------------------------------------------------- init behaviours

def test_schema_init_runs_once_for_same_path(tmp_path, monkeypatch) -> None:
    counter = _install_connect_counter(monkeypatch)
    db = tmp_path / "split.db"
    for _ in range(5):
        SplitSuggestionDecisionStore(db_path=db)._ensure_ready()
    # One DDL connect for the whole run; the other four constructions hit the memo.
    assert counter["n"] == 1


def test_different_paths_each_initialize(tmp_path, monkeypatch) -> None:
    counter = _install_connect_counter(monkeypatch)
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    SplitSuggestionDecisionStore(db_path=db_a)._ensure_ready()
    SplitSuggestionDecisionStore(db_path=db_b)._ensure_ready()
    SplitSuggestionDecisionStore(db_path=db_a)._ensure_ready()  # memoized; no third connect
    assert counter["n"] == 2
    # Both paths remain independently usable.
    SplitSuggestionDecisionStore(db_path=db_a).record("A", "k1")
    SplitSuggestionDecisionStore(db_path=db_b).record("B", "k2")
    assert SplitSuggestionDecisionStore(db_path=db_a).dismissed([("A", "k1"), ("B", "k2")]) == {
        ("A", "k1")
    }


def test_explicit_path_targets_that_path(tmp_path) -> None:
    # `isolated_telemetry_db` (autouse) redirects MENHIR_MCP_TELEMETRY_DB to a temp DB, so the
    # default resolves to a different path than the explicit one we write to below.
    explicit = tmp_path / "explicit.db"
    SplitSuggestionDecisionStore(db_path=explicit).record("A", "k1")
    assert SplitSuggestionDecisionStore(db_path=explicit).dismissed([("A", "k1")]) == {("A", "k1")}
    # The default path must NOT contain the row written to the explicit path.
    assert SplitSuggestionDecisionStore().dismissed([("A", "k1")]) == set()


def test_thread_safety_initializes_once(tmp_path, monkeypatch) -> None:
    counter = _install_connect_counter(monkeypatch)
    db = tmp_path / "threaded.db"

    def init() -> None:
        SplitSuggestionDecisionStore(db_path=db)._ensure_ready()

    threads = [threading.Thread(target=init) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # The class-level lock serialises the first run so the DDL connect happens exactly once.
    assert counter["n"] == 1
    # Still usable after concurrent initialization.
    SplitSuggestionDecisionStore(db_path=db).record("A", "k1")
    assert SplitSuggestionDecisionStore(db_path=db).dismissed([("A", "k1")]) == {("A", "k1")}


def test_ensure_ready_is_a_public_wrapper(store) -> None:
    store.ensure_ready()
    store.record("A", "k1")
    assert store.dismissed([("A", "k1")]) == {("A", "k1")}
