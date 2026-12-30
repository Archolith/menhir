"""Offline tests for mention-form candidate subject resolution and the E3c-2 statements.

Spec ``spec-e3c2.md``. Pure/offline (no graph, no I/O): the ``match_mention_subject`` table, the
shared evidence text, the rendered Cypher for both dialects and the statement results against a
fake ``neo4j`` that records every ``execute`` call.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from menhir.domain.candidate_write import build_candidate_write, evidence_text_for
from menhir.domain.mention_subject import MentionMatch, match_mention_subject
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure import candidate_approval_repository as repo_module
from menhir.infrastructure.candidate_approval_repository import (
    abort_candidate_reject,
    begin_candidate_reject,
    bind_candidate_subject,
    claim_candidate_ingest,
    fetch_mention_candidates,
    list_stuck_candidate_approvals,
    set_candidate_episode,
)
from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorCandidateRepository,
)

pytestmark = pytest.mark.unit

CANDIDATE_UUID = "cand-1"
SUBJECT_UUID = "ent-1"
EPISODE_UUID = "ep-1"
FALLBACK_VALID_AT = "2026-01-01T00:00:00+00:00"
LEARNED_AT = "2026-01-02T00:00:00+00:00"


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


# --------------------------------------------------------------------------- match_mention_subject
def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "uuid": SUBJECT_UUID,
        "name": "Alice",
        "labels": ["Entity", "Person"],
        "entity_kind": "person",
        "surfaces": [],
    }
    row.update(overrides)
    return row


def _match(rows: list[dict[str, Any]], **kwargs: Any) -> MentionMatch:
    params: dict[str, Any] = {"mention": "Alice", "kind": "person"}
    params.update(kwargs)
    return match_mention_subject(rows, **params)


def test_mention_match_normalises_case_and_whitespace() -> None:
    rows = [_row(name="  ALICE   Smith ")]
    assert _match(rows, mention="alice smith") == MentionMatch(SUBJECT_UUID, "matched")


def test_mention_match_accepts_a_surface_name() -> None:
    rows = [_row(name="Someone Else", surfaces=['{"k": "person", "s": "Alice", "r": ""}'])]
    assert _match(rows) == MentionMatch(SUBJECT_UUID, "matched")


def test_mention_match_accepts_a_relation_only_surface() -> None:
    rows = [_row(name="Someone Else", surfaces=['{"k": "person", "s": "", "r": "r"}'])]
    assert _match(rows, mention="my brother", relation="r") == MentionMatch(
        SUBJECT_UUID, "matched"
    )


def test_mention_match_relation_does_not_match_without_a_relation() -> None:
    rows = [_row(name="Someone Else", surfaces=['{"k": "person", "s": "", "r": "r"}'])]
    assert _match(rows, mention="my brother") == MentionMatch(None, "none")


def test_mention_match_kind_unknown_entity_passes_the_kind_test() -> None:
    rows = [_row(labels=["Entity"], entity_kind=None, surfaces=[])]
    assert _match(rows, kind="person") == MentionMatch(SUBJECT_UUID, "matched")


def test_mention_match_kind_unknown_entity_with_a_surface_kind_passes() -> None:
    rows = [
        _row(
            labels=["Entity"],
            entity_kind=None,
            surfaces=['{"k": "person", "s": "Alice", "r": ""}'],
        )
    ]
    assert _match(rows, kind="person") == MentionMatch(SUBJECT_UUID, "matched")


def test_mention_match_kind_mismatch_via_entity_kind() -> None:
    rows = [_row(labels=["Entity"], entity_kind="organization")]
    assert _match(rows, kind="person") == MentionMatch(None, "none")

def test_mention_match_kind_mismatch_via_labels() -> None:
    rows = [_row(labels=["Entity", "Organization"], entity_kind=None)]
    assert _match(rows, kind="person") == MentionMatch(None, "none")


def test_mention_match_kind_mismatch_via_surface_kind() -> None:
    rows = [
        _row(
            labels=["Entity"],
            entity_kind=None,
            surfaces=['{"k": "organization", "s": "Alice", "r": ""}'],
        )
    ]
    assert _match(rows, kind="person") == MentionMatch(None, "none")


def test_mention_match_is_ambiguous_for_two_uuids() -> None:
    rows = [_row(uuid="ent-1"), _row(uuid="ent-2")]
    assert _match(rows) == MentionMatch(None, "ambiguous")


def test_mention_match_counts_the_same_uuid_in_two_rows_once() -> None:
    rows = [_row(uuid="ent-1"), _row(uuid="ent-1", name="Alice")]
    assert _match(rows) == MentionMatch("ent-1", "matched")


def test_mention_match_returns_none_when_nothing_matches() -> None:
    rows = [_row(name="Bob")]
    assert _match(rows) == MentionMatch(None, "none")


def test_mention_match_ignores_unparsable_surface_strings() -> None:
    rows = [_row(surfaces=["not json", "[]", "42", '{"k": "person", "s": "Alice", "r": ""}'])]
    assert _match(rows) == MentionMatch(SUBJECT_UUID, "matched")


def test_mention_match_ignores_unparsable_surfaces_only() -> None:
    rows = [_row(name="Bob", surfaces=["not json", "[]"])]
    assert _match(rows) == MentionMatch(None, "none")


def test_mention_match_relation_without_surfaces_returns_none() -> None:
    rows = [_row(name="Bob", surfaces=[])]
    assert _match(rows, mention="my brother", relation="r") == MentionMatch(None, "none")


# --------------------------------------------------------------------------- evidence text
def _structured(rows: list[dict[str, Any]]):
    return parse_structured_candidate({"entity_uuid": SUBJECT_UUID, "rows": rows})


def _write_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "attribute": "age",
        "value_kind": "count",
        "value": 40,
        "quote": "he is 40",
    }
    row.update(overrides)
    return row


def test_evidence_text_for_matches_the_candidate_write_evidence_text() -> None:
    structured = _structured(
        [
            _write_row(attribute="age", quote="he is 40"),
            _write_row(attribute="height", value_kind="measurement", value=180.0, quote="tall"),
            _write_row(attribute="weight", value_kind="measurement", value=80.0, quote="he is 40"),
        ]
    )
    write = build_candidate_write(
        candidate_uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        structured=structured,
        subject_uuid=SUBJECT_UUID,
        subject_display="Alice",
        tier="user",
        fallback_valid_at=FALLBACK_VALID_AT,
        learned_at=LEARNED_AT,
    )
    assert evidence_text_for(structured) == write.evidence_text
    assert evidence_text_for(structured) == "he is 40\ntall"


# --------------------------------------------------------------------------- rendered Cypher
def _lock_index(query: str) -> int:
    return query.index("_candidate_review_lock")


@pytest.mark.parametrize(
    "builder",
    [
        repo_module._claim_ingest_cypher,
        repo_module._set_episode_cypher,
        repo_module._bind_cypher,
        repo_module._begin_reject_cypher,
        repo_module._abort_reject_cypher,
        repo_module._fail_cypher,
    ],
)
def test_neo4j_statements_take_the_review_lock_before_their_checks(builder: Any) -> None:
    query = builder(NEO4J)
    lock = _lock_index(query)
    assert "n.scope = 'CANDIDATE'" in query
    assert query.index("n.scope = 'CANDIDATE'", lock) > lock


@pytest.mark.parametrize(
    "builder",
    [
        repo_module._claim_ingest_cypher,
        repo_module._set_episode_cypher,
        repo_module._bind_cypher,
        repo_module._begin_reject_cypher,
        repo_module._abort_reject_cypher,
        repo_module._fail_cypher,
    ],
)
def test_falkor_statements_have_no_lock_and_check_in_the_first_where(builder: Any) -> None:
    query = builder(FALKOR)
    assert "_candidate_review_lock" not in query
    assert "n.scope = 'CANDIDATE'" in query


def test_neo4j_claim_ingest_rechecks_the_state_after_the_lock() -> None:
    query = repo_module._claim_ingest_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("coalesce(n.approval_state, 'pending') IN $allowed_from", lock) > lock
    assert "SET n.approval_state = 'ingesting'" in query


def test_falkor_claim_ingest_checks_the_state_in_its_where() -> None:
    query = repo_module._claim_ingest_cypher(FALKOR)
    assert "coalesce(n.approval_state, 'pending') IN $allowed_from" in query
    assert "SET n.approval_state = 'ingesting'" in query


def test_neo4j_set_episode_rechecks_the_state_and_token_after_the_lock() -> None:
    query = repo_module._set_episode_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("n.approval_state = 'ingesting'", lock) > lock
    assert query.index("n.approval_token = $token", lock) > lock
    assert "SET n.approval_episode_uuid = $episode_uuid" in query


def test_falkor_set_episode_checks_the_state_and_token_in_its_where() -> None:
    query = repo_module._set_episode_cypher(FALKOR)
    assert "n.approval_state = 'ingesting'" in query
    assert "n.approval_token = $token" in query


def test_neo4j_bind_rechecks_the_state_and_token_after_the_lock() -> None:
    query = repo_module._bind_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("n.approval_state = 'ingesting'", lock) > lock
    assert query.index("n.approval_token = $token", lock) > lock
    assert "SET n.approval_state = 'binding'" in query


def test_falkor_bind_checks_the_state_and_token_in_its_where() -> None:
    query = repo_module._bind_cypher(FALKOR)
    assert "n.approval_state = 'ingesting'" in query
    assert "n.approval_token = $token" in query


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_bind_carries_the_fence_and_the_subject_guards(dialect: Any) -> None:
    query = repo_module._bind_cypher(dialect)
    assert "EvidenceNamespaceFence" in query
    assert "approval_erasure_epoch" in query
    assert "s.scope" in query
    assert "coalesce(s.scope, 'PERSISTENT') IN ['SESSION', 'PERSISTENT']" in query


def test_neo4j_begin_reject_rechecks_the_state_after_the_lock() -> None:
    query = repo_module._begin_reject_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("coalesce(n.approval_state, 'pending') IN ['pending', 'failed']", lock) > lock
    assert "SET n.approval_state = 'rejecting'" in query


def test_falkor_begin_reject_checks_the_state_in_its_where() -> None:
    query = repo_module._begin_reject_cypher(FALKOR)
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query
    assert "SET n.approval_state = 'rejecting'" in query


def test_neo4j_abort_reject_rechecks_the_rejecting_state_after_the_lock() -> None:
    query = repo_module._abort_reject_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("n.approval_state = 'rejecting'", lock) > lock
    assert "SET n.approval_state = 'failed'" in query


def test_falkor_abort_reject_checks_the_rejecting_state_in_its_where() -> None:
    query = repo_module._abort_reject_cypher(FALKOR)
    assert "n.approval_state = 'rejecting'" in query
    assert "SET n.approval_state = 'failed'" in query


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_fail_renders_both_claim_states_and_requires_the_token(dialect: Any) -> None:
    query = repo_module._fail_cypher(dialect)
    assert "'binding'" in query
    assert "'ingesting'" in query
    assert "n.approval_token = $token" in query


def test_neo4j_fail_rechecks_the_token_after_the_lock() -> None:
    query = repo_module._fail_cypher(NEO4J)
    lock = _lock_index(query)
    assert query.index("n.approval_token = $token", lock) > lock


def test_falkor_mention_query_projects_the_retired_checks_before_filtering() -> None:
    query = repo_module._mention_candidates_cypher(FALKOR)
    assert "AS _e_active" in query
    assert "AS _n_active" in query
    assert "WHERE _e_active AND _n_active" in query


def test_neo4j_mention_query_has_no_native_active_projection() -> None:
    query = repo_module._mention_candidates_cypher(NEO4J)
    assert "_n_active" not in query
    assert "_e_active" not in query


def test_list_stuck_statement_selects_ingesting_and_stale_binding() -> None:
    query = repo_module._list_stuck_cypher()
    assert "n.scope = 'CANDIDATE'" in query
    assert "n.approval_state = 'ingesting'" in query
    assert "toString(n.approval_started_at) < $binding_older_than" in query
    assert "LIMIT $limit" in query


# --------------------------------------------------------------------------- results
def test_claim_ingest_returns_none_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    result = claim_candidate_ingest(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        token="tok-1",
        tier="user",
        started_at="2026-01-01T00:00:00+00:00",
    )
    assert result is None
    assert len(neo4j.calls) == 1


def test_claim_ingest_returns_the_stored_row() -> None:
    row = {"scope": "CANDIDATE", "approval_state": "ingesting", "approval_attempts": 1}
    neo4j = _FakeNeo4j(rows=[row])
    result = claim_candidate_ingest(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        token="tok-1",
        tier="user",
        started_at="2026-01-01T00:00:00+00:00",
    )
    assert result == row


def test_bind_returns_none_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    result = bind_candidate_subject(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        token="tok-1",
        subject_uuid=SUBJECT_UUID,
    )
    assert result is None
    assert len(neo4j.calls) == 1


def test_bind_returns_the_stored_row() -> None:
    row = {"scope": "CANDIDATE", "approval_state": "binding", "approval_subject_uuid": SUBJECT_UUID}
    neo4j = _FakeNeo4j(rows=[row])
    result = bind_candidate_subject(
        neo4j,
        uuid=CANDIDATE_UUID,
        namespace="tenant-a",
        token="tok-1",
        subject_uuid=SUBJECT_UUID,
    )
    assert result == row


def test_begin_reject_returns_none_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert begin_candidate_reject(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a") is None
    assert len(neo4j.calls) == 1


def test_begin_reject_returns_the_stored_row() -> None:
    row = {"scope": "CANDIDATE", "approval_state": "rejecting"}
    neo4j = _FakeNeo4j(rows=[row])
    assert begin_candidate_reject(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a") == row


def test_set_episode_returns_true_when_a_row_was_updated() -> None:
    neo4j = _FakeNeo4j(rows=[{"updated": 1}])
    assert (
        set_candidate_episode(
            neo4j,
            uuid=CANDIDATE_UUID,
            namespace="tenant-a",
            token="tok-1",
            episode_uuid=EPISODE_UUID,
        )
        is True
    )


def test_set_episode_returns_false_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert (
        set_candidate_episode(
            neo4j,
            uuid=CANDIDATE_UUID,
            namespace="tenant-a",
            token="tok-1",
            episode_uuid=EPISODE_UUID,
        )
        is False
    )


def test_abort_reject_returns_true_when_a_row_was_aborted() -> None:
    neo4j = _FakeNeo4j(rows=[{"aborted": 1}])
    assert abort_candidate_reject(neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a", code="boom")


def test_abort_reject_returns_false_on_empty_rows() -> None:
    neo4j = _FakeNeo4j(rows=[])
    assert not abort_candidate_reject(
        neo4j, uuid=CANDIDATE_UUID, namespace="tenant-a", code="boom"
    )


@pytest.mark.parametrize(("limit", "expected"), [(0, 1), (-5, 1), (1, 1), (50, 50), (100, 100), (101, 100), (10_000, 100)])
def test_list_stuck_clamps_the_limit_and_passes_binding_older_than(
    limit: int, expected: int
) -> None:
    neo4j = _FakeNeo4j(rows=[{"uuid": CANDIDATE_UUID}])
    rows = list_stuck_candidate_approvals(
        neo4j, binding_older_than="2026-01-01T00:00:00+00:00", limit=limit
    )
    assert rows == [{"uuid": CANDIDATE_UUID}]
    _query, params = neo4j.calls[0]
    assert params["limit"] == expected
    assert params["binding_older_than"] == "2026-01-01T00:00:00+00:00"


def test_fetch_mention_candidates_flattens_and_dedupes_the_surface_lists() -> None:
    neo4j = _FakeNeo4j(
        rows=[
            {
                "uuid": SUBJECT_UUID,
                "name": "Alice",
                "labels": ["Entity", "Person"],
                "entity_kind": "person",
                "surface_lists": [
                    ['{"k": "person", "s": "Alice", "r": ""}'],
                    ['{"k": "person", "s": "Alice", "r": ""}', '{"k": "person", "s": "Al", "r": ""}'],
                ],
            }
        ]
    )
    result = fetch_mention_candidates(neo4j, episode_uuid=EPISODE_UUID, namespace="tenant-a")
    assert result == [
        {
            "uuid": SUBJECT_UUID,
            "name": "Alice",
            "labels": ["Entity", "Person"],
            "entity_kind": "person",
            "surfaces": [
                '{"k": "person", "s": "Alice", "r": ""}',
                '{"k": "person", "s": "Al", "r": ""}',
            ],
        }
    ]


def test_fetch_mention_candidates_uses_the_falkor_statement_for_a_falkor_repository() -> None:
    neo4j = _FakeFalkor(rows=[])
    fetch_mention_candidates(neo4j, episode_uuid=EPISODE_UUID, namespace="tenant-a")
    query, _params = neo4j.calls[0]
    assert "AS _e_active" in query
    assert "AS _n_active" in query


# --------------------------------------------------------------------------- reject accepts rejecting
def test_rendered_reject_statements_accept_the_rejecting_state() -> None:
    """Both reject statements gate 'rejecting' on the caller's reject token."""
    neo4j = _FakeNeo4j(rows=[{"rejected": 1}])
    assert CandidateRepository(neo4j).reject_candidate(
        CANDIDATE_UUID, namespace="tenant-a", reject_token="tok-A"
    )
    query, params = neo4j.calls[0]
    assert "n.approval_state = 'rejecting'" in query
    assert "n.approval_reject_token = $reject_token" in query
    assert params["reject_token"] == "tok-A"
    falkor_source = inspect.getsource(FalkorCandidateRepository.reject_candidate)
    assert "n.approval_state = 'rejecting'" in falkor_source
    assert "n.approval_reject_token = $reject_token" in falkor_source
