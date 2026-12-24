"""``list_split_suggestions`` lists the conflicting role pairs of one person (I5/I7).

Offline. A fake adapter supplies the self-relation evidence (``r`` mentions and profile fact rows)
plus the visibility/kind/namespace reads; an in-memory fake decision store supplies the dismissed
pairs. All uuids and names are invented.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.self_identity import (
    inferred_self_uuid_for_namespace,
    self_uuid_for_namespace,
)
from menhir.services.split_suggestion_service import (
    MAX_LIST_LIMIT,
    list_split_suggestions,
)

pytestmark = pytest.mark.unit

SELF = self_uuid_for_namespace("default")
INFERRED_SELF = inferred_self_uuid_for_namespace("default")


class _FakeDecisions:
    """An in-memory stand-in for ``SplitSuggestionDecisionStore``."""

    def __init__(self, dismissed: set[tuple[str, str]] | None = None) -> None:
        self.rows: set[tuple[str, str]] = set(dismissed or ())

    def dismissed(self, pairs) -> set[tuple[str, str]]:
        return {pair for pair in pairs if pair in self.rows}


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
        self.profile_fail: set[str] = set()
        self.profile_namespaces: set[Any] = set()
        self.calls: list[str] = []

    def fetch_self_relation_evidence(self, *, namespace, limit, entity_uuids=None):
        self.calls.append("fetch_self_relation_evidence")
        return {"mentions": list(self.mentions), "facts": list(self.facts),
                "sampled": self.sampled}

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
    invalid_at: str | None = None,
    expired_at: str | None = None,
) -> dict[str, Any]:
    return {
        "uuid": uuid, "fact": "a fact", "name": name, "source_uuid": source,
        "source_name": "x", "target_uuid": target, "target_name": "Thing",
        "valid_at": "2023-01-01T00:00:00Z", "invalid_at": invalid_at,
        "expired_at": expired_at, "created_at": "2023-01-01T00:00:00Z",
        "reference_time": None, "ended_by_reason": None, "ended_by_episode": None,
        "ended_by_edge": None, "episodes": list(episodes or []),
    }


def _adapter(person: str, *, ns: str = "default", **kwargs: Any) -> _FakeAdapter:
    return _FakeAdapter(persons={person: "person"}, namespaces={person: ns}, **kwargs)


def test_brother_mention_and_coworker_fact_in_different_episodes_is_one_row() -> None:
    """A family mention and a work fact on disjoint episodes conflict -> one row with both sets."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[_fact("f1", "p1", SELF, "WORKS_WITH", episodes=["ep-2"])],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["sampled"] is False
    assert result["total"] == 1
    (row,) = result["suggestions"]
    assert row["entity_uuid"] == "p1" and row["namespace"] == "default"
    assert row["conflict_key"] == "coworker|family:brother"
    assert row["left"] == {"label": "coworker", "episode_uuids": ["ep-2"], "episodes": 1}
    assert row["right"] == {"label": "family:brother", "episode_uuids": ["ep-1"], "episodes": 1}
    assert row["shared_episodes"] == []


def test_same_episode_for_family_and_work_is_not_a_conflict() -> None:
    """Family against work needs disjoint episodes; one shared episode means no suggestion."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[_fact("f1", "p1", SELF, "WORKS_WITH", episodes=["ep-1"])],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["suggestions"] == []
    assert result["total"] == 0


def test_two_family_roles_are_one_row() -> None:
    """Brother and sister cannot both describe the same person -> one row."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1"), _mention("p1", "sister", "ep-2")],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    (row,) = result["suggestions"]
    assert row["conflict_key"] == "family:brother|family:sister"
    assert row["left"]["episode_uuids"] == ["ep-1"]
    assert row["right"]["episode_uuids"] == ["ep-2"]


def test_relations_stated_only_in_fact_edges_are_listed() -> None:
    """No mentions at all: the two fact edges alone raise the suggestion."""
    adapter = _adapter(
        "p1",
        facts=[
            _fact("f1", "p1", SELF, "BROTHER_OF", episodes=["ep-1"]),
            _fact("f2", "p1", SELF, "WORKS_WITH", episodes=["ep-2"]),
        ],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    (row,) = result["suggestions"]
    assert row["conflict_key"] == "coworker|family:brother"
    assert row["left"]["episode_uuids"] == ["ep-2"]
    assert row["right"]["episode_uuids"] == ["ep-1"]


def test_user_as_the_holder_is_dropped() -> None:
    """``SELF BROTHER_OF p1`` makes the user the holder, not the person -> no evidence."""
    adapter = _adapter(
        "p1",
        facts=[
            _fact("f1", SELF, "p1", "BROTHER_OF", episodes=["ep-1"]),
            _fact("f2", "p1", SELF, "WORKS_WITH", episodes=["ep-2"]),
        ],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["suggestions"] == []


def test_ended_fact_is_ignored() -> None:
    """A fact with ``expired_at`` or ``invalid_at`` set is not current evidence."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[
            _fact("f1", "p1", SELF, "WORKS_WITH", episodes=["ep-2"],
                  expired_at="2023-02-01T00:00:00Z"),
            _fact("f2", "p1", SELF, "WORKS_WITH", episodes=["ep-3"],
                  invalid_at="2023-02-01T00:00:00Z"),
        ],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["suggestions"] == []


def test_two_silos_with_the_same_person_name_are_never_joined() -> None:
    """A fact anchored on another silo's self entity is not evidence for this silo's person."""
    other_self = self_uuid_for_namespace("other")
    adapter = _FakeAdapter(
        persons={"p1": "person", "p2": "person"},
        namespaces={"p1": "default", "p2": "other"},
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[_fact("f1", "p2", other_self, "WORKS_WITH", episodes=["ep-2"])],
    )

    result = list_split_suggestions(adapter, namespace=None, limit=10, decisions=_FakeDecisions())

    assert result["suggestions"] == []


def test_dismissed_pair_is_hidden_and_shows_again_when_cleared() -> None:
    """A dismissed (person, conflict_key) pair is hidden; clearing it lists the row again."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[_fact("f1", "p1", SELF, "WORKS_WITH", episodes=["ep-2"])],
    )
    decisions = _FakeDecisions({("p1", "coworker|family:brother")})

    hidden = list_split_suggestions(adapter, namespace="default", limit=10, decisions=decisions)
    assert hidden["suggestions"] == []
    assert hidden["total"] == 0

    decisions.rows.clear()
    shown = list_split_suggestions(adapter, namespace="default", limit=10, decisions=decisions)
    assert [row["conflict_key"] for row in shown["suggestions"]] == ["coworker|family:brother"]


def test_sampled_evidence_reports_no_total() -> None:
    """A sampled evidence read suppresses the exact total (I7)."""
    adapter = _adapter(
        "p1",
        mentions=[_mention("p1", "brother", "ep-1")],
        facts=[_fact("f1", "p1", SELF, "WORKS_WITH", episodes=["ep-2"])],
        sampled=True,
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["sampled"] is True
    assert result["total"] is None
    assert len(result["suggestions"]) == 1


def test_evidence_read_failure_raises(monkeypatch) -> None:
    """A read failure propagates instead of degrading to "no suggestions"."""
    adapter = _adapter("p1")

    def _raise(*_a, **_k):
        raise RuntimeError("read unavailable")

    monkeypatch.setattr(adapter, "fetch_self_relation_evidence", _raise)

    with pytest.raises(RuntimeError):
        list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())


def test_limit_is_capped_at_max_list_limit() -> None:
    """I7: at most MAX_LIST_LIMIT rows are returned, however large the requested limit."""
    mentions: list[dict[str, Any]] = []
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for i in range(MAX_LIST_LIMIT + 5):
        person = f"p{i}"
        persons[person] = "person"
        namespaces[person] = "default"
        mentions.append(_mention(person, "brother", f"ep-{i}-a"))
        mentions.append(_mention(person, "sister", f"ep-{i}-b"))
    adapter = _FakeAdapter(mentions=mentions, persons=persons, namespaces=namespaces)

    result = list_split_suggestions(adapter, namespace="default", limit=1000,
                                    decisions=_FakeDecisions())

    assert len(result["suggestions"]) == MAX_LIST_LIMIT
    assert result["sampled"] is True


def test_failing_profile_blanks_only_that_row() -> None:
    """One failing profile read yields ``profile = None`` for that row only."""
    mentions: list[dict[str, Any]] = []
    persons: dict[str, str] = {}
    namespaces: dict[str, str] = {}
    for person in ("p1", "p2"):
        persons[person] = "person"
        namespaces[person] = "default"
        mentions.append(_mention(person, "brother", f"ep-{person}-a"))
        mentions.append(_mention(person, "sister", f"ep-{person}-b"))
    adapter = _FakeAdapter(mentions=mentions, persons=persons, namespaces=namespaces)
    adapter.profile_fail.add("p1")

    result = list_split_suggestions(adapter, namespace="default", limit=10,
                                    decisions=_FakeDecisions())

    profiles = {row["entity_uuid"]: row["profile"] for row in result["suggestions"]}
    assert profiles["p1"] is None
    assert profiles["p2"]["uuid"] == "p2"


def test_non_person_uuid_is_dropped() -> None:
    """I5: a suggestion whose person is not a visible person entity is dropped."""
    adapter = _FakeAdapter(
        persons={"p1": "organization"},
        namespaces={"p1": "default"},
        mentions=[_mention("p1", "brother", "ep-1"), _mention("p1", "sister", "ep-2")],
    )

    result = list_split_suggestions(adapter, namespace="default", limit=10, decisions=_FakeDecisions())

    assert result["suggestions"] == []
    assert result["total"] == 0
