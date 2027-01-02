"""Unit tests for the CANDIDATE (review-tier) direct-write path.

Covers CandidateRepository plus its MemoryGraphAdapter delegate. No live Neo4j:
a stub captures the Cypher and params and echoes a row back so the create/refresh
(created flag) logic is exercised deterministically.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.candidate_repository import (
    CandidateRepository,
    _MAX_NOTES,
    _MAX_NOTE_LEN,
    _cap_notes,
)
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorCandidateRepository,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from tests._erasure_fence_fakes import admit_copies
from tests._erasure_fence_fakes import FenceAnswering


@dataclass
class _EchoNeo4j:
    """Stub Neo4j that records calls and echoes a create-shaped row.

    A create echoes the generated UUID; an ON MATCH refresh returns the existing UUID.
    ``echo_created_at`` selects a refresh row for the legacy fixture callers.
    """

    echo_created_at: str | None = None
    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        p = params or {}
        self.calls.append({"query": query, "params": p})
        return [
            {
                "uuid": "existing-candidate" if self.echo_created_at else p.get("uuid"),
                "scope": "CANDIDATE",
                "cluster_id": p.get("cluster_id"),
                "evidence_strength": p.get("evidence_strength"),
                "distinct_sessions": p.get("distinct_sessions"),
                "created_at": self.echo_created_at or p.get("now"),
                "last_seen": p.get("last_seen"),
            }
        ]


@dataclass
class _CountNeo4j:
    """Stub Neo4j that returns a single count row (for promote/reject paths)."""

    count_key: str
    count: int
    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        # reject_candidate reads the node's fence key before its guarded delete; the node is
        # found here, so answer that read without recording it, so calls[0] stays the mutation.
        if "AS fence_key" in query:
            return [{"fence_key": "default"}]
        self.calls.append({"query": query, "params": params or {}})
        return [{self.count_key: self.count}]

    def execute_write(self, work: Any, **_kwargs: Any) -> Any:
        return work(FenceAnswering(self.execute))


@pytest.mark.unit
def test_cap_notes_truncates_count_and_length() -> None:
    notes = [f"note {i}" for i in range(_MAX_NOTES + 5)] + ["x" * (_MAX_NOTE_LEN + 50)]
    capped = _cap_notes(notes)
    assert len(capped) == _MAX_NOTES
    assert all(len(n) <= _MAX_NOTE_LEN for n in capped)
    # Empty/whitespace notes are dropped.
    assert _cap_notes(["  ", "", "keep"]) == ["keep"]
    assert _cap_notes(None) == []


@pytest.mark.unit
def test_create_candidate_writes_candidate_scope_unflagged_and_idempotency_key() -> None:
    neo4j = admit_copies(_EchoNeo4j())
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="Agents keep re-deriving the menhir test command.",
        source="painscan-friction",
        cluster_id="P017",
        label="repeated test-command rediscovery",
        kind="friction",
        candidate_type="tooling",
        evidence_strength="COMMON",
        distinct_sessions=4,
        notes=["sess A note", "sess B note"],
    )

    assert result["created"] is True
    assert result["scope"] == "CANDIDATE"
    assert result["cluster_id"] == "P017"

    call = neo4j.calls[0]
    query, params = call["query"], call["params"]
    # Idempotency key is (source, cluster_id) via MERGE.
    assert "MERGE (n:Entity {source: $source, candidate_cluster_id: $cluster_id, namespace: $stamped_namespace})" in query
    assert params["source"] == "painscan-friction"
    assert params["cluster_id"] == "P017"
    # Review-tier invariants: CANDIDATE scope, never user-flagged (flagged would hit
    # the lifecycle auto-promote shortcut that skips the contradiction check).
    assert "n.scope = 'CANDIDATE'" in query
    assert "n.user_flagged = false" in query
    # ON MATCH refreshes provenance only (never scope/content); the guard reads n.scope in a
    # CASE comparison but never assigns it.
    assert "ON MATCH SET" in query
    on_match_block = query.split("ON MATCH SET", 1)[1].split("RETURN", 1)[0]
    assert on_match_block.count("n.scope") == on_match_block.count("n.scope = 'CANDIDATE'")
    assert "n.content" not in on_match_block


@pytest.mark.unit
def test_create_candidate_reemit_reports_not_created() -> None:
    neo4j = admit_copies(_EchoNeo4j(echo_created_at="2020-01-01T00:00:00+00:00"))
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="same cluster again",
        source="painscan-friction",
        cluster_id="P017",
        label="repeated",
        evidence_strength="COMMON",
        distinct_sessions=5,
    )
    assert result["created"] is False


@pytest.mark.unit
def test_list_and_fetch_candidates_filter_on_candidate_scope() -> None:
    neo4j = _EchoNeo4j()
    repo = CandidateRepository(neo4j)

    repo.list_candidates(source="painscan-friction", limit=10)
    list_call = neo4j.calls[0]
    assert "n.scope = 'CANDIDATE'" in list_call["query"]
    assert "($source IS NULL OR n.source = $source)" in list_call["query"]
    assert list_call["params"]["limit"] == 10

    neo4j.calls.clear()
    repo.fetch_candidate("cand-uuid-1")
    fetch_call = neo4j.calls[0]
    assert "n.scope = 'CANDIDATE'" in fetch_call["query"]
    assert fetch_call["params"]["uuid"] == "cand-uuid-1"


@pytest.mark.unit
def test_promote_candidate_guards_on_candidate_scope() -> None:
    neo4j = _EchoNeo4j()
    # Echo returns a create-shaped row; override execute for count semantics.
    neo4j_count = _CountNeo4j(count_key="promoted", count=1)
    repo = CandidateRepository(neo4j_count)

    assert repo.promote_candidate("cand-1") is True
    query = neo4j_count.calls[0]["query"]
    assert "n.scope = 'CANDIDATE'" in query
    assert "n.scope = 'PERSISTENT'" in query

    neo4j_zero = _CountNeo4j(count_key="promoted", count=0)
    assert CandidateRepository(neo4j_zero).promote_candidate("not-a-candidate") is False


@pytest.mark.unit
def test_reject_candidate_detach_deletes_only_candidates() -> None:
    neo4j = _CountNeo4j(count_key="rejected", count=1)
    repo = CandidateRepository(neo4j)

    assert repo.reject_candidate("cand-1") is True
    query = neo4j.calls[0]["query"]
    assert "n.scope = 'CANDIDATE'" in query
    assert "DETACH DELETE n" in query

    neo4j_zero = _CountNeo4j(count_key="rejected", count=0)
    assert CandidateRepository(neo4j_zero).reject_candidate("missing") is False


@pytest.mark.unit
def test_adapter_delegates_candidate_methods() -> None:
    neo4j = admit_copies(_EchoNeo4j())
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    out = adapter.create_candidate(
        content="c", source="painscan-friction", cluster_id="P001", label="lbl",
    )
    assert out["scope"] == "CANDIDATE"
    assert any("MERGE (n:Entity" in c["query"] for c in neo4j.calls)


@dataclass
class _MemoryTypeStub:
    """Stub graph backend that records the query and echoes a memory_type row."""

    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append({"query": query, "params": params or {}})
        return [{"uuid": "c1", "memory_type": "DECISION"}]


@pytest.mark.unit
@pytest.mark.parametrize(
    "repository_cls",
    [CandidateRepository, FalkorCandidateRepository],
)
def test_fetch_candidate_returns_memory_type(repository_cls: type) -> None:
    stub = _MemoryTypeStub()
    repo = repository_cls(stub)

    result = repo.fetch_candidate("c1")

    assert "n.type AS memory_type" in stub.calls[0]["query"]
    assert result is not None
    assert result["memory_type"] == "DECISION"


# ---------------------------------------------------------------------------
# Structured payload (E3a): storage, immutability, conflict, promote/reject
# ---------------------------------------------------------------------------

def _structured(mention: str = "my brother"):
    return parse_structured_candidate(
        {
            "mention": mention,
            "kind": "Person",
            "rows": [{"attribute": "age", "value_kind": "count", "value": 40, "quote": "he is 40"}],
        }
    )


@dataclass
class _StructuredEchoNeo4j:
    """Stub that echoes ``stored_structured`` so ON CREATE/ON MATCH and conflict are exercised.

    ``stored_structured`` is the value the node already holds (what ON MATCH would read back);
    ``existing`` selects an ON MATCH (not-created) row.
    """

    stored_structured: str | None = None
    existing: bool = False
    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        p = params or {}
        self.calls.append({"query": query, "params": p})
        return [
            {
                "uuid": "existing-candidate" if self.existing else p.get("uuid"),
                "scope": "CANDIDATE",
                "cluster_id": p.get("cluster_id"),
                "evidence_strength": p.get("evidence_strength"),
                "distinct_sessions": p.get("distinct_sessions"),
                "created_at": p.get("now"),
                "last_seen": p.get("last_seen"),
                "stored_structured": self.stored_structured,
            }
        ]


@pytest.mark.unit
def test_create_candidate_stores_structured_json_and_pending_state() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j())
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="c", source="s", cluster_id="P1", label="l", structured=_structured(),
    )

    query, params = neo4j.calls[0]["query"], neo4j.calls[0]["params"]
    assert "n.candidate_structured = $structured_json" in query
    assert "n.approval_state = CASE WHEN $structured_json IS NULL THEN null ELSE 'pending' END" in query
    assert params["structured_json"] == _structured().to_json()
    assert result["created"] is True
    assert result["structured_conflict"] is False


@pytest.mark.unit
def test_create_candidate_without_structured_stores_null_payload() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j())
    repo = CandidateRepository(neo4j)

    repo.create_candidate(content="c", source="s", cluster_id="P1", label="l")

    params = neo4j.calls[0]["params"]
    assert params["structured_json"] is None


@pytest.mark.unit
def test_on_match_never_touches_structured_or_approval_state() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j())
    repo = CandidateRepository(neo4j)
    repo.create_candidate(content="c", source="s", cluster_id="P1", label="l")
    query = neo4j.calls[0]["query"]
    on_match_block = query.split("ON MATCH SET", 1)[1].split("RETURN", 1)[0]
    assert "candidate_structured" not in on_match_block
    # It may read approval_state (a done node is left alone) but never assigns it.
    assert "approval_state =" not in on_match_block
    assert "coalesce(n.approval_state, '') <> 'done'" in on_match_block


@pytest.mark.unit
def test_on_match_guards_every_assignment_on_candidate_scope() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j())
    repo = CandidateRepository(neo4j)
    repo.create_candidate(content="c", source="s", cluster_id="P1", label="l")
    on_match_block = neo4j.calls[0]["query"].split("ON MATCH SET", 1)[1].split("RETURN", 1)[0]
    # Every assignment is guarded so a re-add cannot change a PERSISTENT entity.
    assert on_match_block.count("CASE WHEN n.scope = 'CANDIDATE'") >= 5


@pytest.mark.unit
def test_structured_conflict_true_when_stored_differs() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j(
        stored_structured=_structured("my sister").to_json(), existing=True
    ))
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="c", source="s", cluster_id="P1", label="l", structured=_structured("my brother"),
    )

    assert result["created"] is False
    assert result["structured_conflict"] is True


@pytest.mark.unit
def test_structured_conflict_true_when_none_vs_present() -> None:
    neo4j = admit_copies(_StructuredEchoNeo4j(stored_structured=None, existing=True))
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="c", source="s", cluster_id="P1", label="l", structured=_structured(),
    )

    assert result["created"] is False
    assert result["structured_conflict"] is True


@pytest.mark.unit
def test_structured_conflict_false_when_stored_matches() -> None:
    payload = _structured()
    neo4j = admit_copies(_StructuredEchoNeo4j(stored_structured=payload.to_json(), existing=True))
    repo = CandidateRepository(neo4j)

    result = repo.create_candidate(
        content="c", source="s", cluster_id="P1", label="l", structured=payload,
    )

    assert result["created"] is False
    assert result["structured_conflict"] is False


@pytest.mark.unit
def test_promote_refuses_structured_candidate() -> None:
    neo4j = _CountNeo4j(count_key="promoted", count=1)
    CandidateRepository(neo4j).promote_candidate("cand-1")
    query = neo4j.calls[0]["query"]
    assert "n.candidate_structured IS NULL" in query


@pytest.mark.unit
def test_reject_allows_pending_and_failed_states() -> None:
    neo4j = _CountNeo4j(count_key="rejected", count=1)
    CandidateRepository(neo4j).reject_candidate("cand-1")
    query = neo4j.calls[0]["query"]
    assert "n.candidate_structured IS NULL" in query
    assert "coalesce(n.approval_state, 'pending') IN ['pending', 'failed']" in query
    assert "n.approval_episode_uuid IS NULL" in query
    assert "size(coalesce(n.approval_episode_uuids, [])) = 0" in query
    assert "n.approval_state = 'rejecting'" in query
    assert "n.approval_reject_token = $reject_token" in query
    assert neo4j.calls[0]["params"]["reject_token"] is None


@pytest.mark.unit
def test_reject_passes_the_reject_token_as_a_query_param() -> None:
    neo4j = _CountNeo4j(count_key="rejected", count=1)
    CandidateRepository(neo4j).reject_candidate("cand-1", reject_token="tok-A")
    assert neo4j.calls[0]["params"]["reject_token"] == "tok-A"


@pytest.mark.unit
def test_fetch_candidate_parses_structured_payload() -> None:
    payload = _structured()
    neo4j = _StructuredEchoNeo4j()
    neo4j.execute = lambda q, p=None: [  # type: ignore[method-assign]
        {"uuid": "cand-1", "structured_json": payload.to_json(), "approval_state": "pending"}
    ]
    row = CandidateRepository(neo4j).fetch_candidate("cand-1")
    assert row is not None
    assert row["structured"] == json.loads(payload.to_json())
    assert row["approval_state"] == "pending"


@pytest.mark.unit
def test_list_candidates_parses_structured_payload() -> None:
    payload = _structured()
    neo4j = _StructuredEchoNeo4j()
    neo4j.execute = lambda q, p=None: [  # type: ignore[method-assign]
        {"uuid": "cand-1", "structured_json": payload.to_json(), "approval_state": "pending"}
    ]
    rows = CandidateRepository(neo4j).list_candidates()
    assert rows[0]["structured"] == json.loads(payload.to_json())
    assert rows[0]["approval_state"] == "pending"


@pytest.mark.unit
def test_fetch_candidate_without_payload_reports_none() -> None:
    neo4j = _StructuredEchoNeo4j()
    neo4j.execute = lambda q, p=None: [  # type: ignore[method-assign]
        {"uuid": "cand-1", "structured_json": None}
    ]
    row = CandidateRepository(neo4j).fetch_candidate("cand-1")
    assert row["structured"] is None
    assert row["approval_state"] is None
