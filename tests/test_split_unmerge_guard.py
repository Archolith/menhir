"""Unit 4a: offline tests for the split/unmerge guard and its unmerge-side wiring.

Real SQLite journal under ``tmp_path``; only the graph adapter is faked. Invented names.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.domain import merge_delta as md
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.services.legacy_unmerge_coordinator import (
    SPLIT_SINCE_MERGE as LEGACY_SPLIT_SINCE_MERGE,
)
from menhir.services.legacy_unmerge_coordinator import LegacyUnmergeCoordinator
from menhir.services.merge_coordinator import merge_state_fingerprint, pair_key
from menhir.services.saga_erasure_epoch import EPOCH_KEY
from menhir.services.saga_reconcile_outcomes import WOULD_RESTORE
from menhir.services.split_unmerge_guard import (
    SPLIT_SINCE_MERGE,
    find_split_blocking_unmerge,
    find_unmerge_blocking_split,
)
from menhir.services.unmerge_coordinator import (
    MISSING_PEER,
    UnmergeCoordinator,
)
from menhir.services.unmerge_coordinator import (
    SPLIT_SINCE_MERGE as UNMERGE_SPLIT_SINCE_MERGE,
)

pytestmark = pytest.mark.unit

S, A, P, Q, U = "survivor-1", "absorbed-1", "peer-1", "peer-2", "unrelated-1"
F1, F2 = "fact-one", "fact-two"
MERGE = "merge-op-1"
BASE_TIME = "2026-01-01T00:00:00+00:00"
EARLIER_TIME = "2025-12-31T00:00:00+00:00"
LATER_TIME = "2026-01-02T00:00:00+00:00"
FAR_LATER = "2099-01-01T00:00:00+00:00"

_MERGED = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}
_RESTORED = {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False}


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


# --------------------------------------------------------------------------- journal helpers


def _insert_row(
    journal,
    op_id,
    kind,
    *,
    state="COMMITTED",
    original_uuid=None,
    request_json=None,
    reverses_op_id=None,
    created_at=BASE_TIME,
    snapshot_json=None,
    owner_token=None,
    expected_after=None,
):
    journal.get("")
    if request_json is None:
        request_json = json.dumps({
            "op_id": op_id,
            "original_uuid": original_uuid,
            "moved_fact_uuids": [],
        })
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "INSERT INTO graph_operations "
            "(op_id, operation_kind, target_uuid, request_json, before_snapshot_json, "
            "expected_after_sha256, state, created_at, updated_at, reverses_op_id, owner_token) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                op_id, kind, original_uuid, request_json, snapshot_json, expected_after,
                state, created_at, created_at, reverses_op_id, owner_token,
            ),
        )
        conn.commit()


def _split_request(original_uuid, moved=(), op_id="split-op"):
    return json.dumps({
        "op_id": op_id,
        "original_uuid": original_uuid,
        "moved_fact_uuids": list(moved),
    })


def _insert_split(
    journal,
    op_id,
    original_uuid,
    *,
    state="COMMITTED",
    moved=(),
    created_at=LATER_TIME,
    request_json=None,
):
    _insert_row(
        journal,
        op_id,
        "ENTITY_SPLIT",
        state=state,
        original_uuid=original_uuid,
        request_json=(
            request_json
            if request_json is not None
            else _split_request(original_uuid, moved, op_id)
        ),
        created_at=created_at,
    )


def _insert_undo(
    journal,
    op_id,
    split_op_id,
    original_uuid,
    *,
    state="COMMITTED",
    moved=(),
    created_at=LATER_TIME,
):
    _insert_row(
        journal,
        op_id,
        "ENTITY_SPLIT_UNDO",
        state=state,
        original_uuid=original_uuid,
        request_json=json.dumps({
            "op_id": op_id,
            "split_op_id": split_op_id,
            "original_uuid": original_uuid,
            "moved_fact_uuids": list(moved),
        }),
        reverses_op_id=split_op_id,
        created_at=created_at,
    )


def _insert_merge(journal, op_id=MERGE, *, created_at=BASE_TIME, snapshot_json="{}"):
    _insert_row(
        journal,
        op_id,
        "ENTITY_MERGE",
        state="COMMITTED",
        original_uuid=A,
        request_json=json.dumps({"survivor_uuid": S, "absorbed_uuid": A}),
        snapshot_json=snapshot_json,
        created_at=created_at,
    )


def _rows(journal):
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM graph_operations ORDER BY rowid"
        )]


def _rows_of_kind(journal, kind):
    return [r for r in _rows(journal) if r["operation_kind"] == kind]


def _locks(journal, op_id):
    with sqlite3.connect(journal.db_path) as conn:
        return [r[0] for r in conn.execute(
            "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
        )]


# --------------------------------------------------------------------------- graph helpers


def _node_props(uuid):
    return {
        "uuid": uuid,
        "summary": "summary",
        "content": "content",
        "source": "claude-code",
        "source_confidence": 0.7,
    }


def _fact_rel(uuid=F1, peer=P):
    return {
        "type": "RELATES_TO",
        "direction": "out",
        "peer_uuid": peer,
        "peer_labels": ["Entity"],
        "peer_identity": peer,
        "properties": {"uuid": uuid, "fact": "a fact"},
    }


def _snapshot_json(fact_pairs=()):
    rels = [_fact_rel(uuid, peer) for uuid, peer in fact_pairs]
    snap = ms.build_snapshot(
        survivor=ms.encode_node(
            uuid=S, labels=["Entity"], properties=_node_props(S), relationships=[]
        ),
        absorbed=ms.encode_node(
            uuid=A, labels=["Entity"], properties=_node_props(A), relationships=rels
        ),
        similarity=0.97,
    )
    return ms.dumps(snap)


class _Graph:
    """Merge/unmerge adapter: merged by default, restored by restore_merge_snapshot."""

    def __init__(self, *, state=None, on_peers_exist=None):
        self.state = dict(state or _MERGED)
        self.on_peers_exist = on_peers_exist
        self.peers = None
        self.peer_calls: list[list[str]] = []
        self.restore_calls = 0
        self.survivor_properties = {
            "uuid": S,
            **md.replay_survivor_merge(_node_props(S), _node_props(A)),
        }

    def read_merge_copy_epoch(self, survivor_uuid):
        return 0

    def undo_copy_refusal(self, survivor_uuid, *, read_epoch, anchor_uuids):
        return None if read_epoch == 0 else "epoch_moved"

    def fetch_merge_state(self, survivor_uuid, absorbed_uuid):
        return dict(self.state)

    def fetch_survivor_properties(self, survivor_uuid):
        return dict(self.survivor_properties)

    def peers_exist(self, uuids):
        self.peer_calls.append(list(uuids))
        if self.on_peers_exist is not None:
            self.on_peers_exist(self, list(uuids))
        if self.peers is None:
            return set(uuids)
        return set(self.peers) & set(uuids)

    def restore_merge_snapshot(self, **kwargs):
        self.restore_calls += 1
        self.state = dict(_RESTORED)
        return {"restored": 1}


def _prepare_unmerge(
    journal,
    *,
    op_id,
    merge_op_id=MERGE,
    snapshot_json,
    expected_before,
    expected_after,
    token="test-token",
):
    request = {
        "op_id": op_id,
        "merge_op_id": merge_op_id,
        "survivor_uuid": S,
        "absorbed_uuid": A,
        "requested_at": BASE_TIME,
        "expected_before_sha256": expected_before,
        "fact_uuids": [],
        EPOCH_KEY: 0,
    }
    journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_UNMERGE",
        request_json=json.dumps(request),
        target_uuid=A,
        target_key=pair_key(S, A),
        before_snapshot_json=snapshot_json,
        expected_after_sha256=expected_after,
        reverses_op_id=merge_op_id,
        op_id=op_id,
        owner_token=token,
    )
    return journal.get(op_id)


def _guard(journal, *, facts=((F1, P),), merge_op_id=MERGE):
    return find_split_blocking_unmerge(
        journal,
        survivor_uuid=S,
        absorbed_uuid=A,
        facts=facts,
        merge_op_id=merge_op_id,
    )


# --------------------------------------------------------------------------- G1 survivor rule


def test_survivor_split_after_merge_refuses_and_writes_no_row(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json())
    _insert_split(journal, "split-after", S, state="COMMITTED", created_at=LATER_TIME)
    graph = _Graph()
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)

    result = coord.unmerge(MERGE)

    assert result["restored"] == 0
    assert result["reason"] == SPLIT_SINCE_MERGE == UNMERGE_SPLIT_SINCE_MERGE
    assert result["diagnostics"]["split_op_id"] == "split-after"
    assert result["diagnostics"]["merge_op_id"] == MERGE
    assert result["diagnostics"]["original_uuid"] == S
    assert result["diagnostics"]["rule"] == "survivor_split"
    assert "undo the split first" in result["message"]
    assert "split-after" in result["message"]
    assert graph.restore_calls == 0
    assert _rows_of_kind(journal, "ENTITY_UNMERGE") == []


def test_the_same_split_undone_allows_the_unmerge(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json())
    _insert_split(journal, "split-done", S, state="COMMITTED", created_at=LATER_TIME)
    _insert_undo(journal, "undo-done", "split-done", S, state="COMMITTED", created_at=FAR_LATER)
    graph = _Graph()
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)

    result = coord.unmerge(MERGE)

    assert result["restored"] == 1, result
    assert graph.restore_calls == 1
    assert journal.get(MERGE)["state"] == "REVERSED"


def test_a_failed_split_allows(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json())
    _insert_split(journal, "split-failed", S, state="FAILED", created_at=LATER_TIME)

    assert _guard(journal, facts=()) is None


def test_a_needs_review_split_refuses(journal):
    _insert_merge(journal)
    _insert_split(journal, "split-review", S, state="NEEDS_REVIEW", created_at=LATER_TIME)

    block = _guard(journal, facts=())

    assert block is not None
    assert block.split_op_id == "split-review"
    assert block.rule == "survivor_split"


def test_split_older_than_the_merge_allows(journal):
    _insert_split(journal, "split-old", S, state="COMMITTED", created_at=EARLIER_TIME)
    _insert_merge(journal, created_at=BASE_TIME)

    assert _guard(journal, facts=()) is None


def test_equal_created_at_refuses(journal):
    _insert_merge(journal, created_at=BASE_TIME)
    _insert_split(journal, "split-equal", S, state="COMMITTED", created_at=BASE_TIME)

    block = _guard(journal, facts=())

    assert block is not None
    assert block.split_op_id == "split-equal"
    assert block.rule == "survivor_split"


def test_smaller_created_at_but_larger_rowid_refuses(journal):
    _insert_merge(journal, created_at=BASE_TIME)
    _insert_split(journal, "split-rowid-late", S, state="COMMITTED", created_at=EARLIER_TIME)

    block = _guard(journal, facts=())

    assert block is not None
    assert block.split_op_id == "split-rowid-late"
    assert block.rule == "survivor_split"


def test_merge_row_missing_is_not_proven_older_and_refuses(journal):
    _insert_split(journal, "split-no-merge", S, state="COMMITTED", created_at=EARLIER_TIME)

    block = _guard(journal, merge_op_id="merge-missing", facts=())

    assert block is not None
    assert block.split_op_id == "split-no-merge"
    assert block.rule == "survivor_split"


# --------------------------------------------------------------------------- G2 fact rule


def test_split_of_a_facts_peer_refuses(journal):
    _insert_split(journal, "split-peer", P, state="COMMITTED", moved=[F1])

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "split-peer"
    assert block.original_uuid == P
    assert block.rule == "fact_moved"


def test_split_of_the_same_peer_moving_a_different_fact_allows(journal):
    _insert_split(journal, "split-peer-other", P, state="COMMITTED", moved=[F2])

    assert _guard(journal, facts=((F1, P),)) is None


def test_split_of_absorbed_moving_the_fact_refuses(journal):
    _insert_split(journal, "split-absorbed", A, state="COMMITTED", moved=[F1])

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "split-absorbed"
    assert block.original_uuid == A
    assert block.rule == "fact_moved"


def test_split_of_unrelated_entity_listing_fact_is_allowed_when_committed(journal):
    _insert_split(journal, "split-unrelated", U, state="COMMITTED", moved=[F1])

    assert _guard(journal, facts=((F1, P),)) is None


def test_split_of_unrelated_entity_listing_fact_is_refused_when_unresolved(journal):
    _insert_split(journal, "split-unrelated-open", U, state="NEEDS_REVIEW", moved=[F1])

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "split-unrelated-open"
    assert block.original_uuid == U
    assert block.rule == "split_in_flight"


# --------------------------------------------------------------------------- G3 in-flight rule


def test_unresolved_undo_touching_the_fact_refuses(journal):
    _insert_undo(journal, "undo-open", "split-hidden", U, state="PREPARED", moved=[F1])

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "undo-open"
    assert block.rule == "split_in_flight"


# --------------------------------------------------------------------------- G5 unreadable request


def test_unreadable_split_request_refuses(journal):
    _insert_split(
        journal, "split-bad-json", A, state="COMMITTED", request_json="{not json"
    )

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "split-bad-json"
    assert block.rule == "unreadable_split"


@pytest.mark.parametrize("state", ["COMMITTED", "PREPARED"])
@pytest.mark.parametrize("extra", [{}, {"moved_fact_uuids": None}, {"moved_fact_uuids": [7]}])
def test_split_request_without_a_usable_fact_list_refuses(journal, state, extra):
    _insert_split(
        journal, "split-no-list", P, state=state,
        request_json=json.dumps({"op_id": "split-no-list", "original_uuid": P, **extra}),
    )

    block = _guard(journal, facts=((F1, P),))

    assert block is not None
    assert block.split_op_id == "split-no-list"
    assert block.rule == "unreadable_split"


# --------------------------------------------------------------------------- apply-time guards


def test_split_committed_between_precheck_and_prepare_is_caught_inside_apply(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json([(F1, P)]))

    def insert_late(_graph, _uuids):
        if not _rows_of_kind(journal, "ENTITY_SPLIT"):
            _insert_split(
                journal, "split-race", S, state="COMMITTED", created_at=FAR_LATER
            )

    graph = _Graph(on_peers_exist=insert_late)
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)

    result = coord.unmerge(MERGE)

    assert result["restored"] == 0
    assert result["reason"] == SPLIT_SINCE_MERGE
    assert result["diagnostics"]["split_op_id"] == "split-race"
    assert result["diagnostics"]["op_id"]
    assert graph.restore_calls == 0
    rows = _rows_of_kind(journal, "ENTITY_UNMERGE")
    assert len(rows) == 1
    assert rows[0]["state"] == "FAILED"
    assert _locks(journal, rows[0]["op_id"]) == []
    assert journal.get(MERGE)["state"] == "COMMITTED"


def test_peer_vanished_between_guard3_and_apply_is_missing_peer_and_failed(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json([(F1, P)]))
    calls = {"n": 0}

    def vanish_on_second(_graph, _uuids):
        calls["n"] += 1
        if calls["n"] >= 2:
            _graph.peers = set()

    graph = _Graph(on_peers_exist=vanish_on_second)
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)

    result = coord.unmerge(MERGE)

    assert result["restored"] == 0
    assert result["reason"] == MISSING_PEER
    assert result["diagnostics"]["op_id"]
    assert result["diagnostics"]["missing_peers"] == [P]
    assert graph.restore_calls == 0
    rows = _rows_of_kind(journal, "ENTITY_UNMERGE")
    assert len(rows) == 1
    assert rows[0]["state"] == "FAILED"
    assert _locks(journal, rows[0]["op_id"]) == []
    assert journal.get(MERGE)["state"] == "COMMITTED"


# --------------------------------------------------------------------------- replay / dry-run


def test_already_applied_replay_commits_even_with_a_standing_split(journal):
    snapshot = _snapshot_json([(F1, P)])
    _insert_merge(journal, snapshot_json=snapshot)
    _insert_split(journal, "split-standing", S, state="COMMITTED", created_at=LATER_TIME)
    op_id = "unmerge-replay"
    row = _prepare_unmerge(
        journal,
        op_id=op_id,
        snapshot_json=snapshot,
        expected_before=merge_state_fingerprint(_MERGED, op_id=op_id),
        expected_after=merge_state_fingerprint(_RESTORED, op_id=op_id),
    )
    graph = _Graph(state=_RESTORED)
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)

    outcome, diag = coord.replay_prepared_row(row, owner_token="test-token")

    assert outcome == "REPLAYED", diag
    assert journal.get(op_id)["state"] == "COMMITTED"
    assert graph.restore_calls == 0


def test_dry_run_classification_adds_split_conflict_and_writes_nothing(journal):
    snapshot = _snapshot_json([(F1, P)])
    _insert_merge(journal, snapshot_json=snapshot)
    _insert_split(journal, "split-dry", S, state="COMMITTED", created_at=LATER_TIME)
    op_id = "unmerge-dry"
    _prepare_unmerge(
        journal,
        op_id=op_id,
        snapshot_json=snapshot,
        expected_before=merge_state_fingerprint(_MERGED, op_id=op_id),
        expected_after=merge_state_fingerprint(_RESTORED, op_id=op_id),
    )
    graph = _Graph(state=_MERGED)
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)
    before = _rows(journal)

    outcome, diag = coord.classify_prepared_row(journal.get(op_id))

    assert outcome == WOULD_RESTORE
    assert diag["split_conflict"] == "split-dry"
    assert _rows(journal) == before
    assert graph.restore_calls == 0


def test_unmerge_dry_run_reports_the_same_split_refusal(journal):
    _insert_merge(journal, snapshot_json=_snapshot_json())
    _insert_split(journal, "split-dry-refuse", S, state="COMMITTED", created_at=LATER_TIME)
    graph = _Graph()
    coord = UnmergeCoordinator(graph_adapter=graph, journal=journal)
    before = _rows(journal)

    result = coord.unmerge(MERGE, dry_run=True)

    assert result["restored"] == 0
    assert result["reason"] == SPLIT_SINCE_MERGE
    assert result["diagnostics"]["split_op_id"] == "split-dry-refuse"
    assert "undo the split first" in result["message"]
    assert _rows(journal) == before
    assert graph.restore_calls == 0


# --------------------------------------------------------------------------- G4 helper


def test_unresolved_unmerge_missing_fact_uuids_blocks_a_split(journal):
    _insert_row(
        journal,
        "unmerge-no-facts",
        "ENTITY_UNMERGE",
        state="PREPARED",
        original_uuid=A,
        request_json=json.dumps({"op_id": "unmerge-no-facts", "survivor_uuid": S}),
    )

    assert (
        find_unmerge_blocking_split(journal, moved_fact_uuids=[F1], own_op_id="split-1")
        == "unmerge-no-facts"
    )


def test_unresolved_unmerge_sharing_a_fact_uuid_blocks_a_split(journal):
    _insert_row(
        journal,
        "unmerge-shared",
        "ENTITY_UNMERGE",
        state="NEEDS_REVIEW",
        original_uuid=A,
        request_json=json.dumps({
            "op_id": "unmerge-shared", "survivor_uuid": S, "fact_uuids": [F1],
        }),
    )

    assert (
        find_unmerge_blocking_split(journal, moved_fact_uuids=[F1], own_op_id="split-1")
        == "unmerge-shared"
    )
    assert (
        find_unmerge_blocking_split(journal, moved_fact_uuids=[F2], own_op_id="split-1")
        is None
    )
    assert (
        find_unmerge_blocking_split(journal, moved_fact_uuids=[F1], own_op_id="unmerge-shared")
        is None
    )


def test_unresolved_unmerge_with_unreadable_request_blocks_a_split(journal):
    _insert_row(
        journal,
        "unmerge-bad",
        "ENTITY_UNMERGE",
        state="PREPARED",
        original_uuid=A,
        request_json="{not json",
    )

    assert (
        find_unmerge_blocking_split(journal, moved_fact_uuids=[F1], own_op_id="split-1")
        == "unmerge-bad"
    )


# --------------------------------------------------------------------------- legacy lane (G1 only)


_LEGACY_SNAPSHOT = {
    "survivor_uuid": S,
    "absorbed_uuid": A,
    "properties": {"uuid": A, "name": "absorbed"},
    "relationships": [],
    "absorbed_episodes": [],
    "rebound_episodes": [],
}


class _LegacyAudit:
    def fetch_merge_audit(self, *, absorbed_uuid, limit=1):
        return [{"snapshot_json": json.dumps(_LEGACY_SNAPSHOT)}]


def test_legacy_standing_split_of_survivor_refuses_unacknowledged_and_acknowledged(journal):
    _insert_split(journal, "split-legacy", S, state="COMMITTED", created_at=LATER_TIME)
    graph = _Graph()
    coord = LegacyUnmergeCoordinator(
        graph_adapter=graph, journal=journal, telemetry_store=_LegacyAudit()
    )

    for acknowledge in (False, True):
        result = coord.unmerge_legacy(A, manifest=[A], acknowledge_degraded=acknowledge)
        assert result["restored"] == 0
        assert result["exact"] is False
        assert result["reason"] == SPLIT_SINCE_MERGE == LEGACY_SPLIT_SINCE_MERGE
        assert result["diagnostics"]["split_op_id"] == "split-legacy"
        assert result["diagnostics"]["merge_op_id"] is None
        assert result["degradations"]
        assert "undo the split first" in result["message"]

    assert graph.restore_calls == 0
    assert _rows_of_kind(journal, "LEGACY_ENTITY_UNMERGE") == []


def test_legacy_split_appearing_after_prepare_is_refused_inside_apply(journal):
    def insert_late(_graph, _uuids):
        if not _rows_of_kind(journal, "ENTITY_SPLIT"):
            _insert_split(
                journal, "split-legacy-late", S, state="COMMITTED", created_at=FAR_LATER
            )

    graph = _Graph(on_peers_exist=insert_late)
    coord = LegacyUnmergeCoordinator(
        graph_adapter=graph, journal=journal, telemetry_store=_LegacyAudit()
    )

    result = coord.unmerge_legacy(A, manifest=[A], acknowledge_degraded=True)

    assert result["restored"] == 0
    assert result["exact"] is False
    assert result["reason"] == SPLIT_SINCE_MERGE
    assert result["diagnostics"]["split_op_id"] == "split-legacy-late"
    assert result["diagnostics"]["op_id"]
    assert result["degradations"]
    assert graph.restore_calls == 0
    rows = _rows_of_kind(journal, "LEGACY_ENTITY_UNMERGE")
    assert len(rows) == 1
    assert rows[0]["state"] == "FAILED"
    assert _locks(journal, rows[0]["op_id"]) == []
