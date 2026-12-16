"""Scalar View read predicates must match BOTH persisted spellings of the default silo.

Live default-silo scalar Views are stamped ``group_id='default'`` while the timeline passes
``''`` (``namespace_to_group_ids``); a raw ``n.group_id = $ns`` compare made one side blind. The
reads now use the spelling-agnostic ``tenant_scope_cypher`` / ``tenant_scope_params``. Offline:
asserts query shape and bound params (the Cypher runs unchanged on Neo4j and FalkorDB, which share
this mixin).
"""

from __future__ import annotations

import pytest

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.view_repository import ViewRepository


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, query, params=None):
        self.calls.append((query, params or {}))
        return []


class _Repo(ViewRepository):
    def __init__(self, neo4j) -> None:
        self.neo4j = neo4j


def _calls(invoke):
    rec = _Recorder()
    invoke(_Repo(rec))
    assert rec.calls
    return rec.calls


_READS = {
    "list_scalar_state_views": lambda r, ns: r.list_scalar_state_views(subject_uuid="s", namespace=ns),
    "list_scalar_history_views": lambda r, ns: r.list_scalar_history_views(subject_uuid="s", namespace=ns),
    "list_recall_visible_scalar_history_views":
        lambda r, ns: r.list_recall_visible_scalar_history_views(subject_uuid="s", namespace=ns),
    "fetch_current_scalar_view_for_slot": lambda r, ns: r.fetch_current_scalar_view_for_slot(
        subject_uuid="s", attribute="a", scope="", value_kind="k", unit="", namespace=ns),
    "list_scalar_history_views_for_namespace":
        lambda r, ns: r.list_scalar_history_views_for_namespace(namespace=ns or ""),
}


@pytest.mark.parametrize("name", sorted(_READS))
@pytest.mark.parametrize("ns", ["default", ""])
def test_both_default_spellings_bind_the_same_scope(name: str, ns: str) -> None:
    (query, params), = _calls(lambda r: _READS[name](r, ns))[:1]
    assert tenant_scope_cypher("n") in query
    assert "n.group_id = $" not in query
    for key, value in tenant_scope_params(ns).items():
        assert params[key] == value
    assert set(params[next(iter(tenant_scope_params(ns)))]) == {"default", ""}


@pytest.mark.parametrize("name", sorted(set(_READS) - {"list_scalar_history_views_for_namespace"}))
def test_unscoped_read_binds_null_scope(name: str) -> None:
    (query, params), = _calls(lambda r: _READS[name](r, None))[:1]
    assert tenant_scope_cypher("n") in query
    assert params[next(iter(tenant_scope_params(None)))] is None


_DRILL = {
    "fetch_scalar_authority_contributors":
        lambda r, ns: r.fetch_scalar_authority_contributors(view_uuid="v", namespace=ns),
    "list_scalar_history_entries":
        lambda r, ns: r.list_scalar_history_entries(view_uuid="v", namespace=ns),
}


@pytest.mark.parametrize("name", sorted(_DRILL))
@pytest.mark.parametrize("caller_ns", ["", "default"])
def test_drilldown_matches_view_stored_with_group_id_default(name: str, caller_ns: str) -> None:
    """A View stored group_id='default' is matched whether the caller passes '' or 'default'."""
    rec = _Recorder()
    _DRILL[name](_Repo(rec), caller_ns)
    assert len(rec.calls) == 2  # count query and page query
    for query, params in rec.calls:
        assert tenant_scope_cypher("v") in query
        assert "v.group_id = $namespace" not in query
        (key, spellings), = tenant_scope_params(caller_ns).items()
        assert params[key] == spellings
        # the predicate is `coalesce(v.namespace, v.group_id, '') IN $spellings`
        assert "default" in spellings


@pytest.mark.parametrize("name", sorted(_DRILL))
def test_drilldown_unscoped_is_no_filter(name: str) -> None:
    rec = _Recorder()
    _DRILL[name](_Repo(rec), None)
    for _, params in rec.calls:
        assert params[next(iter(tenant_scope_params(None)))] is None


@pytest.mark.parametrize("ns", ["default", ""])
def test_slot_read_prefers_the_callers_spelling(ns: str) -> None:
    """One slot can have a current View under each spelling; LIMIT 1 must not pick arbitrarily."""
    (query, params), = _calls(lambda r: _READS["fetch_current_scalar_view_for_slot"](r, ns))[:1]
    order = query.index("ORDER BY CASE WHEN n.view_key STARTS WITH $silo_prefix THEN 0 ELSE 1 END")
    assert order < query.index("LIMIT 1")
    assert params["silo_prefix"] == f"{ns}::"


def test_non_default_namespace_stays_exact() -> None:
    (_, params), = _calls(lambda r: _READS["list_scalar_state_views"](r, "acme"))[:1]
    assert params[next(iter(tenant_scope_params("acme")))] == ["acme"]
