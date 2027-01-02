"""Offline tests for the candidate-approval saga's three statements.

Spec ``spec-e3c1.md``. Pure/offline (no graph, no I/O): the rendered Cypher for both dialects and
the read/claim/fail results against a fake ``neo4j`` that records every ``execute`` call.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
import pytest

from menhir.infrastructure import candidate_approval_repository as repo_module
from menhir.infrastructure.candidate_approval_repository import (
    claim_candidate_approval,
    fail_candidate_approval,
    pending_candidate_assertion_ids,
    read_candidate_approval,
    store_candidate_assertion_vectors,
    unembedded_candidate_assertions,
)
from menhir.infrastructure.candidate_repository import CandidateRepository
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
        # reject_candidate reads the node's fence key before its guarded delete; the node is
        # found here, so answer that read without recording it, so calls[0] stays the mutation.
        if "AS fence_key" in query:
            return [{"fence_key": "default"}]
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
    assert "coalesce(n.approval_state, 'pending') IN $allowed_from" in query


def test_falkor_claim_has_no_lock_but_checks_the_state_in_its_where() -> None:
    query = repo_module._claim_cypher(FALKOR)
    assert "_candidate_review_lock" not in query
    assert "coalesce(n.approval_state, 'pending') IN $allowed_from" in query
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


# --------------------------------------------------------------------------- reject saga


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_begin_reject_statement_claims_under_a_reject_token(dialect: Any) -> None:
    query = repo_module._begin_reject_cypher(dialect)
    assert "SET n.approval_state = 'rejecting'" in query
    assert "n.approval_reject_token = $token" in query
    assert "n.approval_reject_started_at = $now" in query
    # A stale ``rejecting`` claim (older than the 300 s window) is reclaimable.
    assert "n.approval_state = 'rejecting'" in query
    assert "coalesce(n.approval_reject_started_at, '') < $stale_before" in query
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query


def test_begin_reject_statement_uses_a_300_second_stale_window() -> None:
    neo4j = _FakeNeo4j(rows=[])
    repo_module.begin_candidate_reject(
        neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a", token="tok-1"
    )
    query, params = neo4j.calls[0]
    assert "coalesce(n.approval_reject_started_at, '') < $stale_before" in query
    assert params["token"] == "tok-1"
    started = datetime.fromisoformat(params["now"])
    stale_before = datetime.fromisoformat(params["stale_before"])
    assert (started - stale_before).total_seconds() == 300.0


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_abort_reject_statement_moves_rejecting_to_failed(dialect: Any) -> None:
    query = repo_module._abort_reject_cypher(dialect)
    assert "n.approval_state = 'rejecting'" in query
    assert "SET n.approval_state = 'failed'" in query
    assert "n.approval_error = $code" in query
    assert "RETURN count(n) AS aborted" in query
    assert "approval_reject_token" not in query


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_abort_reject_statement_with_token_only_aborts_the_claim_holding_it(dialect: Any) -> None:
    query = repo_module._abort_reject_cypher(dialect, with_token=True)
    assert "n.approval_reject_token = $token" in query
    assert "SET n.approval_state = 'failed'" in query


def test_abort_reject_passes_the_token_only_when_given() -> None:
    neo4j = _FakeNeo4j(rows=[{"aborted": 1}])
    assert repo_module.abort_candidate_reject(
        neo4j, uuid=CANDIDATE_UUID, namespace=None, code="erase_failed", token="tok-1"
    )
    query, params = neo4j.calls[0]
    assert "n.approval_reject_token = $token" in query
    assert params["token"] == "tok-1"

    neo4j = _FakeNeo4j(rows=[{"aborted": 1}])
    assert repo_module.abort_candidate_reject(
        neo4j, uuid=CANDIDATE_UUID, namespace=None, code="erase_failed"
    )
    query, params = neo4j.calls[0]
    assert "approval_reject_token" not in query
    assert "token" not in params


def test_list_stuck_statement_includes_stale_rejecting_candidates() -> None:
    query = repo_module._list_stuck_cypher()
    assert "n.scope = 'CANDIDATE'" in query
    assert "n.approval_state = 'ingesting'" in query
    assert "n.approval_state = 'binding' AND toString(n.approval_started_at) < $binding_older_than" in query
    assert "n.approval_state = 'rejecting'" in query
    assert "coalesce(n.approval_reject_started_at, '') < $binding_older_than" in query
    assert "LIMIT $limit" in query


def test_list_stuck_passes_the_stale_cutoff_and_a_bounded_limit() -> None:
    neo4j = _FakeNeo4j(rows=[])
    repo_module.list_stuck_candidate_approvals(
        neo4j, binding_older_than="2026-01-01T00:00:00+00:00", limit=500
    )
    query, params = neo4j.calls[0]
    assert "coalesce(n.approval_reject_started_at, '') < $binding_older_than" in query
    assert params.pop("now")
    assert params == {"binding_older_than": "2026-01-01T00:00:00+00:00", "limit": 100}
    # Least recently checked first, stamped as listed, so waiting rows cannot fill every page.
    assert query.index("ORDER BY coalesce(n.approval_checked_at") < query.index("LIMIT $limit")
    assert query.index("LIMIT $limit") < query.index("SET n.approval_checked_at = $now")


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_set_episode_statement_appends_without_duplicates(dialect: Any) -> None:
    query = repo_module._set_episode_cypher(dialect)
    assert "n.approval_episode_uuid = $episode_uuid" in query
    assert (
        "CASE WHEN $episode_uuid IN coalesce(n.approval_episode_uuids, []) "
        "THEN coalesce(n.approval_episode_uuids, []) "
        "ELSE coalesce(n.approval_episode_uuids, []) + [$episode_uuid] END"
    ) in query
    assert "n.approval_state = 'ingesting' AND n.approval_token = $token" in query


# --------------------------------------------------------------------------- reject delete guard


def _reject_delete_query(fake: Any) -> str:
    CandidateRepository(fake).reject_candidate(
        CANDIDATE_UUID, namespace="tenant-a", reject_token="tok-1"
    )
    query, _params = fake.calls[0]
    return query


@pytest.mark.parametrize("fake_cls", [_FakeNeo4j, _FakeFalkor])
def test_reject_delete_only_deletes_a_rejecting_candidate_with_the_matching_token(
    fake_cls: Any,
) -> None:
    query = _reject_delete_query(fake_cls(rows=[{"rejected": 1}]))
    assert "DETACH DELETE n" in query
    assert "n.scope = 'CANDIDATE'" in query
    assert "n.approval_state = 'rejecting'" in query
    assert "$reject_token IS NOT NULL" in query
    assert "n.approval_reject_token = $reject_token" in query
    # A structured candidate mid-approval, or one that owns an episode, is never deleted.
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query
    assert "n.approval_episode_uuid IS NULL" in query
    assert "size(coalesce(n.approval_episode_uuids, [])) = 0" in query


def test_reject_delete_passes_the_reject_token() -> None:
    neo4j = _FakeNeo4j(rows=[{"rejected": 1}])
    assert CandidateRepository(neo4j).reject_candidate(
        CANDIDATE_UUID, namespace="tenant-a", reject_token="tok-1"
    )
    _query, params = neo4j.calls[0]
    assert params["reject_token"] == "tok-1"
    assert params["uuid"] == CANDIDATE_UUID


# --------------------------------------------------------------------------- vector fill


@pytest.mark.parametrize("fake_cls", [_FakeNeo4j, _FakeFalkor])
def test_unembedded_read_walks_founds_with_the_read_guard(fake_cls: Any) -> None:
    fake = fake_cls(rows=[{"assertion_id": "a-1", "stated_span": "six seats", "extra": 1}])
    rows = unembedded_candidate_assertions(fake, uuid=CANDIDATE_UUID, limit=500)

    assert rows == [{"assertion_id": "a-1", "stated_span": "six seats", "extra": 1}]
    query, params = fake.calls[0]
    assert "MATCH (t:TurnEvidence)-[:FOUNDS]->(a:TypedAssertion)" in query
    assert "t.session_id = $session_id" in query
    assert "t.origin = 'candidate_approval'" in query
    assert "a.name_embedding IS NULL" in query
    assert "trim(coalesce(a.stated_span, '')) <> ''" in query
    assert "NOT coalesce(a.superseded, false)" in query
    assert "a.binding_pending" in query and "evidence_quarantined" in query
    assert "_r6_fence" in query and "_assertion_marker" in query and "_subject_marker" in query
    assert "WITH a, turn, episode WHERE" in query
    assert "coalesce(a.episode_uuid, '') = '' OR turn IS NOT NULL OR episode IS NOT NULL" in query
    assert "DISTINCT" in query and "rand()" in query and "LIMIT $limit" in query
    assert params == {
        "limit": 100,
        "default_silo_spellings": ["default", ""],
        "session_id": f"candidate:{CANDIDATE_UUID}",
    }


def test_unembedded_read_without_uuid_scopes_by_candidate_prefix() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert unembedded_candidate_assertions(neo4j, uuid=None, limit=20) == []
    query, params = neo4j.calls[0]
    assert "t.session_id STARTS WITH 'candidate:'" in query
    assert "t.session_id = $session_id" not in query
    assert params == {"limit": 20, "default_silo_spellings": ["default", ""]}


@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (-5, 1), (500, 100)])
def test_unembedded_read_clamps_its_limit(limit: int, expected: int) -> None:
    neo4j = _FakeNeo4j(rows=[])
    unembedded_candidate_assertions(neo4j, uuid=CANDIDATE_UUID, limit=limit)
    _query, params = neo4j.calls[0]
    assert params["limit"] == expected


@pytest.mark.parametrize("fake_cls", [_FakeNeo4j, _FakeFalkor])
def test_store_sets_only_null_vectors_on_matching_rows(fake_cls: Any) -> None:
    rows = [{"assertion_id": "a-1", "stated_span": "six seats", "vector": [0.5, 0.25]}]
    fake = fake_cls(rows=[{"stored": 1}])
    assert store_candidate_assertion_vectors(fake, rows=rows, embed_version="v1") == 1
    query, params = fake.calls[0]
    assert "UNWIND $rows AS row" in query
    assert "MATCH (a:TypedAssertion {assertion_id: row.assertion_id})" in query
    assert "a.stated_span = row.stated_span" in query
    assert "a.name_embedding IS NULL" in query
    assert "NOT coalesce(a.superseded, false)" in query
    assert "MERGE" not in query and "CREATE" not in query
    vector = "vecf32(row.vector)" if fake_cls is _FakeFalkor else "row.vector"
    assert f"SET a.name_embedding = {vector}" in query
    assert "a.embed_version = $embed_version" in query
    assert "RETURN count(a) AS stored" in query
    assert params == {"rows": rows, "embed_version": "v1"}


def test_store_returns_zero_for_empty_rows_without_a_query() -> None:
    neo4j = _FakeNeo4j(rows=[{"stored": 9}])
    assert store_candidate_assertion_vectors(neo4j, rows=[], embed_version="v1") == 0
    assert neo4j.calls == []


def test_store_returns_zero_when_the_query_returns_no_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    rows = [{"assertion_id": "a-1", "stated_span": "s", "vector": [0.1]}]
    assert store_candidate_assertion_vectors(neo4j, rows=rows, embed_version="v1") == 0
