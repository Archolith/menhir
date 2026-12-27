"""Defensive regression coverage for the default-silo read compatibility slice."""

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.namespace import (
    legacy_scalar_read_scope,
    namespace_to_group_id,
    namespace_to_group_ids,
    optional_recall_namespace,
    stamped_namespace,
    turn_evidence_cursor_keys,
)
from menhir.domain.oracles import CandidateMemory, OraclePolarity, QueryContext
from menhir.domain.scope import MemoryScope, scope_conflict
from menhir.domain.warden import ScopeWarden, WardenContext, WardenDecision
from menhir.services.recall_pipeline_history import _memory_admitted
from menhir.services.retrieval_oracles import ScopeOracle
from menhir.services.scalar_view_items import fetch_scalar_view_items

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("requested", ["", "default", "   ", "  default  "])
@pytest.mark.parametrize("meta", [{"namespace": ""}, {"namespace": "default"}, {"group_id": ""}])
def test_explicit_default_aliases_agree_for_verified_legacy_rows(
    requested: str, meta: dict[str, object],
) -> None:
    service = SimpleNamespace(counting_enabled=True, _session_scope_admitted=lambda *a, **kw: True)
    assert _memory_admitted(service, meta, include_session=False, session_id=None, namespace=requested)
    result = ScopeOracle().evaluate(QueryContext(text="recall", namespace=requested), CandidateMemory("m", "", meta))
    assert result.polarity is OraclePolarity.SUPPORT


def test_group_only_named_memory_is_never_misattributed_to_default() -> None:
    service = SimpleNamespace(counting_enabled=True, _session_scope_admitted=lambda *a, **kw: True)
    meta = {"group_id": "T1"}
    assert not _memory_admitted(service, meta, include_session=False, session_id=None, namespace="default")
    assert _memory_admitted(service, meta, include_session=False, session_id=None, namespace="T1")


@pytest.mark.parametrize(("requested", "actual"), [("T1", ""), ("", "T1"), ("t1", "T1")])
def test_warden_and_oracle_refuse_known_mismatched_scopes(requested: str, actual: str) -> None:
    q = MemoryScope(namespace=requested)
    c = MemoryScope(namespace=actual)
    assert scope_conflict(q, c) == (True, ("namespace",))
    assert ScopeWarden().evaluate(WardenContext(candidate_id="m", query_scope=q, candidate_scope=c)).decision is WardenDecision.REFUSE
    result = ScopeOracle().evaluate(QueryContext(text="recall", namespace=requested), CandidateMemory("m", "", {"namespace": actual}))
    assert result.polarity is OraclePolarity.CONTRADICT


def test_candidate_metadata_carries_the_effective_scope_without_fabricating_default() -> None:
    from menhir.infrastructure.cypher import ENTITY_METADATA_FIELDS

    assert "coalesce(n.namespace, n.group_id) AS namespace" in ENTITY_METADATA_FIELDS


@pytest.mark.parametrize("dialect", ["neo4j", "falkor"])
@pytest.mark.parametrize(
    ("requested", "expected"),
    [(None, None), ("", ["default", ""]), ("default", ["default", ""]),
     ("  ", ["default", ""]), (" default ", ["default", ""]), ("T1", ["T1"])],
)
def test_pending_query_bindings_keep_scope_and_visibility_guards(
    dialect: str, requested: str | None, expected: list[str] | None,
) -> None:
    from menhir.domain.episode_nodes import menhir_queue_episode_cypher
    from menhir.domain.namespace import tenant_scope_cypher
    from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
    from menhir.infrastructure.erasure_fence_cypher import EPISODE_ERASURE_CLEAR
    from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository

    calls: list[tuple[str, dict[str, Any]]] = []

    class _Repository:
        cypher_engine = dialect

        def execute(self, query: str, *, params: dict[str, Any]) -> list[dict[str, object]]:
            calls.append((query, params))
            return []

    repo = EpisodeLifecycleRepository()
    repo.neo4j = _Repository()
    assert repo.fetch_relevant_pending_episodes("apple", namespace=requested) == []
    query, params = calls[0]
    assert params["tenant_namespaces"] == expected
    assert EPISODE_NOT_ERASED in query
    assert '_episode_marker.subject_uuid = n.uuid' in query
    assert query.index(EPISODE_ERASURE_CLEAR) < query.index('LIMIT')
    assert menhir_queue_episode_cypher("n") in query
    assert tenant_scope_cypher("n") in query
    if dialect == "falkor":
        assert "NOT _retired" in query


def test_candidate_namespace_uses_stamp_before_legacy_group() -> None:
    oracle = ScopeOracle()
    candidate = CandidateMemory("m", "", {"namespace": "", "group_id": "T1"})
    assert oracle.evaluate(QueryContext(text="x", namespace="default"), candidate).polarity is OraclePolarity.SUPPORT
    assert oracle.evaluate(QueryContext(text="x", namespace="T1"), candidate).polarity is OraclePolarity.CONTRADICT


@pytest.mark.parametrize("dimension", ["repo", "project", "branch"])
def test_nonstring_scope_dimensions_are_ignored_symmetrically(dimension: str) -> None:
    oracle = ScopeOracle()
    for q, c in [(17, "17"), ("17", 17)]:
        query = QueryContext(text="x", **{dimension: q})
        candidate = CandidateMemory("m", "", {dimension: c})
        assert oracle.evaluate(query, candidate).polarity is OraclePolarity.MISSING


def test_staging_keeps_single_group_writer_stamp_and_all_cursor_keys_unchanged() -> None:
    # Compatibility release only; this is not a data migration or key collapse.
    assert legacy_scalar_read_scope("") == ""
    assert legacy_scalar_read_scope("default") == "default"
    assert legacy_scalar_read_scope(None) == "default"
    assert stamped_namespace(None) == "default"
    assert namespace_to_group_id(None) == ""
    assert namespace_to_group_ids("default") == [""]
    assert turn_evidence_cursor_keys("default") == ["default", "", "\x00null"]
    assert optional_recall_namespace("  T1  ") == "  T1  "
    with pytest.raises(TypeError):
        optional_recall_namespace(False)


@pytest.mark.parametrize("requested", [None, "", "default", "   ", "  default  "])
def test_scalar_drilldown_uses_explicit_default_scope_for_both_branches(requested: str | None) -> None:
    calls: list[dict[str, object]] = []

    def read(**kwargs: object) -> dict:
        calls.append(kwargs)
        return {}

    adapter = SimpleNamespace(fetch_scalar_authority_contributors=read, list_scalar_history_entries=read)
    assert fetch_scalar_view_items(adapter, view_uuid="view-1", namespace=requested)["total"] == 0
    assert len(calls) == 2
    assert all(call["namespace"] == "default" for call in calls)

@pytest.mark.parametrize("requested", ["", "default", "T1"])
@pytest.mark.parametrize("meta", [{}, {"namespace": 17, "group_id": ""}, {"group_id": False}, {"namespace": "  "}])
def test_unverified_candidate_is_refused_only_when_query_is_explicitly_scoped(
    requested: str, meta: dict[str, object],
) -> None:
    service = SimpleNamespace(counting_enabled=True, _session_scope_admitted=lambda *a, **kw: True)
    assert not _memory_admitted(service, meta, include_session=False, session_id=None, namespace=requested)
    assert _memory_admitted(service, meta, include_session=False, session_id=None, namespace=None)
    query = MemoryScope(namespace=requested)
    assert ScopeWarden().evaluate(WardenContext(
        candidate_id="m", query_scope=query, candidate_scope=MemoryScope.from_candidate_metadata(meta),
    )).decision is WardenDecision.REFUSE
    assert ScopeWarden().evaluate(WardenContext(candidate_id="m", query_scope=query)).decision is WardenDecision.REFUSE
    oracle = ScopeOracle()
    candidate = CandidateMemory("m", "", meta)
    assert oracle.evaluate(QueryContext(text="x", namespace=requested), candidate).polarity is OraclePolarity.CONTRADICT
    assert oracle.evaluate(QueryContext(text="x"), candidate).polarity is OraclePolarity.MISSING
