"""Count-unavailable hint (#1110): pure detector and recall wiring. Offline."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from menhir.domain.count_anchor_hint import count_unavailable_hint
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.domain.namespace import EPISODE_RECALL_NAMESPACE_FIELD
from menhir.domain.recall import RecallResult
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

ANCHORED = (
    "How many properties did I view before making an offer on the townhouse "
    "in the Brookside neighborhood?"
)
COUNT_QUERY = "How many times has the deploy failed?"


# --------------------------------------------------------------------------- detector

@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "How many times has the deploy failed?",
    "how often do deploys fail",
    "number of times we rolled back",
    "How many deploys failed?",
])
def test_count_question_without_counted_total_yields_note(query) -> None:
    # Fails if the count-question gate misses a phrasing or the note text changes.
    hint = count_unavailable_hint(query, has_counted_total=False)
    assert hint is not None
    assert hint.startswith("No counted total came back for this question;")


@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "How many times has the deploy failed?",
    "how often do deploys fail",
    "number of times we rolled back",
    "How many deploys failed?",
])
def test_count_question_with_counted_total_yields_no_note(query) -> None:
    # Fails if the note is emitted even when a counted total exists.
    assert count_unavailable_hint(query, has_counted_total=True) is None


@pytest.mark.unit
@pytest.mark.parametrize("query", [
    "what database do we use",
    "why did the deploy fail",
    "",
    None,
])
def test_non_count_queries_yield_no_note(query) -> None:
    # Fails if the detector fires on non-count or empty queries.
    assert count_unavailable_hint(query, has_counted_total=False) is None


# --------------------------------------------------------------------------- recall pipeline

def _setup_search_and_metadata(client, adapter) -> None:
    """Baseline search results and metadata: the standard two-entity pool."""
    client.search_scored_results = [
        ("entity-1", "Test Entity", 0.85),
        ("entity-2", "Another Entity", 0.65),
    ]
    adapter.candidate_metadata = [
        {
            "uuid": "entity-1", "name": "Test Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "test content", "summary": None,
            "last_accessed": datetime.now(timezone.utc), "edge_count": 5,
            "freshness": "ACTIVE", "user_flagged": False,
        },
        {
            "uuid": "entity-2", "name": "Another Entity", "scope": "PERSISTENT",
            "type": "SEMANTIC", "content": "other content", "summary": None,
            "last_accessed": datetime.now(timezone.utc), "edge_count": 3,
            "freshness": "ACTIVE", "user_flagged": False,
        },
    ]


async def _recall(client, adapter, query, namespace="proj", **svc_kw) -> RecallResult:
    _setup_search_and_metadata(client, adapter)
    for row in adapter.candidate_metadata:  # in-namespace, so candidates survive
        row["namespace"] = namespace
    svc_kw.setdefault("scalar_view_authority_enabled", True)
    svc = RecallService(
        graphiti_client=client, graph_adapter=adapter, scoring_service=ScoringService(), **svc_kw)
    return await svc.recall(query, namespace=namespace)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_counting_enabled_count_question_without_counted_view_gets_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if recall stops setting the note when counting is on but no counted View exists.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, COUNT_QUERY,
                        counting_enabled=True)
    assert res.query_hint is not None
    assert "No counted total came back" in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_counting_disabled_count_question_has_no_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the note is emitted when counting is off (no counted total is expected then).
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, COUNT_QUERY,
                        counting_enabled=False)
    assert res.query_hint is None or "No counted total" not in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_anchored_count_question_gets_both_hints(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the two hints are not space-joined, or one replaces the other.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, ANCHORED,
                        counting_enabled=True)
    assert res.query_hint is not None
    assert "This count is anchored on" in res.query_hint
    assert "No counted total came back" in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_non_count_query_with_counting_enabled_has_no_hint(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if a hint is emitted for a query that asks for no count.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter,
                        "what database do we use", counting_enabled=True)
    assert res.query_hint is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_count_question_without_namespace_gets_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if a namespace-less recall skips the note: it now reads the default silo's totals
    # (#1183), so with none back the client must still be told the mentions are not a total.
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, COUNT_QUERY,
                        namespace=None, counting_enabled=True)
    assert res.query_hint is not None and "No counted total came back" in res.query_hint


@pytest.mark.unit
@pytest.mark.asyncio
async def test_count_question_with_no_candidates_still_gets_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the early empty-result return drops the note: right after the statements are
    # written is exactly when nothing has been counted or extracted yet.
    stub_graphiti_client.search_scored_results = []
    stub_memory_graph_adapter.candidate_metadata = []
    svc = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                        scoring_service=ScoringService(), counting_enabled=True,
                        scalar_view_authority_enabled=True)
    res = await svc.recall(COUNT_QUERY, namespace="proj")
    assert res.results == []
    assert res.query_hint is not None and "No counted total came back" in res.query_hint


class _Svc:
    counting_enabled = True
    scalar_view_authority_enabled = True


class _Verdict:
    def __init__(self, kind, basis):
        self.kind, self.basis = kind, basis


@pytest.mark.unit
def test_as_of_answer_suppresses_note() -> None:
    # Fails if a dated question ("As of January, how many...") gets the note under its dated answer.
    from menhir.services.recall_pipeline import _count_unavailable_note

    assert _count_unavailable_note(_Svc(), COUNT_QUERY, "proj", [_Verdict("as_of", None)]) is None


@pytest.mark.unit
@pytest.mark.parametrize("basis", ["counted", None])
def test_any_current_verdict_suppresses_note(basis) -> None:
    # Fails if a stated total (basis None) still gets "no counted total" printed under its answer.
    from menhir.services.recall_pipeline import _count_unavailable_note

    assert _count_unavailable_note(_Svc(), COUNT_QUERY, "proj", [_Verdict("current", basis)]) is None
    assert _count_unavailable_note(_Svc(), COUNT_QUERY, "proj", []) is not None


@pytest.mark.unit
def test_authority_off_has_no_note() -> None:
    # Fails if the note fires when the authority layer, the only place a total comes back, is off.
    from menhir.services.recall_pipeline import _count_unavailable_note

    svc = _Svc()
    svc.scalar_view_authority_enabled = False
    assert _count_unavailable_note(svc, COUNT_QUERY, "proj", []) is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_count_question_answered_only_by_pending_memories_gets_note(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    # Fails if the pending-only return drops the note: the statements were just written, nothing
    # is extracted or counted yet, and the client would read the pending rows as the total.
    stub_graphiti_client.search_scored_results = []
    stub_memory_graph_adapter.pending_episode_rows["pending-1"] = {
        "uuid": "pending-1", "name": "pending memory", "content": COUNT_QUERY,  # stub matches the query
        "scope": "SESSION", "processing_state": "PENDING", "group_id": "proj", "namespace": "proj",
        EPISODE_RECALL_NAMESPACE_FIELD: "proj",  # projected by discovery and processing-status reads
    }

    class StubIngestService:
        async def wait_for_episode_processing(self, episode_uuid: str, *, timeout_s: float):
            # The status read, not the discovery row, supplies fresh eligibility.
            return {
                **stub_memory_graph_adapter.pending_episode_rows[episode_uuid],
                EPISODE_RECALL_VISIBLE_FIELD: True,
            }

    svc = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                        scoring_service=ScoringService(), ingest_service=StubIngestService(),
                        counting_enabled=True, scalar_view_authority_enabled=True)
    res = await svc.recall(COUNT_QUERY, namespace="proj", wait_for_pending=True, include_session=True,
                           pending_wait_timeout_s=0.01)
    assert [r.memory_type for r in res.results] == ["EPISODIC_PENDING"]
    assert res.query_hint is not None and "No counted total came back" in res.query_hint


class _SlottedVerdict:
    def __init__(self, kind: str, basis: str | None, attribute: str, scope: str = "") -> None:
        self.kind = kind
        self.basis = basis
        self.attribute = attribute
        self.scope = scope


@pytest.mark.unit
@pytest.mark.parametrize("attribute", ["goal", "owned", "weight", "museum_goal"])
def test_unrelated_stated_verdict_does_not_suppress_count_note(attribute: str) -> None:
    """#1192: an unrelated current stated verdict must not hide the count-unavailable note."""
    from menhir.services.recall_pipeline import _count_unavailable_note

    query = "How many museum visits have I made?"
    verdicts = [_SlottedVerdict("current", None, attribute)]
    hint = _count_unavailable_note(_Svc(), query, "proj", verdicts)
    assert hint is not None
    assert hint.startswith("No counted total came back for this question;")


@pytest.mark.unit
def test_matching_counted_verdict_suppresses_count_note() -> None:
    """#1192: a current counted verdict for the asked slot suppresses the note."""
    from menhir.services.recall_pipeline import _count_unavailable_note

    query = "How many museum visits have I made?"
    verdicts = [
        _SlottedVerdict("current", None, "goal"),
        _SlottedVerdict("current", "counted", "museum_visit_count"),
    ]
    assert _count_unavailable_note(_Svc(), query, "proj", verdicts) is None


@pytest.mark.unit
def test_unrelated_counted_verdict_does_not_suppress_count_note() -> None:
    """#1192: a counted verdict for a different slot must not suppress the note."""
    from menhir.services.recall_pipeline import _count_unavailable_note

    query = "How many museum visits have I made?"
    verdicts = [_SlottedVerdict("current", "counted", "concert_ticket_count")]
    hint = _count_unavailable_note(_Svc(), query, "proj", verdicts)
    assert hint is not None
    assert hint.startswith("No counted total came back for this question;")


@pytest.mark.unit
def test_matching_stated_verdict_suppresses_count_note() -> None:
    """#1192: a current stated verdict for the asked slot itself still suppresses the note."""
    from menhir.services.recall_pipeline import _count_unavailable_note

    query = "How many museum visits have I made?"
    verdicts = [_SlottedVerdict("current", None, "museum_visit_count")]
    assert _count_unavailable_note(_Svc(), query, "proj", verdicts) is None
