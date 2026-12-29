"""Offline parity checks for the Falkor view-projection repair repository.

Mirrors ``tests/test_view_projection_repair.py`` (the Neo4j repository) with a
recording stub instead of a live graph: canonical receipt keys, synthetic
view keys, operation isolation, claim validations, fencing, and the
current-version check on completion, all in Falkor-compatible syntax
(``$now``/``$lease_expires_at`` parameters, no ``datetime()``/``duration()``/
``randomUUID()``).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from menhir.infrastructure.falkor_backend.repairs_and_bindings import (
    FalkorViewProjectionRepairRepository,
)
from menhir.infrastructure.view_projection_repair import (
    INGEST_APPLY_SCALAR_REBUILD,
    OPERATION_SCOPED_KINDS,
    ViewProjectionRepairClaim,
    ViewProjectionRepairRepository,
    scalar_rebuild_repair_key,
)

pytestmark = pytest.mark.unit

_TARGET = {"kind": "scalar_state", "namespace": "ns1", "subject_uuid": "subj-1"}


class _StubRepo:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}, kwargs))
        return self.responses.pop(0) if self.responses else []


def _claim_row() -> dict[str, Any]:
    return {
        "repair_key": "r1",
        "owner_id": "worker-1",
        "claim_token": "tok-1",
        "view_uuid": "v1",
        "view_key": "ingest-apply:scalar_state:subj-1",
        "view_kind": "scalar_state",
        "view_subtype": "",
        "source_family": "ingest_apply",
        "namespace": "ns1",
        "namespace_key": "ns1",
        "fence_generation": 7,
        "subject_uuid": "subj-1",
        "predicate": "",
        "domain": "",
        "attempt_count": 1,
    }


def _claim(**changes: Any) -> ViewProjectionRepairClaim:
    base = ViewProjectionRepairClaim(
        repair_key="op-1\x1fscalar_state\x1fns1\x1fsubj-1",
        owner_id="worker-1",
        claim_token="tok-1",
        view_uuid="v1",
        view_key="ingest-apply:scalar_state:subj-1",
        view_kind="scalar_state",
        view_subtype="",
        source_family="ingest_apply",
        namespace="ns1",
        namespace_key="ns1",
        fence_generation=7,
        subject_uuid="subj-1",
        predicate="",
        domain="",
        attempt_count=1,
    )
    return replace(base, **changes)


def _falkor(responses: list[list[dict[str, Any]]]) -> tuple[FalkorViewProjectionRepairRepository, _StubRepo]:
    stub = _StubRepo(responses)
    return FalkorViewProjectionRepairRepository(stub), stub


def test_produce_uses_canonical_key_synthetic_view_key_and_operation_kind() -> None:
    repo, stub = _falkor([[{"created": True}], [{"created": False}]])

    created = repo.produce_scalar_rebuild_receipts(
        operation_id="op-1",
        targets=[dict(_TARGET), {**_TARGET, "kind": "scalar_history"}],
    )

    assert created == 1
    query, params, _ = stub.calls[0]
    assert params["repair_key"] == scalar_rebuild_repair_key("op-1", _TARGET)
    assert params["repair_key"] == "op-1\x1fscalar_state\x1fns1\x1fsubj-1"
    assert params["operation_kind"] == INGEST_APPLY_SCALAR_REBUILD
    assert params["operation_kind"] == "INGEST_APPLY_SCALAR_REBUILD"
    assert params["view_key"] == "ingest-apply:scalar_state:subj-1"
    assert params["operation_id"] == "op-1"
    assert params["namespace"] == "ns1"
    assert params["subject_uuid"] == "subj-1"
    assert "r.operation_kind = $operation_kind" in query
    assert "r.view_key = $view_key" in query
    assert "r.source_family = 'ingest_apply'" in query
    assert "r.view_subtype = ''" in query
    assert "r.predicate = ''" in query
    assert "r.domain = ''" in query
    assert "r.status = 'pending'" in query
    assert "datetime()" not in query
    assert "randomUUID()" not in query
    assert stub.calls[1][1]["view_key"] == "ingest-apply:scalar_history:subj-1"
    assert stub.calls[1][1]["repair_key"] == "op-1\x1fscalar_history\x1fns1\x1fsubj-1"


def test_produce_rejects_blank_operation_id_without_writing() -> None:
    repo, stub = _falkor([])
    with pytest.raises(ValueError, match="operation_id must be non-blank"):
        repo.produce_scalar_rebuild_receipts(operation_id="", targets=[dict(_TARGET)])
    assert stub.calls == []


def test_produce_empty_targets_creates_nothing() -> None:
    repo, stub = _falkor([])
    assert repo.produce_scalar_rebuild_receipts(operation_id="op-1", targets=[]) == 0
    assert stub.calls == []


def test_claim_without_operation_id_excludes_operation_scoped_kinds() -> None:
    repo, stub = _falkor([[_claim_row()]])

    claims = repo.claim_pending(owner_id="worker-1", limit=3, lease_seconds=90)

    query, params, _ = stub.calls[0]
    assert params["operation_scoped_kinds"] == list(OPERATION_SCOPED_KINDS)
    assert params["operation_scoped_kinds"] == ["INGEST_APPLY_SCALAR_REBUILD"]
    assert "coalesce(r.operation_kind, '') IN $operation_scoped_kinds" in query
    assert "NOT (coalesce(r.operation_kind, '') IN $operation_scoped_kinds)" in query
    assert "r.operation_id = $operation_id" not in query
    assert "operation_id" not in params
    assert params["owner_id"] == "worker-1"
    assert params["limit"] == 3
    assert params["now"] and params["lease_expires_at"] and params["claim_token_prefix"]
    # Lock, then re-check eligibility (fencing/CAS), as in the Neo4j repository.
    lock_at = query.index("SET r.claim_lock_version")
    assert query.index("WHERE r.status IN ['pending', 'failed', 'blocked']", lock_at) > lock_at
    assert "MERGE (f:EvidenceNamespaceFence {namespace_key: namespace_key})" in query
    assert "r.claimed_fence_generation = coalesce(f.generation, 0)" in query
    assert (
        "r.claim_token = string.join(CASE WHEN $claim_token_prefix IS NULL OR r.repair_key IS NULL "
        "THEN null ELSE [$claim_token_prefix, ':', r.repair_key] END, '')"
    ) in query
    assert "r.lease_expires_at = $lease_expires_at" in query
    assert "r.attempt_count = coalesce(r.attempt_count, 0) + 1" in query
    # Falkor-compatible syntax only.
    assert "datetime()" not in query
    assert "duration(" not in query
    assert "randomUUID()" not in query
    assert claims[0].repair_key == "r1"
    assert claims[0].fence_generation == 7
    assert claims[0].view_key == "ingest-apply:scalar_state:subj-1"


def test_claim_with_operation_id_isolates_to_that_operation() -> None:
    repo, stub = _falkor([[_claim_row()]])

    repo.claim_pending(
        owner_id="worker-1", limit=5, lease_seconds=60,
        namespaces=["ns1"], operation_id="op-1",
    )

    query, params, _ = stub.calls[0]
    assert "r.operation_id = $operation_id" in query
    assert params["operation_id"] == "op-1"
    assert "operation_scoped_kinds" not in params
    assert "operation_scoped_kinds" not in query
    assert "coalesce(r.namespace_key, r.namespace, 'default') IN $namespaces" in query
    assert params["namespaces"] == ["ns1"]


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"owner_id": ""}, "owner_id must be non-blank"),
        ({"owner_id": "   "}, "owner_id must be non-blank"),
        ({"owner_id": "w", "limit": 0}, "limit must be positive"),
        ({"owner_id": "w", "lease_seconds": 0}, "lease_seconds must be positive"),
    ],
)
def test_claim_validations(kwargs: dict[str, Any], message: str) -> None:
    repo, stub = _falkor([])
    with pytest.raises(ValueError, match=message):
        repo.claim_pending(**kwargs)
    assert stub.calls == []


def test_complete_checks_current_versions_and_preserves_fencing() -> None:
    repo, stub = _falkor([[{"completed": 1}]])

    assert repo.complete(_claim()) is True

    query, params, _ = stub.calls[0]
    assert params["repair_key"] == _claim().repair_key
    assert params["owner_id"] == "worker-1"
    assert params["claim_token"] == "tok-1"
    assert params["now"]
    assert "r.claim_owner = $owner_id" in query
    assert "r.claim_token = $claim_token" in query
    assert "toString(r.lease_expires_at) > $now" in query
    assert "coalesce(f.generation, 0) = r.claimed_fence_generation" in query
    assert "OPTIONAL MATCH (current:Entity)" in query
    assert "coalesce(current.view_current, current.qs_current, false)" in query
    assert "NOT coalesce(current.retired, false)" in query
    assert "coalesce(current.view_key, current.qs_key, '') = r.claimed_view_key" in query
    assert "[v IN collect(current) WHERE v IS NOT NULL] AS current_versions" in query
    assert "all(v IN current_versions WHERE" in query
    assert "coalesce(toString(v.view_kind), '') = r.claimed_view_kind" in query
    assert "coalesce(toString(v.view_subtype), '') = r.claimed_view_subtype" in query
    assert "trim(r.claimed_namespace)" in query
    assert "coalesce(toString(v.view_subject_uuid), '') = r.claimed_subject_uuid" in query
    assert "coalesce(toString(v.view_predicate), '') = r.claimed_predicate" in query
    assert "coalesce(toString(v.view_domain), '') = r.claimed_domain" in query
    assert "r.status = 'complete'" in query
    assert "r.completed_at = $now" in query
    assert "datetime()" not in query


def test_complete_returns_false_when_claim_is_stale() -> None:
    repo, _ = _falkor([[{"completed": 0}]])
    assert repo.complete(_claim(claim_token="stale")) is False
    repo2, _ = _falkor([[]])
    assert repo2.complete(_claim()) is False


def test_fail_and_terminal_keep_lease_checks() -> None:
    repo, stub = _falkor([[{"updated": 1}], [{"updated": 1}]])
    assert repo.fail(_claim(), "fold failed") is True
    assert repo.terminal_not_rebuildable(_claim(), "no rebuild path") is True
    fail_query, fail_params, _ = stub.calls[0]
    assert fail_params["status"] == "failed"
    assert fail_params["terminal"] is False
    assert "toString(r.lease_expires_at) > $now" in fail_query
    assert "r.failure_count = coalesce(r.failure_count, 0) + 1" in fail_query
    assert "datetime()" not in fail_query
    _, term_params, _ = stub.calls[1]
    assert term_params["status"] == "terminal_not_rebuildable"
    assert term_params["terminal"] is True


def test_release_returns_to_pending_and_undoes_attempt_increment() -> None:
    repo, stub = _falkor([[{"released": 1}]])

    assert repo.release(_claim()) is True

    query, params, _ = stub.calls[0]
    assert params["repair_key"] == _claim().repair_key
    assert params["owner_id"] == "worker-1"
    assert params["claim_token"] == "tok-1"
    assert "r.status = 'pending'" in query
    assert "r.claim_owner = null" in query
    assert "r.lease_expires_at = null" in query
    assert "r.attempt_count = CASE" in query
    assert "r.attempt_count - 1" in query
    assert "toString(r.lease_expires_at) > $now" in query
    assert "failure_count" not in query
    assert "datetime()" not in query

    repo2, _ = _falkor([[{"released": 0}]])
    assert repo2.release(_claim()) is False


def test_produce_and_claim_match_neo4j_repository() -> None:
    # Produce: same canonical key, operation_kind, and synthetic view_key.
    neo_stub = _StubRepo([[{"created": 1}]])
    neo = ViewProjectionRepairRepository(neo_stub)
    assert neo.produce_scalar_rebuild_receipts(operation_id="op-1", targets=[dict(_TARGET)]) == 1
    neo_query, neo_params, _ = neo_stub.calls[0]
    assert neo_params["operation_kind"] == INGEST_APPLY_SCALAR_REBUILD
    assert neo_params["rows"][0]["repair_key"] == "op-1\x1fscalar_state\x1fns1\x1fsubj-1"
    assert neo_params["rows"][0]["view_key"] == "ingest-apply:scalar_state:subj-1"

    falkor_repo, falkor_stub = _falkor([[{"created": True}]])
    assert falkor_repo.produce_scalar_rebuild_receipts(
        operation_id="op-1", targets=[dict(_TARGET)]
    ) == 1
    _, falkor_params, _ = falkor_stub.calls[0]
    assert falkor_params["repair_key"] == neo_params["rows"][0]["repair_key"]
    assert falkor_params["view_key"] == neo_params["rows"][0]["view_key"]
    assert falkor_params["operation_kind"] == neo_params["operation_kind"]

    # Claim (unscoped): same scoped-kind exclusion and same parsed claims.
    neo_claim_stub = _StubRepo([[_claim_row()]])
    neo_claims = ViewProjectionRepairRepository(neo_claim_stub).claim_pending(
        owner_id="worker-1", limit=3, lease_seconds=90
    )
    falkor_claim_repo, falkor_claim_stub = _falkor([[_claim_row()]])
    falkor_claims = falkor_claim_repo.claim_pending(owner_id="worker-1", limit=3, lease_seconds=90)
    assert falkor_claims == neo_claims
    assert falkor_claim_stub.calls[0][1]["operation_scoped_kinds"] == (
        neo_claim_stub.calls[0][1]["operation_scoped_kinds"]
    )
    for q in (neo_claim_stub.calls[0][0], falkor_claim_stub.calls[0][0]):
        assert "coalesce(r.operation_kind, '') IN $operation_scoped_kinds" in q
        assert "r.claimed_fence_generation = coalesce(f.generation, 0)" in q

    # Complete: same fence + current-version checks (Falkor uses $now).
    neo_done_stub = _StubRepo([[{"completed": 1}]])
    assert ViewProjectionRepairRepository(neo_done_stub).complete(_claim()) is True
    falkor_done_repo, falkor_done_stub = _falkor([[{"completed": 1}]])
    assert falkor_done_repo.complete(_claim()) is True
    for q in (neo_done_stub.calls[0][0], falkor_done_stub.calls[0][0]):
        assert "coalesce(f.generation, 0) = r.claimed_fence_generation" in q
        assert "all(v IN current_versions WHERE" in q
        assert "coalesce(toString(v.view_subject_uuid), '') = r.claimed_subject_uuid" in q
    assert "datetime()" not in falkor_done_stub.calls[0][0]
