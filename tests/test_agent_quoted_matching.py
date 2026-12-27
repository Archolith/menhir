"""One definition of agent-quoted evidence at every reader (CF-287)."""

from __future__ import annotations

from typing import Literal

import pytest

from menhir.domain.self_identity import _is_agent_quoted
from menhir.domain.truth.admission_gate import evaluate_user_tier_claim
from menhir.domain.turn_role import is_agent_quoted, resolve_turn_role
from menhir.infrastructure.view_repository import ViewRepository

pytestmark = pytest.mark.unit

SPELLINGS = ("agent-quoted", "Agent_Quoted", " AGENT-QUOTED ", "agent_quoted")
TURN = "I moved to Lisbon two weeks ago."


@pytest.mark.parametrize("kind", SPELLINGS[:3])
def test_resolve_turn_role_ignores_non_canonical_agent_quoted_evidence(kind) -> None:
    claimed = {
        "content": TURN,
        "turn_evidence_count": 1,
        "turn_evidence_text": TURN,
        "turn_evidence_role": "user",
        "turn_evidence_source_kind": kind,
        "namespace": "ns",
        "turn_evidence_namespace": "ns",
        "turn_role": "assistant",
    }
    assert resolve_turn_role(claimed) == "assistant"


def test_admission_gate_denies_non_canonical_agent_quoted() -> None:
    verdict = evaluate_user_tier_claim(
        requested_source="user",
        turn_evidence={"turn_id": "t1", "role": "user", "declarant": "user", "text": TURN, "source_kind": "Agent-Quoted"},
        claimed_text=TURN,
        session_id=None,
        namespace=None,
    )
    assert verdict.granted is False
    assert "agent_quoted" in verdict.reason


def test_is_agent_quoted_matches_self_identity() -> None:
    for kind in SPELLINGS:
        assert is_agent_quoted(kind) is True
        assert _is_agent_quoted({"turn_evidence_source_kind": kind}) is True
    for kind in ("agent_quotedx", "", None):
        assert is_agent_quoted(kind) is False
        assert _is_agent_quoted({"turn_evidence_source_kind": kind}) is False


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
def test_scalar_view_queries_use_the_normalised_expression(engine: Literal["neo4j", "falkor"]) -> None:
    class RecordingGraph:
        cypher_engine = engine

        def __init__(self) -> None:
            self.queries: list[str] = []

        def execute(self, query: str, params: dict) -> list[dict[str, bool]]:
            self.queries.append(query)
            return [{"founded": True}]

    graph = RecordingGraph()
    views = ViewRepository(graph)
    assert views.scalar_view_has_user_foundation(view_uuid="view", namespace="ns")
    assert views.assertions_have_user_foundation(assertion_ids=["assertion"], namespace="ns")
    view_query, assertion_query = graph.queries
    assert "[:CURRENT_ANCHOR]" in view_query
    assert "a.assertion_id IN $ids" in assertion_query
    expr = "replace(toLower(trim(coalesce(te.source_kind, ''))), '-', '_') <> 'agent_quoted'"
    for query in (view_query, assertion_query):
        assert "[:FOUNDS]" in query
        assert expr in query
        assert "coalesce(te.source_kind, '') <> 'agent_quoted'" not in query
