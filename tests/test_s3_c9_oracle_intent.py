"""Entry-point and oracle regressions for S3 C9."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from menhir.domain import oracles
from menhir.domain.artifact_role import (
    ContentRole,
    derive_content_role,
    derive_work_artifact_projection,
)
from menhir.domain.oracle_combiner import LogSpaceOracleCombiner
from menhir.domain.oracles import CandidateMemory, OraclePolarity, QueryContext
from menhir.domain.query_intent import TaskIntent, classify_intent
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.temporal import InvalidTemporalCutoff, RecallTemporalContext
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.context_builder import ContextBuilderService
from menhir.services.recall_policies import _query_wants_history
from menhir.services.retrieval_oracles import (
    EvidenceOracle,
    IntentOracle,
    ScopeOracle,
    StructureOracle,
    TemporalOracle,
)
from tests.services.test_frontier_episode_source_guard import _FrontierHarness
from tests.test_recall_service import (
    _build_recall_service,
    _meta,
    _one_observation_hit,
    _setup_expired_slot,
    _setup_search_and_metadata,
)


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


@pytest.mark.parametrize("query", [
    "what was the config when i deployed it",
    "which plan was live before i left for berlin",
    "what was the error when i couldn't log in",
    "which backup was used after i almost deleted the index",
    "what broke after I rebuilt the index",
    "what broke after i re-indexed the repo",
    "which version ran when i last deployed",
    "what was the limit before i accidentally changed it",
    "what was the plan when\ti  was in berlin",
    "which vendor was it before i agreed to the terms",
    "what was the fallback when i didn't have a key",
    "which meeting moved after i overslept",
])
def test_when_before_after_i_with_a_past_verb_asks_for_history(query):
    hits, _ = classify_intent(query)
    assert any(hit.intent is TaskIntent.RECALL_PERSONAL_HISTORY for hit in hits)
    assert _query_wants_history(query)


@pytest.mark.parametrize("query", [
    "what flags do i set before i deploy",
    "which tests run after i push",
    "what happens when i need a new token",
    "which limit applies when i exceed the quota",
    "which model loads when i embed a document",
    "what flags matter before i set the limit",
    "what restarts when i apply changed settings",
    "what is the order when i first open the app",
    "which checks pass after i have deployed",
    "which model loads when i re-embed a document",
    "what opens when i left-click a row",
])
def test_when_before_after_i_without_a_past_verb_asks_about_now(query):
    hits, _ = classify_intent(query)
    assert not any(hit.intent is TaskIntent.RECALL_PERSONAL_HISTORY for hit in hits)
    assert not _query_wants_history(query)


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
    assert derive_content_role({"anchors": "docs/benchmarking.md"}) == {ContentRole.BENCHMARK}
    assert derive_content_role({"anchors": "src/BenchmarkRunner.py"}) == {ContentRole.BENCHMARK}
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
async def test_scalar_expiry_verdict_stays_current_and_keeps_authority(
    stub_graphiti_client, stub_memory_graph_adapter, warden_enabled,
):
    _setup_expired_slot(stub_graphiti_client, stub_memory_graph_adapter, founded=True)
    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter, scalar_view_authority_enabled=True)
    tuning = RetrievalTuningConfig(enable_warden_gate=warden_enabled)
    result = await svc.recall("how many rare coins do I own now", namespace="proj", tuning=tuning)
    expiry = next(row for row in result.results if "EXPIRED" in row.name)
    # "Current value unknown" is itself a current claim; a historical flag would contradict it.
    assert expiry.warden_label is None
    assert expiry.is_scalar_authority is True
    assert any(verdict.kind == "expired" for verdict in result.authority_layer)
    context = await ContextBuilderService(recall_service=svc, retrieval_tuning=tuning).build_context(
        "how many rare coins do I own now", namespace="proj",
    )
    line = next(line for line in context.context.splitlines() if "EXPIRED" in line)
    assert "(current authority)" in line and "flagged" not in line


@pytest.mark.asyncio
async def test_authority_annotation_keeps_metadata_from_vector_search(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    view_name = "user's owned: 37. current owned = 37."
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    stub_graphiti_client.search_scored_results.append(("view-owned-current", view_name, 0.9))
    stub_memory_graph_adapter.candidate_metadata.append({
        **_meta("view-owned-current", view_name), "content": view_name, "view_kind": "scalar_state",
        "view_current": True, "namespace": "proj", "summary": "kept from search",
    })
    stub_memory_graph_adapter.search_assertion_embeddings = (
        lambda vec, *, limit, namespaces: _one_observation_hit())
    stub_memory_graph_adapter.fetch_current_scalar_view_for_slot = (
        lambda *, subject_uuid, attribute, scope, value_kind, unit, namespace: {
            "uuid": "view-owned-current", "value": 37, "name": view_name, "attribute": "owned",
            "subject_uuid": subject_uuid, "namespace": "proj",
            "valid_at": "2026-07-02T00:00:00+00:00", "recall_eligible": True,
        })
    stub_memory_graph_adapter.scalar_state_service = lambda: SimpleNamespace(
        current_authority=lambda subj, *, namespace, as_of: {("owned", "", "count", ""): "user"})
    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter, scalar_view_authority_enabled=True)
    seen: dict[str, dict[str, object]] = {}
    original = type(svc)._apply_frontier

    async def spy(self, query, namespace, scored, metadata_by_uuid, *args, **kwargs):
        seen.update({uuid: dict(meta) for uuid, meta in metadata_by_uuid.items()})
        return await original(self, query, namespace, scored, metadata_by_uuid, *args, **kwargs)

    monkeypatch.setattr(type(svc), "_apply_frontier", spy)
    await svc.recall("how many rare coins now", namespace="proj")
    view = seen["view-owned-current"]
    assert view["summary"] == "kept from search"          # search-row metadata survives
    assert view["view_current"] is True and view["ss_value"] == 37   # authority keys win
