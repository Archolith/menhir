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
    ) == {"mention_count": 0, "first_seen": None, "last_seen": None, "surfaces": []}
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
    }
    assert len(neo.calls) == 2
    assert "count(DISTINCT e)" in neo.calls[0][0]
    assert "m['surfaces']" in neo.calls[1][0]
    assert "LIMIT $surface_limit" in neo.calls[1][0]
    assert neo.calls[1][1]["surface_limit"] == 5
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
