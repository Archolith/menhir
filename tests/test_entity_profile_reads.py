"""Offline query-shape checks for the entity-profile graph reads."""

from __future__ import annotations

import re

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

_WRITE_CLAUSE = re.compile(r"\b(CREATE|MERGE|SET|DELETE|REMOVE)\b")


class _FakeNeo4j:
    def __init__(self, rows=None):
        self.calls = []
        self.rows = rows or []

    def execute(self, query, params=None):
        self.calls.append((query, params))
        return list(self.rows)


def _assert_read_only(neo):
    for query, _params in neo.calls:
        assert not _WRITE_CLAUSE.search(query), query


def _assert_tenant_params(neo):
    for _query, params in neo.calls:
        assert params is not None
        assert params.get("tenant_namespaces") == ["ns1"]


@pytest.mark.unit
def test_empty_uuid_lists_return_without_a_query():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_profile_facts(node_uuids=[], namespace="ns1", limit=5) == []
    assert repo.fetch_profile_facts_by_uuid(edge_uuids=[], namespace="ns1") == []
    assert repo.fetch_fact_conflicts(edge_uuids=[], namespace="ns1") == []
    assert repo.fetch_profile_mentions(
        node_uuids=[], namespace="ns1", surface_limit=5
    ) == {"mention_count": 0, "first_seen": None, "last_seen": None, "surfaces": [],
          "sampled": False}
    assert TypedAssertionRepository(neo).count_current_assertions(
        [], namespace="ns1"
    ) == 0
    assert neo.calls == []


@pytest.mark.unit
def test_profile_entity_query_is_tenant_scoped_and_read_only():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_profile_entity(node_uuid="a", namespace="ns1") is None
    query, _params = neo.calls[-1]
    assert "coalesce(n.is_self, false) AS is_self" in query
    assert "merged_from" in query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_profile_facts_query_has_limit_tenant_scope_and_no_write():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_profile_facts(node_uuids=["a"], namespace="ns1", limit=5) == []
    query, params = neo.calls[-1]
    assert "(a:Entity)-[r:RELATES_TO]->(b:Entity)" in query
    assert "(a.uuid IN $uuids OR b.uuid IN $uuids)" in query
    assert "LIMIT $limit" in query
    assert params["limit"] == 5
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_profile_facts_limit_is_clamped_to_at_least_one():
    neo = _FakeNeo4j()
    MemoryQueryRepository(neo).fetch_profile_facts(
        node_uuids=["a"], namespace="ns1", limit=0
    )
    assert neo.calls[-1][1]["limit"] == 1


@pytest.mark.unit
def test_profile_facts_by_uuid_query_is_tenant_scoped_and_read_only():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_profile_facts_by_uuid(edge_uuids=["e1"], namespace="ns1") == []
    query, _params = neo.calls[-1]
    assert "r.uuid IN $edge_uuids" in query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_fact_conflicts_query_is_tenant_scoped_and_read_only():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_fact_conflicts(edge_uuids=["e1"], namespace="ns1") == []
    query, _params = neo.calls[-1]
    assert "(c:EdgeInvalidationConflict)" in query
    assert "c.status = 'unresolved'" in query
    assert "kept_fact" not in query
    assert "cause_fact" not in query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_profile_mentions_queries_have_limit_tenant_scope_and_no_write():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    result = repo.fetch_profile_mentions(
        node_uuids=["a"], namespace="ns1", surface_limit=5
    )
    assert result == {
        "mention_count": 0, "first_seen": None, "last_seen": None, "surfaces": [],
        "sampled": False,
    }
    assert len(neo.calls) == 2
    assert "count(DISTINCT e)" in neo.calls[0][0]
    # The surfaces read is per (episode, surface), newest episodes first, capped by the row limit.
    surfaces_query = neo.calls[1][0]
    assert "m['surfaces']" in surfaces_query
    assert "e.uuid AS episode_uuid" in surfaces_query
    assert "ORDER BY e.valid_at DESC" in surfaces_query
    assert "LIMIT $edge_limit" in surfaces_query
    assert neo.calls[1][1]["edge_limit"] == 6  # edge cap + 1 detects a sampled read
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_mention_bands_query_is_bounded_and_read_only():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.fetch_mention_bands(
        node_uuid="a", namespace="ns1", edge_limit=500
    ) == {"mentions": [], "existing_uuids": [], "sampled": False}
    # One bounded MENTIONS read; no existence query is issued when there is no proposal uuid.
    assert len(neo.calls) == 1
    band_query, band_params = neo.calls[0]
    assert "m['surfaces']" in band_query
    assert "LIMIT $edge_limit" in band_query
    assert band_params["edge_limit"] == 501  # one over the cap detects a sampled read
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_count_current_assertions_query_is_tenant_scoped_and_read_only():
    neo = _FakeNeo4j(rows=[{"current_count": 3}])
    repo = TypedAssertionRepository(neo)
    assert repo.count_current_assertions(["a"], namespace="ns1") == 3
    query, _params = neo.calls[-1]
    assert "a.subject_uuid IN $subject_uuids" in query
    assert "NOT coalesce(a.superseded, false)" in query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_list_profile_entities_query_is_tenant_scoped_read_only_and_ordered():
    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    assert repo.list_profile_entities(namespace="ns1", kind="Person", limit=10) == []
    query, params = neo.calls[-1]
    assert "MATCH (n:Entity)" in query
    assert "n.entity_kind = $entity_kind" in query and params["entity_kind"] == "Person"
    # The page query is the plain eligibility shape FalkorDB accepts: no WITH, no OPTIONAL MATCH;
    # the sort key is projected and ORDER BY uses only the returned aliases.
    assert "toLower(coalesce(n.name, '')) AS sort_name" in query
    assert "ORDER BY sort_name, uuid" in query
    assert "LIMIT $limit" in query and params["limit"] == 10
    # No clause-level WITH / OPTIONAL MATCH after the eligibility filter (FalkorDB cannot resolve
    # the visibility predicate once either follows it); "STARTS WITH" in the predicate is not one.
    assert "\nWITH " not in query
    assert "OPTIONAL MATCH" not in query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_list_profile_entities_counts_query_is_a_second_mention_read():
    """A non-empty page triggers a separate mention-count read shaped like the totals query."""
    neo = _FakeNeo4j(rows=[{"uuid": "e1", "name": "Ann", "entity_kind": "Person", "is_self": False}])
    repo = MemoryQueryRepository(neo)
    repo.list_profile_entities(namespace="ns1", limit=10)
    page_query, _page_params = neo.calls[0]
    counts_query, counts_params = neo.calls[1]
    assert "MATCH (n:Entity)" in page_query and "count(DISTINCT" not in page_query
    assert "MATCH (e:Episodic)-[:MENTIONS]->(n:Entity)" in counts_query
    assert "n.uuid IN $uuids" in counts_query
    assert "count(DISTINCT e) AS mention_count" in counts_query
    assert "toString(max(e.valid_at)) AS last_seen" in counts_query
    assert counts_params["uuids"] == ["e1"]
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_list_profile_entities_keyset_cursor_carries_only_the_uuid():
    neo = _FakeNeo4j(
        rows=[{"uuid": "u1", "name": "Ann", "sort_name": "ann"}]
    )
    repo = MemoryQueryRepository(neo)
    repo.list_profile_entities(namespace="ns1", after="u1", limit=5)
    # The anchor is resolved to its own sort key by a separate simple query; the name is never a
    # parameter (it is resolved to a sort key in Cypher, from the same expression used for n).
    anchor_query, params = neo.calls[0]
    assert params["after_uuid"] == "u1"
    assert "after_name" not in params
    assert "MATCH (a:Entity {uuid: $after_uuid})" in anchor_query
    assert "toLower(coalesce(a.name, '')) AS sort_name" in anchor_query
    # The page query keysets on the bound anchor sort key.
    page_query, page_params = neo.calls[1]
    assert page_params["anchor_sort"] == "ann"
    assert "n.uuid > $after_uuid" in page_query
    assert "toLower(coalesce(n.name, '')) > $anchor_sort" in page_query
    _assert_read_only(neo)
    _assert_tenant_params(neo)


@pytest.mark.unit
def test_list_profile_entities_raises_when_the_anchor_is_gone():
    from menhir.infrastructure.memory_queries_provenance import ListCursorExpired

    neo = _FakeNeo4j()
    repo = MemoryQueryRepository(neo)
    with pytest.raises(ListCursorExpired, match="cursor expired"):
        repo.list_profile_entities(namespace="ns1", after="u1", limit=5)
    # Only the anchor query ran; the page query is never issued.
    assert len(neo.calls) == 1
