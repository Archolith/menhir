"""ENTITY_SPLIT / ENTITY_SPLIT_UNDO journal kinds (Unit 3a).

The split fences its original and its new entity at PREPARE, the subject index reaches the split
row from either entity or any picked episode, and only a COMMITTED undo of THAT split counts as
reversing it. Real SQLite journal under ``tmp_path``; no graph adapter involved.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.infrastructure import operation_owner as oo
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.telemetry.store import McpTelemetryStore

pytestmark = [pytest.mark.unit]

SPLIT_KINDS = ("ENTITY_SPLIT", "ENTITY_SPLIT_UNDO")
PAIR_KINDS = ("ENTITY_MERGE", "ENTITY_UNMERGE", "LEGACY_ENTITY_UNMERGE")
#: Every kind that fences its participants, so any of them must be refused on a locked entity.
COMPETING_KINDS = (
    *PAIR_KINDS,
    "ENTITY_DELETE",
    "SESSION_TTL_DELETE",
    "DECAY_DELETE",
    "EXPLICIT_ERASURE",
    *SPLIT_KINDS,
)
PICKED_EPISODES = ("ep-picked-1", "ep-picked-2", "ep-picked-3")
OLD = "2000-01-01T00:00:00+00:00"


def _journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _split_request(original: str, new: str, **extra) -> str:
    return json.dumps({"original_uuid": original, "new_uuid": new, **extra})


def _prepare_split(
    journal: GraphOperationsJournal,
    *,
    kind: str = "ENTITY_SPLIT",
    original: str = "orig-entity-3a",
    new: str = "new-entity-3a",
    episodes: tuple[str, ...] = (),
    **kwargs,
) -> str:
    extra = {"episode_uuids": list(episodes)} if episodes else {}
    return journal.prepare(
        operation_kind=kind, request_json=_split_request(original, new, **extra), **kwargs
    )


def _request_touching(kind: str, entity_uuid: str) -> str:
    """A request of ``kind`` naming ``entity_uuid`` as one of its participants."""
    if kind in PAIR_KINDS:
        return json.dumps({"survivor_uuid": entity_uuid, "absorbed_uuid": f"{entity_uuid}-peer"})
    if kind in SPLIT_KINDS:
        return _split_request(f"{entity_uuid}-peer", entity_uuid)
    return json.dumps({"targets": [entity_uuid]})


def _competing_prepare(journal: GraphOperationsJournal, kind: str, entity_uuid: str) -> str:
    return journal.prepare(
        operation_kind=kind, request_json=_request_touching(kind, entity_uuid)
    )


def _locked(journal: GraphOperationsJournal, op_id: str | None = None) -> set[str]:
    sql = "SELECT entity_uuid FROM graph_operation_locks"
    params: tuple[object, ...] = ()
    if op_id is not None:
        sql += " WHERE op_id = ?"
        params = (op_id,)
    with sqlite3.connect(journal.db_path) as conn:
        return {r[0] for r in conn.execute(sql, params)}


def _subjects(journal: GraphOperationsJournal, op_id: str) -> set[str]:
    with sqlite3.connect(journal.db_path) as conn:
        return {
            r[0]
            for r in conn.execute(
                "SELECT subject_uuid FROM graph_operation_subjects WHERE op_id = ?", (op_id,)
            )
        }


# ------------------------------------------------------------------ fencing


@pytest.mark.parametrize("kind", SPLIT_KINDS)
def test_both_split_kinds_lock_original_and_new_at_prepare(tmp_path, kind):
    journal = _journal(tmp_path)
    op_id = _prepare_split(journal, kind=kind, original="O-split", new="N-split")

    assert _locked(journal, op_id) == {"O-split", "N-split"}


@pytest.mark.parametrize("competing_kind", COMPETING_KINDS)
def test_any_participant_kind_is_refused_while_split_is_prepared(tmp_path, competing_kind):
    journal = _journal(tmp_path)
    _prepare_split(journal, original="O-lock", new="N-lock")

    for entity_uuid in ("O-lock", "N-lock"):
        with pytest.raises(GraphOperationError, match="already fenced"):
            _competing_prepare(journal, competing_kind, entity_uuid)


@pytest.mark.parametrize("competing_kind", COMPETING_KINDS)
def test_any_participant_kind_is_refused_while_split_needs_review(tmp_path, competing_kind):
    journal = _journal(tmp_path)
    op_id = _prepare_split(journal, original="O-review", new="N-review")
    journal.mark_needs_review(op_id, owner_token=oo.process_owner_token())

    for entity_uuid in ("O-review", "N-review"):
        with pytest.raises(GraphOperationError, match="already fenced"):
            _competing_prepare(journal, competing_kind, entity_uuid)


@pytest.mark.parametrize("competing_kind", COMPETING_KINDS)
def test_any_participant_kind_is_allowed_after_split_failed(tmp_path, competing_kind):
    journal = _journal(tmp_path)
    op_id = _prepare_split(journal, original="O-free", new="N-free")
    journal.mark_failed(op_id, owner_token=oo.process_owner_token(), reason="abstained")
    assert _locked(journal, op_id) == set()
    _competing_prepare(journal, competing_kind, "O-free")
    _competing_prepare(journal, competing_kind, "N-free")
    assert {"O-free", "N-free"} <= _locked(journal)


@pytest.mark.parametrize("kind", SPLIT_KINDS)
def test_backfill_restores_split_locks_whose_rows_were_deleted(tmp_path, kind):
    journal = _journal(tmp_path)
    op_id = _prepare_split(journal, kind=kind, original="O-backfill", new="N-backfill")
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute("DELETE FROM graph_operation_locks WHERE op_id = ?", (op_id,))
        conn.commit()
    assert _locked(journal, op_id) == set()

    GraphOperationsJournal(db_path=journal.db_path)._ensure_ready()

    assert _locked(journal, op_id) == {"O-backfill", "N-backfill"}


# ------------------------------------------------------------------ subject index


@pytest.mark.parametrize("kind", SPLIT_KINDS)
def test_subject_index_holds_original_new_and_every_picked_episode(tmp_path, kind):
    journal = _journal(tmp_path)
    op_id = _prepare_split(
        journal,
        kind=kind,
        original="O-index",
        new="N-index",
        episodes=PICKED_EPISODES,
    )

    assert _subjects(journal, op_id) == {"O-index", "N-index", *PICKED_EPISODES}


def test_subject_index_skips_non_string_and_missing_split_values(tmp_path):
    journal = _journal(tmp_path)
    op_id = journal.prepare(
        operation_kind="ENTITY_SPLIT",
        request_json=json.dumps(
            {
                "original_uuid": "O-skip",
                "new_uuid": None,
                "episode_uuids": ["ep-keep", 7, None, ""],
            }
        ),
    )

    assert _subjects(journal, op_id) == {"O-skip", "ep-keep"}


# ------------------------------------------------------------------ lineage read


def test_committed_split_undo_op_ids_returns_only_committed_undos_of_that_split(tmp_path):
    journal = _journal(tmp_path)
    token = oo.process_owner_token()
    split_one = _prepare_split(journal, original="O-one", new="N-one")
    journal.mark_committed(split_one, owner_token=token)
    split_two = _prepare_split(journal, original="O-two", new="N-two")
    journal.mark_committed(split_two, owner_token=token)

    failed_undo = _prepare_split(
        journal, kind="ENTITY_SPLIT_UNDO", original="O-one", new="N-one",
        reverses_op_id=split_one,
    )
    journal.mark_failed(failed_undo, owner_token=token, reason="abstained")
    committed_undo = _prepare_split(
        journal, kind="ENTITY_SPLIT_UNDO", original="O-one", new="N-one",
        reverses_op_id=split_one,
    )
    journal.mark_committed(committed_undo, owner_token=token)
    other_undo = _prepare_split(
        journal, kind="ENTITY_SPLIT_UNDO", original="O-two", new="N-two",
        reverses_op_id=split_two,
    )
    journal.mark_committed(other_undo, owner_token=token)
    _prepare_split(  # stays PREPARED, so it proves nothing yet
        journal, kind="ENTITY_SPLIT_UNDO", original="O-one", new="N-one",
        reverses_op_id=split_one,
    )

    assert journal.committed_split_undo_op_ids(split_one) == [committed_undo]
    assert journal.committed_split_undo_op_ids(split_two) == [other_undo]
    # The split kinds are deliberately NOT part of the merge/unmerge listings.
    assert journal.pair_unmerge_op_ids("O-one|N-one") == []
    assert [r["op_id"] for r in journal.list_committed_unmerges()] == []


# ------------------------------------------------------------------ retention


def test_prune_operation_snapshots_keeps_a_split_snapshot(tmp_path):
    db = tmp_path / "t.db"
    journal = GraphOperationsJournal(db_path=db)
    token = oo.process_owner_token()
    split = _prepare_split(
        journal, original="O-prune", new="N-prune",
        before_snapshot_json=json.dumps({"nodes": {"O-prune": {"uuid": "O-prune"}}}),
    )
    journal.mark_committed(split, owner_token=token)
    old_delete = journal.prepare(
        operation_kind="ENTITY_DELETE",
        request_json=json.dumps({"targets": ["d-prune"]}),
        before_snapshot_json=json.dumps({"nodes": {"d-prune": {"uuid": "d-prune"}}}),
    )
    journal.mark_committed(old_delete, owner_token=token)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "UPDATE graph_operations SET updated_at = ? WHERE op_id = ?",
            [(OLD, split), (OLD, old_delete)],
        )
        conn.commit()

    deleted = McpTelemetryStore(db_path=db).prune_telemetry_tables(
        observability_days=1, diagnostic_days=1
    )

    assert deleted["graph_operations.before_snapshot_json"] == 1
    with sqlite3.connect(db) as conn:
        snapshots = dict(
            conn.execute(
                "SELECT op_id, before_snapshot_json FROM graph_operations WHERE op_id IN (?, ?)",
                (split, old_delete),
            ).fetchall()
        )
    assert snapshots[split] is not None
    assert snapshots[old_delete] is None
