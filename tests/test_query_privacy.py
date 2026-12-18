"""Query-text privacy: the recall query text never reaches logs or the audit trail.

Covers the :mod:`menhir.domain.query_privacy` helpers and every log/audit site that
renders the query or an exception whose try body touches the query.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import traceback
from types import SimpleNamespace

import pytest

from menhir.domain.oracles import CandidateMemory, OracleResult, QueryContext
from menhir.domain.query_privacy import (
    WithheldMessageError,
    query_ref,
    withheld_exc_info,
)
from menhir.domain.retrieval_tuning import RetrievalScoreKind, RetrievalTuningConfig
from menhir.domain.warden import WardenDecision
from menhir.infrastructure.audit_trail import RECALL
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.assertion_pipeline import (
    AdmissionResult,
    AssertionOutcome,
    AssertionPipeline,
)
from menhir.services.oracle_executor import OracleExecutor
from tests.test_recall_service import _build_recall_service, _setup_search_and_metadata

#: Canary query containing a fake GitHub token built at runtime from parts, so neither
#: the full token nor the query text appears literally in this source file.
TOKEN = "".join(("ghp_", "fake", "github", "token"))
CANARY = f"investigate {TOKEN} yawn.rip vps"


def _assert_never_logged(caplog: pytest.LogCaptureFixture, canary: str, token: str) -> None:
    """Assert neither the canary nor the token appears in captured text or any record."""
    assert canary not in caplog.text
    assert token not in caplog.text
    formatter = logging.Formatter()
    for record in caplog.records:
        formatted = formatter.format(record)
        assert canary not in formatted, f"canary in formatted record {record!r}"
        assert token not in formatted, f"token in formatted record {record!r}"


def _search_wrapper(monkeypatch: pytest.MonkeyPatch) -> GraphitiClient:
    """A GraphitiClient stub with an embedder and no real search helpers."""
    wrapper = GraphitiClient.__new__(GraphitiClient)
    wrapper.client = type("C", (), {"driver": object()})()

    async def _embed(query: str) -> list[float]:
        return [0.1, 0.2]

    monkeypatch.setattr(wrapper, "embed_query", _embed)
    return wrapper


# --- 1. query_ref -----------------------------------------------------------------


@pytest.mark.unit
def test_query_ref_is_stable_prefix_and_surrogate_safe() -> None:
    assert query_ref(CANARY) == query_ref(CANARY)
    digest = hashlib.sha256(CANARY.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]
    assert query_ref(CANARY) == f"sha256:{digest} len={len(CANARY)}"
    assert query_ref(None) == query_ref("")
    assert query_ref(None) == "sha256:e3b0c44298fc len=0"
    # Lone surrogates must never raise.
    assert query_ref("\ud800") == query_ref("\ud800")
    assert query_ref("\ud800") == (
        f"sha256:{hashlib.sha256('\ud800'.encode('utf-8', errors='surrogatepass')).hexdigest()[:12]} len=1"
    )


# --- 2. withheld_exc_info ----------------------------------------------------------


@pytest.mark.unit
def test_withheld_exc_info_withholds_all_messages() -> None:
    # Cause wins over non-suppressed context; notes must be withheld too.
    try:
        try:
            raise ValueError("cause secret must not appear")
        except ValueError as cause:
            exc = RuntimeError("boom " + CANARY)
            exc.__cause__ = cause
            exc.add_note("note secret must not appear")
            raise exc
    except RuntimeError as exc:
        etype, value, tb = withheld_exc_info(exc)
        assert etype is WithheldMessageError
        assert isinstance(value, WithheldMessageError)
        assert value.__cause__ is None
        assert value.__context__ is None
        assert not getattr(value, "__notes__", None)
        assert tb is exc.__traceback__

        formatted = "".join(traceback.format_exception(etype, value, tb))
        assert "test_withheld_exc_info_withholds_all_messages" in formatted
        assert "RuntimeError" in formatted and "ValueError" in formatted
        assert "boom" not in formatted
        assert CANARY not in formatted
        assert "cause secret" not in formatted
        assert "note secret" not in formatted

    # Context-only chain (__cause__ unset, context not suppressed).
    try:
        raise KeyError("context secret must not appear")
    except KeyError:
        exc = RuntimeError("boom " + CANARY)
        try:
            raise exc
        except RuntimeError:
            etype, value, tb = withheld_exc_info(exc)
            formatted = "".join(traceback.format_exception(etype, value, tb))
            assert "KeyError" in formatted
            assert "RuntimeError" in formatted
            assert "context secret" not in formatted
            assert CANARY not in formatted
            assert "boom" not in formatted


# --- 3. fused search failure and BM25 lane failure echoing the query --------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_fused_search_failure_withholds_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from graphiti_core.search import search_utils

    wrapper = _search_wrapper(monkeypatch)

    async def _fail_search_(query, config, *, group_ids=None):
        raise RuntimeError("fused search backend: " + CANARY)

    monkeypatch.setattr(wrapper.client, "search_", _fail_search_, raising=False)

    async def _empty(driver, query, filters, group_ids, limit):
        return []

    monkeypatch.setattr(search_utils, "node_fulltext_search", _empty)
    monkeypatch.setattr(search_utils, "node_similarity_search", _empty)

    with caplog.at_level(logging.DEBUG):
        results = await wrapper.search_scored(CANARY)

    assert results == []
    _assert_never_logged(caplog, CANARY, TOKEN)
    assert any(record.exc_info is not None for record in caplog.records)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_bm25_lane_failure_withholds_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from graphiti_core.search import search_utils

    wrapper = _search_wrapper(monkeypatch)

    async def _boom_bm25(driver, query, filters, group_ids, limit):
        raise RuntimeError("bm25 lane boom: " + CANARY)

    async def _empty(driver, vector, filters, group_ids, limit):
        return []

    monkeypatch.setattr(search_utils, "node_fulltext_search", _boom_bm25)
    monkeypatch.setattr(search_utils, "node_similarity_search", _empty)

    with caplog.at_level(logging.DEBUG):
        ranked = await wrapper.search_ranked_by_method(
            CANARY, methods=["bm25", "cosine_similarity"]
        )

    assert ranked["bm25"] == []
    assert ranked["cosine_similarity"] == []
    _assert_never_logged(caplog, CANARY, TOKEN)
    assert any(record.exc_info is not None for record in caplog.records)


# --- 4. full RecallService.recall with search failing, echoing the query ----------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_search_failure_withholds_query(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stub_graphiti_client,
    stub_memory_graph_adapter,
) -> None:
    async def fail_search(query, *, num_results=50, group_ids=None):
        raise RuntimeError("search backend: " + CANARY)

    stub_graphiti_client.search_scored = fail_search
    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter)

    with caplog.at_level(logging.DEBUG):
        result = await svc.recall(CANARY)

    assert result.results == []
    assert result.search_error == "graphiti_search_unavailable:RuntimeError"
    _assert_never_logged(caplog, CANARY, TOKEN)
    assert any(record.exc_info is not None for record in caplog.records)


# --- 5. sync and batch oracle failures echoing the query --------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_oracle_failures_withhold_query(caplog: pytest.LogCaptureFixture) -> None:
    class _EchoOracle:
        name = "echo"

        def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
            raise RuntimeError("sync oracle boom: " + query.text)

    class _BatchEchoOracle:
        name = "batch-echo"

        async def evaluate_batch(
            self, query: QueryContext, candidates: list[CandidateMemory]
        ) -> dict[str, OracleResult]:
            raise RuntimeError("batch oracle boom: " + query.text)

    ex = OracleExecutor([_EchoOracle()], batch_oracles=[_BatchEchoOracle()])
    candidates = [CandidateMemory(id="m", content="x")]
    with caplog.at_level(logging.DEBUG):
        out = await ex.evaluate(QueryContext(text=CANARY), candidates)

    assert out["m"][0].note.startswith("error:")
    _assert_never_logged(caplog, CANARY, TOKEN)
    assert any(record.exc_info is not None for record in caplog.records)


# --- 6. frontier failure and the FRONTIER_TRACE line -------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_frontier_failure_withholds_query(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    async def _boom_run(
        self, query: QueryContext, candidates: list[CandidateMemory]
    ) -> AssertionOutcome:
        raise RuntimeError("frontier boom: " + query.text)

    monkeypatch.setattr(AssertionPipeline, "run", _boom_run, raising=True)

    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    scored = [
        SimpleNamespace(
            uuid="c1",
            content="c1 content",
            name="c1",
            breakdown=SimpleNamespace(semantic_similarity=0.5),
            retrieval_score_kind=RetrievalScoreKind.GRAPHITI_RRF,
        )
    ]
    tuning = RetrievalTuningConfig(enable_oracle_ranking=True)
    with caplog.at_level(logging.DEBUG):
        result, note = await svc._apply_frontier(CANARY, None, scored, {}, tuning)

    assert result is scored
    assert note is None
    _assert_never_logged(caplog, CANARY, TOKEN)
    assert any(record.exc_info is not None for record in caplog.records)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_frontier_trace_uses_query_ref(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    monkeypatch.setenv("MENHIR_FRONTIER_TRACE", "1")

    async def _fake_run(
        self, query: QueryContext, candidates: list[CandidateMemory]
    ) -> AssertionOutcome:
        return AssertionOutcome(
            admitted=[
                AdmissionResult(
                    candidate_id="c1",
                    rank=1,
                    score=0.9,
                    decision=WardenDecision.ADMIT,
                    label=None,
                    reason="",
                )
            ]
        )

    monkeypatch.setattr(AssertionPipeline, "run", _fake_run, raising=True)

    svc = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    scored = [
        SimpleNamespace(
            uuid="c1",
            content="c1 content",
            name="c1",
            breakdown=SimpleNamespace(semantic_similarity=0.5),
            retrieval_score_kind=RetrievalScoreKind.GRAPHITI_RRF,
        )
    ]
    tuning = RetrievalTuningConfig(enable_oracle_ranking=True)
    with caplog.at_level(logging.DEBUG):
        await svc._apply_frontier(CANARY, None, scored, {}, tuning)

    assert "FRONTIER_TRACE" in caplog.text
    assert query_ref(CANARY) in caplog.text
    assert CANARY not in caplog.text
    assert TOKEN not in caplog.text


# --- 7. recall audit channel stores query_ref, not the canary ----------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recall_audit_records_query_ref_not_canary(
    tmp_path, monkeypatch: pytest.MonkeyPatch, stub_graphiti_client, stub_memory_graph_adapter,
) -> None:
    store = McpTelemetryStore(tmp_path / "audit.db")
    monkeypatch.setattr(
        "menhir.infrastructure.audit_trail.record_lifecycle_event",
        functools.partial(record_lifecycle_event, store=store),
    )
    RECALL.set_enabled(True)
    try:
        _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
        for row in stub_memory_graph_adapter.candidate_metadata:
            row["namespace"] = "ns-1"
        svc = _build_recall_service(
            stub_graphiti_client, stub_memory_graph_adapter, scalar_view_authority_enabled=True,
        )
        await svc.recall(CANARY, namespace="ns-1", update_access=False)
    finally:
        RECALL.set_enabled(False)

    rows = store.fetch_recent_lifecycle_events(component=RECALL.component, limit=200)
    assert any(row["state"] == "no_verified_query_target_and_predecessor" for row in rows)
    details_text = " ".join(row["details_json"] or "" for row in rows)
    assert '"query_ref"' in details_text
    assert CANARY not in details_text
    assert TOKEN not in details_text


# --- 8. a lane raising BaseException cancels and finishes its sibling --------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_base_exception_lane_cancels_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from graphiti_core.search import search_utils

    from tests.test_cf175_concurrent_lanes import _lane_wrapper

    class _Boom(BaseException):
        pass

    wrapper = _lane_wrapper(monkeypatch)
    sibling_finished = asyncio.Event()

    async def _bm25(driver, query, filters, group_ids, limit):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            sibling_finished.set()
            raise
        return []

    async def _boom_cosine(driver, vector, filters, group_ids, limit):
        raise _Boom("neo4j down")

    monkeypatch.setattr(search_utils, "node_fulltext_search", _bm25)
    monkeypatch.setattr(search_utils, "node_similarity_search", _boom_cosine)

    with pytest.raises(_Boom):
        await wrapper.search_ranked_by_method(
            "q", methods=["bm25", "cosine_similarity"], num_results=5
        )
    assert sibling_finished.is_set(), "sibling lane was not cancelled and finished"
