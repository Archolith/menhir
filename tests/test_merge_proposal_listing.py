"""``list_merge_proposals`` combines both proposal sources into one bounded read (I3/I5/I7).

Offline. A fake adapter supplies the MENTIONS ``p`` proposals and the visibility/kind/namespace
reads; a real ``PendingActionStore``, ``MergePairDecisionStore`` and ``GraphOperationsJournal`` over
``tmp_path`` (redirected autouse by conftest) supply the pending rows, keep-separate rows and
unmerge history. All uuids and names are invented.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from menhir.domain.merge_identity import pair_key
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.merge_pair_decisions import (
    KEEP_SEPARATE,
    MergePairDecisionStore,
)
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.services import auto_mutation_policy as amp
from menhir.services.merge_proposal_service import (
    MAX_LIST_LIMIT,
    SCAN_CAP,
    list_merge_proposals,
)

pytestmark = pytest.mark.unit


class _FakeAdapter:
    """A graph adapter whose visibility/kind/namespace tables the test controls directly."""

    def __init__(
        self,
        *,
        persons: dict[str, str] | None = None,
        namespaces: dict[str, str] | None = None,
        proposals: list[dict[str, Any]] | None = None,
        sampled: bool = False,
    ) -> None:
        self.persons = dict(persons or {})
        self.namespaces = dict(namespaces or {})
        self.proposals = list(proposals or [])
        self.sampled = sampled
        self.profile_fail: set[str] = set()
        #: uuid -> (name, surface payloads, fact rows) for the short profiles.
        self.people: dict[str, dict[str, Any]] = {}
        self.profile_namespaces: set[Any] = set()
        self.calls: list[str] = []

    def fetch_identity_proposals(self, *, namespace, limit, entity_uuids=None):
        self.calls.append("fetch_identity_proposals")
        rows = list(self.proposals)
        if entity_uuids is not None:
            wanted = set(entity_uuids)
            rows = [r for r in rows if r.get("entity_uuid") in wanted or r.get("proposed_uuid") in wanted]
        return {"proposals": rows, "sampled": self.sampled}

    def fetch_entity_kinds(self, uuids, namespace):
        self.calls.append("fetch_entity_kinds")
        # Scope-aware: an unscoped caller (None) sees every silo; a scoped caller sees only its own.
        out: dict[str, str] = {}
        for u in uuids:
            if u not in self.persons:
                continue
            if namespace is None or self.namespaces.get(u) == namespace:
                out[u] = self.persons[u]
        return out

    def fetch_node_namespaces(self, uuids):
        self.calls.append("fetch_node_namespaces")
        return {u: self.namespaces[u] for u in uuids if u in self.namespaces}

    def fetch_profile_entity(self, *, node_uuid, namespace):
        if node_uuid in self.profile_fail:
            raise RuntimeError("profile read failed")
        self.profile_namespaces.add(namespace)
        if node_uuid not in self.persons:
            return None
        name = self.people.get(node_uuid, {}).get("name", f"Person {node_uuid}")
        return {"uuid": node_uuid, "name": name, "entity_kind": "person", "merged_from": []}

    def fetch_profile_facts(self, *, node_uuids, namespace, limit):
        texts = self.people.get(node_uuids[0], {}).get(
            "facts", ["knows someone", "lives somewhere", "third"])
        return [_fact_row(f"{node_uuids[0]}-f{i}", node_uuids[0], text)
                for i, text in enumerate(texts)]

    def fetch_profile_facts_by_uuid(self, *, edge_uuids, namespace):
        return []

    def fetch_fact_conflicts(self, *, edge_uuids, namespace):
        return []

    def _surfaces(self, uuid):
        return [
            {"episode_uuid": f"ep-{uuid}-{i}", "surface": json.dumps(payload)}
            for i, payload in enumerate(self.people.get(uuid, {}).get("surfaces", []))
        ]

    def fetch_mention_bands(self, *, node_uuid, namespace, edge_limit):
        return {"mentions": self._surfaces(node_uuid), "existing_uuids": [], "sampled": False}

    def fetch_profile_mentions(self, *, node_uuids, namespace, surface_limit):
        return {"mention_count": 1, "first_seen": "2023-01-01", "last_seen": "2023-06-01",
                "surfaces": self._surfaces(node_uuids[0]), "sampled": False}


def _fact_row(uuid: str, source: str, text: str) -> dict[str, Any]:
    return {
        "uuid": uuid, "fact": text, "name": "RELATES_TO", "source_uuid": source,
        "source_name": "x", "target_uuid": "thing", "target_name": "Thing",
        "valid_at": "2023-01-01T00:00:00Z", "invalid_at": None, "expired_at": None,
        "created_at": "2023-01-01T00:00:00Z", "reference_time": None, "ended_by_reason": None,
        "ended_by_episode": None, "ended_by_edge": None, "episodes": [],
    }


def _pending(action=amp.MERGE_PROPOSAL) -> PendingActionStore:
    return PendingActionStore()


def _record_pending(rows: list[tuple[str, str | None, str]]) -> None:
    _pending().record_proposals(amp.MERGE_PROPOSAL, rows)


def _mention_row(entity: str, proposed: str, *, ns: str = "default", name: str = "Alias") -> dict:
    return {
        "entity_uuid": entity, "proposed_uuid": proposed, "namespace": ns,
        "episode_uuid": f"ep-{entity}-{proposed}", "name": name, "b": "medium",
        "c": ["nickname"],
    }


def test_both_sources_group_into_one_row() -> None:
    """A pair proposed by a pending row AND by a MENTIONS ``p`` is listed once with both sources."""
    _record_pending([("abs", "surv", json.dumps({"reason": "AUTO_MERGE_PROPOSED"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert result["truncated"] is False
    assert result["total"] == 1
    (row,) = result["proposals"]
    assert row["survivor_uuid"] == "surv" and row["absorbed_uuid"] == "abs"
    assert row["sources"] == ["identity_match", "pending_action"]


def test_reversed_duplicate_is_one_pair() -> None:
    """A MENTIONS row naming the pair in the other order does not create a second entry."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("surv", "abs")],
    )

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert len(result["proposals"]) == 1


def test_mentions_only_pair_keeps_proposed_entity_as_survivor() -> None:
    """Without a pending row, the proposed (older) entity survives."""
    adapter = _FakeAdapter(
        persons={"e": "person", "p": "person"},
        namespaces={"e": "default", "p": "default"},
        proposals=[_mention_row("e", "p")],
    )

    (row,) = list_merge_proposals(adapter, namespace="default", limit=10)["proposals"]

    assert row["survivor_uuid"] == "p" and row["absorbed_uuid"] == "e"
    assert row["sources"] == ["identity_match"]


def test_keep_separate_pair_is_dropped() -> None:
    """I3: a pair with a direct keep_separate row is never listed."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    MergePairDecisionStore().record("surv", "abs", KEEP_SEPARATE)
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert result["proposals"] == []
    assert result["total"] == 0


def test_previously_unmerged_pair_is_dropped() -> None:
    """I3: a pair the journal proves was unmerged is never listed."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    journal = GraphOperationsJournal()
    journal._ensure_ready()
    with sqlite3.connect(journal.db_path) as conn:
        conn.execute(
            "INSERT INTO graph_operations (op_id, operation_kind, target_key, request_json, "
            "state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("op-u", "ENTITY_UNMERGE", "abs::surv", "{}", "COMMITTED",
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
        )
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    assert list_merge_proposals(adapter, namespace="default", limit=10)["proposals"] == []


def test_non_person_side_is_dropped() -> None:
    """I5: a pair whose side is not a visible person entity is dropped."""
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "organization"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )

    assert list_merge_proposals(adapter, namespace="default", limit=10)["proposals"] == []


def test_cross_namespace_pair_is_dropped_when_unscoped() -> None:
    """I5: with namespace=None the two nodes' normalised namespaces are compared explicitly."""
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "silo-a", "abs": "silo-b"},
        proposals=[_mention_row("abs", "surv", ns="silo-a")],
    )

    assert list_merge_proposals(adapter, namespace=None, limit=10)["proposals"] == []


def test_scoped_list_hides_out_of_scope_pair() -> None:
    """I5: a scoped caller does not see a pair whose entities are outside its silo."""
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "other", "abs": "other"},
        proposals=[_mention_row("abs", "surv", ns="other")],
    )

    # The scoped read filters by silo, so a pair living only in ``other`` is not visible.
    assert list_merge_proposals(adapter, namespace="default", limit=10)["proposals"] == []


def test_foreign_rows_ahead_do_not_hide_a_local_pair() -> None:
    """600 foreign rows ahead of one local pair -> the local pair IS listed (paged past the backlog).

    Before the paging fix the scan read only the oldest 500 rows, so a local pair behind 600
    non-person/foreign rows was reported as "none". It must now be found.
    """
    rows = []
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for i in range(600):
        absorbed, survivor = f"foreign-abs-{i}", f"foreign-surv-{i}"
        rows.append((absorbed, survivor, json.dumps({"reason": "x"})))
        persons[absorbed] = persons[survivor] = "person"
        namespaces[absorbed] = namespaces[survivor] = "other"
    # The single in-scope local row sits beyond the old 500-row scan cap.
    rows.append(("local-abs", "local-surv", json.dumps({"reason": "x"})))
    persons["local-abs"] = persons["local-surv"] = "person"
    namespaces["local-abs"] = namespaces["local-surv"] = "default"
    _record_pending(rows)
    adapter = _FakeAdapter(persons=persons, namespaces=namespaces)

    result = list_merge_proposals(adapter, namespace="default", limit=25)

    assert [row["pair_key"] for row in result["proposals"]] == [
        pair_key("local-surv", "local-abs")
    ]
    assert result["truncated"] is False
    assert result["total"] == 1


def test_sampled_mentions_read_reports_sampled_and_no_total() -> None:
    """A MENTIONS edge cap hit sets ``sampled`` and suppresses the exact total (I7)."""
    adapter = _FakeAdapter(
        persons={"e": "person", "p": "person"},
        namespaces={"e": "default", "p": "default"},
        proposals=[_mention_row("e", "p")],
        sampled=True,
    )

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert result["sampled"] is True
    assert result["total"] is None


def test_limit_is_capped_at_max_list_limit() -> None:
    """I7: at most MAX_LIST_LIMIT pairs are returned, however large the requested limit."""
    rows = []
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for i in range(MAX_LIST_LIMIT + 5):
        absorbed, survivor = f"abs-{i}", f"surv-{i}"
        rows.append((absorbed, survivor, json.dumps({"reason": "x"})))
        persons[absorbed] = persons[survivor] = "person"
        namespaces[absorbed] = namespaces[survivor] = "default"
    _record_pending(rows)
    adapter = _FakeAdapter(persons=persons, namespaces=namespaces)

    result = list_merge_proposals(adapter, namespace="default", limit=1000)

    assert len(result["proposals"]) == MAX_LIST_LIMIT


def test_listing_is_read_only() -> None:
    """I7: listing writes no decision row and leaves the pending queue untouched."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    list_merge_proposals(adapter, namespace="default", limit=10)

    assert MergePairDecisionStore().get("surv", "abs") is None
    assert len(_pending().fetch_pending(amp.MERGE_PROPOSAL, limit=100)) == 1


def test_profile_is_attached_to_listed_pairs() -> None:
    """A listed pair carries a short profile of each side."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    (row,) = list_merge_proposals(adapter, namespace="default", limit=10)["proposals"]

    assert row["profile"]["survivor"]["uuid"] == "surv"
    assert row["profile"]["absorbed"]["uuid"] == "abs"
    assert row["profile"]["survivor"]["sample_facts"] == ["knows someone", "lives somewhere"]


def test_unnamed_relative_and_named_person_are_told_apart() -> None:
    """The plan's "my brother" / "Sam" pair: names, relation, band and reasons are all listed."""
    adapter = _FakeAdapter(
        persons={"bro": "person", "sam": "person"},
        namespaces={"bro": "default", "sam": "default"},
        proposals=[
            {**_mention_row("sam", "bro", name="my brother Sam"), "b": "low", "c": ["role"]},
            {**_mention_row("sam", "bro", name="Sam"), "b": "medium", "c": ["name", "role"]},
        ],
    )
    adapter.people = {
        "bro": {"name": "my brother", "facts": ["my brother moved to Leeds"],
                "surfaces": [{"k": "person", "s": "my brother", "r": "brother"}]},
        "sam": {"name": "Sam", "facts": ["Sam plays the cello"],
                "surfaces": [{"k": "person", "s": "Sam"}, {"k": "person", "s": "Sammy"}]},
    }

    (row,) = list_merge_proposals(adapter, namespace=None, limit=10)["proposals"]

    assert row["band"] == "medium" and row["reasons"] == ["name", "role"]
    assert row["similarity"] is None
    survivor, absorbed = row["profile"]["survivor"], row["profile"]["absorbed"]
    assert survivor["names"] == ["my brother"]
    assert survivor["relations"][0] == "family:brother of you"
    assert survivor["sample_facts"] == ["my brother moved to Leeds"]
    assert absorbed["names"] == ["Sam", "Sammy"]
    assert "family:brother of you" not in absorbed["relations"]
    # An unscoped caller still reads each profile in the pair's own silo.
    assert adapter.profile_namespaces == {"default"}


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        (json.dumps({"reason": "x", "similarity": 0.91}), 0.91),
        (json.dumps({"reason": "x"}), None),
        (json.dumps({"similarity": "0.9"}), None),
        (json.dumps({"similarity": True}), None),
        ('{"similarity": NaN}', None),
        ("not json", None),
        ("[1]", None),
    ],
)
def test_similarity_is_listed_only_when_a_number_was_recorded(context, expected) -> None:
    _record_pending([("abs", "surv", context)])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )

    (row,) = list_merge_proposals(adapter, namespace="default", limit=10)["proposals"]

    assert row["similarity"] == expected
    assert row["band"] is None and row["reasons"] == []


def test_credentials_in_profile_text_are_redacted() -> None:
    secret = "ghp_" + "a1B2c3D4e5" * 3 + "f6G7h8"
    _record_pending([("abs", "surv", "{}")])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv", name=f"Sam {secret}")],
    )
    adapter.people = {"abs": {"name": f"Sam {secret}", "facts": [f"token is {secret}"]}}

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert result["proposals"][0]["profile"]["absorbed"]["sample_facts"]
    assert secret not in json.dumps(result)


def test_candidate_cap_reports_truncated_and_no_total() -> None:
    """Stopping at the candidate cap leaves rows unread, so no exact total is claimed."""
    people = {}
    rows = []
    for i in range(SCAN_CAP + 5):
        rows.append((f"abs-{i}", f"surv-{i}", "{}"))
        people[f"abs-{i}"] = people[f"surv-{i}"] = "person"
    _record_pending(rows)
    adapter = _FakeAdapter(persons=people, namespaces=dict.fromkeys(people, "default"))

    result = list_merge_proposals(adapter, namespace="default", limit=1)

    assert result["truncated"] is True
    assert result["total"] is None


# ---------------------------------------------------------------------------
# B: paging past a permanent non-person backlog
# ---------------------------------------------------------------------------


def test_non_person_rows_older_than_one_pair_do_not_hide_it() -> None:
    """600 non-person rows ahead of one person pair -> the pair is still listed.

    Non-person entities never leave the queue under the newer scans, so an oldest-500 read would
    hide every person behind them forever. The paged read must find the pair.
    """
    rows = []
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for i in range(600):
        node, source = f"org-{i}", f"org-peer-{i}"
        rows.append((node, source, json.dumps({"reason": "x"})))
        # Both sides exist but are NOT persons, so the pair is invisible to the reviewer.
        persons[node] = persons[source] = "organization"
        namespaces[node] = namespaces[source] = "default"
    rows.append(("person-abs", "person-surv", json.dumps({"reason": "x"})))
    persons["person-abs"] = persons["person-surv"] = "person"
    namespaces["person-abs"] = namespaces["person-surv"] = "default"
    _record_pending(rows)
    adapter = _FakeAdapter(persons=persons, namespaces=namespaces)

    result = list_merge_proposals(adapter, namespace="default", limit=25)

    assert [row["pair_key"] for row in result["proposals"]] == [
        pair_key("person-surv", "person-abs")
    ]
    assert result["truncated"] is False
    assert result["total"] == 1


def test_scan_stops_at_the_page_limit_and_reports_truncated() -> None:
    """More than PAGE_SCAN_LIMIT rows are never fully scanned -> truncated True, total None."""
    from menhir.services import merge_proposal_service as mps

    page_limit = mps.PAGE_SCAN_LIMIT
    rows = [
        (f"foreign-abs-{i}", f"foreign-surv-{i}", json.dumps({"reason": "x"}))
        for i in range(page_limit + 10)
    ]
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for absorbed, survivor, _ctx in rows:
        persons[absorbed] = persons[survivor] = "person"
        namespaces[absorbed] = namespaces[survivor] = "other"
    _record_pending(rows)
    adapter = _FakeAdapter(persons=persons, namespaces=namespaces)

    result = list_merge_proposals(adapter, namespace="default", limit=25)

    assert result["truncated"] is True
    assert result["total"] is None, "a truncated scan never reports an exact total"


# ---------------------------------------------------------------------------
# C: a read error must not look like "nothing to review"
# ---------------------------------------------------------------------------


def _raise(*_a, **_k):
    raise RuntimeError("read unavailable")


def test_pending_read_failure_raises(monkeypatch) -> None:
    """A pending_actions read failure propagates instead of degrading to "none"."""
    from menhir.infrastructure.pending_actions import PendingActionStore

    monkeypatch.setattr(PendingActionStore, "fetch_pending_page", _raise)
    adapter = _FakeAdapter()

    with pytest.raises(RuntimeError):
        list_merge_proposals(adapter, namespace="default", limit=10)


def test_entity_kind_resolve_failure_raises(monkeypatch) -> None:
    """A visibility (entity-kind) resolve failure propagates."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )
    monkeypatch.setattr(adapter, "fetch_entity_kinds", _raise)

    with pytest.raises(RuntimeError):
        list_merge_proposals(adapter, namespace="default", limit=10)


def test_namespace_resolve_failure_raises(monkeypatch) -> None:
    """A namespace resolve failure propagates."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )
    monkeypatch.setattr(adapter, "fetch_node_namespaces", _raise)

    with pytest.raises(RuntimeError):
        list_merge_proposals(adapter, namespace="default", limit=10)


def test_keep_separate_read_failure_raises(monkeypatch) -> None:
    """A kept-separate (decision) read failure propagates, not "no candidates"."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )
    monkeypatch.setattr(MergePairDecisionStore, "kept_separate_pairs", _raise)

    with pytest.raises(RuntimeError):
        list_merge_proposals(adapter, namespace="default", limit=10)


def test_journal_read_failure_raises(monkeypatch) -> None:
    """A journal unmerge read failure propagates."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person"},
        namespaces={"surv": "default", "abs": "default"},
    )
    monkeypatch.setattr(GraphOperationsJournal, "pair_unmerge_op_ids", _raise)

    with pytest.raises(RuntimeError):
        list_merge_proposals(adapter, namespace="default", limit=10)


def test_no_visible_person_makes_no_namespace_read() -> None:
    """Proposals whose sides are all non-person never reach the namespace read."""
    _record_pending([("abs", "surv", json.dumps({"reason": "x"}))])
    adapter = _FakeAdapter(
        persons={"surv": "organization", "abs": "organization"},
        namespaces={"surv": "default", "abs": "default"},
        proposals=[_mention_row("abs", "surv")],
    )

    assert list_merge_proposals(adapter, namespace="default", limit=10)["proposals"] == []
    assert "fetch_node_namespaces" not in adapter.calls


def test_visible_persons_alone_are_sent_to_namespace_read() -> None:
    """A visible pair is still listed, and a hidden entity's uuid is not asked about."""
    seen: list[list[str]] = []
    adapter = _FakeAdapter(
        persons={"surv": "person", "abs": "person", "org": "organization"},
        namespaces={"surv": "default", "abs": "default", "org": "default"},
        proposals=[_mention_row("abs", "surv"), _mention_row("org", "surv")],
    )
    original = adapter.fetch_node_namespaces

    def spy(uuids):
        seen.append(list(uuids))
        return original(uuids)

    adapter.fetch_node_namespaces = spy  # type: ignore[method-assign]

    result = list_merge_proposals(adapter, namespace="default", limit=10)

    assert [r["absorbed_uuid"] for r in result["proposals"]] == ["abs"]
    assert seen and all("org" not in batch for batch in seen)
