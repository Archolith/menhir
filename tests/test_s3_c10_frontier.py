"""Bounded, offline checks for the active recall frontier and its receipts."""

import math
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from menhir.domain import temporal
from menhir.domain.oracles import OracleResult, OracleTarget
from menhir.domain.query_privacy import query_ref
from menhir.domain.recall import WardenExecutionStatus
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.truth.labels import WardenLabel
from menhir.services import recall_support_frontier as frontier
from menhir.services.assertion_pipeline import AssertionPipeline
from menhir.services.recall_service import RecallService
from menhir.services.rerank_oracle import RERANK_ORACLE_NAME, RERANK_SOURCE_FAMILY
from menhir.services.scoring_service import ScoringService


@pytest.fixture
def recall_service(stub_graphiti_client, stub_memory_graph_adapter):
    stub_graphiti_client.search_scored_results = [("one", "Plan", 0.9), ("two", "Other plan", 0.7)]
    stub_memory_graph_adapter.candidate_metadata = [
        {
            "uuid": uuid, "name": uuid, "content": f"sample {uuid}", "scope": "PERSISTENT",
            "freshness": "ACTIVE", "type": "SEMANTIC", "namespace": "team",
            "valid_at": "2026-05-01", "created_at": "2026-05-02",
        }
        for uuid in ("one", "two")
    ]
    stub_memory_graph_adapter.candidate_provenance_rows = [
        {"uuid": uuid, "evidence_node_kinds": ["user"]} for uuid in ("one", "two")
    ]
    return RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(), read_only=True,
    )


@pytest.mark.parametrize("weight", [math.nan, math.inf, -math.inf, -0.01, 2.01])
def test_oracle_residual_rejects_invalid_direct_tuning(weight):
    with pytest.raises(ValueError, match="oracle_rank_weight"):
        RetrievalTuningConfig(oracle_rank_weight=weight)


@pytest.mark.parametrize("weight", [0.0, 0.25, 2.0])
def test_oracle_residual_preserves_supported_weights(weight):
    assert RetrievalTuningConfig(oracle_rank_weight=weight).oracle_rank_weight == weight


@pytest.mark.asyncio
async def test_recorder_failure_preserves_baseline_and_reports_unassessed(recall_service, monkeypatch, caplog):
    query = "sample internal orchard plan"
    plain = await recall_service.recall(
        query, namespace="team", tuning=RetrievalTuningConfig(enable_warden_gate=False, enable_oracle_ranking=False),
    )
    events = []

    async def broken_pipeline(*args, **kwargs):
        raise RuntimeError(query)

    def broken_recorder(**fields):
        events.append(fields)
        raise RuntimeError(query)

    monkeypatch.setattr(AssertionPipeline, "run", broken_pipeline)
    monkeypatch.setattr(frontier, "record_mcp_event", broken_recorder)
    result = await recall_service.recall(query, namespace="team", include_warden_status=True)
    receipt = result.warden_status
    assert [m.uuid for m in result.results] == [m.uuid for m in plain.results]
    assert (receipt.state, receipt.evaluated, receipt.unassessed) == ("failed", 0, 2)
    assert not receipt.applied_guards
    assert events[0]["payload"] == {"query_ref": query_ref(query)}
    assert events[0]["namespace"] == "team"
    assert query not in caplog.text


@pytest.mark.asyncio
async def test_failed_oracle_is_reported_as_partial_without_claiming_missing_verdicts(
    recall_service, monkeypatch,
):
    original = AssertionPipeline.run

    async def partly_failed(self, query, candidates):
        outcome = await original(self, query, candidates)
        outcome.oracle_failures = 1
        return outcome

    monkeypatch.setattr(AssertionPipeline, "run", partly_failed)
    result = await recall_service.recall("sample", namespace="team", include_warden_status=True)
    receipt = result.warden_status
    assert (receipt.state, receipt.evaluated, receipt.unassessed) == ("partial", 2, 0)
    assert receipt.applied_guards
    assert receipt.metadata_gaps == ("oracle_failed",)


@pytest.mark.asyncio
async def test_bad_provenance_rows_do_not_publish_partial_metadata(recall_service):
    recall_service.graph_adapter.candidate_provenance_rows = [
        None,
        {"uuid": "one", "anchor_paths": "./broken.py"},
        {"uuid": "one", "evidence_node_kinds": ["user"], "anchor_projects": [42]},
        {"uuid": "one", "evidence_node_kinds": ["user"], "anchor_paths": ["./docs/example.py", 42]},
        {"uuid": "two", "evidence_node_kinds": ["user"], "anchor_paths": [None, "./docs/example.py"],
         "work_artifacts": [{"status": "APPROVED", "artifact_type": "plan"}],
         "fact_temporal": {"total": 1, "active": 1, "valid_ats": ["2026-05-01"]}},
        {"uuid": "not-requested", "anchor_paths": ["unneeded.py"]},
    ]
    metadata = {
        "one": {"namespace": "team"}, "two": {"namespace": "team", "artifact_type": "decision"},
        "not-requested": {"namespace": "team"},
    }
    receipt = WardenExecutionStatus()
    await recall_service._attach_frontier_metadata(["one", "two"], metadata, warden_status=receipt)
    assert metadata["one"] == metadata["not-requested"] == {"namespace": "team"}
    assert metadata["two"]["files"] == ("docs/example.py",)
    assert metadata["two"]["evidence_kinds"] == ("file", "user")
    assert metadata["two"]["artifact_type"] == "decision"
    assert metadata["two"]["valid_at"] == "2026-05-01"
    assert receipt.metadata_gaps == ("provenance_malformed_row", "provenance_missing_rows")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,lens_on,historical,world_only,knowledge_only",
    [
        ("show the plan as of 2026-05-30", True, True, True, False),
        ("what did we believe as of 2026-05-30", True, True, False, True),
        ("show the plan as of 2026-05-30", False, False, True, False),
        ("show the plan on 2026-02-30", True, False, False, False),
    ],
)
async def test_explicit_cutoff_lens_matches_shadow_without_changing_temporal_context(
    recall_service, monkeypatch, query, lens_on, historical, world_only, knowledge_only,
):
    now = datetime(2026, 6, 20, tzinfo=timezone.utc)
    monkeypatch.setattr(temporal, "temporal_now", lambda: now)
    seen = []
    original = AssertionPipeline.run

    async def capture(self, qctx, candidates):
        seen.append((qctx.intent, qctx.temporal))
        return await original(self, qctx, candidates)

    monkeypatch.setattr(AssertionPipeline, "run", capture)
    result = await recall_service.recall(
        query, namespace="team", trace=True,
        tuning=RetrievalTuningConfig(enable_intent_lens=lens_on),
    )
    assert result.results
    assert len(seen) == 2  # active frontier + assertion shadow
    assert all(intent == ("historical" if historical else "current") for intent, _ in seen)
    active, shadow = (ctx for _, ctx in seen)
    assert active is shadow and active.now == now
    assert (active.world_only, active.knowledge_only) == (world_only, knowledge_only)


@pytest.mark.asyncio
async def test_intent_alone_does_not_execute_frontier(recall_service, monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("intent alone should not dispatch to the assertion pipeline")

    monkeypatch.setattr(AssertionPipeline, "run", unexpected)
    rows = [SimpleNamespace(uuid="one")]
    explained = {}
    result = await recall_service._apply_frontier(
        "a plan as of 2026-05-30", "team", rows, {},
        RetrievalTuningConfig(enable_warden_gate=False, enable_oracle_ranking=False),
        explain=explained,
    )
    assert result == (rows, None) and not explained


@pytest.mark.asyncio
async def test_a_failed_frontier_step_leaves_no_half_filled_explanation(recall_service):
    class _FailsOnDecisions(dict):
        partly: tuple[str, ...] = ()

        def __setitem__(self, key, value):
            if key == "decisions":
                self.partly = tuple(self)
                raise RuntimeError("synthetic failure after packets were recorded")
            super().__setitem__(key, value)

    plain = await recall_service.recall(
        "sample plan", namespace="team",
        tuning=RetrievalTuningConfig(enable_oracle_ranking=False, enable_warden_gate=False),
    )
    metadata = {m["uuid"]: dict(m) for m in recall_service.graph_adapter.candidate_metadata}
    explained = _FailsOnDecisions()

    result, note = await recall_service._apply_frontier(
        "sample plan", "team", plain.results, metadata, RetrievalTuningConfig(), explain=explained,
    )

    assert explained.partly == ("packets",)
    assert result == plain.results and note is None
    assert explained == {}


@pytest.mark.asyncio
async def test_combined_report_keeps_rank_details_and_redacts_debug_query(
    recall_service, monkeypatch, caplog,
):
    query = "sample private orchard plan"
    metadata = {m["uuid"]: dict(m) for m in recall_service.graph_adapter.candidate_metadata}
    plain = await recall_service.recall(
        query, namespace="team", tuning=RetrievalTuningConfig(enable_oracle_ranking=False, enable_warden_gate=False),
    )
    monkeypatch.setattr(frontier, "_frontier_trace_enabled", lambda: True)
    explained = {}
    result, note = await recall_service._apply_frontier(
        query, "team", plain.results, metadata, RetrievalTuningConfig(),
        rerank_results={"two": OracleResult(
            oracle=RERANK_ORACLE_NAME, probability=0.85, source_family=RERANK_SOURCE_FAMILY,
            target=OracleTarget.RELEVANCE, log_odds=1.75,
        )},
        explain=explained,
    )
    assert note.startswith("frontier: oracle_combined")
    assert [r.uuid for r in result] == ["two", "one"]
    assert set(explained["packets"]) == set(explained["decisions"]) == {"one", "two"}
    assert result[0].warden_label is not WardenLabel.HISTORICAL
    assert query_ref(query) in caplog.text and query not in caplog.text


_WITHDRAWN_BELIEFS = {
    "current": {"valid_at": "2024-01-01T00:00:00Z", "created_at": "2024-01-02T00:00:00Z"},
    "withdrawn_after": {
        "valid_at": "2024-01-01T00:00:00Z", "created_at": "2024-01-02T00:00:00Z",
        "expired_at": "2025-06-01T00:00:00Z",
    },
    "withdrawn_before": {
        "valid_at": "2023-01-01T00:00:00Z", "created_at": "2023-01-02T00:00:00Z",
        "expired_at": "2024-06-01T00:00:00Z",
    },
    "superseded_undated": {
        "valid_at": "2024-01-01T00:00:00Z", "created_at": "2024-01-02T00:00:00Z", "superseded": True,
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [True, False])
@pytest.mark.parametrize(
    "query,expected",
    [
        # World time: a belief withdrawn by now is a former belief whatever its date.
        (
            "as of 2025-03-01 what was the plan",
            {"current": None, "withdrawn_after": WardenLabel.HISTORICAL,
             "withdrawn_before": WardenLabel.HISTORICAL, "superseded_undated": WardenLabel.HISTORICAL},
        ),
        # Knowledge time: only beliefs already withdrawn at the cutoff are former beliefs.
        (
            "what did we believe as of 2025-03-01 about the plan",
            {"current": None, "withdrawn_after": None, "withdrawn_before": WardenLabel.HISTORICAL},
        ),
    ],
)
async def test_explicit_cutoff_labels_withdrawn_beliefs_historical(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, gate, query, expected,
):
    monkeypatch.setattr(temporal, "temporal_now", lambda: datetime(2026, 6, 20, tzinfo=timezone.utc))
    stub_graphiti_client.search_scored_results = [
        (uuid, f"plan {uuid}", 0.9 - i / 100) for i, uuid in enumerate(_WITHDRAWN_BELIEFS)
    ]
    stub_memory_graph_adapter.candidate_metadata = [
        {
            "uuid": uuid, "name": f"plan {uuid}", "content": f"the plan is {uuid}", "scope": "PERSISTENT",
            "freshness": "ACTIVE", "type": "SEMANTIC", "namespace": "team", **stamps,
        }
        for uuid, stamps in _WITHDRAWN_BELIEFS.items()
    ]
    stub_memory_graph_adapter.candidate_provenance_rows = [
        {"uuid": uuid, "evidence_node_kinds": ["user"]} for uuid in _WITHDRAWN_BELIEFS
    ]
    service = RecallService(
        graphiti_client=stub_graphiti_client, graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(), read_only=True,
    )
    result = await service.recall(query, namespace="team", tuning=RetrievalTuningConfig(enable_warden_gate=gate))
    labels = {row.uuid: row.warden_label for row in result.results}
    assert labels == expected
    assert result.results[0].uuid == "current"
    assert not any(row.is_scalar_authority for row in result.results if row.warden_label is WardenLabel.HISTORICAL)
