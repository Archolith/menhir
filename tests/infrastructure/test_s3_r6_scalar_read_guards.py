"""R6 contract tests. Query recorders do not execute a graph server."""

from datetime import datetime, timedelta, timezone

import pytest

from menhir.domain.namespace import projected_memory_scope
from menhir.infrastructure import scalar_view_repository
from menhir.infrastructure.typed_assertion_write_repository import TypedAssertionWriteMixin
from menhir.infrastructure.view_repository import ViewRepository


class _RecordingStore:
    cypher_engine = "neo4j"

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params))
        return self.rows


class _FalkorRecorder(_RecordingStore):
    cypher_engine = "falkor"


class _Views(ViewRepository):
    def __init__(self, store):
        self.neo4j = store


@pytest.mark.parametrize("factory", [_RecordingStore, _FalkorRecorder])
@pytest.mark.parametrize(("namespace", "expected"), [("Case", ["Case"]), ("default", ["default", ""])])
def test_page_and_count_share_the_same_owner_and_erasure_contract(factory, namespace, expected):
    store = factory()
    views = _Views(store)
    for fetch in (views.fetch_scalar_authority_contributors, views.list_scalar_history_entries):
        store.calls.clear()
        fetch(view_uuid="view", namespace=namespace, limit=2)
        (count, cp), (page, pp) = store.calls
        assert page.startswith(count.removesuffix(" RETURN count(*) AS total"))
        assert cp["tenant_namespaces"] == pp["tenant_namespaces"] == expected
        assert cp["default_silo_spellings"] == pp["default_silo_spellings"] == ["default", ""]
        assert "['erased_at']" in count or ".erased_at IS NULL" in count
        assert "subject_uuid: a.episode_uuid" in count
        assert "EvidenceNamespaceFence" in count and "_r6_fence IS NULL" in count
        assert "a.activation_pending" in count and "v.retired" in count
        assert "_r6_turn.namespace IN $default_silo_spellings" in count
        assert "coalesce(a.episode_uuid, '') = '' OR turn IS NOT NULL OR episode IS NOT NULL" in count
        assert count.count("WHERE a.episode_uuid <> '' AND") == 2
        assert "size(turns) = 1 AND size(episodes) = 0" in count
        assert "size(turns) = 0 AND size(episodes) = 1" in count
        assert "RETURN count(*) AS total" in count
        assert "SKIP $offset" in page and page.index("LIMIT $limit") < page.rindex("collect(")


@pytest.mark.parametrize(
    ("factory", "cutoff_comparison", "time_type"),
    [
        (_RecordingStore, "a.valid_at <= datetime($scalar_read_cutoff)", "a.valid_at IS :: ZONED DATETIME NOT NULL"),
        (_FalkorRecorder, "_r6_valid_at <= $scalar_read_cutoff", "typeOf(a.valid_at) = 'String'"),
    ],
)
def test_ordinary_drilldown_captures_one_effective_cutoff_per_operation(
    monkeypatch, factory, cutoff_comparison, time_type,
):
    first = datetime(2026, 12, 17, 23, 59, 59, 654321, timezone.utc)
    second = first + timedelta(seconds=1)
    instants = iter((first, second))

    class SteppingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return next(instants)

    monkeypatch.setattr(scalar_view_repository, "datetime", SteppingClock)
    store = factory()
    views = _Views(store)
    views.fetch_scalar_authority_contributors(view_uuid="view", namespace="Case")
    views.list_scalar_history_entries(view_uuid="view", namespace="Case")

    assert [params["scalar_read_cutoff"] for _, params in store.calls] == [
        first.isoformat(), first.isoformat(), second.isoformat(), second.isoformat(),
    ]
    for query, _ in store.calls:
        assert cutoff_comparison in query and time_type in query
        if factory is _FalkorRecorder:
            assert "THEN a.valid_at ELSE NULL END AS _r6_valid_at" in query
            assert "_r6_valid_at ENDS WITH '+00:00'" in query
            assert "size(_r6_valid_at) = 25" in query and "size(_r6_valid_at) = 32" in query
        assert "a.activation_pending" in query and "a.binding_pending" in query
        assert not any(f"a.{prop}" in query for prop in (
            "invalid_at", "expired_at", "learned_at", "recorded_at", "superseded",
        ))
    assert "valid_at: he.valid_at" in store.calls[-1][0]


@pytest.mark.parametrize("factory", [_RecordingStore, _FalkorRecorder])
def test_synthetic_contributor_hydration_keeps_verified_source_and_preselected_time_lens(factory):
    store = factory([{"assertion_id": "A1", "episode_uuid": "verified-turn", "ordinal": 1,
                      "verified_total": 1}])
    result = TypedAssertionWriteMixin(store).fetch_assertion_contributors(
        assertion_ids=["omitted", "A1", "A1"], relations={"A1": "CURRENT_ANCHOR"}, namespace="Case",
        limit=1,
    )

    (query, params), = store.calls
    assert params["tenant_namespaces"] == ["Case"]
    assert "coalesce(a.episode_uuid, '') = '' OR turn IS NOT NULL OR episode IS NOT NULL" in query
    assert "_r6_turn.namespace IN $default_silo_spellings" in query
    assert "coalesce(turn.turn_id, episode.uuid, '') AS episode_uuid" in query
    assert params["ids"] == ["omitted", "A1"] and params["limit"] == 1
    assert query.index("AS verified_total") < query.index("[0..$limit]") < query.index("turn.text")
    for key in ("episode_uuid", "assertion_id", "subject_uuid"):
        assert query.index(f"subject_uuid: a.{key}") < query.index("AS verified_total")
    assert "$scalar_read_cutoff" not in query and "scalar_read_cutoff" not in params
    assert result == {
        "contributors": [{"assertion_id": "A1", "episode_uuid": "verified-turn",
                          "relation": "CURRENT_ANCHOR"}],
        "total": 1,
        "truncated": False,
        "next_offset": None,
    }


def test_synthetic_contributor_limit_keeps_visible_total_but_has_no_cursor():
    store = _RecordingStore([{"assertion_id": "a1", "ordinal": 0, "verified_total": 2}])
    result = TypedAssertionWriteMixin(store).fetch_assertion_contributors(
        assertion_ids=["a1", "a2", "omitted"], limit=1,
    )
    assert result == {"contributors": [{"assertion_id": "a1", "relation": "CONTRIBUTOR"}],
                      "total": 2, "truncated": True, "next_offset": None}


def test_long_synthetic_contributor_history_keeps_verified_rows_but_withholds_total():
    store = _RecordingStore([{"assertion_id": "id-3", "ordinal": 3, "verified_total": 1}])
    ids = [f"id-{i}" for i in range(70)]
    result = TypedAssertionWriteMixin(store).fetch_assertion_contributors(assertion_ids=ids)
    (_, params), = store.calls
    assert params["ids"] == ids[:50]
    assert result == {"contributors": [{"assertion_id": "id-3", "relation": "CONTRIBUTOR"}],
                      "total": None, "truncated": True, "next_offset": None}


@pytest.mark.parametrize("factory", [_RecordingStore, _FalkorRecorder])
def test_foundation_needs_a_scoped_live_positive_user_edge(factory):
    store = factory([{"founded": True}])
    views = _Views(store)
    assert views.scalar_view_has_user_foundation(view_uuid="view", namespace="Case")
    assert views.assertions_have_user_foundation(assertion_ids=["assertion"], namespace="Case")
    assert len(store.calls) == 2
    for query, params in store.calls:
        assert "[:FOUNDS]" in query and "declarant: 'user'" in query
        assert "te.turn_id = a.episode_uuid" in query
        assert "te.namespace IN $default_silo_spellings" in query
        assert "te.evidence_quarantined" in query and "subject_uuid: te.turn_id" in query
        assert "_r6_fence IS NULL" in query
        assert params["tenant_namespaces"] == ["Case"]
    assert "[:CURRENT_ANCHOR]" in store.calls[0][0]
    assert "NOT coalesce(a.superseded, false)" in store.calls[0][0]


@pytest.mark.parametrize("factory", [_RecordingStore, _FalkorRecorder])
def test_suppression_has_own_scope_eligibility_and_same_clock(factory):
    store = factory()
    repo = TypedAssertionWriteMixin(store)
    assert repo.suppressible_provenance(namespace="Case", candidate_uuids=["memory"]) == []
    (query, params), = store.calls
    assert "coalesce(n.namespace, n.group_id, '') IN $tenant_namespaces" in query
    assert "coalesce(epi.namespace, epi.group_id, '') IN $tenant_namespaces" in query
    assert "subject_uuid: epi.uuid" in query and "subject_uuid: n.uuid" in query
    assert "view_count = 1 AND eligible_view_count = 1" in query
    assert "a.activation_pending" in query and "subject_uuid: a.episode_uuid" in query
    assert params["scalar_read_cutoff"].endswith("+00:00")
    if factory is _FalkorRecorder:
        assert query.count("_r6_valid_at <= $scalar_read_cutoff") == 2
    else:
        assert "c.valid_at <= datetime($scalar_read_cutoff)" in query
        assert "a.valid_at <= datetime($scalar_read_cutoff)" in query
    latest = query.index("ORDER BY a.valid_at DESC")
    assert query.index("NOT coalesce(a.superseded, false)") < latest
    assert query.index("a.activation_pending") < latest
    assert (query.index("coalesce(a.assertion_id, '') DESC LIMIT 1")
            < query.index("RETURN collect(a) AS selected_anchors")
            < query.index("WITH c, selected_anchors[0] AS a")
            < query.index("a.erased_at IS NULL") < query.index("subject_uuid: a.episode_uuid"))
    assert "WHERE a IS NOT NULL AND" in query
    for key in ("assertion_id", "subject_uuid"):
        assert query.index(f"subject_uuid: c.{key}") < latest
        assert query.index(f"subject_uuid: a.{key}") > latest
    assert query.index("turn IS NOT NULL OR episode IS NOT NULL") > latest
    assert "peer.valid_at = a.valid_at" in query and "conflicting_peers = 0" in query


def test_current_lookup_projects_independent_stored_scope_fields():
    store = _RecordingStore([{
        "uuid": "view", "namespace_stamp": None, "namespace_group_id": "",
        "recall_eligible": True,
    }])
    view = _Views(store).fetch_current_scalar_view_for_slot(
        subject_uuid="subject", attribute="count", scope="", value_kind="number",
        unit="", namespace="default",
    )
    (query, params), = store.calls
    assert "n.namespace AS namespace_stamp, n.group_id AS namespace_group_id" in query
    assert "withheld_view_sources = 0" in query
    assert view["namespace"] == projected_memory_scope(view) == "default"
    assert projected_memory_scope({}) is None
    assert set(params["tenant_namespaces"]) == {"", "default"}


def test_retired_view_source_does_not_switch_off_the_whole_view():
    """Retiring one of a View's sources leaves it eligible; erased or quarantined sources do not."""
    from menhir.infrastructure.scalar_read_guards import (
        scalar_episode_visible,
        scalar_view_sources_check,
    )

    check = scalar_view_sources_check("n")
    assert "src.memory_retired" not in check
    assert "_r6_source_marker IS NOT NULL" in check
    assert "src.evidence_quarantined" in check
    assert "coalesce(src.scope, 'PERSISTENT') <> 'CANDIDATE'" in check
    # Drill-down rows still leave out contributions from a retired source.
    assert "ep.memory_retired" in scalar_episode_visible("ep")
