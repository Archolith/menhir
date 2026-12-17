"""Entry-point and oracle regressions for S3 C9."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from menhir.domain import oracles
from menhir.domain.artifact_role import ContentRole, derive_content_role, derive_work_artifact_projection
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, OraclePolarity, OracleTarget, QueryContext
from menhir.domain.query_intent import TaskIntent, classify_intent
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.temporal import InvalidTemporalCutoff, RecallTemporalContext
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.recall_policies import _query_wants_history
from menhir.services.retrieval_oracles import EvidenceOracle, IntentOracle, ScopeOracle, StructureOracle, TemporalOracle
from tests.services.test_frontier_episode_source_guard import _FrontierHarness
from tests.test_recall_service import _build_recall_service, _setup_expired_slot


@pytest.mark.parametrize(("query", "personal"), [
    ("when is the release", False),
    ("when i bought the ticket", True),
    ("did i\tpay the ticket fee", True),
    ("when is its anniversary", False),
    ("what was the first issue i had this week", True),
])
def test_personal_history_token_boundaries(query, personal):
    hits, _ = classify_intent(query)
    assert any(hit.intent is TaskIntent.RECALL_PERSONAL_HISTORY for hit in hits) is personal


def test_history_pointer_hydration_honors_intent_lens_switch():
    assert _query_wants_history("have we already tried this")
    assert not _query_wants_history("have we already tried this", enabled=False)


def test_relative_anchors_and_scalar_metadata_use_whole_tokens():
    assert derive_content_role({
        "artifact_type": " PLAN ",
        "artifact_types": " RUNBOOK ",
        "anchors": r"tests\calls.md",
        "evidence_kinds": " TEST ",
    }) == {ContentRole.PLAN, ContentRole.RUNBOOK, ContentRole.TEST}
    assert derive_content_role({"anchors": "plans/start.md"}) == {ContentRole.PLAN}
    assert derive_content_role({"anchors": "workbench/outline.md"}) == {ContentRole.REFERENCE}
    assert derive_content_role({"anchors": "archolith_bench/sample.md"}) == {ContentRole.BENCHMARK}
    assert derive_content_role({"anchors": 4, "artifact_types": None, "evidence_kinds": ["", 17]}) == {
        ContentRole.REFERENCE,
    }


def test_untyped_work_artifact_does_not_erase_known_role():
    prior = {"artifact_type": "plan", "status": "SUPERSEDED", "superseded_by": "replacement"}
    assert derive_work_artifact_projection([prior, {"artifact_type": "rfc"}]) == {
        "artifact_type": "plan", "artifact_status": "historical", "superseded_by": "replacement",
    }
    # Explicit active lifecycle evidence still prevents the whole entity being marked old.
    assert derive_work_artifact_projection([prior, {"artifact_type": "rfc", "status": "OPEN"}]) == {}


@pytest.mark.asyncio
async def test_frontier_keeps_entity_and_projected_artifact_roles():
    harness = _FrontierHarness([{
        "uuid": "candidate", "work_artifacts": [{"artifact_type": "plan", "status": "APPROVED"}],
    }])
    metadata = {"candidate": {"artifact_type": "decision", "artifact_types": "runbook"}}
    await harness._attach_frontier_metadata(["candidate"], metadata)
    assert metadata["candidate"]["artifact_type"] == "decision"
    assert derive_content_role(metadata["candidate"]) == {ContentRole.DECISION, ContentRole.RUNBOOK, ContentRole.PLAN}


@pytest.mark.parametrize("value", [None, 4, {"service": "x"}, [None, 42, ""]])
def test_optional_oracle_metadata_is_missing(value):
    ctx = QueryContext("x", symbols=("Route",))
    cand = CandidateMemory("m", "", {"symbols": value, "evidence_kinds": value})
    assert StructureOracle().evaluate(ctx, cand).polarity is OraclePolarity.MISSING
    assert EvidenceOracle().evaluate(ctx, cand).polarity is OraclePolarity.MISSING


def test_oracle_metadata_scalar_text_is_not_split():
    ctx = QueryContext("x", symbols=("Route",))
    cand = CandidateMemory("m", "", {"symbols": "Route", "evidence_kinds": " TEST "})
    assert StructureOracle().evaluate(ctx, cand).probability == 1.0
    assert EvidenceOracle().evaluate(ctx, cand).probability == 1.0
    assert ScopeOracle().evaluate(
        QueryContext("x", namespace="default"), CandidateMemory("m", "", {"namespace": ""}),
    ).polarity is OraclePolarity.SUPPORT


def test_intent_oracle_caches_per_query_and_never_rewards_penalized_role(monkeypatch):
    calls = []
    def classify(text):
        calls.append(text)
        return classify_intent(text)
    monkeypatch.setattr(oracles, "classify_intent", classify)
    oracle = IntentOracle()
    ctx = QueryContext("what did i buy")
    ignored = oracle.evaluate(ctx, CandidateMemory("a", "", {"artifact_type": "plan"}))
    preferred = oracle.evaluate(ctx, CandidateMemory("b", "", {"artifact_type": "decision"}))
    assert len(calls) == 1
    assert ignored.polarity is OraclePolarity.NEUTRAL and ignored.probability == 0.0
    assert preferred.polarity is OraclePolarity.SUPPORT
    penalized = oracle.evaluate(QueryContext("why is the floor failing"), CandidateMemory("p", "", {
        "artifact_type": "benchmark",
    }))
    assert penalized.polarity is OraclePolarity.NEUTRAL and penalized.probability == 0.0


@pytest.mark.asyncio
async def test_verify_currentness_labels_old_rows_without_ranking_bonus():
    pipe = AssertionPipeline(LogSpaceOracleCombiner(), contradiction_interrupt=True)
    ctx = QueryContext("is this still accurate", temporal=RecallTemporalContext.capture(
        now=datetime(2026, 12, 17, tzinfo=UTC),
    ))
    outcome = await pipe.run(ctx, [
        CandidateMemory("new", "matching text", {"valid_at": "2026-03-01"}),
        CandidateMemory("old", "matching text", {"valid_at": "2026-03-01", "expired_at": "2026-10-01"}),
        CandidateMemory("ended", "matching text", {"valid_at": "2026-03-01", "invalid_at": "2026-10-01"}),
        CandidateMemory("node", "matching text", {"artifact_status": "historical"}),
        CandidateMemory("future", "matching text", {"valid_at": "2027-03-01"}),
        CandidateMemory("bad-time", "matching text", {"valid_at": "invalid"}),
    ])
    labels = {r.candidate_id: r.label for r in outcome.flagged}
    assert labels == {"old": "historical", "ended": "historical", "node": "historical", "future": "future"}
    assert {r.candidate_id for r in outcome.admitted} == {"new"}
    assert {r.candidate_id for r in outcome.refused} == {"bad-time"}
    assert outcome.packets["new"].combined_probability == outcome.packets["old"].combined_probability
    assert outcome.packets["new"].combined_probability == outcome.packets["ended"].combined_probability


def test_invalidated_only_unknown_is_not_direct_under_knowledge_cutoff():
    ctx = QueryContext("past", temporal=RecallTemporalContext.capture(
        "2026-05-01", knowledge_only=True, now=datetime(2026, 12, 17, tzinfo=UTC),
    ))
    result = TemporalOracle().evaluate(ctx, CandidateMemory("episode", "", {"invalid_at": "2026-12-01"}))
    assert result.polarity is OraclePolarity.MISSING and result.directness < 1.0
    with pytest.raises(InvalidTemporalCutoff):
        TemporalOracle().evaluate(QueryContext("invalid", as_of_time="not a date"), CandidateMemory("episode", ""))


@pytest.mark.asyncio
@pytest.mark.parametrize("warden_enabled", [True, False])
async def test_scalar_expiry_keeps_its_verdict_and_is_not_current(
    stub_graphiti_client, stub_memory_graph_adapter, warden_enabled,
):
    _setup_expired_slot(stub_graphiti_client, stub_memory_graph_adapter, founded=True)
    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter, scalar_view_authority_enabled=True)
    result = await svc.recall("how many rare coins do I own now", namespace="proj", tuning=RetrievalTuningConfig(enable_warden_gate=warden_enabled))
    expiry = next(row for row in result.results if "EXPIRED" in row.name)
    assert expiry.warden_label == "historical"
    assert expiry.is_scalar_authority is True
    assert any(verdict.kind == "expired" for verdict in result.authority_layer)
