"""``decide_split_suggestion`` answers one split suggestion (I5/I6, I8).

Offline. A fake adapter supplies the self-relation evidence (``r`` mentions and profile fact rows)
plus the visibility/kind/namespace reads; an in-memory fake decision store supplies the dismissed
pairs and records the answers. All uuids and names are invented.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.services.split_suggestion_service import (
    CLEAR,
    SAME_PERSON,
    decide_split_suggestion,
    list_split_suggestions,
)

pytestmark = pytest.mark.unit

SELF = self_uuid_for_namespace("default")
CONFLICT = "coworker|family:brother"


class _FakeDecisions:
    """An in-memory stand-in for ``SplitSuggestionDecisionStore``."""

    def __init__(self, dismissed: set[tuple[str, str]] | None = None) -> None:
        self.rows: set[tuple[str, str]] = set(dismissed or ())
        self.recorded: list[tuple[str, str]] = []
        self.fail_record = False

    def dismissed(self, pairs) -> set[tuple[str, str]]:
        return {pair for pair in pairs if pair in self.rows}

    def record(self, entity_uuid: str, conflict_key: str) -> str:
        if self.fail_record:
            raise RuntimeError("store unavailable")
        self.recorded.append((entity_uuid, conflict_key))
        self.rows.add((entity_uuid, conflict_key))
        return "dec-1"

    def clear(self, entity_uuid: str, conflict_key: str) -> bool:
        pair = (entity_uuid, conflict_key)
        if pair not in self.rows:
            return False
        self.rows.discard(pair)
        return True


class _FakeAdapter:
    """A graph adapter whose evidence, visibility and namespace tables the test controls."""

    def __init__(
        self,
        *,
        mentions: list[dict[str, Any]] | None = None,
        facts: list[dict[str, Any]] | None = None,
        persons: dict[str, str] | None = None,
        namespaces: dict[str, str] | None = None,
        sampled: bool = False,
    ) -> None:
        self.mentions = list(mentions or [])
        self.facts = list(facts or [])
        self.persons = dict(persons or {})
        self.namespaces = dict(namespaces or {})
        self.sampled = sampled
        self.evidence_filters: list[list[str] | None] = []

    def fetch_self_relation_evidence(self, *, namespace, limit, entity_uuids=None):
        self.evidence_filters.append(entity_uuids)
        mentions = list(self.mentions)
        facts = list(self.facts)
        if entity_uuids is not None:
            wanted = set(entity_uuids)
            mentions = [m for m in mentions if m.get("entity_uuid") in wanted]
            facts = [
                f for f in facts
                if f.get("source_uuid") in wanted or f.get("target_uuid") in wanted
            ]
        return {"mentions": mentions, "facts": facts, "sampled": self.sampled}

    def fetch_entity_kinds(self, uuids, namespace):
        # Scope-aware: an unscoped caller (None) sees every silo; a scoped caller sees only its own.
        out: dict[str, str] = {}
        for u in uuids:
            if u not in self.persons:
                continue
            if namespace is None or self.namespaces.get(u) == namespace:
                out[u] = self.persons[u]
        return out

    def fetch_node_namespaces(self, uuids):
        return {u: self.namespaces[u] for u in uuids if u in self.namespaces}

    def fetch_profile_entity(self, *, node_uuid, namespace):
        if node_uuid not in self.persons:
            return None
        return {"uuid": node_uuid, "name": f"Person {node_uuid}", "entity_kind": "person",
                "merged_from": []}

    def fetch_profile_facts(self, *, node_uuids, namespace, limit):
        return []

    def fetch_profile_facts_by_uuid(self, *, edge_uuids, namespace):
        return []

    def fetch_fact_conflicts(self, *, edge_uuids, namespace):
        return []

    def fetch_mention_bands(self, *, node_uuid, namespace, edge_limit):
        return {"mentions": [], "existing_uuids": [], "sampled": False}

    def fetch_profile_mentions(self, *, node_uuids, namespace, surface_limit):
        return {"mention_count": 0, "first_seen": None, "last_seen": None, "surfaces": [],
                "sampled": False}


def _mention(entity: str, role: str, episode: str, *, ns: str = "default") -> dict[str, Any]:
    return {"entity_uuid": entity, "namespace": ns, "episode_uuid": episode, "role": role}


def _fact(
    uuid: str,
    source: str,
    target: str,
    name: str,
    *,
    episodes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "uuid": uuid, "fact": "a fact", "name": name, "source_uuid": source,
        "source_name": "x", "target_uuid": target, "target_name": "Thing",
        "valid_at": "2023-01-01T00:00:00Z", "invalid_at": None,
        "expired_at": None, "created_at": "2023-01-01T00:00:00Z",
        "reference_time": None, "ended_by_reason": None, "ended_by_episode": None,
        "ended_by_edge": None, "episodes": list(episodes or []),
    }


def _conflicting_adapter(person: str = "p1", *, ns: str = "default") -> _FakeAdapter:
    """One person whose family mention and work fact sit on disjoint episodes."""
    return _FakeAdapter(
        persons={person: "person"},
        namespaces={person: ns},
        mentions=[_mention(person, "brother", "ep-1", ns=ns)],
        facts=[_fact("f1", person, SELF, "WORKS_WITH", episodes=["ep-2"])],
    )


def test_same_person_records_and_the_suggestion_disappears() -> None:
    """Recording ``same_person`` hides the pair from the very next listing."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "recorded"
    assert result["decision"] == SAME_PERSON
    assert result["decision_id"] == "dec-1"
    assert result["entity_uuid"] == "p1" and result["conflict_key"] == CONFLICT
    assert decisions.recorded == [("p1", CONFLICT)]

    listed = list_split_suggestions(adapter, namespace="default", limit=10, decisions=decisions)
    assert listed["suggestions"] == []
    assert listed["total"] == 0


def test_same_person_without_a_current_conflict_is_refused() -> None:
    """``same_person`` answers suggestions only: with no conflict now, it refuses."""
    adapter = _FakeAdapter(persons={"p1": "person"}, namespaces={"p1": "default"})
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "refused" and result["reason"] == "no_suggestion"
    assert decisions.recorded == []


def test_same_person_for_another_conflict_key_is_refused() -> None:
    """A conflict key the evidence does not raise right now is refused, not recorded."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key="family:brother|family:sister",
        decision=SAME_PERSON, namespace="default", decisions=decisions,
    )

    assert result["status"] == "refused" and result["reason"] == "no_suggestion"
    assert decisions.recorded == []


def test_person_outside_the_callers_silo_is_refused() -> None:
    """I5: a person in another silo cannot be decided on, for either decision."""
    adapter = _conflicting_adapter("p1", ns="other")
    decisions = _FakeDecisions()

    for decision in (SAME_PERSON, CLEAR):
        result = decide_split_suggestion(
            adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=decision,
            namespace="default", decisions=decisions,
        )
        assert result["status"] == "refused" and result["reason"] == "not_found"

    assert decisions.recorded == []


def test_unknown_person_is_refused() -> None:
    """An entity the caller cannot see at all is refused as ``not_found``."""
    adapter = _FakeAdapter(persons={}, namespaces={})
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="ghost", conflict_key=CONFLICT, decision=CLEAR,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "refused" and result["reason"] == "not_found"


def test_empty_entity_or_conflict_key_is_refused() -> None:
    """A blank uuid or conflict key is refused as ``not_found``."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    blank_entity = decide_split_suggestion(
        adapter, entity_uuid="", conflict_key=CONFLICT, decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )
    blank_key = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key="", decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )

    assert blank_entity["status"] == "refused" and blank_entity["reason"] == "not_found"
    assert blank_key["status"] == "refused" and blank_key["reason"] == "not_found"
    assert decisions.recorded == []


def test_invalid_decision_is_refused() -> None:
    """An unknown decision code is refused with the code echoed in diagnostics."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision="nonsense",
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "refused" and result["reason"] == "invalid_decision"
    assert result["diagnostics"] == {"decision": "nonsense"}
    assert decisions.recorded == []


def test_clear_removes_the_decision_and_the_suggestion_shows_again() -> None:
    """``clear`` deletes the stored answer, so the pair is listed again."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions({("p1", CONFLICT)})

    hidden = list_split_suggestions(adapter, namespace="default", limit=10, decisions=decisions)
    assert hidden["suggestions"] == []

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=CLEAR,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "cleared"
    assert result["removed"] is True
    assert result["entity_uuid"] == "p1" and result["conflict_key"] == CONFLICT

    shown = list_split_suggestions(adapter, namespace="default", limit=10, decisions=decisions)
    assert [row["conflict_key"] for row in shown["suggestions"]] == [CONFLICT]


def test_clear_of_an_absent_decision_reports_removed_false() -> None:
    """``clear`` with nothing stored is not an error: ``removed`` is False."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=CLEAR,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "cleared"
    assert result["removed"] is False


def test_clear_needs_no_current_conflict() -> None:
    """``clear`` works on a visible person even when the evidence no longer conflicts."""
    adapter = _FakeAdapter(persons={"p1": "person"}, namespaces={"p1": "default"})
    decisions = _FakeDecisions({("p1", CONFLICT)})

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=CLEAR,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "cleared"
    assert result["removed"] is True


def test_the_entity_uuid_filter_is_passed_to_the_evidence_read() -> None:
    """The conflict check narrows the evidence read to the one person via ``entity_uuids``."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "recorded"
    assert adapter.evidence_filters == [["p1"]]


def test_a_dismissed_conflict_can_still_be_recorded_again() -> None:
    """The conflict check runs before any decision is applied, so a dismissed pair still counts."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions({("p1", CONFLICT)})

    result = decide_split_suggestion(
        adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
        namespace="default", decisions=decisions,
    )

    assert result["status"] == "recorded"
    assert decisions.recorded == [("p1", CONFLICT)]


def test_store_failure_propagates() -> None:
    """A store write failure propagates instead of looking like a recorded decision."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()
    decisions.fail_record = True

    with pytest.raises(RuntimeError):
        decide_split_suggestion(
            adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
            namespace="default", decisions=decisions,
        )


def test_evidence_read_failure_propagates(monkeypatch) -> None:
    """A read failure while checking the conflict propagates; it is not ``no_suggestion``."""
    adapter = _conflicting_adapter()
    decisions = _FakeDecisions()

    def _raise(*_a, **_k):
        raise RuntimeError("read unavailable")

    monkeypatch.setattr(adapter, "fetch_self_relation_evidence", _raise)

    with pytest.raises(RuntimeError):
        decide_split_suggestion(
            adapter, entity_uuid="p1", conflict_key=CONFLICT, decision=SAME_PERSON,
            namespace="default", decisions=decisions,
        )
