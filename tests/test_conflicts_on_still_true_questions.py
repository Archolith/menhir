"""S3.4.3 F11: "is this still true?" shows an open conflict, labelled; plain questions still hide it."""

from __future__ import annotations

import pytest

from menhir.domain.belief import QueryIntent
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, QueryContext
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.warden import ContradictionWarden, WardenContext, WardenDecision
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.context_builder import ContextBuilderService
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

pytestmark = pytest.mark.unit

STILL = "do backups still run nightly"
PLAIN = "how often do backups run"
OPEN = {"conflict_group_id": "g1", "conflict_status": "unresolved"}


async def _run(text: str, metadata: dict[str, object], *, auto_intent: bool = True):
    pipeline = AssertionPipeline(
        LogSpaceOracleCombiner(), contradiction_interrupt=True, auto_intent=auto_intent,
    )
    outcome = await pipeline.run(
        QueryContext(text=text), [CandidateMemory("m", "backups run nightly", metadata)],
    )
    [row] = outcome.ranked
    return row


def test_warden_labels_an_open_conflict_only_on_a_currentness_check() -> None:
    plain = ContradictionWarden().evaluate(WardenContext("c", recorded_conflict=True))
    assert plain.decision is WardenDecision.REFUSE
    check = ContradictionWarden().evaluate(
        WardenContext("c", intent=QueryIntent.CURRENT, recorded_conflict=True, checks_currentness=True)
    )
    assert (check.decision, check.label) == (WardenDecision.FLAG, WardenLabel.CONFLICT)
    assert check.reason == "contradiction on a currentness check"


@pytest.mark.asyncio
async def test_open_conflict_is_labelled_on_still_true_and_refused_on_plain() -> None:
    still = await _run(STILL, OPEN)
    assert (still.decision, still.labels) == (WardenDecision.FLAG, (WardenLabel.CONFLICT,))
    assert (await _run(PLAIN, OPEN)).decision is WardenDecision.REFUSE


@pytest.mark.asyncio
async def test_open_conflict_stays_refused_when_the_question_is_not_classified() -> None:
    assert (await _run(STILL, OPEN, auto_intent=False)).decision is WardenDecision.REFUSE


@pytest.mark.asyncio
async def test_replaced_memory_in_an_open_conflict_gets_both_labels_on_still_true() -> None:
    row = await _run(STILL, {**OPEN, "all_facts_expired": True})
    assert row.decision is WardenDecision.FLAG
    assert row.labels == (WardenLabel.HISTORICAL, WardenLabel.CONFLICT)


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [
    {"erased_at": "2026-01-01T00:00:00Z"},
    {"valid_at": "not a date"},
], ids=["erased", "invalid_dates"])
async def test_still_true_does_not_bring_back_rows_refused_for_another_reason(metadata) -> None:
    assert (await _run(STILL, {**OPEN, **metadata})).decision is WardenDecision.REFUSE


def _service(stub_graphiti_client, stub_memory_graph_adapter) -> RecallService:
    texts = {"nightly": "backups run nightly", "weekly": "backups run weekly"}
    stub_graphiti_client.search_scored_results = [
        ("nightly", texts["nightly"], 0.85), ("weekly", texts["weekly"], 0.80),
    ]
    stub_memory_graph_adapter.candidate_metadata = [
        {
            "uuid": uuid, "name": text, "scope": "PERSISTENT", "type": "SEMANTIC", "content": text,
            "summary": text, "last_accessed": None, "created_at": "2025-01-01T00:00:00Z",
            "edge_count": 1, "sharpness": 0.2, "freshness": "ACTIVE", "user_flagged": False, **OPEN,
        }
        for uuid, text in texts.items()
    ]
    return RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )


@pytest.mark.asyncio
async def test_default_recall_shows_both_sides_labelled_only_on_still_true(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    service = _service(stub_graphiti_client, stub_memory_graph_adapter)
    still = await service.recall(STILL, tuning=RetrievalTuningConfig())
    assert {r.uuid: r.warden_labels for r in still.results} == {
        "nightly": (WardenLabel.CONFLICT,), "weekly": (WardenLabel.CONFLICT,),
    }
    assert (await service.recall(PLAIN, tuning=RetrievalTuningConfig())).results == []


@pytest.mark.asyncio
async def test_context_text_marks_both_sides_on_still_true(
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    service = _service(stub_graphiti_client, stub_memory_graph_adapter)
    built = await ContextBuilderService(
        recall_service=service, retrieval_tuning=RetrievalTuningConfig(),
    ).build_context(STILL)
    lines = [line for line in built.context.splitlines() if "flagged: conflict" in line]
    assert any("nightly" in line for line in lines) and any("weekly" in line for line in lines)
