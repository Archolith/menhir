"""Recorded graph query contracts for R7; no hosted or native backend is invoked."""

from datetime import datetime, timedelta, timezone

import pytest

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER, VALUE_CLAIM_OPS_CYPHER
from menhir.infrastructure.view_repository import ViewRepository

CUTOFF = datetime(2026, 12, 17, 23, 59, 59, tzinfo=timezone(timedelta(hours=-6)))


class _Recorder:
    cypher_engine = "neo4j"

    def __init__(self):
        self.calls = []

    def execute(self, query, params=None):
        self.calls.append((query, params))
        return []


class _FalkorRecorder(_Recorder):
    cypher_engine = "falkor"


class _Views(ViewRepository):
    def __init__(self, store):
        self.neo4j = store


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
@pytest.mark.parametrize(("namespace", "members"), [
    (None, None), ("", ["default", ""]), ("default", ["default", ""]), ("Lab", ["Lab"]),
])
def test_scoped_evidence_query_verifies_source_beginnings_and_erasure(engine, namespace, members):
    store = (_FalkorRecorder if engine == "falkor" else _Recorder)()
    _Views(store).newer_subject_assertions(
        subject_uuids=["subject"], value_kind="count", before=CUTOFF,
        namespace=namespace, limit=9, include_occurrences=True, count_match=True,
    )
    [(query, args)] = store.calls
    assert args["tenant_namespaces"] == members
    assert args["default_silo_spellings"] == ["default", ""]
    assert args["us"] == ["subject"] and args["before"] == "2026-12-18T05:59:59+00:00"
    assert args["limit"] == 9 and args["include_occurrences"] and args["count_match"]
    assert "a.subject_uuid IN $us" in query
    assert "($tenant_namespaces IS NULL OR a.namespace IN $tenant_namespaces)" in query
    assert "coalesce(a.superseded, false)" in query and "coalesce(a.binding_pending, false)" in query
    for prop in ("erased_at", "activation_pending", "rederive_pending", "evidence_quarantined"):
        assert f"a.{prop}" in query
    for ident in ("assertion_id", "subject_uuid", "episode_uuid"):
        assert f"subject_uuid: a.{ident}" in query
    assert "EvidenceNamespaceFence" in query and "_r6_fence.erasing_ops" in query
    assert "_r6_turn.namespace IN $default_silo_spellings" in query
    assert "size(turns) = 1 AND size(episodes) = 0" in query
    assert "size(turns) = 0 AND size(episodes) = 1" in query
    assert "coalesce(a.episode_uuid, '') = '' OR turn IS NOT NULL OR episode IS NOT NULL" in query
    assert "_assertion_marker IS NULL AND _subject_marker IS NULL" in query
    assert f"a.operation IN {VALUE_CLAIM_OPS_CYPHER}" in query
    assert f"$include_occurrences AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}" in query
    assert f"$count_match AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}" in query
    assert "'approximate'" not in query
    assert "ORDER BY newest DESC, attribute, count_family, count_object" in query
    assert query.index("_assertion_marker IS NULL") < query.index("max(a.valid_at)")
    assert "created_at" not in query and "recorded_at" not in query
    if engine == "neo4j":
        assert "a.valid_at IS :: ZONED DATETIME NOT NULL AND a.valid_at <= datetime($before)" in query
    else:
        assert "typeOf(a.valid_at) = 'String'" in query
        assert "_r6_valid_at <= $before" in query and "datetime($before)" not in query


def test_counting_off_does_not_request_occurrences_or_reshaping():
    store = _Recorder()
    _Views(store).newer_subject_assertions(
        subject_uuids=["subject"], value_kind="count", before=CUTOFF, count_match=True,
    )
    [(_, args)] = store.calls
    assert args["include_occurrences"] is False and args["count_match"] is False


def test_newer_evidence_requires_an_actual_effective_time_ceiling():
    store = _Recorder()
    with pytest.raises(ValueError, match="effective-time cutoff"):
        _Views(store).newer_subject_assertions(
            subject_uuids=["subject"], value_kind="count", before=CUTOFF.replace(tzinfo=None),
        )
    assert store.calls == []


@pytest.mark.parametrize("store_factory", [_Recorder, _FalkorRecorder])
def test_same_slot_proof_uses_exact_scoped_snapshot_and_projects_only_id(store_factory):
    store = store_factory()
    snapshot = {"assertion_id": "a", "subject_uuid": "s", "attribute": "postcard_count",
                "value_kind": "count", "operation": "occurrence", "valid_at": CUTOFF.isoformat(),
                "stated_span": "An ordinary observation"}
    assert _Views(store).verify_scalar_observation_sources([snapshot], namespace="") == set()
    [(query, args)] = store.calls
    assert args["namespace"] == "" and args["default_silo_spellings"] == ["default", ""]
    assert args["tenant_namespaces"] == ["default", ""]
    assert "$tenant_namespaces" in query
    assert args["observations"][0]["valid_at"] == snapshot["valid_at"]
    assert "stated_span" not in args["observations"][0]
    assert "a.namespace = $namespace" in query and "size(matches) = 1" in query
    assert "a.subject_uuid = observed.subject_uuid" in query
    assert "toString(a.valid_at) = observed.valid_at" in query
    assert 'coalesce(a.count_family' in query
    assert "_assertion_marker IS NULL AND _subject_marker IS NULL" in query
    assert "WHERE turn IS NOT NULL OR episode IS NOT NULL" in query
    assert "coalesce(a.episode_uuid, '') = ''" not in query
    assert "RETURN DISTINCT a.assertion_id AS assertion_id" in query
    assert "turn.text" not in query and "a.stated_span" not in query


def test_same_slot_proof_never_reads_more_than_the_observation_page():
    store = _Recorder()
    repo = _Views(store)
    assert repo.verify_scalar_observation_sources([], namespace="proj") == set()
    with pytest.raises(ValueError, match="observation page"):
        repo.verify_scalar_observation_sources([{"assertion_id": str(i)} for i in range(11)],
                                               namespace="proj")
    assert store.calls == []
