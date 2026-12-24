"""Unit 3b: offline tests for the journaled split / split-undo coordinator.

Real SQLite journal and pair-decision store under ``tmp_path``; only the graph is faked.
"""

from __future__ import annotations

import copy
import json
import sqlite3
import uuid as uuidlib

import pytest

from menhir.domain import merge_eligibility as me
from menhir.domain.entity_split import (
    NEW_FROM_THIS_SPLIT,
    AssertionGrounding,
    SplitState,
    has_split_audit_entry,
)
from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_operations_model import GraphOperationError
from menhir.infrastructure.merge_pair_decisions import (
    KEEP_SEPARATE,
    MergePairDecisionStore,
)
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.saga_reconcile_dispatcher import (
    SagaReconcileDispatcher,
    build_handlers,
)
from menhir.services.saga_reconcile_outcomes import (
    LIVE_OWNER,
    UNKNOWN_KIND,
    WOULD_MARK_ALREADY_APPLIED,
    WOULD_NEEDS_REVIEW,
    WOULD_REPLAY,
)
from menhir.services.split_coordinator import (
    ALL_EPISODES,
    ALREADY_UNDONE,
    BAN_NOT_RECORDED,
    CHANGED,
    EMBEDDING_UNAVAILABLE,
    EPISODE_NOT_LINKED,
    INVALID_NAME,
    NO_EPISODES,
    NOT_COMMITTED,
    NOT_ELIGIBLE,
    NOT_FOUND,
    PREPARE_FAILED,
    SPLIT_KIND,
    TOO_MANY,
    UNDO_BLOCKED,
    UNDO_KIND,
    SplitCoordinator,
)

pytestmark = pytest.mark.unit

O = "orig-entity"
EP1, EP2, EP3 = "ep-1", "ep-2", "ep-3"
P1, P2 = "peer-1", "peer-2"


def _rel(rtype, direction, peer, props=None, peer_labels=("Entity",)):
    return {
        "type": rtype,
        "direction": direction,
        "peer_uuid": peer,
        "peer_labels": list(peer_labels),
        "properties": dict(props or {}),
        "peer_identity": peer,
    }


def _original_node():
    return {
        "uuid": O,
        "labels": ["Entity", "Person"],
        "properties": {"uuid": O, "name": "Original Name", "namespace": "default"},
        "relationships": [
            _rel("MENTIONS", "in", EP1, {}, ("Episodic",)),
            _rel("MENTIONS", "in", EP2, {}, ("Episodic",)),
            _rel("MENTIONS", "in", EP3, {}, ("Episodic",)),
            _rel("RELATES_TO", "out", P1, {
                "uuid": "fact-1", "fact": "a owns p", "episodes": [EP1],
            }),
            _rel("RELATES_TO", "out", P2, {
                "uuid": "fact-both", "fact": "both", "episodes": [EP1, EP3],
            }),
            _rel("RELATES_TO", "out", P2, {
                "uuid": "fact-unsourced", "fact": "none", "episodes": [],
            }),
            _rel("RELATES_TO", "out", P1, {
                "uuid": "fact-stay", "fact": "stay", "episodes": [EP3],
            }),
            _rel("RETENTION_SOURCE", "in", EP1, {}, ("Episodic",)),
        ],
    }


class FakeSplitGraph:
    """In-memory graph implementing the coordinator's narrow split adapter surface."""

    def __init__(self, *, namespace="default"):
        self.nodes: dict[str, dict] = {O: _original_node()}
        self.signals: dict[str, me.NodeSignals] = {
            O: me.NodeSignals(
                uuid=O, exists=True, ineligible_role=False, namespace=namespace,
                freshness="ACTIVE", scope="PERSISTENT", user_flagged=False,
                conflict_status=None,
            )
        }
        self.visible_episodes = [EP1, EP2, EP3]
        self.groundings = {
            O: [
                AssertionGrounding("src-move", (EP1,)),
                AssertionGrounding("src-both", (EP1, EP3)),
                AssertionGrounding("src-none", ()),
                AssertionGrounding("src-stay", (EP3,)),
            ],
            "new": [],
        }
        self.split_calls = 0
        self.undo_calls = 0
        self.last_split = None
        self.last_undo = None
        self.split_override = None
        self.undo_override = None
        self.rebound_source_keys: dict[str, list[str]] = {}

    def split_rebound_source_keys(self, split_op_id):
        return list(self.rebound_source_keys.get(split_op_id, []))

    def fetch_node_signals(self, uuids):
        return {u: self.signals[u] for u in uuids if u in self.signals}

    def capture_node_state(self, uuid):
        node = self.nodes.get(uuid)
        return copy.deepcopy(node) if node is not None else None

    def list_split_episodes(self, uuid, *, namespace):
        return list(self.visible_episodes)

    def fetch_split_groundings(self, uuid):
        return list(self.groundings.get(uuid, []))

    def fetch_split_state(self, original_uuid, new_uuid, op_id):
        original = self.nodes.get(original_uuid)
        new = self.nodes.get(new_uuid)
        if new is None:
            new_node = "absent"
        else:
            props = new.get("properties") or {}
            if (
                "Entity" in (new.get("labels") or [])
                and props.get("split_from") == original_uuid
                and props.get("split_by_op") == op_id
            ):
                new_node = NEW_FROM_THIS_SPLIT
            else:
                new_node = "foreign"
        original_props = (original or {}).get("properties") or {}
        return SplitState(
            original_present=original is not None,
            new_node=new_node,
            audit_recorded=has_split_audit_entry(
                original_props.get("split_audit"), op_id
            ),
        )

    def split_entity(self, **kwargs):
        self.split_calls += 1
        self.last_split = dict(kwargs)
        if self.split_override is not None:
            return self.split_override(self, kwargs)
        return self._apply_split(kwargs)

    def _apply_split(self, kwargs):
        original = self.nodes[kwargs["original_uuid"]]
        new_uuid = kwargs["new_uuid"]
        op_id = kwargs["op_id"]
        picks = set(kwargs["episode_uuids"])
        moved_facts = set(kwargs["moved_fact_uuids"])
        props = original.setdefault("properties", {})
        props["split_audit"] = list(props.get("split_audit") or []) + [
            kwargs["audit_entry"]
        ]
        new_rels = []
        kept_rels = []
        mentions = facts = retention = 0
        for rel in original.get("relationships", []):
            props_r = rel.get("properties") or {}
            if (
                rel["type"] == "MENTIONS"
                and rel["direction"] == "in"
                and rel.get("peer_uuid") in picks
            ):
                new_rels.append(copy.deepcopy(rel))
                mentions += 1
            elif rel["type"] == "RELATES_TO" and props_r.get("uuid") in moved_facts:
                new_rels.append(copy.deepcopy(rel))
                facts += 1
            else:
                kept_rels.append(rel)
                if (
                    rel["type"] == "RETENTION_SOURCE"
                    and rel["direction"] == "in"
                    and rel.get("peer_uuid") in picks
                ):
                    new_rels.append(copy.deepcopy(rel))
                    retention += 1
        original["relationships"] = kept_rels
        self.nodes[new_uuid] = {
            "uuid": new_uuid,
            "labels": list(kwargs["labels"]),
            "properties": {
                "uuid": new_uuid,
                "name": kwargs["name"],
                "split_from": kwargs["original_uuid"],
                "split_by_op": op_id,
            },
            "relationships": new_rels,
        }
        self.groundings[new_uuid] = []
        return {
            "mentions_moved": mentions,
            "facts_moved": facts,
            "retention_copied": retention,
        }

    def undo_split_entity(self, **kwargs):
        self.undo_calls += 1
        self.last_undo = dict(kwargs)
        if self.undo_override is not None:
            return self.undo_override(self, kwargs)
        return self._apply_undo(kwargs)

    def _apply_undo(self, kwargs):
        original_uuid = kwargs["original_uuid"]
        new_uuid = kwargs["new_uuid"]
        original = self.nodes.get(original_uuid)
        new = self.nodes.get(new_uuid)
        if original is None or new is None:
            return None
        mentions = facts = retention = assertions = 0
        for rel in new.get("relationships", []):
            if rel["type"] == "MENTIONS":
                mentions += 1
                original["relationships"].append(copy.deepcopy(rel))
            elif rel["type"] == "RELATES_TO":
                facts += 1
                original["relationships"].append(copy.deepcopy(rel))
            elif rel["type"] == "RETENTION_SOURCE":
                retention += 1
            elif rel["type"] == "HAS_ASSERTION":
                assertions += 1
        del self.nodes[new_uuid]
        props = original.get("properties") or {}
        entries = props.get("split_audit")
        if isinstance(entries, list):
            kept = [e for e in entries if e != kwargs["audit_entry"]]
            props["split_audit"] = kept
        return {
            "mentions_moved": mentions,
            "facts_moved": facts,
            "retention_removed": retention,
            "assertion_links_removed": assertions,
        }


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


@pytest.fixture
def decisions(tmp_path):
    return MergePairDecisionStore(db_path=tmp_path / "decisions.db")


@pytest.fixture
def graph():
    return FakeSplitGraph()


@pytest.fixture
def coord(graph, journal, decisions):
    return SplitCoordinator(graph_adapter=graph, journal=journal, decisions=decisions)


# --------------------------------------------------------------------------- helpers


def _rows(journal):
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM graph_operations ORDER BY created_at, op_id"
        )]


def _locks(journal, op_id):
    with sqlite3.connect(journal.db_path) as conn:
        return sorted(
            r[0]
            for r in conn.execute(
                "SELECT entity_uuid FROM graph_operation_locks WHERE op_id = ?", (op_id,)
            )
        )


def _set_row(journal, op_id, **fields):
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            f"UPDATE graph_operations SET {assignments} WHERE op_id = ?",
            (*fields.values(), op_id),
        )
        conn.commit()


def _split(coord, *, execute=True, **overrides):
    kwargs = {
        "episode_uuids": [EP1, EP2],
        "new_name": "Nova Quill",
        "name_embedding": [0.25, 0.5, 0.75],
        "execute": execute,
    }
    kwargs.update(overrides)
    return coord.split_node(O, **kwargs)


def _split_and_commit(coord):
    result = _split(coord)
    assert result["status"] == "split", result
    return result


def _crash_after_prepare(coord, journal, monkeypatch, kind):
    def boom(*_args, **_kwargs):
        raise RuntimeError("crash after prepare")

    original = coord._apply_owned
    monkeypatch.setattr(coord, "_apply_owned", boom)
    try:
        if kind == "split":
            with pytest.raises(RuntimeError):
                _split(coord)
        else:
            split_op = next(r for r in _rows(journal) if r["operation_kind"] == SPLIT_KIND)[
                "op_id"
            ]
            with pytest.raises(RuntimeError):
                coord.undo_split(split_op, execute=True)
    finally:
        monkeypatch.setattr(coord, "_apply_owned", original)
    expected_kind = SPLIT_KIND if kind == "split" else UNDO_KIND
    row = next(
        r for r in journal.list_by_state("PREPARED")
        if r["operation_kind"] == expected_kind
    )
    return row


def _crash_before_commit(journal):
    original = journal.mark_committed

    def boom(*_args, **_kwargs):
        raise RuntimeError("crash before commit")

    journal.mark_committed = boom  # type: ignore[method-assign]
    return original


# --------------------------------------------------------------------------- previews


def test_split_preview_returns_plan_counts_and_writes_nothing(coord, graph, journal, decisions):
    before = copy.deepcopy(graph.nodes)
    result = _split(coord, execute=False, name_embedding=None)

    assert result["status"] == "preview"
    assert result["counts"]["moved_facts"] == 1
    assert result["counts"]["mentions_moved"] == 2
    assert result["moved_fact_uuids"] == ["fact-1"]
    assert result["facts_citing_both"] == ["fact-both"]
    assert result["facts_without_source"] == ["fact-unsourced"]
    assert result["moved_source_keys"] == ["src-move"]
    assert result["assertions_citing_both"] == ["src-both"]
    assert result["assertions_without_source"] == ["src-none"]
    assert result["mentions_moved"] == 2
    assert _rows(journal) == []
    assert decisions.get(O, "anything") is None
    assert graph.split_calls == 0 and graph.undo_calls == 0
    assert graph.nodes == before


def test_undo_preview_reports_what_is_on_new_and_writes_nothing(
    coord, graph, journal, decisions
):
    split = _split_and_commit(coord)
    rows_before = _rows(journal)
    new_uuid = split["new_uuid"]

    result = coord.undo_split(split["op_id"], execute=False)

    assert result["status"] == "preview"
    assert result["counts"]["mentions_moved"] == 2
    assert result["counts"]["facts_moved"] == 1
    assert result["counts"]["retention_removed"] == 1
    assert result["new_uuid"] == new_uuid
    assert _rows(journal) == rows_before
    assert decisions.get(O, new_uuid)["decision"] == KEEP_SEPARATE
    assert graph.undo_calls == 0


# --------------------------------------------------------------------------- refusals


def test_every_split_refusal_code_writes_nothing(coord, graph, journal, decisions):
    before_nodes = copy.deepcopy(graph.nodes)
    before_rows = _rows(journal)

    def refused(result, code):
        assert result["status"] == "refused", result
        assert result["reason"] == code, result
        assert _rows(journal) == before_rows, code
        assert graph.split_calls == 0, code
        assert graph.nodes == before_nodes, code
        assert decisions.get(O, "x") is None, code

    graph.signals.pop(O)
    refused(_split(coord), NOT_FOUND)
    graph.signals[O] = me.NodeSignals(
        uuid=O, exists=True, ineligible_role=False, namespace="default",
        freshness="ACTIVE", scope="PERSISTENT", user_flagged=False,
        conflict_status=None,
    )

    refused(_split(coord, episode_uuids=[]), NO_EPISODES)
    refused(_split(coord, episode_uuids=["missing-ep"]), EPISODE_NOT_LINKED)
    refused(_split(coord, episode_uuids=[EP1, EP2, EP3]), ALL_EPISODES)
    refused(
        _split(coord, episode_uuids=[f"ep-{i}" for i in range(501)]), TOO_MANY
    )
    refused(_split(coord, new_name="   "), INVALID_NAME)
    refused(_split(coord, execute=True, name_embedding=None), EMBEDDING_UNAVAILABLE)
    refused(_split(coord, execute=True, name_embedding=["bad"]), EMBEDDING_UNAVAILABLE)

    graph.signals[O] = me.NodeSignals(
        uuid=O, exists=True, ineligible_role=False, namespace="default",
        freshness="ACTIVE", scope="PERSISTENT", user_flagged=True,
        conflict_status=None,
    )
    refused(_split(coord), NOT_ELIGIBLE)


def test_wrong_namespace_refuses_split_as_not_found(coord, journal, decisions):
    graph = coord.graph_adapter
    graph.signals[O] = me.NodeSignals(
        uuid=O, exists=True, ineligible_role=False, namespace="project-a",
        freshness="ACTIVE", scope="PERSISTENT", user_flagged=False,
        conflict_status=None,
    )

    result = _split(coord, namespace="project-b")

    assert result["status"] == "refused"
    assert result["reason"] == NOT_FOUND
    assert _rows(journal) == []
    assert graph.split_calls == 0
    assert decisions.get(O, "x") is None


def test_wrong_namespace_refuses_undo_as_not_found(coord, graph, journal, decisions):
    split = _split_and_commit(coord)
    rows_before = _rows(journal)
    before_nodes = copy.deepcopy(graph.nodes)

    result = coord.undo_split(split["op_id"], namespace="other-project", execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == NOT_FOUND
    assert _rows(journal) == rows_before
    assert graph.undo_calls == 0
    assert graph.nodes == before_nodes
    assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


def test_ban_is_recorded_before_prepare(coord, graph, journal, decisions, monkeypatch):
    seen = []
    real_prepare = journal.prepare

    def wrapped(**kwargs):
        request = json.loads(kwargs["request_json"])
        row = decisions.get(request["original_uuid"], request["new_uuid"])
        seen.append(None if row is None else row["decision"])
        return real_prepare(**kwargs)

    monkeypatch.setattr(journal, "prepare", wrapped)

    result = _split(coord)

    assert result["status"] == "split"
    assert seen == [KEEP_SEPARATE]


def test_ban_failure_refuses_with_no_journal_row(coord, graph, journal, decisions, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("decision store down")

    monkeypatch.setattr(decisions, "record", boom)

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == BAN_NOT_RECORDED
    assert _rows(journal) == []
    assert graph.split_calls == 0


def test_prepare_failure_keeps_the_ban(coord, graph, journal, decisions, monkeypatch):
    captured = {}
    real_prepare = journal.prepare

    def boom(**kwargs):
        request = json.loads(kwargs["request_json"])
        captured["new_uuid"] = request["new_uuid"]
        raise GraphOperationError("another operation holds this participant")

    monkeypatch.setattr(journal, "prepare", boom)

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == PREPARE_FAILED
    assert "another operation holds" in result["details"]["error"]
    assert _rows(journal) == []
    assert graph.split_calls == 0
    row = decisions.get(O, captured["new_uuid"])
    assert row is not None and row["decision"] == KEEP_SEPARATE
    monkeypatch.setattr(journal, "prepare", real_prepare)


def _erase_during_planning(coord, monkeypatch, erase):
    """Run ``erase`` after the split has read O and before it prepares its row."""
    collect = coord._collect_split_inputs

    def collect_then_erase(*args, **kwargs):
        out = collect(*args, **kwargs)
        erase()
        return out

    monkeypatch.setattr(coord, "_collect_split_inputs", collect_then_erase)


@pytest.mark.parametrize("erased", [O, EP1])
def test_an_erase_that_ran_while_the_split_was_planned_refuses_prepare(
    coord, graph, journal, monkeypatch, erased
):
    subjects = ErasureSubjectStore(db_path=journal.db_path)

    def erase():
        subjects.record_subjects("erase", [("NODE_UUID", erased)])
        subjects.mark_purged("erase")

    _erase_during_planning(coord, monkeypatch, erase)

    result = _split(coord)

    assert (result["status"], result["reason"]) == ("refused", PREPARE_FAILED)
    assert _rows(journal) == []
    assert graph.split_calls == 0


def test_a_purge_that_finished_while_the_split_was_planned_refuses_prepare(
    coord, graph, journal, monkeypatch
):
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    subjects.record_subjects("erase", [("NODE_UUID", O)])
    _erase_during_planning(coord, monkeypatch, lambda: subjects.mark_purged("erase"))

    result = _split(coord)

    assert (result["status"], result["reason"]) == ("refused", PREPARE_FAILED)
    assert _rows(journal) == []
    assert graph.split_calls == 0


def test_an_erase_of_something_else_does_not_stop_a_split(coord, journal, monkeypatch):
    subjects = ErasureSubjectStore(db_path=journal.db_path)
    _erase_during_planning(
        coord, monkeypatch,
        lambda: subjects.record_subjects("erase", [("NODE_UUID", "someone-else")]),
    )

    assert _split(coord)["status"] == "split"


def test_request_json_never_contains_name_or_embedding(coord, graph, journal):
    result = _split(coord)

    row = journal.get(result["op_id"])
    request_text = row["request_json"]
    assert "Nova Quill" not in request_text
    assert "0.25" not in request_text
    assert "name_embedding" not in request_text
    assert "Nova Quill" in row["before_snapshot_json"]
    assert "name_embedding" in row["before_snapshot_json"]


# --------------------------------------------------------------------------- replay


def test_split_crash_after_prepare_replays_once(coord, graph, journal, monkeypatch):
    prepared = _crash_after_prepare(coord, journal, monkeypatch, "split")
    assert graph.split_calls == 0

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert graph.split_calls == 1
    assert _locks(journal, prepared["op_id"]) == []


def test_split_crash_before_commit_commits_once_without_second_statement(
    coord, graph, journal
):
    original = _crash_before_commit(journal)
    try:
        with pytest.raises(RuntimeError):
            _split(coord)
    finally:
        journal.mark_committed = original  # type: ignore[method-assign]

    prepared = journal.list_by_state("PREPARED")[0]
    assert graph.split_calls == 1

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert graph.split_calls == 1


def test_undo_crash_after_prepare_replays_once(coord, graph, journal, decisions, monkeypatch):
    split = _split_and_commit(coord)
    prepared = _crash_after_prepare(coord, journal, monkeypatch, "undo")
    assert graph.undo_calls == 0

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert decisions.get(O, split["new_uuid"]) is None
    assert graph.undo_calls == 1
    assert _locks(journal, prepared["op_id"]) == []


def test_undo_crash_before_commit_commits_once_without_second_statement(
    coord, graph, journal, decisions
):
    split = _split_and_commit(coord)
    original = _crash_before_commit(journal)
    try:
        with pytest.raises(RuntimeError):
            coord.undo_split(split["op_id"], execute=True)
    finally:
        journal.mark_committed = original  # type: ignore[method-assign]

    prepared = next(
        r for r in journal.list_by_state("PREPARED")
        if r["operation_kind"] == UNDO_KIND
    )
    assert graph.undo_calls == 1

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert decisions.get(O, split["new_uuid"]) is None
    assert graph.undo_calls == 1


def test_replay_with_erased_snapshot_at_before_quarantines_without_statement(
    coord, graph, journal, monkeypatch
):
    prepared = _crash_after_prepare(coord, journal, monkeypatch, "split")
    _set_row(journal, prepared["op_id"], before_snapshot_json=ERASED_MARKER)

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "DRIFTED", diag
    assert journal.get(prepared["op_id"])["state"] == "NEEDS_REVIEW"
    assert "unreplayable row" in journal.get(prepared["op_id"])["last_error"]
    assert graph.split_calls == 0


def test_replay_with_erased_snapshot_at_after_commits(coord, graph, journal):
    original = _crash_before_commit(journal)
    try:
        with pytest.raises(RuntimeError):
            _split(coord)
    finally:
        journal.mark_committed = original  # type: ignore[method-assign]
    prepared = journal.list_by_state("PREPARED")[0]
    _set_row(journal, prepared["op_id"], before_snapshot_json=ERASED_MARKER)

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert graph.split_calls == 1


# --------------------------------------------------------------------------- abstentions


def _split_prepared(coord, journal, monkeypatch):
    return _crash_after_prepare(coord, journal, monkeypatch, "split")


def test_split_none_at_before_fails_releases_locks_and_reports_changed(
    coord, graph, journal
):
    graph.split_override = lambda _g, _kw: None

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == CHANGED
    row = next(r for r in _rows(journal) if r["operation_kind"] == SPLIT_KIND)
    assert row["state"] == "FAILED"
    assert _locks(journal, row["op_id"]) == []
    assert graph.nodes.get(O) is not None
    assert len(graph.nodes) == 1


def test_split_copy_fenced_at_before_fails_releases_locks_and_reports_changed(
    coord, graph, journal
):
    def fence(_g, _kw):
        raise CopyFenced("source_marked")

    graph.split_override = fence

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == CHANGED
    assert result["details"]["fence_reason"] == "source_marked"
    row = next(r for r in _rows(journal) if r["operation_kind"] == SPLIT_KIND)
    assert row["state"] == "FAILED"
    assert _locks(journal, row["op_id"]) == []
    assert len(graph.nodes) == 1


def test_undo_none_at_before_fails_releases_locks_and_reports_changed(
    coord, graph, journal
):
    split = _split_and_commit(coord)
    graph.undo_override = lambda _g, _kw: None

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == CHANGED
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "FAILED"
    assert _locks(journal, undo_row["op_id"]) == []
    assert graph.nodes.get(split["new_uuid"]) is not None


def test_undo_copy_fenced_at_before_fails_releases_locks_and_reports_changed(
    coord, graph, journal
):
    split = _split_and_commit(coord)

    def fence(_g, _kw):
        raise CopyFenced("source_marked")

    graph.undo_override = fence

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == CHANGED
    assert result["details"]["fence_reason"] == "source_marked"
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "FAILED"
    assert _locks(journal, undo_row["op_id"]) == []
    assert graph.nodes.get(split["new_uuid"]) is not None


def test_split_drift_quarantines_and_keeps_locks(coord, graph, journal, monkeypatch):
    prepared = _split_prepared(coord, journal, monkeypatch)
    new_uuid = json.loads(prepared["request_json"])["new_uuid"]
    del graph.nodes[O]

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "DRIFTED", diag
    assert journal.get(prepared["op_id"])["state"] == "NEEDS_REVIEW"
    assert _locks(journal, prepared["op_id"]) == sorted([O, new_uuid])


def test_undo_drift_quarantines_and_keeps_locks(coord, graph, journal, monkeypatch):
    split = _split_and_commit(coord)
    prepared = _crash_after_prepare(coord, journal, monkeypatch, "undo")
    del graph.nodes[split["new_uuid"]]

    outcome, diag = coord.replay_prepared_row(
        prepared, owner_token=prepared["owner_token"]
    )

    assert outcome == "DRIFTED", diag
    assert journal.get(prepared["op_id"])["state"] == "NEEDS_REVIEW"
    assert _locks(journal, prepared["op_id"]) == sorted([O, split["new_uuid"]])


def test_unknown_exception_not_proven_rollback_leaves_row_prepared(coord, graph, journal):
    def boom(_g, _kw):
        raise RuntimeError("driver exploded after maybe-commit")

    graph.split_override = boom

    with pytest.raises(RuntimeError):
        _split(coord)

    row = next(r for r in _rows(journal) if r["operation_kind"] == SPLIT_KIND)
    assert row["state"] == "PREPARED"
    assert row["attempt_count"] == 1
    request = json.loads(row["request_json"])
    assert _locks(journal, row["op_id"]) == sorted([O, request["new_uuid"]])


# --------------------------------------------------------------------------- undo rules


def test_second_undo_after_committed_undo_is_refused_at_load(coord, journal):
    split = _split_and_commit(coord)
    first = coord.undo_split(split["op_id"], execute=True)
    assert first["status"] == "undone"
    rows_before = _rows(journal)

    second = coord.undo_split(split["op_id"], execute=True)

    assert second["status"] == "refused"
    assert second["reason"] == ALREADY_UNDONE
    assert _rows(journal) == rows_before


def test_undo_refused_at_load_when_split_committed_with_committed_undo(
    coord, journal
):
    split = _split_and_commit(coord)
    request = json.loads(journal.get(split["op_id"])["request_json"])
    token = "test-token"
    undo_id = journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind=UNDO_KIND,
        request_json=json.dumps({
            "op_id": "undo-existing",
            "split_op_id": split["op_id"],
            "original_uuid": O,
            "new_uuid": split["new_uuid"],
            "namespace": "default",
            "episode_uuids": request["episode_uuids"],
            "moved_fact_uuids": request["moved_fact_uuids"],
            "rebound_source_keys": [],
            "split_audit_entry": request["split_audit_entry"],
            "requested_at": "2026-01-01T00:00:00+00:00",
            "expected_before_sha256": "x",
        }),
        target_uuid=O,
        target_key=None,
        expected_after_sha256="y",
        reverses_op_id=split["op_id"],
        op_id="undo-existing",
        owner_token=token,
    )
    journal.mark_committed(undo_id, owner_token=token)
    rows_before = _rows(journal)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == ALREADY_UNDONE
    assert _rows(journal) == rows_before
    assert journal.get(split["op_id"])["state"] == "COMMITTED"


def test_undo_refused_inside_apply_when_first_commits_in_between(
    coord, graph, journal, monkeypatch
):
    split = _split_and_commit(coord)
    request = json.loads(journal.get(split["op_id"])["request_json"])
    token = "test-token"
    journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind=UNDO_KIND,
        request_json=json.dumps({
            "op_id": "undo-existing",
            "split_op_id": split["op_id"],
            "original_uuid": O,
            "new_uuid": split["new_uuid"],
            "namespace": "default",
            "episode_uuids": request["episode_uuids"],
            "moved_fact_uuids": request["moved_fact_uuids"],
            "rebound_source_keys": [],
            "split_audit_entry": request["split_audit_entry"],
            "requested_at": "2026-01-01T00:00:00+00:00",
            "expected_before_sha256": "x",
        }),
        target_uuid=O,
        expected_after_sha256="y",
        reverses_op_id=split["op_id"],
        op_id="undo-existing",
        owner_token=token,
    )
    journal.mark_committed("undo-existing", owner_token=token)

    real = journal.committed_split_undo_op_ids
    calls = {"n": 0}

    def fake(split_id):
        calls["n"] += 1
        return [] if calls["n"] == 1 else real(split_id)

    monkeypatch.setattr(journal, "committed_split_undo_op_ids", fake)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == ALREADY_UNDONE
    undo_rows = [r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND]
    new_rows = [r for r in undo_rows if r["op_id"] != "undo-existing"]
    assert len(new_rows) == 1 and new_rows[0]["state"] == "FAILED"
    assert _locks(journal, new_rows[0]["op_id"]) == []
    assert graph.undo_calls == 0


def test_undo_writer_accepts_its_own_undo_committed_by_recovery(
    coord, graph, journal, monkeypatch
):
    _split_and_commit(coord)
    prepared = _crash_after_prepare(coord, journal, monkeypatch, "undo")
    outcome, diag = coord.replay_prepared_row(prepared, owner_token=prepared["owner_token"])
    assert outcome == "REPLAYED", diag

    # The original writer wakes up late, holding a claim that is no longer current.
    result = coord._apply_owned(
        json.loads(prepared["request_json"]), owner_token="late-writer-token"
    )

    assert result["status"] == "undone", result
    assert result["completed_by_other_owner"] is True
    assert journal.get(prepared["op_id"])["state"] == "COMMITTED"
    assert graph.undo_calls == 1


def test_new_entity_uuid_uses_the_canonical_dashed_form(coord):
    new_uuid = _split_and_commit(coord)["new_uuid"]
    assert str(uuidlib.UUID(new_uuid)) == new_uuid


def test_undo_not_committed_split_is_refused_without_writes(coord, journal, decisions):
    token = "t"
    journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind=SPLIT_KIND,
        request_json=json.dumps({"original_uuid": O, "new_uuid": "n", "namespace": "default"}),
        target_uuid=O,
        op_id="prepared-split",
        owner_token=token,
    )
    rows_before = _rows(journal)

    result = coord.undo_split("prepared-split", execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == NOT_COMMITTED
    assert _rows(journal) == rows_before


def test_undo_blocked_when_new_gained_a_mention_or_fact(coord, graph, journal, decisions):
    split = _split_and_commit(coord)
    new_node = graph.nodes[split["new_uuid"]]
    new_node["relationships"].append(
        _rel("MENTIONS", "in", "ep-new", {}, ("Episodic",))
    )
    rows_before = _rows(journal)
    nodes_before = copy.deepcopy(graph.nodes)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == UNDO_BLOCKED
    assert any(
        blocker["reason"] == "new_mention"
        for blocker in result["details"]["blockers"]
    )
    assert _rows(journal) == rows_before
    assert graph.undo_calls == 0
    assert graph.nodes == nodes_before
    assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


def test_undo_blocked_when_original_regained_a_picked_episode_mention(
    coord, graph, journal
):
    split = _split_and_commit(coord)
    graph.nodes[O]["relationships"].append(
        _rel("MENTIONS", "in", EP1, {}, ("Episodic",))
    )

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == UNDO_BLOCKED
    assert any(
        blocker["reason"] == "original_regained_mention"
        for blocker in result["details"]["blockers"]
    )
    assert graph.undo_calls == 0


def test_undo_works_when_split_snapshot_was_erased(coord, graph, journal, decisions):
    split = _split_and_commit(coord)
    _set_row(journal, split["op_id"], before_snapshot_json=ERASED_MARKER)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "undone"
    assert result["counts"]["mentions_moved"] == 2
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "COMMITTED"
    assert graph.nodes.get(split["new_uuid"]) is None
    assert decisions.get(O, split["new_uuid"]) is None


def test_mark_reversed_failure_does_not_fail_committed_undo(
    coord, graph, journal, decisions, monkeypatch
):
    split = _split_and_commit(coord)

    def boom(*_args, **_kwargs):
        raise RuntimeError("mark reversed failed")

    monkeypatch.setattr(journal, "mark_reversed", boom)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "undone"
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "COMMITTED"
    assert journal.get(split["op_id"])["state"] == "COMMITTED"
    assert decisions.get(O, split["new_uuid"]) is None


def test_ban_clear_failure_does_not_fail_committed_undo(
    coord, graph, journal, decisions, monkeypatch
):
    split = _split_and_commit(coord)

    def boom(*_args, **_kwargs):
        raise RuntimeError("decision store down")

    monkeypatch.setattr(decisions, "clear", boom)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "undone"
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "COMMITTED"
    assert journal.get(split["op_id"])["state"] == "REVERSED"
    assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


# --------------------------------------------------------------------------- recovery wiring


def test_classify_prepared_row_covers_both_kinds_and_skips_others(coord, graph):
    split_row = {
        "op_id": "x",
        "operation_kind": "ENTITY_MERGE",
        "request_json": "{}",
    }
    outcome, _ = coord.classify_prepared_row(split_row)
    assert outcome == "SKIP"

    # Unparseable request quarantines.
    bad = {"op_id": "bad", "operation_kind": SPLIT_KIND, "request_json": "{"}
    outcome, diag = coord.classify_prepared_row(bad)
    assert outcome == WOULD_NEEDS_REVIEW
    assert "unparseable" in diag["observed_error"]


def test_reconcile_is_dry_run_only(coord):
    with pytest.raises(NotImplementedError):
        coord.reconcile(dry_run=False)


def test_default_style_dispatcher_handlers_include_both_split_kinds_and_not_unknown(
    coord, graph, journal, monkeypatch
):
    handlers = build_handlers(split=coord)
    assert handlers[SPLIT_KIND] is coord and handlers[UNDO_KIND] is coord

    prepared = _split_prepared(coord, journal, monkeypatch)
    run = SagaReconcileDispatcher(journal=journal, handlers=handlers).observe()
    by_id = {r["op_id"]: r for r in run.rows}
    assert by_id[prepared["op_id"]]["outcome"] != UNKNOWN_KIND
    assert by_id[prepared["op_id"]]["outcome"] == LIVE_OWNER


def test_build_default_dispatcher_registers_split_kind_handlers():
    from menhir.services.saga_preflight import build_default_dispatcher

    built = build_default_dispatcher(object())
    assert SPLIT_KIND in built.handlers
    assert UNDO_KIND in built.handlers
    assert built.handlers[SPLIT_KIND] is built.handlers[UNDO_KIND]


# --------------------------------------------------------------------------- dry-run classify


def test_classify_prepared_row_forecasts_split_and_undo_states(
    coord, graph, journal, monkeypatch
):
    prepared = _split_prepared(coord, journal, monkeypatch)
    outcome, _ = coord.classify_prepared_row(prepared)
    assert outcome == WOULD_REPLAY

    # After the statement landed, classify reports already applied.
    split = json.loads(prepared["request_json"])
    graph._apply_split({
        "original_uuid": O,
        "new_uuid": split["new_uuid"],
        "op_id": prepared["op_id"],
        "labels": ["Entity", "Person"],
        "name": "Nova Quill",
        "episode_uuids": split["episode_uuids"],
        "moved_fact_uuids": split["moved_fact_uuids"],
        "audit_entry": split["split_audit_entry"],
    })
    outcome, _ = coord.classify_prepared_row(prepared)
    assert outcome == WOULD_MARK_ALREADY_APPLIED


# --------------------------------------------------------------------------- G4 split/unmerge guard (Unit 4b)

from menhir.services.split_coordinator import UNMERGE_IN_PROGRESS  # noqa: E402

_MERGE_S, _MERGE_A, _MERGE_P = "merge-s", "merge-a", "merge-peer"
_MERGED_STATE = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}
_RESTORED_STATE = {
    "survivor_present": True, "absorbed_present": True, "lineage_recorded": False,
}


def _insert_unmerge(journal, op_id, *, fact_uuids=None, state="PREPARED"):
    request = {
        "op_id": op_id,
        "merge_op_id": "merge-op-1",
        "survivor_uuid": f"unmerge-survivor-{op_id}",
        "absorbed_uuid": f"unmerge-absorbed-{op_id}",
        "requested_at": "2026-01-01T00:00:00+00:00",
    }
    if fact_uuids is not None:
        request["fact_uuids"] = list(fact_uuids)
    token = f"token-{op_id}"
    journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_UNMERGE",
        request_json=json.dumps(request),
        target_uuid=f"unmerge-absorbed-{op_id}",
        target_key=f"unmerge-pair-{op_id}",
        expected_after_sha256="after",
        op_id=op_id,
        owner_token=token,
    )
    if state == "COMMITTED":
        journal.mark_committed(op_id, owner_token=token)
    elif state == "NEEDS_REVIEW":
        journal.mark_needs_review(op_id, owner_token=token, observed_error="test")
    elif state == "FAILED":
        journal.mark_failed(op_id, owner_token=token, reason="test")
    return journal.get(op_id)


def _insert_unmerge_during_apply(coord, journal, monkeypatch, method_name, unmerge_id):
    real = getattr(coord, method_name)

    def wrapped(*args, **kwargs):
        outcome = real(*args, **kwargs)
        _insert_unmerge(journal, unmerge_id, fact_uuids=["fact-1"])
        return outcome

    monkeypatch.setattr(coord, method_name, wrapped)


def test_split_refused_before_prepare_while_unresolved_unmerge_shares_a_moved_fact(
    coord, graph, journal, decisions
):
    _insert_unmerge(journal, "unmerge-blocking", fact_uuids=["fact-1"])
    rows_before = _rows(journal)

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == UNMERGE_IN_PROGRESS
    assert result["details"]["unmerge_op_id"] == "unmerge-blocking"
    assert _rows(journal) == rows_before
    assert not any(r["operation_kind"] == SPLIT_KIND for r in _rows(journal))
    assert graph.split_calls == 0
    assert decisions.get(O, "any") is None


def test_undo_split_refused_before_prepare_while_unresolved_unmerge_shares_a_moved_fact(
    coord, graph, journal, decisions
):
    split = _split_and_commit(coord)
    _insert_unmerge(journal, "unmerge-blocking", fact_uuids=["fact-1"])
    rows_before = _rows(journal)

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == UNMERGE_IN_PROGRESS
    assert result["details"]["unmerge_op_id"] == "unmerge-blocking"
    assert result["details"]["split_op_id"] == split["op_id"]
    assert _rows(journal) == rows_before
    assert not any(r["operation_kind"] == UNDO_KIND for r in _rows(journal))
    assert graph.undo_calls == 0
    assert journal.get(split["op_id"])["state"] == "COMMITTED"
    assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


def test_split_refused_inside_apply_when_unmerge_appears_after_prepare(
    coord, graph, journal, decisions, monkeypatch
):
    _insert_unmerge_during_apply(
        coord, journal, monkeypatch, "_classify_split_row", "unmerge-late"
    )

    result = _split(coord)

    assert result["status"] == "refused"
    assert result["reason"] == UNMERGE_IN_PROGRESS
    assert result["details"]["unmerge_op_id"] == "unmerge-late"
    assert graph.split_calls == 0
    split_row = next(r for r in _rows(journal) if r["operation_kind"] == SPLIT_KIND)
    assert split_row["state"] == "FAILED"
    assert _locks(journal, split_row["op_id"]) == []
    new_uuid = json.loads(split_row["request_json"])["new_uuid"]
    assert decisions.get(O, new_uuid)["decision"] == KEEP_SEPARATE


def test_undo_split_refused_inside_apply_when_unmerge_appears_after_prepare(
    coord, graph, journal, decisions, monkeypatch
):
    split = _split_and_commit(coord)
    _insert_unmerge_during_apply(
        coord, journal, monkeypatch, "_classify_undo_row", "unmerge-late"
    )

    result = coord.undo_split(split["op_id"], execute=True)

    assert result["status"] == "refused"
    assert result["reason"] == UNMERGE_IN_PROGRESS
    assert result["details"]["unmerge_op_id"] == "unmerge-late"
    assert result["details"]["split_op_id"] == split["op_id"]
    assert graph.undo_calls == 0
    undo_row = next(r for r in _rows(journal) if r["operation_kind"] == UNDO_KIND)
    assert undo_row["state"] == "FAILED"
    assert _locks(journal, undo_row["op_id"]) == []
    assert journal.get(split["op_id"])["state"] == "COMMITTED"
    assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


def test_unresolved_unmerge_with_other_facts_does_not_block_split_or_undo(
    coord, graph, journal, decisions
):
    _insert_unmerge(journal, "unmerge-other", fact_uuids=["fact-other"])

    split = _split(coord)

    assert split["status"] == "split", split
    assert graph.split_calls == 1
    undone = coord.undo_split(split["op_id"], execute=True)
    assert undone["status"] == "undone", undone
    assert graph.undo_calls == 1


@pytest.mark.parametrize("kind", ["split", "undo"])
def test_unresolved_unmerge_without_fact_uuids_blocks(
    kind, coord, graph, journal, decisions
):
    split = _split_and_commit(coord) if kind == "undo" else None
    _insert_unmerge(journal, "unmerge-no-facts")
    rows_before = _rows(journal)

    result = (
        _split(coord)
        if kind == "split"
        else coord.undo_split(split["op_id"], execute=True)
    )

    assert result["status"] == "refused"
    assert result["reason"] == UNMERGE_IN_PROGRESS
    assert result["details"]["unmerge_op_id"] == "unmerge-no-facts"
    assert _rows(journal) == rows_before
    if kind == "split":
        assert graph.split_calls == 0
        assert decisions.get(O, "any") is None
    else:
        assert graph.undo_calls == 0
        assert decisions.get(O, split["new_uuid"])["decision"] == KEEP_SEPARATE


@pytest.mark.parametrize("state", ["COMMITTED", "FAILED"])
def test_resolved_unmerge_does_not_block_split_or_undo(state, coord, graph, journal):
    _insert_unmerge(journal, f"unmerge-{state.lower()}", fact_uuids=["fact-1"], state=state)

    split = _split(coord)
    assert split["status"] == "split", split

    undone = coord.undo_split(split["op_id"], execute=True)
    assert undone["status"] == "undone", undone
    assert graph.split_calls == 1 and graph.undo_calls == 1


class _MergeReplayGraph:
    def __init__(self):
        self.state = dict(_MERGED_STATE)
        self.restore_calls = 0

    def read_merge_copy_epoch(self, survivor_uuid):
        return 0

    def undo_copy_refusal(self, survivor_uuid, *, read_epoch, anchor_uuids):
        return None if read_epoch == 0 else "epoch_moved"

    def fetch_merge_state(self, survivor_uuid, absorbed_uuid):
        return dict(self.state)

    def peers_exist(self, uuids):
        return set(uuids)

    def restore_merge_snapshot(self, **kwargs):
        self.restore_calls += 1
        self.state = dict(_RESTORED_STATE)
        return {"restored": 1}


def _merge_props(uuid):
    return {
        "uuid": uuid, "summary": "summary", "content": "content",
        "source": "claude-code", "source_confidence": 0.7,
    }


def _merge_snapshot_json():
    from menhir.domain import merge_snapshot as ms

    fact_rel = {
        "type": "RELATES_TO",
        "direction": "out",
        "peer_uuid": _MERGE_P,
        "peer_labels": ["Entity"],
        "peer_identity": {"uuid": _MERGE_P},
        "properties": {"uuid": "fact-1", "fact": "a fact"},
    }
    snap = ms.build_snapshot(
        survivor=ms.encode_node(
            uuid=_MERGE_S, labels=["Entity"], properties=_merge_props(_MERGE_S), relationships=[]
        ),
        absorbed=ms.encode_node(
            uuid=_MERGE_A, labels=["Entity"], properties=_merge_props(_MERGE_A),
            relationships=[fact_rel],
        ),
        similarity=0.97,
    )
    return ms.dumps(snap)


def _prepare_recovery_unmerge(journal, op_id="unmerge-crash"):
    from menhir.services.merge_coordinator import merge_state_fingerprint, pair_key

    token = f"token-{op_id}"
    request = {
        "op_id": op_id,
        "merge_op_id": "merge-op-1",
        "survivor_uuid": _MERGE_S,
        "absorbed_uuid": _MERGE_A,
        "requested_at": "2026-01-01T00:00:00+00:00",
        "expected_before_sha256": merge_state_fingerprint(_MERGED_STATE, op_id=op_id),
        "fact_uuids": ["fact-1"],
    }
    journal.prepare(
        erasure_watermark=journal.read_erasure_watermark(),
        operation_kind="ENTITY_UNMERGE",
        request_json=json.dumps(request),
        target_uuid=_MERGE_A,
        target_key=pair_key(_MERGE_S, _MERGE_A),
        before_snapshot_json=_merge_snapshot_json(),
        expected_after_sha256=merge_state_fingerprint(_RESTORED_STATE, op_id=op_id),
        reverses_op_id="merge-op-1",
        op_id=op_id,
        owner_token=token,
    )
    return journal.get(op_id)


def test_crash_with_prepared_unmerge_and_split_fails_first_and_completes_second(
    coord, graph, journal, decisions, monkeypatch
):
    from menhir.services.unmerge_coordinator import UnmergeCoordinator

    prepared_split = _crash_after_prepare(coord, journal, monkeypatch, "split")
    assert prepared_split["state"] == "PREPARED"
    unmerge_row = _prepare_recovery_unmerge(journal)
    merge_graph = _MergeReplayGraph()
    unmerge_coord = UnmergeCoordinator(graph_adapter=merge_graph, journal=journal)

    unmerge_coord.replay_prepared_row(
        unmerge_row, owner_token=unmerge_row["owner_token"]
    )

    assert journal.get(unmerge_row["op_id"])["state"] == "FAILED"
    assert merge_graph.restore_calls == 0
    assert _locks(journal, unmerge_row["op_id"]) == []
    assert journal.get(prepared_split["op_id"])["state"] == "PREPARED"

    outcome, diag = coord.replay_prepared_row(
        journal.get(prepared_split["op_id"]),
        owner_token=prepared_split["owner_token"],
    )

    assert outcome == "REPLAYED", diag
    assert journal.get(prepared_split["op_id"])["state"] == "COMMITTED"
    assert graph.split_calls == 1
    assert _locks(journal, prepared_split["op_id"]) == []


# --------------------------------------------------------------------------- unit 5b: scalar hook


class _RecordingScalarState:
    """The narrow scalar-repair surface the coordinator reports ONE committed op to."""

    def __init__(self, *, raises: bool = False, complete: bool = True) -> None:
        self.raises = raises
        self.complete = complete
        self.calls: list[dict] = []

    def repair_split_reconciliations(
        self, *, committed_splits=None, committed_split_undos=None, allowed_namespaces=None
    ):
        self.calls.append({
            "committed_splits": [dict(op) for op in committed_splits or []],
            "committed_split_undos": [dict(op) for op in committed_split_undos or []],
            "allowed_namespaces": allowed_namespaces,
        })
        if self.raises:
            raise RuntimeError("scalar hook boom")
        split_ids = [op["op_id"] for op in committed_splits or []] if self.complete else []
        undo_ids = [op["op_id"] for op in committed_split_undos or []] if self.complete else []
        return {"split_op_ids": split_ids, "split_undo_op_ids": undo_ids,
                "incomplete_split_op_ids": [], "incomplete_split_undo_op_ids": []}


@pytest.mark.unit
def test_5b_h_coordinator_hook_failure_keeps_split_result_and_reports_pending(
    graph, journal, decisions
):
    hook = _RecordingScalarState(raises=True)
    coord = SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=hook)
    result = _split(coord)
    assert result["status"] == "split" and result["scalar_state"] == "pending"
    assert result["counts"]["moved_facts"] == 1
    assert result["moved_source_keys"] == ["src-move"]
    assert len(hook.calls) == 1
    assert hook.calls[0]["committed_splits"] == [{
        "op_id": result["op_id"], "original_uuid": O,
        "new_uuid": result["new_uuid"], "source_keys": ["src-move"]}]
    assert hook.calls[0]["committed_split_undos"] == []
    assert journal.get(result["op_id"])["state"] == "COMMITTED"


@pytest.mark.unit
def test_5b_h_coordinator_without_a_hook_reports_pending(coord):
    result = _split(coord)
    assert result["status"] == "split" and result["scalar_state"] == "pending"


@pytest.mark.unit
def test_5b_h_coordinator_with_nothing_to_move_reports_not_needed(graph, journal, decisions):
    graph.groundings[O] = [AssertionGrounding("src-both", (EP1, EP3))]
    hook = _RecordingScalarState()
    coord = SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=hook)
    result = _split(coord)
    assert result["status"] == "split" and result["scalar_state"] == "not_needed"
    assert result["moved_source_keys"] == [] and hook.calls == []
    # an undo whose split moved no claims has nothing to move back either
    undone = coord.undo_split(result["op_id"], execute=True)
    assert undone["status"] == "undone" and undone["scalar_state"] == "not_needed"
    assert hook.calls == []


@pytest.mark.unit
def test_5b_h_incomplete_op_from_the_hook_reports_pending(graph, journal, decisions):
    hook = _RecordingScalarState(complete=False)
    coord = SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=hook)
    result = _split(coord)
    assert result["status"] == "split" and result["scalar_state"] == "pending"
    assert len(hook.calls) == 1


@pytest.mark.unit
def test_5b_h_completing_hook_reports_complete_for_split_and_undo(
    graph, journal, decisions
):
    hook = _RecordingScalarState()
    coord = SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=hook)
    result = _split(coord)
    assert result["status"] == "split" and result["scalar_state"] == "complete"
    graph.rebound_source_keys[result["op_id"]] = ["src-move"]
    undone = coord.undo_split(result["op_id"], execute=True)
    assert undone["status"] == "undone" and undone["scalar_state"] == "complete"
    assert hook.calls[-1]["committed_splits"] == []
    assert hook.calls[-1]["committed_split_undos"] == [{
        "op_id": undone["op_id"], "split_op_id": result["op_id"],
        "original_uuid": O, "new_uuid": result["new_uuid"]}]


@pytest.mark.unit
def test_5b_h_previews_and_refusals_never_call_the_hook(graph, journal, decisions):
    hook = _RecordingScalarState()
    coord = SplitCoordinator(
        graph_adapter=graph, journal=journal, decisions=decisions, scalar_state=hook)
    preview = _split(coord, execute=False)
    assert preview["status"] == "preview" and "scalar_state" not in preview
    refusal = _split(coord, episode_uuids=[])
    assert refusal["status"] == "refused" and "scalar_state" not in refusal
    assert hook.calls == []
    executed = _split(coord)
    assert executed["status"] == "split"
    before = len(hook.calls)
    undo_preview = coord.undo_split(executed["op_id"], execute=False)
    assert undo_preview["status"] == "preview" and "scalar_state" not in undo_preview
    assert len(hook.calls) == before
