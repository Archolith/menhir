"""All warden labels: ordered label tuples across pipeline, recall, MCP, REST, remote and context."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api import routes_recall
from menhir.api.routes import router
from menhir.core.backend_impl import BackendClient
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, QueryContext
from menhir.domain.recall import RecallResult, ScoredMemory
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.truth.labels import WardenLabel, merge_labels
from menhir.domain.warden import WardenChain, WardenContext, WardenDecision, WardenVerdict
from menhir.mcp.formatters_memory import _compact_scored_item
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.context_builder import ContextBuilderService, _deduplicate, _name_markers
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

PAST = "what car did i used to drive"
PLAIN = "what car do i drive"


def _breakdown() -> RelevanceBreakdown:
    return RelevanceBreakdown(
        semantic_similarity=0.9,
        adjacency_bonus=0.0,
        recency_bonus=0.0,
        prominence_bonus=0.0,
        conflict_bonus=0.0,
        type_boost=0.0,
        preset="knowledge",
        alpha=0.2,
        beta=0.1,
        gamma=0.1,
        delta=0.0,
    )


def _mem(uuid: str, content: str, score: float) -> ScoredMemory:
    return ScoredMemory(
        uuid=uuid,
        name="Task",
        content=content,
        scope="PERSISTENT",
        memory_type="SEMANTIC",
        final_score=score,
        breakdown=_breakdown(),
    )


def _recall_result(memories: list[ScoredMemory]) -> RecallResult:
    return RecallResult(
        query="q",
        preset="knowledge",
        results=memories,
        candidates_evaluated=len(memories),
        nodes_touched=len(memories),
    )


async def _run(text: str, metadata: dict[str, object], **kwargs):
    pipeline = AssertionPipeline(LogSpaceOracleCombiner(), contradiction_interrupt=True, **kwargs)
    outcome = await pipeline.run(
        QueryContext(text=text),
        [CandidateMemory("old", "drives a civic", metadata), CandidateMemory("new", "drives a tacoma", {})],
    )
    return {r.candidate_id: r for r in outcome.ranked}


class _Fixed:
    name = "fixed"

    def __init__(self, verdict: WardenVerdict) -> None:
        self.verdict = verdict

    def evaluate(self, ctx) -> WardenVerdict:
        return self.verdict


# --- assertion pipeline labels -------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "conflict_label"), [
    ("pending_llm_review", WardenLabel.POSSIBLE_CONFLICT),
    ("auto-resolved", WardenLabel.UNSETTLED_CONFLICT),
])
async def test_replaced_with_conflict_on_plain_keeps_historical_first(status, conflict_label):
    rows = await _run(PLAIN, {
        "all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": status,
    })
    old = rows["old"]
    assert old.label is WardenLabel.HISTORICAL
    assert old.labels == (WardenLabel.HISTORICAL, conflict_label)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "conflict_label"), [
    ("pending_llm_review", WardenLabel.POSSIBLE_CONFLICT),
    ("auto-resolved", WardenLabel.UNSETTLED_CONFLICT),
    ("unresolved", WardenLabel.CONFLICT),
])
async def test_replaced_with_conflict_on_past_keeps_conflict_first(status, conflict_label):
    rows = await _run(PAST, {
        "all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": status,
    })
    old = rows["old"]
    assert old.label is conflict_label
    assert old.labels == (conflict_label, WardenLabel.HISTORICAL)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_replaced_with_unresolved_conflict_on_plain_is_still_refused():
    rows = await _run(PLAIN, {
        "all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": "unresolved",
    })
    assert rows["old"].decision is WardenDecision.REFUSE
    assert rows["old"].label is None
    assert rows["old"].labels == ()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {"all_facts_expired": True},
    {"all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": "pending_llm_review"},
], ids=["no_conflict", "pending_conflict"])
async def test_dated_question_never_gets_historical_label(metadata):
    pipeline = AssertionPipeline(LogSpaceOracleCombiner(), contradiction_interrupt=True)
    outcome = await pipeline.run(
        QueryContext(text="what did we believe as of 2025-03-01", intent="historical"),
        [CandidateMemory("old", "drives a civic", metadata)],
    )
    old = outcome.ranked[0]
    assert WardenLabel.HISTORICAL not in old.labels
    if "conflict_status" in metadata:
        assert old.label is WardenLabel.POSSIBLE_CONFLICT
        assert old.labels == (WardenLabel.POSSIBLE_CONFLICT,)
    else:
        assert (old.decision, old.label, old.labels) == (WardenDecision.ADMIT, None, ())


# --- recall labels -------------------------------------------------------------


def _metadata_row(uuid: str, text: str, **extra: object) -> dict[str, object]:
    return {
        "uuid": uuid, "name": text, "scope": "PERSISTENT", "type": "SEMANTIC", "content": text,
        "summary": text, "last_accessed": None, "created_at": "2025-01-01T00:00:00Z",
        "edge_count": 1, "sharpness": 0.2, "freshness": "ACTIVE", "user_flagged": False,
        **extra,
    }


def _recall_service(stub_graphiti_client, stub_memory_graph_adapter, rows, scored) -> RecallService:
    stub_graphiti_client.search_scored_results = scored
    stub_memory_graph_adapter.candidate_metadata = rows
    return RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_past_end_date_with_pending_conflict_puts_possible_conflict_first(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    score = ScoringService.score_candidates
    monkeypatch.setattr(ScoringService, "score_candidates", lambda *args, **kwargs: [
        replace(row, is_scalar_authority=True) for row in score(*args, **kwargs)
    ])
    service = _recall_service(
        stub_graphiti_client, stub_memory_graph_adapter,
        [_metadata_row(
            "old", "drives a civic", valid_at="2024-01-01T00:00:00Z", invalid_at="2025-01-01T00:00:00Z",
            conflict_group_id="g1", conflict_status="pending_llm_review",
        )],
        [("old", "drives a civic", 0.85)],
    )
    result = await service.recall(
        PAST, tuning=RetrievalTuningConfig(enable_warden_gate=True, enable_intent_lens=True),
    )
    [row] = result.results
    assert row.warden_label is WardenLabel.POSSIBLE_CONFLICT
    assert row.warden_labels == (WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL)
    assert row.is_scalar_authority is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dated_recall_of_withdrawn_memory_with_pending_conflict_adds_historical(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    service = _recall_service(
        stub_graphiti_client, stub_memory_graph_adapter,
        [_metadata_row(
            "old", "drives a civic", valid_at="2024-01-01T00:00:00Z", expired_at="2025-06-01T00:00:00Z",
            conflict_group_id="g1", conflict_status="pending_llm_review",
        )],
        [("old", "drives a civic", 0.85)],
    )
    result = await service.recall(
        "as of 2025-03-01 what car did i drive",
        tuning=RetrievalTuningConfig(enable_warden_gate=True, enable_intent_lens=True),
    )
    [row] = result.results
    assert row.warden_label is WardenLabel.POSSIBLE_CONFLICT
    assert row.warden_labels == (WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_future_memory_with_pending_conflict_puts_future_first(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    future_start = (datetime.now(timezone.utc) + timedelta(days=400)).isoformat()
    service = _recall_service(
        stub_graphiti_client, stub_memory_graph_adapter,
        [_metadata_row(
            "later", "plans a trip", valid_at=future_start,
            conflict_group_id="g1", conflict_status="pending_llm_review",
        )],
        [("later", "plans a trip", 0.85)],
    )
    result = await service.recall(
        "what is planned", tuning=RetrievalTuningConfig(enable_warden_gate=True, enable_intent_lens=True),
    )
    [row] = result.results
    assert row.warden_label is WardenLabel.FUTURE
    assert row.warden_labels == (WardenLabel.FUTURE, WardenLabel.POSSIBLE_CONFLICT)
    assert row.is_scalar_authority is False


# --- WardenChain and label helpers --------------------------------------------

@pytest.mark.unit
def test_warden_chain_keeps_all_labels_in_order():
    chain = WardenChain([
        _Fixed(WardenVerdict(WardenDecision.FLAG, "first", label=WardenLabel.HISTORICAL)),
        _Fixed(WardenVerdict(WardenDecision.FLAG, "second", label=WardenLabel.CONFLICT)),
        _Fixed(WardenVerdict(WardenDecision.ATTENUATE, "damp", factor=0.5)),
    ])
    verdict = chain.evaluate(WardenContext("c"))
    assert verdict.decision is WardenDecision.ATTENUATE
    assert verdict.label is WardenLabel.HISTORICAL
    assert verdict.labels == (WardenLabel.HISTORICAL, WardenLabel.CONFLICT)
    assert verdict.factor == 0.5


@pytest.mark.unit
def test_warden_chain_puts_the_winners_own_label_before_earlier_flags():
    chain = WardenChain([
        _Fixed(WardenVerdict(WardenDecision.FLAG, "first", label=WardenLabel.HISTORICAL)),
        _Fixed(WardenVerdict(
            WardenDecision.ATTENUATE, "damp", label=WardenLabel.POSSIBLE_CONFLICT, factor=0.5,
        )),
    ])
    verdict = chain.evaluate(WardenContext("c"))
    assert verdict.label is WardenLabel.POSSIBLE_CONFLICT
    assert verdict.labels == (WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL)


@pytest.mark.unit
def test_warden_chain_deduplicates_labels_and_leaves_admit_unlabelled():
    repeated = WardenChain([
        _Fixed(WardenVerdict(WardenDecision.FLAG, "a", label=WardenLabel.HISTORICAL)),
        _Fixed(WardenVerdict(WardenDecision.FLAG, "b", label=WardenLabel.HISTORICAL)),
        _Fixed(WardenVerdict(WardenDecision.FLAG, "c", label=WardenLabel.POSSIBLE_CONFLICT)),
    ])
    verdict = repeated.evaluate(WardenContext("c"))
    assert verdict.label is WardenLabel.HISTORICAL
    assert verdict.labels == (WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT)

    admitted = WardenChain([_Fixed(WardenVerdict(WardenDecision.ADMIT, "a"))]).evaluate(WardenContext("c"))
    assert admitted.decision is WardenDecision.ADMIT
    assert admitted.label is None
    assert admitted.labels == ()


@pytest.mark.unit
def test_verdict_label_initialization_replace_and_merge_labels():
    single = WardenVerdict(WardenDecision.FLAG, "w", label=WardenLabel.FUTURE)
    assert single.label is WardenLabel.FUTURE
    assert single.labels == (WardenLabel.FUTURE,)
    assert WardenVerdict(WardenDecision.ADMIT, "w").labels == ()

    both = WardenVerdict(
        WardenDecision.FLAG, "w", label=WardenLabel.HISTORICAL,
        labels=(WardenLabel.HISTORICAL, WardenLabel.CONFLICT),
    )
    assert both.labels == (WardenLabel.HISTORICAL, WardenLabel.CONFLICT)
    replaced = replace(both, label=WardenLabel.POSSIBLE_CONFLICT)
    assert replaced.label is WardenLabel.POSSIBLE_CONFLICT
    assert replaced.labels == (
        WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL, WardenLabel.CONFLICT,
    )

    assert merge_labels() == ()
    assert merge_labels((), (None,)) == ()
    assert merge_labels(
        (WardenLabel.HISTORICAL,),
        (None, WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL),
    ) == (WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_traced_recall_reports_all_labels_in_shadow_and_ranking_rows(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    service = _recall_service(
        stub_graphiti_client, stub_memory_graph_adapter,
        [_metadata_row(
            "old", "drives a civic", superseded=True,
            conflict_group_id="g1", conflict_status="pending_llm_review",
        )],
        [("old", "drives a civic", 0.85)],
    )
    result = await service.recall(PAST, trace=True, tuning=RetrievalTuningConfig(
        enable_warden_gate=True, enable_intent_lens=True, enable_assertion_shadow=True,
    ))
    expected = (WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL)
    [row] = result.results
    [shadow] = result.trace.assertion_shadow.rows
    [ranking] = result.trace.ranking
    assert row.warden_labels == shadow.labels == ranking.labels == expected


# --- labels do not change scores or ranks -------------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_label_only_change_keeps_score_rank_order_and_decision():
    plain = await _run(PLAIN, {"all_facts_expired": True})
    labelled = await _run(PLAIN, {
        "all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": "pending_llm_review",
    })
    def snapshot(rows):
        return [
            (r.candidate_id, r.rank, r.score, r.decision)
            for r in sorted(rows.values(), key=lambda row: row.rank)
        ]
    assert snapshot(labelled) == snapshot(plain)
    assert labelled["old"].label is WardenLabel.HISTORICAL
    assert labelled["old"].labels == (WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT)


# --- MCP compact, REST and remote round-trip ----------------------------------

@pytest.mark.unit
def test_mcp_compact_item_emits_labels_as_plain_ordered_strings():
    memory = replace(
        _mem("m", "drives a civic", 0.9),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT),
    )
    item = _compact_scored_item(memory)
    assert item["warden_label"] is WardenLabel.HISTORICAL
    assert item["warden_labels"] == ["historical", "possible_conflict"]
    assert [type(label) for label in item["warden_labels"]] == [str, str]


@pytest.mark.unit
def test_mcp_compact_item_falls_back_to_single_label_and_omits_unlabelled():
    single = SimpleNamespace(
        uuid="n", name="note", content="drives a civic", warden_label=WardenLabel.FUTURE,
    )
    item = _compact_scored_item(single)
    assert item["warden_label"] is WardenLabel.FUTURE
    assert item["warden_labels"] == ["future"]

    unlabelled = _compact_scored_item(_mem("plain", "drives a civic", 0.9))
    assert "warden_label" not in unlabelled
    assert "warden_labels" not in unlabelled


@pytest.mark.unit
def test_rest_recall_returns_warden_labels_list_and_empty_for_unlabelled():
    backend = SimpleNamespace(recall=AsyncMock(return_value={
        "query": "q",
        "preset": "knowledge",
        "results": [
            {
                "uuid": "old", "name": "old", "content": "drives a civic", "scope": "PERSISTENT",
                "memory_type": "SEMANTIC", "final_score": 0.9, "warden_label": "historical",
                "warden_labels": ["historical", "possible_conflict"],
            },
            {
                "uuid": "new", "name": "new", "content": "drives a tacoma", "scope": "PERSISTENT",
                "memory_type": "SEMANTIC", "final_score": 0.8,
            },
        ],
        "candidates_evaluated": 2,
    }))
    app = FastAPI()
    app.include_router(router)
    with patch.object(routes_recall, "_get_backend", return_value=backend):
        response = TestClient(app).post("/api/recall", json={"query": "q"})
    assert response.status_code == 200
    rows = response.json()["results"]
    assert rows[0]["warden_labels"] == ["historical", "possible_conflict"]
    assert rows[0]["warden_label"] == "historical"
    assert rows[1]["warden_labels"] == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_remote_recall_preserves_ordered_label_strings():
    recalled = _recall_result([
        replace(
            _mem("old", "drives a civic", 0.9),
            warden_label=WardenLabel.HISTORICAL,
            warden_labels=(WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT),
        ),
    ])
    graph_adapter = SimpleNamespace(count_waiting_episodes=MagicMock(return_value=0))
    recall_service = SimpleNamespace(recall=AsyncMock(return_value=recalled), graph_adapter=graph_adapter)
    ctx = SimpleNamespace(
        built=SimpleNamespace(recall_service=recall_service),
        session=SimpleNamespace(session_id="s", user_id="u"),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = ctx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        backend_client = BackendClient("http://testserver", client=client)
        result = await backend_client.recall("q")
    row = result["results"][0]
    assert row["warden_label"] == "historical"
    assert row["warden_labels"] == ["historical", "possible_conflict"]
    assert [type(label) for label in row["warden_labels"]] == [str, str]


# --- context text and dedup ---------------------------------------------------

@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_renders_all_labels_in_one_marker_and_future_separately():
    two = replace(
        _mem("two", "drives a civic", 0.9),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT),
    )
    one = replace(
        _mem("one", "drives a civic", 0.9),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.HISTORICAL,),
    )
    future = replace(
        _mem("future", "drives a civic", 0.9),
        warden_label=WardenLabel.FUTURE,
        warden_labels=(WardenLabel.FUTURE, WardenLabel.HISTORICAL),
    )
    assert _name_markers(two) == ["flagged: historical, possible_conflict"]
    assert _name_markers(one) == ["flagged: historical"]
    assert _name_markers(future) == [
        "future at the requested cutoff, not current", "flagged: historical",
    ]
    service = ContextBuilderService(
        recall_service=SimpleNamespace(recall=AsyncMock(return_value=_recall_result([two]))),
    )
    built = await service.build_context("q", max_tokens=2000)
    assert "(flagged: historical, possible_conflict)" in built.context


@pytest.mark.unit
def test_context_dedup_keeps_rows_with_different_extra_labels_and_merges_reordered_labels():
    pending = replace(
        _mem("a", "Submit report by Friday", 0.9),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.HISTORICAL, WardenLabel.POSSIBLE_CONFLICT),
    )
    unsettled = replace(
        _mem("b", "Submit report by Friday", 0.8),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.HISTORICAL, WardenLabel.UNSETTLED_CONFLICT),
    )
    assert [m.uuid for m in _deduplicate([pending, unsettled])] == ["a", "b"]

    reordered = replace(
        _mem("c", "Submit report by Friday", 0.7),
        warden_label=WardenLabel.HISTORICAL,
        warden_labels=(WardenLabel.POSSIBLE_CONFLICT, WardenLabel.HISTORICAL),
    )
    assert [m.uuid for m in _deduplicate([pending, reordered])] == ["a"]
