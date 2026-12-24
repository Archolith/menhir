"""``decide_merge_proposal`` answers a proposal through the coordinator (I3/I5/I6, I8).

Offline. A real ``MergeCoordinator`` over real ``GraphOperationsJournal`` /
``MergePairDecisionStore`` (``tmp_path``, autouse-redirected) with a fake graph, plus a fake
proposal adapter. All uuids and names are invented.
"""

from __future__ import annotations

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
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.merge_proposal_service import decide_merge_proposal

pytestmark = pytest.mark.unit

_BOTH = {"survivor_present": True, "absorbed_present": True, "lineage_recorded": False}
_GONE = {"survivor_present": True, "absorbed_present": False, "lineage_recorded": True}


class _Graph:
    """Merge adapter with mutable graph state, mirroring the decision-gate tests' fake."""

    def __init__(self) -> None:
        self.state = dict(_BOTH)
        self.stamp = None
        self.merge_calls = 0

    def evaluate_merge_eligibility(self, survivor_uuid, absorbed_uuid):
        return me.MergeEligibility(
            allowed=True, reason_code=me.ELIGIBLE, diagnostics={},
            survivor_lineage=(survivor_uuid,), absorbed_lineage=(absorbed_uuid,),
        )

    def capture_merge_snapshot(self, survivor_uuid, absorbed_uuid, *, similarity=None):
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
        return {**self.state, "last_merge_op_id": self.stamp}

    def merge_entity(self, survivor_uuid, absorbed_uuid, *, similarity, read_epoch, operation_id=None,
                     expected_fact_uuids=None, expected_mention_surfaces=None):
        self.merge_calls += 1
        self.similarity = similarity
        self.state = dict(_GONE)
        self.stamp = operation_id
        return {"merged": 1}


class _FakeAdapter:
    def __init__(self, *, persons=None, namespaces=None, proposals=None) -> None:
        self.persons = dict(persons or {})
        self.namespaces = dict(namespaces or {})
        self.proposals = list(proposals or [])

    def fetch_identity_proposals(self, *, namespace, limit, entity_uuids=None):
        rows = list(self.proposals)
        if entity_uuids is not None:
            wanted = set(entity_uuids)
            rows = [r for r in rows if r.get("entity_uuid") in wanted or r.get("proposed_uuid") in wanted]
        return {"proposals": rows, "sampled": False}

    def fetch_entity_kinds(self, uuids, namespace):
        return {u: self.persons[u] for u in uuids if u in self.persons}

    def fetch_node_namespaces(self, uuids):
        return {u: self.namespaces[u] for u in uuids if u in self.namespaces}

    def fetch_profile_entity(self, *, node_uuid, namespace):
        return {"uuid": node_uuid, "name": f"Person {node_uuid}", "entity_kind": "person"}

    def fetch_profile_facts(self, *, node_uuids, namespace, limit):
        return []

    def fetch_mention_bands(self, *, node_uuid, namespace, edge_limit):
        return {"mentions": [], "existing_uuids": [], "sampled": False}

    def fetch_profile_mentions(self, *, node_uuids, namespace, surface_limit):
        return {"mention_count": 0, "first_seen": None, "last_seen": None, "surfaces": [],
                "sampled": False}


def _coord(graph, journal, decisions):
    return MergeCoordinator(graph_adapter=graph, journal=journal, decisions=decisions)


@pytest.fixture
def decisions(tmp_path):
    return MergePairDecisionStore(db_path=tmp_path / "decisions.db")


@pytest.fixture
def journal(tmp_path):
    return GraphOperationsJournal(db_path=tmp_path / "ops.db")


def _mention_row(entity: str, proposed: str) -> dict:
    return {"entity_uuid": entity, "proposed_uuid": proposed, "namespace": "default",
            "episode_uuid": "ep-1", "name": "Alias", "b": None, "c": None}


def test_approve_merges_a_pair_with_a_current_proposal(monkeypatch, journal, decisions) -> None:
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    PendingActionStore().record_proposals(
        amp.MERGE_PROPOSAL, [("abs", "surv", '{"similarity": 0.87}')])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "merged"
    assert result["op_id"]
    assert graph.merge_calls == 1
    assert graph.similarity == 0.87, "the recorded similarity reaches the merge audit"


def test_approve_without_a_proposal_is_refused(monkeypatch, journal, decisions) -> None:
    """approve answers proposals only: with none listed for this pair, it refuses."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "refused" and result["reason"] == "no_proposal"
    assert graph.merge_calls == 0


def test_clear_reports_removed_true_when_a_row_was_deleted(journal, decisions) -> None:
    """``removed`` is True when a stored decision existed and was deleted."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("surv", "abs", KEEP_SEPARATE)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="clear", namespace="default"
    )

    assert result["status"] == "cleared"
    assert result["removed"] is True


def test_clear_reports_removed_false_when_there_was_no_row(journal, decisions) -> None:
    """``removed`` is False when there was no stored decision to delete."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="clear", namespace="default"
    )

    assert result["status"] == "cleared"
    assert result["removed"] is False


def test_keep_separate_records_the_decision(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs",
        decision="keep_separate", namespace="default",
    )

    assert result["status"] == "kept_separate"
    assert decisions.get("surv", "abs")["decision"] == KEEP_SEPARATE
    assert graph.merge_calls == 0


def test_keep_separate_reports_an_in_flight_op(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    journal._ensure_ready()
    import sqlite3

    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind, target_key, request_json, "
            "state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("op-p", "ENTITY_MERGE", "abs::surv", "{}", "PREPARED",
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs",
        decision="keep_separate", namespace="default",
    )

    assert result["in_flight_op_id"] == "op-p"


def test_clear_removes_the_decision(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("surv", "abs", KEEP_SEPARATE)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="clear", namespace="default"
    )

    assert result["status"] == "cleared"
    assert decisions.get("surv", "abs") is None


def test_clear_works_when_one_entity_is_gone(journal, decisions) -> None:
    """clear respects the caller's silo using whichever entity is still visible."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("surv", "abs", KEEP_SEPARATE)
    # Only ``surv`` is still visible; ``abs`` has since gone.
    adapter = _FakeAdapter(
        persons={"surv": "person"},
        namespaces={"surv": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="clear", namespace="default"
    )

    assert result["status"] == "cleared"
    assert decisions.get("surv", "abs") is None


def test_clear_with_neither_entity_visible_is_refused(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    decisions.record("surv", "abs", KEEP_SEPARATE)
    adapter = _FakeAdapter(persons={}, namespaces={})

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="clear", namespace="default"
    )

    assert result["status"] == "refused" and result["reason"] == "not_found"
    assert decisions.get("surv", "abs") is not None, "nothing was cleared"


def test_foreign_pair_decision_is_refused(journal, decisions) -> None:
    """I5: a pair outside the caller's silo cannot be decided on."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={},
        namespaces={"surv": "other", "abs": "other"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs",
        decision="keep_separate", namespace="default",
    )

    assert result["status"] == "refused" and result["reason"] == "not_found"
    assert decisions.get("surv", "abs") is None


def test_cross_namespace_pair_decision_is_refused(journal, decisions) -> None:
    """I5: a pair spanning two silos is never decided, even unscoped."""
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "silo-a", "abs": "silo-b"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs",
        decision="approve", namespace=None,
    )

    assert result["status"] == "refused" and result["reason"] == "not_found"
    assert graph.merge_calls == 0


def test_invalid_decision_is_refused(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs",
        decision="nonsense", namespace="default",
    )

    assert result["status"] == "refused" and result["reason"] == "invalid_decision"


def test_self_pair_is_refused(journal, decisions) -> None:
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(persons={"surv": "person"}, namespaces={"surv": "default"})

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="surv",
        decision="keep_separate", namespace="default",
    )

    assert result["status"] == "refused" and result["reason"] == "not_found"


def test_mentions_backed_approve_merges(monkeypatch, journal, decisions) -> None:
    """A proposal sourced only from the MENTIONS ``p`` key satisfies approve."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "merged"
    assert decisions.get("surv", "abs")["decision"] == APPROVED


def test_one_failed_profile_gives_null_for_that_side() -> None:
    """A single side's profile failing yields profile null for that side only."""
    from menhir.services.merge_proposal_service import list_merge_proposals

    PendingActionStore().record_proposals(amp.MERGE_PROPOSAL, [("abs", "surv", "{}")])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    # ``surv`` fails; ``abs`` still resolves.
    def _profile_entity(*, node_uuid, namespace):
        if node_uuid == "surv":
            raise RuntimeError("boom")
        return {"uuid": node_uuid, "name": "Person", "entity_kind": "person"}

    adapter.fetch_profile_entity = _profile_entity

    (row,) = list_merge_proposals(adapter, namespace="default", limit=10)["proposals"]

    assert row["profile"]["survivor"] is None
    assert row["profile"]["absorbed"] is not None


# ---------------------------------------------------------------------------
# A: approve by exact lookup, past any scan cap
# ---------------------------------------------------------------------------


def test_approve_works_for_a_pair_beyond_the_pending_scan_cap(monkeypatch, journal, decisions) -> None:
    """A real proposal beyond the oldest 500 pending rows is approved, never ``no_proposal``.

    The capped scan would refuse this pair; the exact ``(node_uuid, action, source_uuid)`` lookup
    must find it in either direction.
    """
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    # 600 newer unrelated rows ahead of this pair's own proposal.
    store.record_proposals(
        amp.MERGE_PROPOSAL,
        [(f"filler-abs-{i}", f"filler-surv-{i}", "{}") for i in range(600)]
        + [("abs", "surv", "{}")],
    )
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "merged"
    assert graph.merge_calls == 1


def test_approve_finds_a_reverse_direction_pending_row_beyond_the_cap(
    monkeypatch, journal, decisions
) -> None:
    """A pending row recorded with node=survivor, source=absorbed is found in that direction too."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    store = PendingActionStore()
    store.record_proposals(
        amp.MERGE_PROPOSAL,
        [(f"filler-abs-{i}", f"filler-surv-{i}", "{}") for i in range(600)]
        + [("surv", "abs", "{}")],  # node_uuid=survivor, source_uuid=absorbed
    )
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "merged"


def test_approve_uses_the_entity_uuids_filter_for_a_mentions_proposal(
    monkeypatch, journal, decisions
) -> None:
    """The MENTIONS lookup is restricted to the two uuids via ``entity_uuids``."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )
    seen: list = []
    original = adapter.fetch_identity_proposals

    def _spy(*, namespace, limit, entity_uuids=None):
        seen.append(entity_uuids)
        return original(namespace=namespace, limit=limit, entity_uuids=entity_uuids)

    adapter.fetch_identity_proposals = _spy

    result = decide_merge_proposal(
        adapter, coord, keep_uuid="surv", merge_uuid="abs", decision="approve", namespace="default"
    )

    assert result["status"] == "merged"
    assert any(
        uuids is not None and set(uuids) == {"surv", "abs"} for uuids in seen
    ), f"the approve lookup must pass entity_uuids={{surv, abs}}: {seen}"


def test_pending_read_failure_during_approve_raises(monkeypatch, journal, decisions) -> None:
    """A pending read failure while answering approve propagates; it is not ``no_proposal``."""
    monkeypatch.setenv("MENHIR_AUTO_MERGE_MODE", "off")
    graph = _Graph()
    coord = _coord(graph, journal, decisions)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )

    def _raise(*_a, **_k):
        raise RuntimeError("read unavailable")

    monkeypatch.setattr(PendingActionStore, "fetch_pair_actions", _raise)

    with pytest.raises(RuntimeError):
        decide_merge_proposal(
            adapter, coord, keep_uuid="surv", merge_uuid="abs",
            decision="approve", namespace="default",
        )
