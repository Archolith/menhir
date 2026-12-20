"""Offline tests for the candidate-approval saga's three statements.

Spec ``spec-e3c1.md``. Pure/offline (no graph, no I/O): the rendered Cypher for both dialects and
the read/claim/fail results against a fake ``neo4j`` that records every ``execute`` call.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure import candidate_approval_repository as repo_module
from menhir.infrastructure.candidate_approval_repository import (
    claim_candidate_approval,
    fail_candidate_approval,
    pending_candidate_assertion_ids,
    read_candidate_approval,
)
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J

pytestmark = pytest.mark.unit

CANDIDATE_UUID = "cand-1"
SUBJECT_UUID = "ent-1"


class _FakeNeo4j:
    """A repository that records every ``execute`` call and returns canned rows."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows if rows is not None else []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return self.rows


class _FakeFalkor(_FakeNeo4j):
    """The same fake, declaring the FalkorDB engine marker ``dialect_for`` reads."""

    cypher_engine = "falkor"


# --------------------------------------------------------------------------- rendered Cypher
def test_neo4j_claim_takes_the_review_lock_and_rechecks_the_state() -> None:
    query = repo_module._claim_cypher(NEO4J)
    assert "_candidate_review_lock" in query
    assert "n.approval_state" in query
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query


def test_falkor_claim_has_no_lock_but_checks_the_state_in_its_where() -> None:
    query = repo_module._claim_cypher(FALKOR)
    assert "_candidate_review_lock" not in query
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query
    assert "n.scope = 'CANDIDATE'" in query


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_claim_cypher_carries_the_epoch_fence_and_attempts(dialect: Any) -> None:
    query = repo_module._claim_cypher(dialect)
    assert "approval_erasure_epoch" in query
    assert "EvidenceNamespaceFence" in query
    assert "approval_attempts" in query


def test_neo4j_fail_takes_the_review_lock_and_rechecks_the_token() -> None:
    query = repo_module._fail_cypher(NEO4J)
    assert "_candidate_review_lock" in query
    assert "n.approval_state = 'binding'" in query
    assert "n.approval_token = $token" in query


def test_falkor_fail_has_no_lock_but_checks_the_token_in_its_where() -> None:
    query = repo_module._fail_cypher(FALKOR)
    assert "_candidate_review_lock" not in query
    assert "n.approval_state = 'binding'" in query
    assert "n.approval_token = $token" in query


# --------------------------------------------------------------------------- results
def test_read_returns_none_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert read_candidate_approval(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a") is None
    assert len(neo4j.calls) == 1


def test_claim_returns_none_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    result = claim_candidate_approval(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        token="tok-1",
        tier="user",
        started_at="2026-01-01T00:00:00+00:00",
    )
    assert result is None
    assert len(neo4j.calls) == 1


def test_fail_returns_false_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert (
        fail_candidate_approval(
            neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a", token="tok-1", code="boom"
        )
        is False
    )
    assert len(neo4j.calls) == 1


def test_fail_returns_true_when_a_row_was_failed() -> None:
    neo4j = _FakeNeo4j(rows=[{"failed": 1}])
    assert (
        fail_candidate_approval(
            neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a", token="tok-1", code="boom"
        )
        is True
    )


def test_claim_returns_the_stored_row() -> None:
    row = {"scope": "CANDIDATE", "approval_state": "binding", "approval_attempts": 1}
    neo4j = _FakeNeo4j(rows=[row])
    result = claim_candidate_approval(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        token="tok-1",
        tier="user",
        started_at="2026-01-01T00:00:00+00:00",
    )
    assert result == row


def test_read_parses_the_structured_payload() -> None:
    neo4j = _FakeNeo4j(rows=[{"scope": "CANDIDATE", "structured_json": '{"rows": []}'}])
    result = read_candidate_approval(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a")
    assert result is not None
    assert result["structured"] == {"rows": []}


def test_claim_uses_the_falkor_statement_for_a_falkor_repository() -> None:
    neo4j = _FakeFalkor(rows=[])
    claim_candidate_approval(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        subject_uuid=SUBJECT_UUID,
        token="tok-1",
        tier="user",
        started_at="2026-01-01T00:00:00+00:00",
    )
    query, _params = neo4j.calls[0]
    assert "_candidate_review_lock" not in query


def test_read_statement_returns_the_approval_fields_and_the_structured_payload() -> None:
    query = repo_module._read_cypher()
    assert "RETURN" in query
    assert "structured_json" in query


@pytest.mark.parametrize("fake_cls", [_FakeNeo4j, _FakeFalkor])
def test_pending_read_statement_returns_assertion_ids_on_both_dialects(fake_cls: Any) -> None:
    fake = fake_cls(rows=[{"assertion_id": "a-1"}])
    assert pending_candidate_assertion_ids(fake, uuid=CANDIDATE_UUID, namespace=None) == ["a-1"]
    query, _params = fake.calls[0]
    assert "RETURN a.assertion_id AS assertion_id" in query
    assert "FOUNDS" in query


def test_pending_assertion_ids_reads_the_candidate_turn_evidence() -> None:
    neo4j = _FakeNeo4j(rows=[{"assertion_id": "a-1"}, {"assertion_id": "a-2"}])
    result = pending_candidate_assertion_ids(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a")
    assert result == ["a-1", "a-2"]
    query, params = neo4j.calls[0]
    assert params == {"session_id": f"candidate:{CANDIDATE_UUID}"}
    assert "coalesce(a.projection_pending, false) = true" in query
