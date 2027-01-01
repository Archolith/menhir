"""Recall says so when the best reranked result scored very low, and changes nothing else."""

from __future__ import annotations

import math
from dataclasses import replace
from types import SimpleNamespace

import pytest

from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.services import cross_encoder_rerank as cer
from menhir.services.recall_pipeline_notes import (
    NO_STRONG_MATCH_BELOW,
    NO_STRONG_MATCH_NOTE,
    no_strong_match_note,
)
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService
from tests.test_issue_923_922_recall_degradation import _rerank_recall, _rerank_scorer
from tests.test_recall_cross_encoder_rerank import QUERY, FakeScorer, _pool

pytestmark = pytest.mark.unit

LOW = {"Gamma": -9.0, "Beta": -10.0, "Alpha": -11.0}


async def _recall(client, adapter, monkeypatch, scores, *, empty=False, **tuning):
    _pool(client, adapter)
    if empty:
        client.search_scored_results = []
        adapter.candidate_metadata = []
    monkeypatch.setattr(cer, "load_reranker", lambda *_: FakeScorer(scores))
    service = RecallService(graphiti_client=client, graph_adapter=adapter,
                            scoring_service=ScoringService(), rerank_model_dir="m")
    return await service.recall(QUERY, tuning=RetrievalTuningConfig(
        **{"enable_cross_encoder_rerank": True, **tuning}))


@pytest.mark.asyncio
async def test_all_low_scores_add_the_note_and_keep_every_result_in_order(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, LOW)
    assert NO_STRONG_MATCH_NOTE in (res.note or "")
    assert [r.uuid for r in res.results] == ["entity-3", "entity-2", "entity-1"]
    assert [r.final_score for r in res.results] == pytest.approx([cer.sigmoid(x) for x in (-9.0, -10.0, -11.0)])


@pytest.mark.asyncio
async def test_one_better_result_is_enough_to_stay_silent(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, {**LOW, "Beta": -6.0})
    assert NO_STRONG_MATCH_NOTE not in (res.note or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{"enable_cross_encoder_rerank": False}, {"empty": True}])
async def test_no_note_without_a_rerank_or_without_results(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, options,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, LOW, **options)
    assert bool(res.results) is not bool(options.get("empty"))
    assert NO_STRONG_MATCH_NOTE not in (res.note or "")


@pytest.mark.asyncio
async def test_no_note_when_the_reranker_fails_to_load(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    def broken(*_):
        raise cer.RerankUnavailable("no model")

    _pool(stub_graphiti_client, stub_memory_graph_adapter)
    monkeypatch.setattr(cer, "load_reranker", broken)
    service = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
                            scoring_service=ScoringService(), rerank_model_dir="m")
    res = await service.recall(QUERY, tuning=RetrievalTuningConfig(enable_cross_encoder_rerank=True))
    assert res.results
    assert NO_STRONG_MATCH_NOTE not in (res.note or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(("best", "noted"), [(-9.0, True), (2.0, False)])
async def test_oracle_combined_is_judged_by_the_reranker_not_the_blended_score(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, best, noted,
):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
                        {**LOW, "Gamma": best}, ranking_strategy="oracle_combined")
    assert res.results
    assert (NO_STRONG_MATCH_NOTE in (res.note or "")) is noted


@pytest.mark.asyncio
async def test_the_note_judges_returned_rows_by_logit_after_the_gate_and_reorder(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    """The frontier step drops the one strong candidate and raises the blended score of the rest."""
    async def frontier(self, query, namespace, scored, *args, **kwargs):
        return [replace(s, final_score=0.9) for s in scored if s.uuid != "entity-3"], None

    monkeypatch.setattr(RecallService, "_apply_frontier", frontier)
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, {**LOW, "Gamma": 5.0})
    assert [(r.uuid, r.final_score) for r in res.results] == [("entity-2", 0.9), ("entity-1", 0.9)]
    assert NO_STRONG_MATCH_NOTE in (res.note or "")


@pytest.mark.asyncio
async def test_the_note_joins_the_cap_note(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch):
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, LOW, rerank_max_results=2)
    assert NO_STRONG_MATCH_NOTE in res.note.split(" | ")
    assert "capped the default result limit at 2" in res.note


_VIEW_LOW = {"Test Entity": -9.0, "Another Entity": -9.5, "17 postcards": -9.6, "12 coins": -9.7,
             "postcards: 37": -10.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("leads", [True, False])
async def test_a_leading_current_value_silences_the_note_and_an_advisory_one_does_not(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, leads,
):
    _rerank_scorer(monkeypatch, _VIEW_LOW)
    stub_memory_graph_adapter.scalar_view_has_user_foundation = lambda **_: leads
    res = await _rerank_recall(stub_graphiti_client, stub_memory_graph_adapter, top_n=50, max_results=7)
    current = [v.status for v in res.authority_layer or () if v.kind == "current"]
    assert current == ["leads" if leads else "advisory"]
    assert (NO_STRONG_MATCH_NOTE in (res.note or "")) is not leads


def test_the_helper_reads_only_returned_and_scored_results():
    rows = [SimpleNamespace(uuid="a"), SimpleNamespace(uuid="unscored")]
    edge = math.log(NO_STRONG_MATCH_BELOW / (1 - NO_STRONG_MATCH_BELOW))
    assert no_strong_match_note(rows, {"a": edge - 0.01}, ()) == NO_STRONG_MATCH_NOTE
    assert no_strong_match_note(rows, {"a": edge + 0.01}, ()) is None
    # A strong candidate that was not returned does not hide that the returned ones are weak.
    assert no_strong_match_note(rows, {"a": -9.0, "cut": 5.0}, ()) == NO_STRONG_MATCH_NOTE
    assert no_strong_match_note(rows[1:], {"a": -9.0}, ()) is None
    assert no_strong_match_note([], {"a": -9.0}, ()) is None
    assert no_strong_match_note(rows, None, ()) is None
