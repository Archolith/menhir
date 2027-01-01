"""Replaced memories keep their 'historical' label on undated questions about the past (S3.4.3 F12)."""

from __future__ import annotations

import pytest

from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, QueryContext
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.truth.labels import WardenLabel
from menhir.domain.warden import WardenDecision, WardenVerdict
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

PAST = "what car did i used to drive"
PLAIN = "what car do i drive"

REPLACED = {
    "all_facts_expired": {"all_facts_expired": True},
    "superseded_by": {"superseded_by": "newer"},
    "historical_artifact": {"artifact_status": "historical"},
    "withdrawn": {"created_at": "2025-01-01T00:00:00Z", "expired_at": "2025-06-01T00:00:00Z"},
}


async def _run(text: str, metadata: dict[str, object], **kwargs):
    pipeline = AssertionPipeline(LogSpaceOracleCombiner(), contradiction_interrupt=True, **kwargs)
    outcome = await pipeline.run(
        QueryContext(text=text),
        [CandidateMemory("old", "drives a civic", metadata), CandidateMemory("new", "drives a tacoma", {})],
    )
    return {r.candidate_id: r for r in outcome.ranked}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", REPLACED.values(), ids=REPLACED)
@pytest.mark.parametrize("query", [PAST, "have we already tried the civic"])
async def test_undated_past_question_labels_replaced_memory(query, metadata):
    rows = await _run(query, metadata)
    assert (rows["old"].decision, rows["old"].label) == (WardenDecision.FLAG, WardenLabel.HISTORICAL)
    assert (rows["new"].decision, rows["new"].label) == (WardenDecision.ADMIT, None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_label_is_named_in_the_reason():
    rows = await _run(PAST, {"all_facts_expired": True})
    assert rows["old"].reason.endswith("replaced memory on a past question")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"text": "what did we believe as of 2025-03-01", "intent": "historical"},
    {"text": PAST, "as_of_time": "2025-03-01"},
], ids=["date_in_text", "as_of_time"])
async def test_dated_question_is_unchanged(fields):
    pipeline = AssertionPipeline(LogSpaceOracleCombiner(), contradiction_interrupt=True)
    outcome = await pipeline.run(
        QueryContext(**fields), [CandidateMemory("old", "drives a civic", {"all_facts_expired": True})])
    assert [(r.decision, r.label) for r in outcome.ranked] == [(WardenDecision.ADMIT, None)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_memory_past_its_own_end_date_is_left_to_recall():
    """Recall labels these itself and clears their authority, which it skips for a labelled row."""
    rows = await _run(PAST, {"valid_at": "2024-01-01T00:00:00Z", "invalid_at": "2025-01-01T00:00:00Z"})
    assert (rows["old"].decision, rows["old"].label) == (WardenDecision.ADMIT, None)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "label"), [
    ("unresolved", WardenLabel.CONFLICT),
    ("pending_llm_review", WardenLabel.POSSIBLE_CONFLICT),
    ("auto-resolved", WardenLabel.UNSETTLED_CONFLICT),
])
async def test_conflict_label_wins_on_a_past_question(status, label):
    rows = await _run(PAST, {
        "all_facts_expired": True, "conflict_group_id": "g1", "conflict_status": status,
    })
    assert rows["old"].label is label


class _Fixed:
    name = "fixed"

    def __init__(self, verdict: WardenVerdict) -> None:
        self.verdict = verdict

    def evaluate(self, ctx) -> WardenVerdict:
        return self.verdict


@pytest.mark.unit
@pytest.mark.asyncio
async def test_label_keeps_a_refusal_and_a_damping_factor():
    meta = {"all_facts_expired": True}
    plain = await _run(PAST, meta)
    refused = await _run(PAST, meta, wardens=[_Fixed(WardenVerdict(WardenDecision.REFUSE, "fixed"))])
    assert (refused["old"].decision, refused["old"].label) == (WardenDecision.REFUSE, None)
    damped = await _run(
        PAST, meta, wardens=[_Fixed(WardenVerdict(WardenDecision.ATTENUATE, "fixed", factor=0.5))])
    assert (damped["old"].decision, damped["old"].label) == (
        WardenDecision.ATTENUATE, WardenLabel.HISTORICAL)
    assert damped["old"].score == pytest.approx(plain["old"].score * 0.5, abs=1e-5)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "label"), [(PAST, "historical"), (PLAIN, "historical")])
async def test_recall_returns_the_label(
    stub_graphiti_client, stub_memory_graph_adapter, query, label,
):
    def row(uuid: str, text: str) -> dict[str, object]:
        return {
            "uuid": uuid, "name": text, "scope": "PERSISTENT", "type": "SEMANTIC", "content": text,
            "summary": text, "last_accessed": None, "created_at": "2025-01-01T00:00:00Z",
            "edge_count": 1, "sharpness": 0.2, "freshness": "ACTIVE", "user_flagged": False,
        }

    def provenance(uuid: str, active: int, expired: int) -> dict[str, object]:
        return {
            "uuid": uuid, "evidence_node_kinds": [], "anchor_projects": [], "anchor_paths": [],
            "episode_sources": ["agent"], "work_artifacts": [],
            "fact_temporal": {"total": active + expired, "active": active, "expired": expired,
                              "valid_ats": [], "invalid_ats": []},
        }

    stub_graphiti_client.search_scored_results = [
        ("old", "drives a civic", 0.85), ("new", "drives a tacoma", 0.85)]
    stub_memory_graph_adapter.candidate_metadata = [
        row("old", "drives a civic"), row("new", "drives a tacoma")]
    stub_memory_graph_adapter.candidate_provenance_rows = [
        provenance("old", 0, 1), provenance("new", 1, 0)]
    service = RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )
    result = await service.recall(
        query, tuning=RetrievalTuningConfig(enable_warden_gate=True, enable_intent_lens=True))
    assert {r.uuid: r.warden_label for r in result.results} == {"old": label, "new": None}
