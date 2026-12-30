"""MergeCoordinator's durable keep-separate / operator-approval gates.

Offline. Real coordinators, real ``GraphOperationsJournal`` and ``MergePairDecisionStore`` over
``tmp_path``; only the graph is faked. Each test names the invariant it pins (I1-I8).

The fake graph reports a pair's lineages (each node's own uuid plus everything it has absorbed) so
the coordinator's lineage read can be exercised without Neo4j, exactly as the real repository fills
``MergeEligibility.survivor_lineage`` / ``absorbed_lineage``.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from menhir.domain import merge_eligibility as me
from menhir.domain import merge_snapshot as ms
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.merge_pair_decisions import (
    APPROVED,
    KEEP_SEPARATE,
    MergePairDecisionStore,
)
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.services import auto_mutation_policy as amp
from menhir.services.merge_coordinator import (
    APPROVAL_SUPERSEDED,
    DECISION_STORE_UNAVAILABLE,
    MergeCoordinator,
    pair_key,
)

pytestmark = pytest.mark.unit

_BOTH = {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False}
_GONE = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}


def _modes(monkeypatch, merge: str | None) -> None:
    if merge is None:
        monkeypatch.delenv("MENHIR_AUTO_MERGE_MODE", raising=False)
    else:
        monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", merge)


class _Graph:
    """Merge adapter with a mutable graph state and per-node ``merged_from`` lineages."""

    def __init__(self, *, allowed=True, reason_code=me.ELIGIBLE, lineages=None):
        self.allowed = allowed
        self.reason_code = reason_code
        self.lineage: dict[str, list[str]] = dict(lineages or {})
        self.state = dict(_BOTH)
        self.stamp = None
        self.merge_calls = 0
        self.capture_calls = 0
        self.eligibility_calls = 0
        #: When True, ``evaluate_merge_eligibility`` raises (a transient read failure at gate 2).
        self.raise_on_eligibility = False
        #: Optional per-call ``(state, stamp)`` script for ``fetch_merge_state``; the last entry
        #: repeats. Lets a test flip the graph between the classify read and gate 2's re-read.
        self.fetch_states: list[tuple[dict, str | None]] | None = None
        self._fetch_calls = 0

    def _lineage(self, uuid):
        return (uuid, *self.lineage.get(uuid, ()))

    def evaluate_merge_eligibility(self, survivor_uuid, absorbed_uuid):
        self.eligibility_calls += 1
        if self.raise_on_eligibility:
            raise RuntimeError("eligibility read unavailable")
        return me.MergeEligibility(
            allowed=self.allowed,
            reason_code=self.reason_code,
            diagnostics={} if self.allowed else {"reason": self.reason_code},
            survivor_lineage=self._lineage(survivor_uuid),
            absorbed_lineage=self._lineage(absorbed_uuid),
        )

    def capture_merge_snapshot(self, survivor_uuid, absorbed_uuid, *, similarity=None):
        self.capture_calls += 1
        def node(u):
            return ms.encode_node(uuid=u, labels=["Entity"], properties={}, relationships=[])
        return ms.build_snapshot(
            survivor=node(survivor_uuid), absorbed=node(absorbed_uuid), similarity=similarity
        )
    def read_merge_copy_epoch(self, survivor_uuid):
        return 0

    def merge_copy_refusal(self, survivor_uuid, absorbed_uuid, *, read_epoch):
        return None if read_epoch == 0 else "epoch_moved"

    def fetch_merge_state(self, survivor_uuid, absorbed_uuid):
        if self.fetch_states is not None:
            idx = min(self._fetch_calls, len(self.fetch_states) - 1)
            self._fetch_calls += 1
            state, stamp = self.fetch_states[idx]
            return {**state, "last_merge_op_id": stamp}
        return {**self.state, "last_merge_op_id": self.stamp}

    def merge_entity(self, survivor_uuid, absorbed_uuid, *, similarity, read_epoch, operation_id=None,
                     expected_fact_uuids=None, expected_mention_surfaces=None):
        self.merge_calls += 1
        self.state = dict(_GONE)
        self.stamp = operation_id
        self.lineage.setdefault(survivor_uuid, []).append(absorbed_uuid)
        return {"merged": 1}


@pytest.fixture
def decisions(tmp_path) -> MergePairDecisionStore:
    return MergePairDecisionStore(db_path=tmp_path / "decisions.db")


@pytest.fixture
def journal(tmp_path) -> GraphOperationsJournal:
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _coord(graph, journal, decisions):
    return MergeCoordinator(graph_adapter=graph, journal=journal, decisions=decisions)


def _merge(coord, s="s", a="a", similarity=0.97):
    return coord.merge(survivor_uuid=s, absorbed_uuid=a, similarity=similarity)


def _rows(journal) -> list[dict]:
    with sqlite3.connect(journal.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM graph_operations")]


def _pending(action=amp.MERGE_PROPOSAL) -> list[dict]:
    return PendingActionStore().fetch_pending(action, limit=100)


# =========================================================================== 1,2 keep_separate veto
@pytest.mark.parametrize("mode", ["off", "propose", "on"])
def test_1_automatic_merge_refused_when_pair_kept_separate(monkeypatch, journal, decisions, mode):
    """I3: keep_separate blocks an automatic merge in every mode; nothing journaled, no proposal."""
    _modes(monkeypatch, mode)
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", KEEP_SEPARATE)

    result = _merge(coord)

    assert result["merged"] == 0 and result["reason"] == me.KEPT_SEPARATE
    assert _rows(journal) == []
    assert graph.merge_calls == 0 and graph.capture_calls == 0
    assert _pending() == []


@pytest.mark.parametrize("mode", ["off", "propose", "on"])
def test_2_automatic_merge_refused_when_pair_kept_separate_reversed(
    monkeypatch, journal, decisions, mode
):
    """I3: the same refusal holds with survivor/absorbed swapped."""
    _modes(monkeypatch, mode)
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("a", "s", KEEP_SEPARATE)

    result = _merge(coord, s="s", a="a")

    assert result["merged"] == 0 and result["reason"] == me.KEPT_SEPARATE
    assert _rows(journal) == [] and _pending() == []


# =========================================================================== 3 lineage
@pytest.mark.parametrize("mode", ["off", "on"])
def test_3_lineage_crossing_keep_separate_refused_both_directions(
    monkeypatch, journal, decisions, mode
):
    """I3/I5: A|B kept separate, X absorbed B -> A<-X and X<-A are both refused."""
    _modes(monkeypatch, mode)
    graph = _Graph(lineages={"X": ["B"]})
    coord = _coord(graph, journal, decisions)
    decisions.record("A", "B", KEEP_SEPARATE)

    r1 = _merge(coord, s="A", a="X")
    r2 = _merge(coord, s="X", a="A")

    assert r1["merged"] == 0 and r1["reason"] == me.KEPT_SEPARATE
    assert r2["merged"] == 0 and r2["reason"] == me.KEPT_SEPARATE
    assert pair_key("A", "B") in r1["diagnostics"]["blocking_pairs"]
    assert _rows(journal) == []


# =========================================================================== 4 approval bypasses switch
def test_4_approval_merges_eligible_pair_in_mode_off_and_request_carries_decision_id(
    monkeypatch, journal, decisions
):
    """I1: an operator approval bypasses the switch; the journaled request carries the decision id."""
    _modes(monkeypatch, "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)

    result = coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert result["merged"] == 1
    op_id = result["op_id"]
    row = journal.get(op_id)
    assert row["state"] == "COMMITTED"
    request = json.loads(row["request_json"])
    stored = decisions.get("s", "a")
    assert request["operator_approval"] == {"decision_id": stored["decision_id"]}
    assert stored["decision"] == APPROVED


def test_4b_approval_similarity_defaults_to_zero_not_invented(monkeypatch, journal, decisions):
    _modes(monkeypatch, "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")
    (row,) = _rows(journal)
    assert json.loads(row["request_json"])["similarity"] == 0.0


def test_4c_approval_supersedes_the_direct_pairs_own_keep_separate(monkeypatch, journal, decisions):
    """An explicit approval overwrites this pair's own earlier keep_separate."""
    _modes(monkeypatch, "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", KEEP_SEPARATE)
    # automatic is refused first...
    assert _merge(coord)["reason"] == me.KEPT_SEPARATE
    # ...but an approval supersedes it.
    assert coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")["merged"] == 1


# =========================================================================== 5 eligibility still applies
@pytest.mark.parametrize("reason", [
    me.PREVIOUSLY_UNMERGED, me.USER_FLAGGED, me.MEMORY_RETIRED,
    me.NAMESPACE_MISMATCH, me.NON_ACTIVE_FRESHNESS,
])
def test_5_approval_refused_by_eligibility_leaves_stored_decision(
    monkeypatch, journal, decisions, reason
):
    """I2: an ineligible pair is refused and any stored decision is left untouched."""
    _modes(monkeypatch, "off")
    graph = _Graph(allowed=False, reason_code=reason)
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", KEEP_SEPARATE)
    before = decisions.get("s", "a")

    result = coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert result["merged"] == 0 and result["reason"] == reason
    assert _rows(journal) == []
    assert decisions.get("s", "a") == before


def test_5b_approval_refused_when_journal_proves_a_prior_unmerge(monkeypatch, journal, decisions):
    """The journal half of PREVIOUSLY_UNMERGED is checked first, too."""
    _modes(monkeypatch, "off")
    _insert(journal, "unmerge-1", "ENTITY_UNMERGE", "COMMITTED", pair_key("s", "a"))
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", KEEP_SEPARATE)
    before = decisions.get("s", "a")

    result = coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert result["merged"] == 0 and result["reason"] == me.PREVIOUSLY_UNMERGED
    assert decisions.get("s", "a") == before


def test_5c_oversize_snapshot_still_abstains_for_an_approved_merge(monkeypatch, journal, decisions):
    """I2: the snapshot ceiling still applies to an approved merge."""
    from menhir.services.merge_coordinator import MERGE_SNAPSHOT_TOO_LARGE
    _modes(monkeypatch, "off")
    monkeypatch.setattr(ms, "MAX_SNAPSHOT_BYTES", 200)
    graph = _Graph()
    coord = _coord(graph, journal, decisions)

    result = coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert result["merged"] == 0 and result["reason"] == MERGE_SNAPSHOT_TOO_LARGE
    assert graph.merge_calls == 0 and _rows(journal) == []


# =========================================================================== 6,7,8,9,13 gate 2
def test_6_crash_after_prepare_of_an_approved_merge_replays_and_merges(
    monkeypatch, journal, decisions
):
    """I1: with mode off, a replayed approved merge still merges (approval is durable)."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)

    # Crash right after PREPARE, before the mutation.
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")
    (row,) = journal.list_by_state("PREPARED")

    # Replay under mode off: the approval still bypasses the switch.
    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    outcome, _ = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(row["op_id"])["state"] == "COMMITTED"
    assert graph.merge_calls == 1


def test_7_replay_after_later_keep_separate_fails_and_leaves_graph_untouched(
    monkeypatch, journal, decisions
):
    """I3: a keep_separate recorded after PREPARE supersedes the approval on replay."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")
    (row,) = journal.list_by_state("PREPARED")

    # The operator changes their mind before the row is replayed.
    coord.keep_separate("s", "a")

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"  # the row was processed (closed FAILED), not left dangling
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0
    assert journal.list_by_state("PREPARED") == [], "the fence is released"


def test_8_stale_decision_id_is_approval_superseded(monkeypatch, journal, decisions):
    """I1: two approvals; the first op's decision_id no longer current -> APPROVAL_SUPERSEDED."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")
    (first_row,) = journal.list_by_state("PREPARED")

    # A second decision for the same pair (a fresh decision_id) supersedes the first.
    decisions.record("s", "a", APPROVED)

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    outcome, _ = coord.replay_prepared_row(first_row, owner_token=first_row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(first_row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0


def test_8b_gate2_directly_returns_approval_superseded(journal, decisions):
    """Unit: gate 2 marks a stale approval APPROVAL_SUPERSEDED (no graph work)."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", APPROVED)
    request = {
        "op_id": "op-x", "survivor_uuid": "s", "absorbed_uuid": "a", "similarity": 0.5,
        "operator_approval": {"decision_id": "stale-id"},
    }
    out = coord._gate2_decision(request)
    assert out["reason"] == APPROVAL_SUPERSEDED


def test_9_automatic_merge_prepared_then_kept_separate_fails_before_gate2(
    monkeypatch, journal, decisions
):
    """I3: an automatic PREPARED merge whose pair is kept separate before gate 2 fails, unmerged."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord)
    (row,) = journal.list_by_state("PREPARED")

    coord.keep_separate("s", "a")

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    outcome, _ = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0


def test_13_old_format_request_without_operator_approval_follows_the_mode_check(
    monkeypatch, journal, decisions
):
    """A row PREPARED by an older version (no operator_approval) is treated as automatic."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord)
    (row,) = journal.list_by_state("PREPARED")
    assert "operator_approval" not in json.loads(row["request_json"])

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    outcome, _ = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0


# =========================================================================== 10 store failure (I4)
def test_10a_store_failure_at_gate1_fails_closed_no_merge(monkeypatch, journal, decisions):
    """I4: a store read failure at gate 1 refuses the merge and journals nothing."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)

    def boom(*a, **k):
        raise RuntimeError("decision store down")

    monkeypatch.setattr(decisions, "kept_separate_between", boom)
    result = _merge(coord)

    assert result["merged"] == 0 and result["reason"] == DECISION_STORE_UNAVAILABLE
    assert _rows(journal) == [] and graph.merge_calls == 0


def test_10b_store_failure_at_gate2_closes_op_failed(monkeypatch, journal, decisions):
    """I4: a store read failure at gate 2 closes the op FAILED with nothing mutated."""
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord)
    (row,) = journal.list_by_state("PREPARED")

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    monkeypatch.setattr(decisions, "kept_separate_between",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    outcome, _ = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0


# =========================================================================== 11,12 keep_separate reporting
def _insert(journal, op_id, kind, state, key, *, created_at="2026-11-26T00:00:00Z"):
    journal._ensure_ready()
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind, target_key, request_json, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (op_id, kind, key, json.dumps({}), state, created_at,
             created_at),
        )


def test_11a_keep_separate_reports_an_in_flight_prepared_op(journal, decisions):
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    _insert(journal, "op-p", "ENTITY_MERGE", "PREPARED", pair_key("s", "a"))

    result = coord.keep_separate("s", "a")

    assert result["in_flight_op_id"] == "op-p"
    assert decisions.get("s", "a")["decision"] == KEEP_SEPARATE


def test_11b_keep_separate_reports_a_committed_unreversed_op(journal, decisions):
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    _insert(journal, "op-c", "ENTITY_MERGE", "COMMITTED", pair_key("s", "a"))

    result = coord.keep_separate("s", "a")

    assert result["already_merged_op_id"] == "op-c"
    assert decisions.get("s", "a")["decision"] == KEEP_SEPARATE


def test_12_keep_separate_leaves_a_proposal_now_naming_another_survivor(journal, decisions):
    """The proposal row is keyed per absorbed node: drop it ONLY if it still names this pair."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    # absorbed A's proposal now names survivor C (a stale/mismatched row for pair A,B).
    store.record_proposals(amp.MERGE_PROPOSAL, [("A", "C", '{"reason":"x"}')])

    coord.keep_separate("A", "B")

    rows = _pending()
    assert [r["node_uuid"] for r in rows] == ["A"], "a row naming survivor C must survive"


def test_12b_keep_separate_drops_a_proposal_for_this_exact_pair(journal, decisions):
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    store.record_proposals(amp.MERGE_PROPOSAL, [("A", "B", '{"reason":"x"}')])

    coord.keep_separate("A", "B")

    assert _pending() == []


def test_11c_keep_separate_finds_a_merge_behind_a_large_newer_backlog(
    journal, decisions
):
    """A >1000-row backlog of unrelated COMMITTED merges must not hide the pair's own op.

    The old implementation listed the OLDEST 1000 rows per state and filtered in Python, so a pair
    whose merge sat behind 1000+ older unrelated rows was reported as not-yet-merged. The bounded
    per-pair read returns THIS pair's newest op regardless of the backlog.
    """
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    journal._ensure_ready()
    key = pair_key("s", "a")
    # 1200 unrelated COMMITTED merges, all OLDER than the real op for this pair.
    with sqlite3.connect(journal.db_path) as conn:
        conn.executemany(
            "INSERT INTO graph_operations (op_id, operation_kind, target_key, request_json, state, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (f"op-x{i}", "ENTITY_MERGE", pair_key(f"u{i}", f"v{i}"), "{}", "COMMITTED",
                 f"2026-02-01T00:{i // 60:02d}:{i % 60:02d}Z", "2026-02-01T00:00:00Z")
                for i in range(1200)
            ],
        )
        conn.commit()
    # The real op for this pair, NEWEST of all.
    _insert(journal, "op-real", "ENTITY_MERGE", "COMMITTED", key, created_at="2026-09-01T00:00:00Z")

    result = coord.keep_separate("s", "a")

    assert result["already_merged_op_id"] == "op-real"


def test_11d_keep_separate_does_not_report_a_committed_merge_whose_unmerge_committed(
    journal, decisions
):
    """A committed merge whose unmerge already committed is a split pair, not an "already merged" one.

    Having unmerged the pair, the journal proves it may never merge again; reporting
    ``already_merged_op_id`` here would wrongly imply the pair is joined.
    """
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    key = pair_key("s", "a")
    _insert(journal, "op-merge", "ENTITY_MERGE", "COMMITTED", key)
    _insert(journal, "op-unmerge", "ENTITY_UNMERGE", "COMMITTED", key)

    result = coord.keep_separate("s", "a")

    assert "already_merged_op_id" not in result
    assert decisions.get("s", "a")["decision"] == KEEP_SEPARATE


def test_12c_reverse_direction_proposal_is_dropped_after_an_approved_merge(
    monkeypatch, journal, decisions
):
    """A proposal recorded in the REVERSE direction (node=survivor, source=absorbed) is dropped too.

    The saga drops the proposal keyed by the absorbed node via ``complete_proposals``; a row recorded
    the other way round must also be removed once the merge commits.
    """
    _modes(monkeypatch, "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    # Reverse direction: node_uuid = survivor (s), source_uuid = absorbed (a).
    store.record_proposals(amp.MERGE_PROPOSAL, [("s", "a", '{"reason":"x"}')])
    assert [r["node_uuid"] for r in _pending()] == ["s"]

    result = coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert result["merged"] == 1
    assert _pending() == [], "the reverse-direction proposal is dropped"


def test_12d_reverse_direction_proposal_naming_another_survivor_survives(
    monkeypatch, journal, decisions
):
    """The reverse-direction drop is conditional: a row now naming a different source is left alone."""
    _modes(monkeypatch, "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    # node_uuid = survivor (s), but source_uuid names C, not the absorbed node a.
    store.record_proposals(amp.MERGE_PROPOSAL, [("s", "C", '{"reason":"x"}')])

    coord.approve_merge(survivor_uuid="s", absorbed_uuid="a")

    assert [r["node_uuid"] for r in _pending()] == ["s"], "a row naming another source survives"


def test_clear_decision_removes_the_direct_pair_row(journal, decisions):
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("s", "a", KEEP_SEPARATE)
    assert coord.clear_decision("s", "a") is True
    assert decisions.get("s", "a") is None


# =========================================================================== 8 unchanged default (I8)
def test_8i8_defaults_with_no_decisions_behave_as_before(monkeypatch, journal, decisions):
    """I8: with no proposals/decisions and default settings, behaviour is unchanged."""
    _modes(monkeypatch, None)  # unset -> default "propose"
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    assert amp.auto_merge_mode() == "propose"

    result = _merge(coord)

    assert result == {"merged": 0, "reason": amp.AUTO_MERGE_PROPOSED}
    (proposal,) = _pending()
    assert proposal["node_uuid"] == "a" and proposal["source_uuid"] == "s"


# =========================================================================== 14,15 lineage-crossing approval
def test_14_approval_refused_when_a_lineage_crossing_keep_separate_exists(
    monkeypatch, journal, decisions
):
    """I2/I3: A|B kept separate, X absorbed B -> approving A<-X or X<-A is refused, nothing written.

    The direct pair's own row is the one whose pair_key is ``pair_key(survivor, absorbed)``; a row
    that merely has one uuid in each lineage is a lineage-crossing veto, never superseded by an
    approval.
    """
    _modes(monkeypatch, "off")
    graph = _Graph(lineages={"X": ["B"]})
    coord = _coord(graph, journal, decisions)
    decisions.record("A", "B", KEEP_SEPARATE)

    r1 = coord.approve_merge(survivor_uuid="A", absorbed_uuid="X")
    r2 = coord.approve_merge(survivor_uuid="X", absorbed_uuid="A")

    assert r1["merged"] == 0 and r1["reason"] == me.KEPT_SEPARATE
    assert r2["merged"] == 0 and r2["reason"] == me.KEPT_SEPARATE
    assert pair_key("A", "B") in r1["diagnostics"]["blocking_pairs"]
    assert pair_key("A", "B") in r2["diagnostics"]["blocking_pairs"]
    assert _rows(journal) == [], "nothing journaled"
    assert graph.merge_calls == 0 and graph.capture_calls == 0
    assert decisions.get("A", "X") is None, "no approved row written for A|X"
    assert decisions.get("X", "A") is None, "no approved row written for X|A"


def test_15_replay_of_approved_merge_fails_when_a_lineage_crossing_keep_separate_is_recorded(
    monkeypatch, journal, decisions
):
    """I3: a lineage-crossing keep_separate recorded after PREPARE closes the replay FAILED.

    Gate 2 must not treat the crossing row as the direct pair's own row: the approval supersedes
    only ``pair_key(survivor, absorbed)``.
    """
    _modes(monkeypatch, "on")
    graph = _Graph(lineages={"X": ["B"]})
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    coord.approve_merge(survivor_uuid="A", absorbed_uuid="X")
    (row,) = journal.list_by_state("PREPARED")

    # The operator keeps a sub-identity of the absorbed tree apart before the row is replayed.
    coord.keep_separate("A", "B")

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"  # the row was processed (closed FAILED), not left dangling
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0
    assert journal.list_by_state("PREPARED") == [], "the fence is released"


# =========================================================================== gate 2 eligibility fail-closed (I3/I4)
def test_16_gate2_eligibility_read_failure_leaves_row_prepared_then_replay_fails(
    monkeypatch, journal, decisions
):
    """I4: an eligibility read failure at gate 2 RAISES; nothing is mutated or closed.

    The read must not degrade to a fallback eligibility with empty lineages, which would run the
    lineage check against the direct pair only and FAIL OPEN. Because nothing was mutated the row
    stays PREPARED for the reconciler, exactly as a ``fetch_merge_state`` failure does in
    ``_classify_replay``. A later replay, with the read working and a lineage-crossing
    keep_separate recorded, must then close the op FAILED -- proof the real lineages were used.
    """
    _modes(monkeypatch, "on")
    graph = _Graph(lineages={"X": ["B"]})
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord, s="A", a="X")
    (row,) = journal.list_by_state("PREPARED")

    # Gate 2's eligibility read now blows up. The op must not be mutated or closed.
    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    graph.raise_on_eligibility = True
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "FAILED"
    assert graph.merge_calls == 0
    assert journal.get(row["op_id"])["state"] == "PREPARED", "left for the reconciler"

    # The read recovers; the operator keeps a sub-identity of the absorbed tree apart. The replay
    # must now close FAILED, which only holds if the lineage check ran against the real lineages.
    graph.raise_on_eligibility = False
    coord.keep_separate("A", "B")
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert journal.get(row["op_id"])["state"] == "FAILED"
    assert graph.merge_calls == 0


def test_17_gate2_not_allowed_with_graph_unchanged_closes_op_failed(
    monkeypatch, journal, decisions
):
    """I3: gate 2 refuses a pair eligibility no longer allows, with NOTHING mutated.

    The op is proven to be at the before-state, so it closes FAILED with the eligibility reason and
    ``merge_entity`` is never called (it could become allowed in between with the lineage
    unchecked).
    """
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord)
    (row,) = journal.list_by_state("PREPARED")

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    graph.allowed = False
    graph.reason_code = me.USER_FLAGGED
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert graph.merge_calls == 0
    closed = journal.get(row["op_id"])
    assert closed["state"] == "FAILED"
    assert me.USER_FLAGGED in str(closed.get("last_error") or closed.get("reason") or
                                  closed.get("observed_error") or "")


def test_18_gate2_not_allowed_but_already_applied_by_this_op_commits(
    monkeypatch, journal, decisions
):
    """I5: a not-allowed gate 2 must not mark FAILED when THIS op already applied the merge.

    The row reaches gate 2 at the before-state, then -- as a stalled earlier owner of the same op
    would leave it -- the freshly re-read state is the after-state carrying THIS op's stamp. The op
    is committed and reported merged, with no second mutation.
    """
    _modes(monkeypatch, "on")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    monkeypatch.setattr(coord, "_apply", lambda request, owner_token: {"crashed": True})
    _merge(coord)
    (row,) = journal.list_by_state("PREPARED")
    op_id = row["op_id"]

    monkeypatch.setattr(coord, "_apply", MergeCoordinator._apply.__get__(coord, MergeCoordinator))
    graph.allowed = False
    graph.reason_code = me.USER_FLAGGED
    # The classify read sees the before-state; the state re-read by the adjudication carries THIS
    # op's stamp, so the merge is recognized as already applied by this very operation.
    graph.fetch_states = [(dict(_BOTH), None), (dict(_GONE), op_id)]
    outcome, _diag = coord.replay_prepared_row(row, owner_token=row["owner_token"])

    assert outcome == "REPLAYED"
    assert graph.merge_calls == 0
    assert journal.get(op_id)["state"] == "COMMITTED"
