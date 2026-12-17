"""Synthetic end-to-end entity search and recall fallback contracts (S3 C2)."""

from __future__ import annotations

import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from graphiti_core.search import search_utils

from menhir.domain.retrieval_trace_models import FacetShadowRow, FacetShadowTrace
from menhir.domain.retrieval_tuning import CandidateSource, KeywordOnlyEntityHits, RetrievalTuningConfig
from menhir.infrastructure.circuit_breaker import CircuitOpenError, breaker_origin
from menhir.infrastructure.embedding_cache import EmbeddingCache
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MigrationBudget,
    ReplayBudgetExhausted,
    ReplayContext,
    ReplayMiss,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import text_sha256
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService
from tests.test_source_memory_lane import _meta

pytestmark = pytest.mark.unit


def _node(uuid, labels=None):
    return SimpleNamespace(uuid=uuid, name="unchecked discovery name", labels=labels)


def _rows(nodes, scores=None):
    return SimpleNamespace(
        nodes=nodes, node_reranker_scores=[0.9] * len(nodes) if scores is None else scores,
    )


def _wrapper(*, rows=None, admitted=(), cache=None, embedder=None):
    admission = [
        {"uuid": uuid, "name": f"verified {uuid}", "valid_at": None} for uuid in admitted
    ]
    driver = SimpleNamespace(execute_query=AsyncMock(return_value=(admission, None, None)))
    native = SimpleNamespace(driver=driver, search_=AsyncMock(return_value=rows))
    return GraphitiClient(client=native, embedder_ref=embedder, embedding_cache=cache)


@pytest.mark.parametrize(("limit", "nodes", "admitted", "expected"), [
    (2, [_node("a"), _node("b"), _node("c")], ["a", "b", "c"], 2),
    (4, [_node("a"), _node("a"), _node(""), _node("episode", ["Episodic"])], ["a"], 1),
    (2, [_node("a"), _node("a"), _node("self")], ["a"], -1),
    (2, [_node("a"), _node(None), _node("episode", ["Episodic"])], ["a"], -1),
    (2, [_node("a"), _node("self"), _node("b")], ["a", "b"], 2),
])
async def test_cosine_count_keeps_verified_distinct_entities_and_caps_or_reports_unknown(
    limit, nodes, admitted, expected,
):
    client = _wrapper(rows=_rows(nodes), admitted=admitted)
    count = await client.count_similar_by_cosine(
        "fixture", limit=limit, min_cosine=0.62, exclude_uuid="self", group_ids=["named"],
    )
    assert count == expected
    config = client.client.search_.await_args.args[1]
    assert config.limit == limit + 1
    assert [method.value for method in config.node_config.search_methods] == ["cosine_similarity"]
    assert config.node_config.sim_min_score == 0.62
    assert client.client.driver.execute_query.await_args.kwargs["tenant_namespaces"] == ["named"]


async def test_cosine_count_decoder_failure_is_unavailable_without_lexical_retry():
    client = _wrapper(rows=_rows(None, scores=[]))
    assert await client.count_similar_by_cosine("fixture", min_cosine=0.6, exclude_uuid="self") == -1
    client.client.search_.assert_awaited_once()
    client.client.driver.execute_query.assert_not_awaited()


@pytest.mark.parametrize("error", [
    RuntimeError("Vector dimension mismatch"),
    RuntimeError("The supplied vectors do not have the same number of dimensions"),
])
async def test_explicit_keyword_retry_keeps_scope_limit_and_verified_names(error):
    client = _wrapper(admitted=["entity", "episode"])
    native = client.client.search_
    native.side_effect = [error, _rows([_node("episode", ["Episodic"]), _node("entity")])]
    hits = await client.search_scored("fixture", group_ids=[""], num_results=3)
    assert isinstance(hits, KeywordOnlyEntityHits)
    assert hits == [("entity", "verified entity", 0.9)]
    passes = [([method.value for method in c.args[1].node_config.search_methods], c.args[1].limit, c.kwargs) for c in native.await_args_list]
    assert passes == [
        (["bm25", "cosine_similarity"], 3, {"group_ids": [""]}),
        (["bm25"], 3, {"group_ids": [""]}),
    ]
    assert client.client.driver.execute_query.await_args.kwargs["uuids"] == ["entity"]


async def test_fused_rows_ignore_duplicate_and_malformed_scores_and_log_length_mismatch(caplog):
    client = _wrapper(
        rows=_rows(
            [_node(uid) for uid in ["b", "b", "nan", "inf", "bad", "a", "unpaired"]],
            [0.92, 0.8, float("nan"), float("inf"), "malformed", 0.75],
        ),
        admitted=["a", "b", "nan", "inf", "bad", "unpaired"],
    )
    hits = await client.search_scored("fixture", num_results=1)
    assert hits == [("b", "verified b", 0.92)]
    assert client.client.driver.execute_query.await_args.kwargs["uuids"] == ["b", "a"]
    assert "misaligned node and score counts" in caplog.text
    assert "skipped malformed result" in caplog.text


async def test_ranked_lanes_dedup_fetches_and_rank_rows_then_truncate_after_admission(monkeypatch):
    client = _wrapper(admitted=["a", "b", "c"])
    bm25 = AsyncMock(return_value=[_node(uid) for uid in ["withheld", "a", "a", "b", "c"]])
    cosine = AsyncMock(return_value=[_node(uid) for uid in ["c", "a", "b"]])
    monkeypatch.setattr(search_utils, "node_fulltext_search", bm25)
    monkeypatch.setattr(search_utils, "node_similarity_search", cosine)
    client.embed_query = AsyncMock(return_value=[1.0, 2.0])
    got = await client.search_ranked_by_method(
        "fixture", methods=["cosine_similarity", "bm25", "cosine_similarity", "bm25"],
        num_results=2, group_ids=[""],
    )
    assert list(got) == ["cosine_similarity", "bm25"]
    assert got == {
        "cosine_similarity": [("c", "verified c"), ("a", "verified a")],
        "bm25": [("a", "verified a"), ("b", "verified b")],
    }
    for search in (bm25, cosine):
        search.assert_awaited_once()
        assert search.await_args.args[-2:] == ([""], 4)
    client.embed_query.assert_awaited_once()


async def test_duplicate_methods_cannot_mask_total_lane_failure(monkeypatch):
    client = _wrapper()
    bm25 = AsyncMock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(search_utils, "node_fulltext_search", bm25)
    with pytest.raises(RuntimeError, match="all requested Graphiti search lanes failed"):
        await client.search_ranked_by_method("fixture", methods=["bm25", "bm25"])
    bm25.assert_awaited_once()


async def test_isolated_falkor_cosine_failure_marks_lexical_hits_and_does_not_double_score(monkeypatch):
    client = _wrapper(admitted=["a", "b"])
    client.client.search_.side_effect = ValueError("failed fused search")
    client.embed_query = AsyncMock(return_value=[1.0, 2.0])
    monkeypatch.setattr(
        search_utils, "node_fulltext_search",
        AsyncMock(return_value=[_node("a"), _node("a"), _node("b")]),
    )
    monkeypatch.setattr(
        search_utils, "node_similarity_search", AsyncMock(side_effect=RuntimeError("Vector dimension mismatch")),
    )
    hits = await client.search_scored("fixture")
    assert isinstance(hits, KeywordOnlyEntityHits)
    assert hits == [("a", "verified a", 1.0), ("b", "verified b", 0.5)]


@pytest.mark.parametrize("cause_mode", ["explicit", "implicit"])
@pytest.mark.parametrize("error_kind", ["timeout", "non_tripping_http", "refusal"])
async def test_wrapped_own_embedding_outage_uses_one_lexical_retry_without_retrying_embed(
    cause_mode, error_kind, caplog,
):
    client = _wrapper(admitted=["a"])
    calls = []
    async def embed():
        if error_kind == "timeout":
            raise TimeoutError("provider timeout")
        if error_kind == "non_tripping_http":
            request = httpx.Request("POST", "https://fixture.invalid")
            raise httpx.HTTPStatusError(
                "provider refused", request=request, response=httpx.Response(403, request=request),
            )
        raise CircuitOpenError("refusal", snapshot={"name": client.embed_breaker.name, "reason": "open"})

    async def upstream_search(_query, config, **_kwargs):
        calls.append([method.value for method in config.node_config.search_methods])
        if len(config.node_config.search_methods) == 1:
            return _rows([_node("a")])
        try:
            await client.embed_breaker.call(embed)
        except Exception as exc:
            if cause_mode == "explicit":
                raise RuntimeError("adapter wrapper") from exc
            wrapped = RuntimeError("implicit adapter wrapper")
            assert breaker_origin(wrapped) is None
            raise wrapped

    client.client.search_.side_effect = upstream_search
    hits = await client.search_scored("fixture")
    assert isinstance(hits, KeywordOnlyEntityHits)
    assert hits == [("a", "verified a", 0.9)]
    assert calls == [["bm25", "cosine_similarity"], ["bm25"]]
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.parametrize("foreign", [True, False])
async def test_foreign_refusal_and_masked_context_do_not_claim_embedding_is_down(
    foreign, monkeypatch,
):
    client = _wrapper()
    isolated = AsyncMock(return_value={})
    monkeypatch.setattr(client, "search_ranked_by_method", isolated)

    async def fused(*_args, **_kwargs):
        if foreign:
            raise CircuitOpenError("different circuit", snapshot={"name": "reranker:fixture"})
        try:
            async def fail():
                raise TimeoutError("hidden context")
            await client.embed_breaker.call(fail)
        except TimeoutError:
            raise RuntimeError("independent failure") from None

    client.client.search_.side_effect = fused
    result = await client.search_scored("fixture")
    assert result == []
    assert not isinstance(result, KeywordOnlyEntityHits)
    client.client.search_.assert_awaited_once()
    isolated.assert_awaited_once()


async def test_embedding_programming_error_is_logged_and_keeps_keyword_hits(monkeypatch, caplog):
    client = _wrapper(admitted=["a"])
    isolated = AsyncMock(return_value={})
    monkeypatch.setattr(client, "search_ranked_by_method", isolated)
    calls = []

    async def bug():
        raise TypeError("unexpected embedder signature")

    async def search(*_args, **_kwargs):
        calls.append(_args)
        if len(calls) == 1:
            await client.embed_breaker.call(bug)
        return _rows([_node("a")])

    client.client.search_.side_effect = search
    with caplog.at_level("ERROR"):
        result = await client.search_scored("fixture")
    assert isinstance(result, KeywordOnlyEntityHits)
    assert result == [("a", "verified a", 0.9)]
    # One fused attempt, then a BM25-only query: no second embed and no isolated cosine lane.
    assert client.client.search_.await_count == 2
    fallback_config = calls[1][1]
    assert [m.value for m in fallback_config.node_config.search_methods] == ["bm25"]
    isolated.assert_not_awaited()
    assert "after embedder error: TypeError" in caplog.text


def _embedder():
    return SimpleNamespace(
        config=SimpleNamespace(embedding_model="text-embedding-3-small", embedding_dim=2),
        create=AsyncMock(return_value=[3.0, 4.0]),
    )


async def test_direct_embedding_uses_instance_cache_and_reports_its_stats_only():
    cache, other = EmbeddingCache(), EmbeddingCache()
    cache.set("fixture", [1.0, 2.0, 8.0], model="text-embedding-3-small")
    inner = _embedder()
    client = _wrapper(cache=cache, embedder=inner)
    another = _wrapper(cache=other, embedder=_embedder())
    assert await client.embed_query("fixture") == [1.0, 2.0]
    inner.create.assert_not_awaited()
    assert client.embedding_cache_stats() == {"hits": 1, "misses": 0, "size": 1}
    assert another.embedding_cache_stats() == {"hits": 0, "misses": 0, "size": 0}


@pytest.mark.parametrize("migrate", [True, False])
async def test_direct_embedding_serves_held_vector_ahead_of_cache_and_never_pays_for_refused_input(
    migrate,
):
    cached = EmbeddingCache()
    inner = _embedder()
    client = _wrapper(cache=cached, embedder=inner)
    cache_model = inner.config.embedding_model
    cached.set("fixture", [9.0, 9.0], model=cache_model)
    context = (
        ReplayContext(mode=MODE_MIGRATE, budget=MigrationBudget(cap_usd=1e-20))
        if migrate else ReplayContext()
    )
    context.vectors[text_sha256("fixture")] = (cache_model, 2, struct.pack("<2f", 1.0, 2.0))
    with bound_replay_context(context):
        assert await client.embed_query("fixture") == [1.0, 2.0]
        with pytest.raises(ReplayBudgetExhausted if migrate else ReplayMiss):
            await client.embed_query("miss " * 300)
    inner.create.assert_not_awaited()
    assert cached.stats()["hits"] == 0


@pytest.mark.parametrize("case", ["keyword", "keyword_empty", "healthy", "keyword_with_facet"])
async def test_recall_keeps_keyword_candidates_and_note_without_inventing_vector_provenance(
    case, stub_memory_graph_adapter, monkeypatch,
):
    fixture = [] if case == "keyword_empty" else [_node("entity-1")]
    client = _wrapper(rows=_rows(fixture, [0.10] if fixture else []), admitted=["entity-1"])
    if case != "healthy":
        client.client.search_.side_effect = [
            RuntimeError("Vector dimension mismatch"), client.client.search_.return_value,
        ]
    bm25 = AsyncMock(return_value=fixture)
    cosine = AsyncMock(return_value=fixture)
    client.embed_query = AsyncMock(return_value=[1.0, 2.0])
    monkeypatch.setattr(search_utils, "node_fulltext_search", bm25)
    monkeypatch.setattr(search_utils, "node_similarity_search", cosine)

    stub_memory_graph_adapter.candidate_metadata = [_meta("entity-1", "Entity One")]
    service = RecallService(
        graphiti_client=client,
        graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
    )
    facets = case == "keyword_with_facet"
    if facets:
        monkeypatch.setattr(service, "_run_facet_pass", AsyncMock(return_value=FacetShadowTrace(
            pool=1, candidates=1, query_facets=["file=fixture.py"],
            rows=[FacetShadowRow("entity-1", 1, 1.0, {}, [])],
        )))
    result = await service.recall(
        "fixture", trace=True, tuning=RetrievalTuningConfig(
            enable_facet_candidates=facets, facet_weight=0.5,
        ),
    )
    assert result.search_error is None
    assert ("keyword-only" in (result.note or "")) == (case != "healthy")
    if case == "keyword_empty":
        assert not result.results
        cosine.assert_not_awaited()
    elif case == "healthy":
        assert not result.results
        assert result.trace.candidates[0].source == CandidateSource.VECTOR
        cosine.assert_awaited_once()
    else:
        assert [row.uuid for row in result.results] == ["entity-1"]
        (trace_row,) = result.trace.candidates
        assert trace_row.source == CandidateSource.BM25
        assert trace_row.survived_floor and trace_row.cosine_rank is None
        expected_sources = {CandidateSource.BM25}
        if facets:
            expected_sources.add(CandidateSource.FACET)
        assert trace_row.contributing_sources == expected_sources
        cosine.assert_not_awaited()
