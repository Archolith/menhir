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
        erasure_watermark=journal.read_erasure_watermark(),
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
        erasure_watermark=journal.read_erasure_watermark(),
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
        erasure_watermark=journal.read_erasure_watermark(),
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
        erasure_watermark=journal.read_erasure_watermark(),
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


# ------------------------------------------------------------------ unit 5b: split lineage reads


def _commit_split(
    journal: GraphOperationsJournal, *, original: str, new: str,
    keys: tuple[str, ...] = ("k1",),
) -> str:
    op_id = journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_SPLIT",
        request_json=_split_request(original, new, moved_source_keys=list(keys)),
    )
    journal.mark_committed(op_id, owner_token=oo.process_owner_token())
    return op_id


def _commit_split_undo(
    journal: GraphOperationsJournal, split_op_id: str | None, *,
    original: str, new: str, split_op_id_in_request: str | None = None,
) -> str:
    request = {"original_uuid": original, "new_uuid": new}
    split_in_request = split_op_id_in_request or split_op_id
    if split_in_request:
        request["split_op_id"] = split_in_request
    kwargs = {"reverses_op_id": split_op_id} if split_op_id else {}
    op_id = journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_SPLIT_UNDO", request_json=json.dumps(request), **kwargs
    )
    journal.mark_committed(op_id, owner_token=oo.process_owner_token())
    return op_id


def test_5b_a_split_list_excludes_an_undone_split_even_while_still_committed(tmp_path):
    journal = _journal(tmp_path)
    split = _commit_split(journal, original="O-undone", new="N-undone", keys=("k1", "k2"))
    undo = _commit_split_undo(journal, split, original="O-undone", new="N-undone")
    assert journal.get(split)["state"] == "COMMITTED"      # REVERSED is never written here
    assert journal.list_committed_splits() == []
    assert journal.list_committed_split_undos() == [
        {"op_id": undo, "split_op_id": split, "original_uuid": "O-undone", "new_uuid": "N-undone"}
    ]


def test_5b_a_split_list_skips_malformed_rows_and_empty_source_keys(tmp_path):
    journal = _journal(tmp_path)
    token = oo.process_owner_token()
    good = _commit_split(journal, original="O-good", new="N-good", keys=("k1", "k2"))
    for request_json in (
        "{not json",                                                     # malformed JSON
        json.dumps(["not", "an", "object"]),                             # not an object
        _split_request("O-x", "N-x", moved_source_keys="k1"),            # keys not a list
        _split_request("O-empty", "N-empty", moved_source_keys=[]),      # no keys at all
        _split_request("O-blank", "N-blank", moved_source_keys=[" ", 7]),  # no usable key
        json.dumps({"original_uuid": "O-non", "new_uuid": None,
                    "moved_source_keys": ["k1"]}),                       # missing new uuid
    ):
        bad = journal.prepare(
            erasure_watermark=journal.read_erasure_watermark(),
            operation_kind="ENTITY_SPLIT", request_json=request_json,
        )
        journal.mark_committed(bad, owner_token=token)
    prepared = journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_SPLIT",
        request_json=_split_request("O-prep", "N-prep", moved_source_keys=["k1"]),
    )
    assert prepared                                                  # stays PREPARED
    assert journal.list_committed_splits() == [
        {"op_id": good, "original_uuid": "O-good", "new_uuid": "N-good",
         "source_keys": ["k1", "k2"]}
    ]


def test_5b_a_split_undo_list_skips_malformed_and_takes_split_id_from_reverses_or_request(
    tmp_path,
):
    journal = _journal(tmp_path)
    token = oo.process_owner_token()
    reversed_split = _commit_split(journal, original="O-r", new="N-r", keys=("k1",))
    from_request = _commit_split(journal, original="O-q", new="N-q", keys=("k1",))
    by_reverses = _commit_split_undo(journal, reversed_split, original="O-r", new="N-r")
    by_request = _commit_split_undo(
        journal, None, original="O-q", new="N-q", split_op_id_in_request=from_request)
    for request_json in (
        "{not json",
        json.dumps({"split_op_id": "S-x", "original_uuid": "O-x"}),   # missing new uuid
        json.dumps({"original_uuid": "O-x", "new_uuid": "N-x"}),      # no split op id anywhere
    ):
        bad = journal.prepare(
            erasure_watermark=journal.read_erasure_watermark(),
            operation_kind="ENTITY_SPLIT_UNDO", request_json=request_json,
        )
        journal.mark_committed(bad, owner_token=token)
    assert journal.list_committed_split_undos() == [
        {"op_id": by_reverses, "split_op_id": reversed_split,
         "original_uuid": "O-r", "new_uuid": "N-r"},
        {"op_id": by_request, "split_op_id": from_request,
         "original_uuid": "O-q", "new_uuid": "N-q"},
    ]


def test_5b_a_split_lists_page_to_exhaustion_with_page_size_one(tmp_path):
    journal = _journal(tmp_path)
    s1 = _commit_split(journal, original="O-0", new="N-0", keys=("k0",))
    s2 = _commit_split(journal, original="O-1", new="N-1", keys=("k1",))
    s3 = _commit_split(journal, original="O-2", new="N-2", keys=("k2",))
    s4 = _commit_split(journal, original="O-3", new="N-3", keys=("k3",))
    undo_a = _commit_split_undo(journal, s3, original="O-2", new="N-2")
    undo_b = _commit_split_undo(journal, s4, original="O-3", new="N-3")
    assert [row["op_id"] for row in journal.list_committed_splits(page_size=1)] == [s1, s2]
    undos = journal.list_committed_split_undos(page_size=1)
    assert [row["op_id"] for row in undos] == [undo_a, undo_b]
    assert [row["split_op_id"] for row in undos] == [s3, s4]
