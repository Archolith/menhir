"""Unit tests for the one-time unmatched-history clear (#895 PR 3, unit 2).

Every test builds a real SQLite sidecar from the real stores and drives the clear against a
fake graph whose uuid sets the test controls. A distinctive canary stands in for memory text:
it must be gone from a row the clear decided about, and byte-for-byte present in every row the
clear had to keep.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure import graph_operations_prepare
from menhir.infrastructure import unmatched_history as uh
from menhir.infrastructure.departed_subjects_backfill import (
    DECAY_DELETE,
    ENTITY_DELETE,
    ENTITY_MERGE,
    ENTITY_SPLIT,
    ENTITY_SPLIT_UNDO,
)
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry import McpTelemetryStore
from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    NON_CONTENT_COLUMNS,
)
from menhir.services import unmatched_history_clear as clear

pytestmark = pytest.mark.unit

CANARY = "CANARY-unmatched-history-text-9f3a"

#: A live item the seeded history names: what tells the clear this is the history's own graph.
ANCHOR = "0b8f6c1e-3d52-4a7b-9c10-5e2f7a4d8b36"

_ENTITY_UNMERGE = "ENTITY_UNMERGE"

#: ``table -> (key predicate, content columns)`` for the row a test planted.
_CONTENT_QUERY: dict[str, tuple[str, tuple[str, ...]]] = {
    "memory_revisions": ("node_uuid = ?", ("old_value", "new_value")),
    "lifecycle_actions": ("node_uuid = ?", ("notes",)),
    "pending_actions": ("node_uuid = ?", ("context", "failure_reason")),
    "failure_events": ("episode_uuid = ?", ("details_json", "error")),
    "episode_task_events": ("episode_uuid = ?", ("details_json",)),
    "lifecycle_events": ("episode_uuid = ?", ("details_json",)),
    "llm_usage_events": ("episode_uuid = ?", ("provider_usage_json", "error")),
    "graph_operations": (
        "op_id IN (SELECT op_id FROM graph_operation_subjects WHERE subject_uuid = ?)",
        ("before_snapshot_json", "last_error"),
    ),
}


# --------------------------------------------------------------------------- fixtures


class FakeGraph:
    """A graph whose answers the test controls: three uuid sets and an oldest instant."""

    def __init__(self) -> None:
        self.live_nodes: set[str] = {ANCHOR}
        self.live_relationships: set[str] = set()
        self.reserved: set[str] = set()
        self.oldest: str | None = _ago(days=10)
        self.identity: tuple[str, str | None] | None = ("neo4j", "store-1")
        self.calls: list[str] = []
        self.fail_on_call: int | None = None
        self.none_on_call: int | None = None
        #: Runs while the graph answers about a page; not for the check on the first call that
        #: this is the right graph, and not for a page that names the anchor alone.
        self.on_call: Callable[[str], None] | None = None
        self._node_calls = 0

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        # Deliberately may return None for one test: the clear must refuse that answer.
        return self._ask("live_node_uuids", uuids, self.live_nodes)

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        return self._ask("live_relationship_uuids", uuids, self.live_relationships)

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        return self._ask("reserved_episode_uuids_among", uuids, self.reserved)

    def oldest_item_created_at(self) -> str | None:
        self.calls.append("oldest_item_created_at")
        return self.oldest

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        self.calls.append("snapshot_store_identity")
        return self.identity

    def _ask(self, name: str, uuids: list[str], live: set[str]) -> set[str]:
        self.calls.append(name)
        if name == "live_node_uuids":
            self._node_calls += 1
            about_a_page = self._node_calls > 1 and set(uuids) != {ANCHOR}
            if self.on_call is not None and about_a_page:
                self.on_call(name)
            if self.fail_on_call == self._node_calls:
                raise RuntimeError("graph unavailable")
            if self.none_on_call == self._node_calls:
                return None
        return {item for item in uuids if item in live}


@pytest.fixture
def new_db(tmp_path: Path) -> Path:
    """A real sidecar: every store that owns a source table has created its own schema."""
    path = tmp_path / "telemetry.db"
    GraphOperationsJournal(db_path=path)._ensure_ready()
    McpTelemetryStore(db_path=path)._ensure_ready()
    PendingActionStore(db_path=path)._ensure_ready()
    ErasureSubjectStore(db_path=path).ensure_ready()
    return path


@pytest.fixture
def db(new_db: Path) -> Path:
    """A sidecar whose clear was claimed over a day ago and whose history names ``ANCHOR``."""
    _seed(new_db, "memory_revisions", ANCHOR)
    _claim(new_db, hours_ago=25)
    return new_db


@pytest.fixture
def graph() -> FakeGraph:
    return FakeGraph()


# --------------------------------------------------------------------------- helpers


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ago(**kwargs: float) -> str:
    return (_now() - timedelta(**kwargs)).isoformat()


def _soon(**kwargs: float) -> str:
    return (_now() + timedelta(**kwargs)).isoformat()


def _uuid() -> str:
    return str(uuid.uuid4())


def _write(db: Path, sql: str, params: Sequence[object] = ()) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(sql, list(params))
        conn.commit()
    finally:
        conn.close()


def _rows(db: Path, sql: str, params: Sequence[object] = ()) -> list[tuple]:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, list(params)).fetchall()
    finally:
        conn.close()


def _scalar(db: Path, sql: str, params: Sequence[object] = ()) -> object:
    rows = _rows(db, sql, params)
    return rows[0][0] if rows else None


def _run(db: Path, graph: FakeGraph, *, batch_size: int = 500) -> str:
    return clear.run_unmatched_history_clear(
        graph, db, stop=threading.Event(), batch_size=batch_size
    )


def _done_at(db: Path) -> object:
    if _scalar(
        db,
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("unmatched_history_clear",),
    ) is None:
        return None
    return _scalar(db, "SELECT done_at FROM unmatched_history_clear WHERE id = 1")


def _ensure_state_table(db: Path) -> None:
    conn = sqlite3.connect(db)
    try:
        uh.ensure_schema(conn)
        conn.commit()
    finally:
        conn.close()


def _claim(db: Path, *, hours_ago: float) -> None:
    """The state row an earlier start left, with the cutoff that start would have chosen."""
    _ensure_state_table(db)
    _write(
        db,
        "INSERT OR REPLACE INTO unmatched_history_clear (id, started_at, cutoff) "
        "VALUES (1, ?, ?)",
        (_ago(hours=hours_ago), _ago(hours=hours_ago + 1)),
    )


def _stores(db: Path) -> set[str]:
    return {
        str(row[0])
        for row in _rows(db, "SELECT store_identity FROM unmatched_history_clear_stores")
    }


def _seed(db: Path, table: str, key: str, *, when: str | None = None) -> None:
    """One row of ``table`` naming ``key``, with the canary in every handled content column."""
    moment = when if when is not None else _ago(days=2)
    if table == "memory_revisions":
        _write(
            db,
            "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, "
            "new_value, changed_by) VALUES (?, ?, 'content', ?, ?, 'ingest')",
            (moment, key, CANARY, CANARY),
        )
    elif table == "lifecycle_actions":
        _write(
            db,
            "INSERT INTO lifecycle_actions (recorded_at, action, node_uuid, trigger, notes) "
            "VALUES (?, 'compress', ?, 'manual', ?)",
            (moment, key, CANARY),
        )
    elif table == "pending_actions":
        _write(
            db,
            "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, "
            "failure_reason, created_at) VALUES (?, 'compress', ?, NULL, ?, ?)",
            (key, CANARY, CANARY, moment),
        )
    elif table == "failure_events":
        _write(
            db,
            "INSERT INTO failure_events (recorded_at, operation, episode_uuid, error, "
            "details_json) VALUES (?, 'recall', ?, ?, ?)",
            (moment, key, CANARY, CANARY),
        )
    elif table == "episode_task_events":
        _write(
            db,
            "INSERT INTO episode_task_events (recorded_at, episode_uuid, phase, details_json) "
            "VALUES (?, ?, 'extract', ?)",
            (moment, key, CANARY),
        )
    elif table == "lifecycle_events":
        _write(
            db,
            "INSERT INTO lifecycle_events (recorded_at, phase, event, status, episode_uuid, "
            "details_json) VALUES (?, 'lifecycle', 'ev', 'ok', ?, ?)",
            (moment, key, CANARY),
        )
    elif table == "llm_usage_events":
        _write(
            db,
            "INSERT INTO llm_usage_events (call_id, recorded_at, episode_uuid, kind, status, "
            "provider_usage_json, error) VALUES (?, ?, ?, 'chat', 'ok', ?, ?)",
            (f"call-{_uuid()}", moment, key, CANARY, CANARY),
        )
    elif table == "graph_operations":
        _seed_operation(
            db,
            f"op-{_uuid()}",
            ENTITY_DELETE,
            state="COMMITTED",
            subjects=(key,),
            when=moment,
        )
    else:  # pragma: no cover - the parametrisation names only declared tables
        raise AssertionError(table)


def _seed_operation(
    db: Path,
    op_id: str,
    kind: str,
    *,
    state: str,
    subjects: Sequence[str] = (),
    target: str | None = None,
    when: str | None = None,
    canary: str = CANARY,
) -> None:
    moment = when if when is not None else _ago(days=2)
    _write(
        db,
        "INSERT INTO graph_operations (op_id, operation_kind, target_uuid, request_json, "
        "before_snapshot_json, state, created_at, updated_at, last_error) "
        "VALUES (?, ?, ?, '{}', ?, ?, ?, ?, ?)",
        (op_id, kind, target, canary, state, moment, moment, canary),
    )
    for subject in subjects:
        _write(
            db,
            "INSERT INTO graph_operation_subjects (op_id, subject_uuid) VALUES (?, ?)",
            (op_id, subject),
        )


def _content(db: Path, table: str, key: str) -> tuple[object, ...]:
    """The planted row's content columns; the row itself must still exist."""
    where, columns = _CONTENT_QUERY[table]
    rows = _rows(db, f"SELECT {', '.join(columns)} FROM {table} WHERE {where}", (key,))
    assert len(rows) == 1, f"{table} should still hold its one row"
    return rows[0]


def _is_blank(value: object) -> bool:
    return value is None or value == ERASED_MARKER


def _keeps_its_text(db: Path, table: str, key: str) -> bool:
    return any(not _is_blank(value) and CANARY in str(value) for value in _content(db, table, key))


def _arrange_kept(db: Path, graph: FakeGraph, kind: str, uuid_text: str) -> None:
    """Make ``uuid_text`` a row the clear must keep, by the named source."""
    if kind == "live_node":
        graph.live_nodes.add(uuid_text)
    elif kind == "live_relationship":
        graph.live_relationships.add(uuid_text)
    elif kind == "reserved_twin":
        graph.reserved.add(uuid_text)
    elif kind == "departed":
        _write(
            db,
            "INSERT INTO departed_subjects (subject_uuid, namespace, kind, recorded_at) "
            "VALUES (?, 'ns-a', 'node', ?)",
            (uuid_text, _ago(days=1)),
        )
    elif kind == "erasure_subject":
        _write(
            db,
            "INSERT INTO erasure_subjects (op_id, subject_type, subject_value, recorded_at, "
            "purged_at) VALUES ('op-erase', 'NODE_UUID', ?, ?, NULL)",
            (uuid_text, _ago(days=1)),
        )
    elif kind == "prepared_journal_subject":
        op_id = f"op-open-{_uuid()}"
        _seed_operation(db, op_id, ENTITY_MERGE, state="PREPARED")
        _write(
            db,
            "INSERT INTO graph_operation_subjects (op_id, subject_uuid) VALUES (?, ?)",
            (op_id, uuid_text),
        )
    else:  # pragma: no cover - the parametrisation names only these kinds
        raise AssertionError(kind)


# --------------------------------------------------------------- what keeps a row


@pytest.mark.parametrize(
    "keep_kind",
    [
        "live_node",
        "live_relationship",
        "reserved_twin",
        "departed",
        "erasure_subject",
        "prepared_journal_subject",
    ],
)
def test_each_recorded_source_keeps_its_text_and_a_dead_uuid_beside_it_is_cleared(
    db: Path, graph: FakeGraph, keep_kind: str
) -> None:
    kept, dead = _uuid(), _uuid()
    _arrange_kept(db, graph, keep_kind, kept)
    _seed(db, "memory_revisions", kept)
    _seed(db, "memory_revisions", dead)

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", kept), keep_kind
    assert all(_is_blank(value) for value in _content(db, "memory_revisions", dead))


@pytest.mark.parametrize("table", sorted(_CONTENT_QUERY))
def test_every_handled_table_and_column_clears_for_a_dead_uuid(
    db: Path, graph: FakeGraph, table: str
) -> None:
    dead = _uuid()
    _seed(db, table, dead)

    assert _run(db, graph) == "done"

    row = _content(db, table, dead)
    assert all(_is_blank(value) for value in row), row
    if table == "failure_events":
        # ``error`` is NOT NULL, so blanking it writes the marker rather than NULL.
        assert row[1] == ERASED_MARKER


def test_non_uuid_and_null_keys_keep_their_text(db: Path, graph: FakeGraph) -> None:
    _seed(db, "memory_revisions", "__non_episode__")
    _seed(db, "memory_revisions", "pre-cf29")
    _write(
        db,
        "INSERT INTO memory_revisions (recorded_at, node_uuid, field, old_value, new_value, "
        "changed_by) VALUES (?, CAST(X'FF' AS TEXT), 'content', ?, ?, 'ingest')",
        (_ago(days=2), CANARY, CANARY),
    )
    _write(
        db,
        "INSERT INTO failure_events (recorded_at, operation, episode_uuid, error, "
        "details_json) VALUES (?, 'recall', NULL, ?, ?)",
        (_ago(days=2), CANARY, CANARY),
    )
    _seed(db, "lifecycle_events", "rq-999")
    _write(
        db,
        "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, failure_reason, "
        "created_at) VALUES (?, 'compress', ?, '', ?, ?)",
        (_uuid(), CANARY, CANARY, _ago(days=2)),
    )
    dead = _uuid()
    _write(
        db,
        "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, failure_reason, "
        "created_at) VALUES (?, 'compress', ?, 'cap-1234', ?, ?)",
        (dead, CANARY, CANARY, _ago(days=2)),
    )
    null_source = _uuid()
    _write(
        db,
        "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, failure_reason, "
        "created_at) VALUES (?, 'rehydrate', ?, NULL, ?, ?)",
        (null_source, CANARY, CANARY, _ago(days=2)),
    )
    control = _uuid()
    _seed(db, "lifecycle_actions", control)

    assert _run(db, graph) == "done"

    kept_texts = _rows(
        db, "SELECT old_value FROM memory_revisions WHERE node_uuid IN "
        "('__non_episode__', 'pre-cf29')"
    )
    assert [row[0] for row in kept_texts] == [CANARY, CANARY]
    assert _scalar(
        db, "SELECT old_value FROM memory_revisions WHERE node_uuid = CAST(X'FF' AS TEXT)"
    ) == CANARY
    # The lineage trigger rewrites a NULL episode_uuid to the non-episode sentinel, which is not
    # a uuid either, and redacts the error at insert, so the clear leaves the row as stored.
    assert _rows(db, "SELECT episode_uuid, error FROM failure_events") == [
        ("__non_episode__", "[redacted]")
    ]
    assert _scalar(
        db, "SELECT details_json FROM lifecycle_events WHERE episode_uuid = 'rq-999'"
    ) == CANARY
    assert _scalar(db, "SELECT context FROM pending_actions WHERE source_uuid = ''") == CANARY
    assert (
        _scalar(db, "SELECT context FROM pending_actions WHERE source_uuid = 'cap-1234'")
        == CANARY
    )
    # A NULL source_uuid is not a key at all, so that row is decided on its node alone.
    assert all(_is_blank(value) for value in _content(db, "pending_actions", null_source))
    assert all(_is_blank(value) for value in _content(db, "lifecycle_actions", control))


def test_a_row_naming_one_live_and_one_dead_item_is_kept(db: Path, graph: FakeGraph) -> None:
    live, dead = _uuid(), _uuid()
    graph.live_nodes.add(live)
    _write(
        db,
        "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, "
        "failure_reason, created_at) VALUES (?, 'rehydrate', ?, ?, ?, ?)",
        (dead, CANARY, live, CANARY, _ago(days=2)),
    )
    op_id = f"op-{_uuid()}"
    _seed_operation(db, op_id, ENTITY_DELETE, state="COMMITTED", subjects=(dead, live))

    assert _run(db, graph) == "done"

    assert _scalar(
        db, "SELECT context FROM pending_actions WHERE node_uuid = ?", (dead,)
    ) == CANARY
    assert _scalar(
        db, "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?", (op_id,)
    ) == CANARY


def test_a_journal_row_without_subjects_with_another_state_or_kind_is_kept(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    no_subjects = f"op-nosub-{_uuid()}"
    needs_review = f"op-review-{_uuid()}"
    prepared = f"op-prepared-{_uuid()}"
    merged = f"op-merge-{_uuid()}"
    _seed_operation(db, no_subjects, ENTITY_DELETE, state="COMMITTED")
    _seed_operation(db, needs_review, ENTITY_DELETE, state="NEEDS_REVIEW", subjects=(dead,))
    _seed_operation(db, prepared, DECAY_DELETE, state="PREPARED", subjects=(dead,))
    _seed_operation(db, merged, ENTITY_MERGE, state="COMMITTED", subjects=(dead,))
    # Its own uuid, so the open PREPARED row above cannot be what keeps it.
    control = f"op-delete-{_uuid()}"
    _seed_operation(db, control, ENTITY_DELETE, state="COMMITTED", subjects=(_uuid(),))

    assert _run(db, graph) == "done"

    for op_id in (no_subjects, needs_review, prepared, merged):
        assert _scalar(
            db, "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?", (op_id,)
        ) == CANARY, op_id
    assert _scalar(
        db, "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?", (control,)
    ) is None


def test_undo_data_is_untouched_byte_for_byte(db: Path, graph: FakeGraph) -> None:
    dead = _uuid()
    snapshot = json.dumps({"canary": CANARY, "uuid": dead})
    _write(
        db,
        "INSERT INTO merge_audit (recorded_at, survivor_uuid, absorbed_uuid, similarity, "
        "snapshot_json, survivor_namespace, absorbed_namespace) VALUES (?, ?, ?, 0.9, ?, ?, ?)",
        (_ago(days=2), _uuid(), dead, snapshot, "ns-survivor", "ns-absorbed"),
    )
    ops = {
        kind: f"op-{kind}-{_uuid()}"
        for kind in (ENTITY_MERGE, ENTITY_SPLIT, ENTITY_SPLIT_UNDO, _ENTITY_UNMERGE)
    }
    for kind, op_id in ops.items():
        _seed_operation(
            db, op_id, kind, state="COMMITTED", subjects=(dead,), canary=snapshot
        )

    assert _run(db, graph) == "done"

    assert _scalar(db, "SELECT snapshot_json FROM merge_audit") == snapshot
    for op_id in ops.values():
        assert _scalar(
            db, "SELECT before_snapshot_json FROM graph_operations WHERE op_id = ?", (op_id,)
        ) == snapshot


# --------------------------------------------------------------- boundaries


def test_an_empty_graph_clears_nothing_and_stays_due(db: Path, graph: FakeGraph) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.oldest = None

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


def test_a_new_install_finishes_at_once(new_db: Path, graph: FakeGraph) -> None:
    """With no row that could ever be due, an empty graph must not keep the clear waiting."""
    db = new_db
    graph.oldest = None
    fresh = _uuid()
    _seed(db, "memory_revisions", fresh, when=_now().isoformat())

    assert _run(db, graph) == "done"

    assert _done_at(db) is not None
    assert _keeps_its_text(db, "memory_revisions", fresh)
    assert _run(db, graph) == "already_done"


def test_a_store_swapped_during_the_graph_answer_clears_nothing(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)

    def _swap(_name: str) -> None:
        graph.identity = ("neo4j", "store-2")

    graph.on_call = _swap

    assert _run(db, graph) == "failed"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


@pytest.mark.parametrize("respell", [str.upper, lambda text: text.replace("-", "")])
def test_an_unusually_spelled_uuid_is_kept(
    db: Path, graph: FakeGraph, respell: Callable[[str], str]
) -> None:
    """The graph compares text, so a live item could be missed under another spelling."""
    live = "abcdefab-cdef-4abc-8def-abcdefabcdef"
    graph.live_nodes.add(live)
    _seed(db, "memory_revisions", respell(live))
    dead = _uuid()
    _seed(db, "memory_revisions", dead)

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", respell(live))
    assert not _keeps_its_text(db, "memory_revisions", dead)


def test_a_graph_younger_than_the_row_keeps_it(db: Path, graph: FakeGraph) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.oldest = _ago(minutes=1)

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


def test_the_first_start_only_claims_and_a_start_a_day_later_clears(
    new_db: Path, graph: FakeGraph
) -> None:
    db, dead = new_db, _uuid()
    _seed(db, "memory_revisions", ANCHOR)
    _seed(db, "memory_revisions", dead)

    # Twice: two processes starting together must not count as two starts a day apart.
    assert _run(db, graph) == "not_due"
    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    started, cutoff = _rows(db, "SELECT started_at, cutoff FROM unmatched_history_clear")[0]
    assert datetime.fromisoformat(started) - datetime.fromisoformat(cutoff) == timedelta(hours=1)

    _claim(db, hours_ago=23)
    assert _run(db, graph) == "not_due"
    _claim(db, hours_ago=25)
    assert _run(db, graph) == "done"
    assert not _keeps_its_text(db, "memory_revisions", dead)


def test_a_wrong_graph_that_started_first_never_clears(new_db: Path, graph: FakeGraph) -> None:
    """The review's case: the sidecar is used once with another graph, then with its own."""
    db, dead = new_db, _uuid()
    _seed(db, "memory_revisions", ANCHOR)
    _seed(db, "memory_revisions", dead)
    wrong = FakeGraph()
    wrong.identity = ("neo4j", "wrong-store")
    wrong.live_nodes = set()

    assert _run(db, wrong) == "not_due"
    assert _run(db, graph) == "not_due"
    _claim(db, hours_ago=25)

    for candidate in (wrong, graph):
        assert _run(db, candidate) == "not_due"
    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


def test_a_wrong_graph_alone_never_clears(db: Path, graph: FakeGraph) -> None:
    """No second store ever shows up, but this graph knows none of the history's items."""
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.live_nodes = {_uuid()}

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


def test_an_item_with_a_name_derived_uuid_does_not_prove_the_graph(
    db: Path, graph: FakeGraph
) -> None:
    derived, dead = str(uuid.uuid5(uuid.NAMESPACE_OID, "same-name")), _uuid()
    _seed(db, "memory_revisions", derived)
    _seed(db, "memory_revisions", dead)
    graph.live_nodes = {derived}

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)


def test_a_second_store_seen_during_the_graph_answer_clears_nothing(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.on_call = lambda _name: _write(
        db,
        "INSERT OR IGNORE INTO unmatched_history_clear_stores (store_identity, first_seen_at) "
        "VALUES ('other', ?)",
        (_ago(minutes=0),),
    )

    assert _run(db, graph) == "failed"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


def test_an_unknown_store_identity_clears_nothing_and_is_not_recorded(
    db: Path, graph: FakeGraph
) -> None:
    """Two graphs that both answered "unknown" would otherwise count as the same store."""
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.identity = None

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _rows(db, "SELECT store_identity FROM unmatched_history_clear_stores") == []


def test_a_start_that_is_not_due_still_records_its_store(
    new_db: Path, graph: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a wrong graph whose backfill had not finished would leave no trace."""
    _seed(new_db, "memory_revisions", _uuid())
    _write(new_db, "DELETE FROM departed_subjects_backfill")
    monkeypatch.setattr(graph_operations_prepare, "backfill_departures_once", lambda conn: None)

    assert _run(new_db, graph) == "not_due"

    assert _stores(new_db) == {json.dumps(["neo4j", "store-1"])}


# --------------------------------------------------------------- undo data


def _merge_audit(db: Path, absorbed: str, snapshot: str) -> None:
    _write(
        db,
        "INSERT INTO merge_audit (recorded_at, survivor_uuid, absorbed_uuid, similarity, "
        "snapshot_json, survivor_namespace, absorbed_namespace) "
        "VALUES (?, ?, ?, 0.9, ?, 'ns-a', 'ns-a')",
        (_ago(days=2), _uuid(), absorbed, snapshot),
    )


@pytest.mark.parametrize("snapshot,kept", [("{}", True), (ERASED_MARKER, False), ("", False)])
def test_an_item_an_old_merge_can_bring_back_keeps_its_history(
    db: Path, graph: FakeGraph, snapshot: str, kept: bool
) -> None:
    absorbed = _uuid()
    _merge_audit(db, absorbed, snapshot)
    _seed(db, "memory_revisions", absorbed)

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", absorbed) is kept


@pytest.mark.parametrize("state", ["COMMITTED", "REVERSED"])
@pytest.mark.parametrize("kind", [ENTITY_MERGE, ENTITY_SPLIT])
@pytest.mark.parametrize("snapshot,kept", [("{}", True), (ERASED_MARKER, False)])
def test_an_item_a_journalled_undo_can_bring_back_keeps_its_history(
    db: Path, graph: FakeGraph, kind: str, state: str, snapshot: str, kept: bool
) -> None:
    subject = _uuid()
    _seed_operation(
        db, f"op-{_uuid()}", kind, state=state, subjects=(subject,), canary=snapshot
    )
    _seed(db, "memory_revisions", subject)

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", subject) is kept


def test_an_undo_that_finishes_during_the_graph_answer_keeps_the_history(
    db: Path, graph: FakeGraph
) -> None:
    """The graph said the item was gone, then the undo brought it back and closed its rows."""
    subject, op_id = _uuid(), f"op-{_uuid()}"
    _seed_operation(
        db, op_id, ENTITY_MERGE, state="COMMITTED", subjects=(subject,), canary="{}"
    )
    _seed(db, "memory_revisions", subject)
    graph.on_call = lambda _name: _write(
        db, "UPDATE graph_operations SET state = 'REVERSED' WHERE op_id = ?", (op_id,)
    )

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", subject)


def test_a_missing_backfill_marker_leaves_the_clear_not_due(
    db: Path, graph: FakeGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    _write(db, "DELETE FROM departed_subjects_backfill")
    monkeypatch.setattr(graph_operations_prepare, "backfill_departures_once", lambda conn: None)

    assert _run(db, graph) == "not_due"

    assert _keeps_its_text(db, "memory_revisions", dead)
    assert _done_at(db) is None


@pytest.mark.parametrize("failure", ["raises", "none"])
def test_a_graph_failure_on_page_two_leaves_no_marker_and_the_next_run_finishes(
    db: Path, graph: FakeGraph, failure: str
) -> None:
    dead = [_uuid() for _ in range(3)]
    for uuid_text in dead:
        _seed(db, "memory_revisions", uuid_text)
    # Calls: is this the right graph, the anchor's page, dead[0]'s page, dead[1]'s page.
    if failure == "raises":
        graph.fail_on_call = 4
    else:
        graph.none_on_call = 4

    assert _run(db, graph, batch_size=1) == "failed"

    assert _done_at(db) is None
    assert all(_is_blank(value) for value in _content(db, "memory_revisions", dead[0]))
    assert _keeps_its_text(db, "memory_revisions", dead[2])

    graph.fail_on_call = None
    graph.none_on_call = None
    assert _run(db, graph, batch_size=1) == "done"
    for uuid_text in dead:
        assert all(_is_blank(value) for value in _content(db, "memory_revisions", uuid_text))


def test_an_item_that_departs_during_the_graph_answer_is_kept(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)

    def _record_departure(_name: str) -> None:
        # The item leaves the graph while the clear is asking about it: by the time the write
        # transaction re-reads the sources, a departed_subjects row exists and keeps the row.
        _write(
            db,
            "INSERT INTO departed_subjects (subject_uuid, namespace, kind, recorded_at) "
            "VALUES (?, 'ns-a', 'node', ?)",
            (dead, _ago(days=0)),
        )

    graph.on_call = _record_departure

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", dead)


def test_another_connection_can_write_while_a_graph_call_runs(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    _write(db, "CREATE TABLE other_writer (n INTEGER NOT NULL)")
    written: list[int] = []

    def _write_from_elsewhere(_name: str) -> None:
        other = sqlite3.connect(db, timeout=0.2)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("INSERT INTO other_writer (n) VALUES (1)")
            other.commit()
            written.append(1)
        finally:
            other.close()

    graph.on_call = _write_from_elsewhere

    assert _run(db, graph) == "done"
    assert written == [1]
    assert _scalar(db, "SELECT COUNT(*) FROM other_writer") == 1


def test_the_stop_flag_mid_run_leaves_no_done_marker(db: Path, graph: FakeGraph) -> None:
    dead = [_uuid() for _ in range(3)]
    for uuid_text in dead:
        _seed(db, "memory_revisions", uuid_text)
    stop = threading.Event()
    graph.on_call = lambda _name: stop.set()

    assert clear.run_unmatched_history_clear(graph, db, stop=stop, batch_size=1) == "stopped"

    assert _done_at(db) is None
    for uuid_text in dead:
        assert _keeps_its_text(db, "memory_revisions", uuid_text)


def test_a_second_run_does_nothing_and_makes_no_graph_calls(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    assert _run(db, graph) == "done"

    graph.calls.clear()

    assert _run(db, graph) == "already_done"
    assert graph.calls == []
    assert all(_is_blank(value) for value in _content(db, "memory_revisions", dead))


# --------------------------------------------------------------- times


def test_rows_after_the_cutoff_or_within_the_hour_before_it_are_kept(
    db: Path, graph: FakeGraph
) -> None:
    within_the_hour, after_the_cutoff, old = _uuid(), _uuid(), _uuid()
    # The clear was claimed 25 hours ago, so its cutoff is 26 hours ago.
    _seed(db, "memory_revisions", within_the_hour, when=_ago(hours=25, minutes=30))
    _seed(db, "memory_revisions", after_the_cutoff, when=_soon(hours=1))
    _seed(db, "memory_revisions", old, when=_ago(days=2))

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", within_the_hour)
    assert _keeps_its_text(db, "memory_revisions", after_the_cutoff)
    assert all(_is_blank(value) for value in _content(db, "memory_revisions", old))


def test_a_late_failed_at_keeps_the_pending_action(db: Path, graph: FakeGraph) -> None:
    dead = _uuid()
    _write(
        db,
        "INSERT INTO pending_actions (node_uuid, action, context, source_uuid, "
        "failure_reason, created_at, failed_at) VALUES (?, 'compress', ?, NULL, ?, ?, ?)",
        (dead, CANARY, CANARY, _ago(days=2), _ago(minutes=10)),
    )

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "pending_actions", dead)


def test_a_pending_action_refreshed_during_the_graph_answer_keeps_its_row(
    db: Path, graph: FakeGraph
) -> None:
    dead = _uuid()
    _seed(db, "pending_actions", dead)
    refreshed = "CONTEXT-refreshed-while-the-graph-was-asked"
    failed_at = _ago(days=1)

    def _refresh(_name: str) -> None:
        _write(
            db,
            "UPDATE pending_actions SET context = ?, failed_at = ? WHERE node_uuid = ?",
            (refreshed, failed_at, dead),
        )

    graph.on_call = _refresh

    assert _run(db, graph) == "done"

    (context, failure_reason, stored_failed_at) = _rows(
        db,
        "SELECT context, failure_reason, failed_at FROM pending_actions WHERE node_uuid = ?",
        (dead,),
    )[0]
    assert (context, failure_reason, stored_failed_at) == (refreshed, CANARY, failed_at)


def test_a_row_older_than_the_graph_is_kept_while_a_newer_dead_row_clears(
    db: Path, graph: FakeGraph
) -> None:
    older_than_graph, newer = _uuid(), _uuid()
    graph.oldest = _ago(days=10)
    _seed(db, "memory_revisions", older_than_graph, when=_ago(days=20))
    _seed(db, "memory_revisions", newer, when=_ago(days=2))

    assert _run(db, graph) == "done"

    assert _keeps_its_text(db, "memory_revisions", older_than_graph)
    assert all(_is_blank(value) for value in _content(db, "memory_revisions", newer))
    assert _done_at(db) is not None


def test_timestamp_formats_are_compared_as_instants(db: Path, graph: FakeGraph) -> None:
    base = _now() - timedelta(days=2)
    cases = [
        (base.strftime("%Y-%m-%dT%H:%M:%SZ"), True),
        (base.astimezone(timezone(timedelta(hours=5))).isoformat(), True),
        (base.replace(tzinfo=None).isoformat(), False),
        ("not a timestamp", False),
    ]
    rows = [(_uuid(), stamp, cleared) for stamp, cleared in cases]
    for uuid_text, stamp, _cleared in rows:
        _seed(db, "memory_revisions", uuid_text, when=stamp)

    assert _run(db, graph) == "done"

    for uuid_text, stamp, cleared in rows:
        blank = all(_is_blank(value) for value in _content(db, "memory_revisions", uuid_text))
        assert blank is cleared, stamp


@pytest.mark.parametrize(
    "oldest",
    [
        "2020-01-01T00:00:00.123456789Z",
        "2020-01-01T00:00:00+00:00[Etc/UTC]",
        "2020-01-01T00:00:00.123456789+00:00[Etc/UTC]",
    ],
)
def test_a_neo4j_native_oldest_instant_is_parsed(
    db: Path, graph: FakeGraph, oldest: str
) -> None:
    dead = _uuid()
    _seed(db, "memory_revisions", dead)
    graph.oldest = oldest

    assert _run(db, graph) == "done"

    assert all(_is_blank(value) for value in _content(db, "memory_revisions", dead))


# --------------------------------------------------------------- declarations


def test_every_content_column_is_handled_or_not_handled() -> None:
    handled = uh.handled_columns()
    unclassified = sorted(
        f"{entry.table}.{entry.column}"
        for entry in CONTENT_COLUMNS
        if (entry.table, entry.column) not in handled
        and (entry.table, entry.column) not in uh.NOT_HANDLED
    )
    assert unclassified == []
    assert handled & set(uh.NOT_HANDLED) == set()
    assert all(
        reason.strip() and "\n" not in reason for reason in uh.NOT_HANDLED.values()
    )


@pytest.mark.parametrize("table", [uh.STATE_TABLE, uh.STORES_TABLE])
def test_the_state_table_columns_are_classified_non_content(db: Path, table: str) -> None:
    columns = {str(row[1]) for row in _rows(db, f"PRAGMA table_info({table})")}

    assert columns
    assert columns <= {column for name, column in NON_CONTENT_COLUMNS if name == table}
