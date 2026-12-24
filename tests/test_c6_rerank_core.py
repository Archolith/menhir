"""S3.2.2 (C6) cross-encoder rerank fixes: F01-F08, F10, F11. Fakes only; no model, no network."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest

from menhir.domain.oracles import CandidateMemory, OracleResult, OracleTarget, QueryContext
from menhir.services import cross_encoder_rerank as cer
from menhir.services.rerank_oracle import (
    CrossEncoderRerankOracle,
    PrecomputedBatchOracle,
    RerankFailed,
    logits_of,
)
from tests.test_recall_cross_encoder_rerank import _recall

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(cer, "_CACHE", {})
    monkeypatch.setattr(cer, "_warned", set())
    monkeypatch.setattr(cer, "_fetch_retries", {})


class _Enc:
    def __init__(self, n):
        self.ids, self.attention_mask, self.type_ids = list(range(1, n + 1)), [1] * n, [0] * n


def _rows(*pairs):
    return [SimpleNamespace(uuid=u, name=n, content=n) for u, n in pairs]


# --- F01 ---

def test_logits_of_is_none_when_nothing_finite():
    assert logits_of({}) is None
    assert logits_of({"a": OracleResult.neutral("x")}) is None
    assert logits_of({"a": _rerank_result(float("nan"))}) is None
    assert logits_of({"a": replace(_rerank_result(1.5), target=OracleTarget.SCOPE)}) is None
    assert logits_of({"a": _rerank_result(1.5)}) == {"a": 1.5}


@pytest.mark.asyncio
async def test_all_nan_rerank_falls_back_to_the_floor_without_cap(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    class NanScorer:
        label, device = "fake", "cpu"

        def score(self, query, passages):
            return [float("nan")] * len(passages)

    monkeypatch.setattr(cer, "load_reranker", lambda d, dev: NanScorer())
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter)
    assert [r.uuid for r in res.results] == ["entity-1", "entity-2"]  # the floor, entity-3 cut
    assert "no finite logits" in (res.note or "")
    assert "capped" not in (res.note or "")


@pytest.mark.asyncio
async def test_all_finite_but_ineligible_rerank_keeps_floor(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch,
):
    async def score_batch(self, query, candidates):
        ineligible = replace(_rerank_result(6.0), target=OracleTarget.SCOPE)
        return {candidate.id: ineligible for candidate in candidates}, None

    monkeypatch.setattr(CrossEncoderRerankOracle, "score_batch", score_batch)
    res = await _recall(stub_graphiti_client, stub_memory_graph_adapter)
    assert [memory.uuid for memory in res.results] == ["entity-1", "entity-2"]
    assert "RRF floor applied" in (res.note or "")
    assert "capped" not in (res.note or "")


@pytest.mark.asyncio
async def test_top_n_zero_scores_nothing_so_logits_of_is_none():
    # RetrievalTuningConfig already rejects rerank_top_n < 1; the oracle contract still must not
    # report an empty-but-present logit map.
    oracle = CrossEncoderRerankOracle(model_dir="m", device="cpu", top_n=0, loader=lambda d, dev: pytest.fail())
    results, note = await oracle.score_batch(
        QueryContext(text="q"), [CandidateMemory(id="a", content="x", metadata={})])
    assert note is None and logits_of(results) is None


# --- F02 ---

def test_blank_model_dir_is_unset_everywhere(monkeypatch):
    with pytest.raises(cer.RerankUnavailable, match="not set"):
        cer.load_reranker("   ", "cpu")
    loaded = []
    monkeypatch.setattr(cer, "load_reranker", lambda d, dev: loaded.append(d))
    assert cer.preload_for_settings(SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir="  ", recall_rerank_device="cpu")) is None
    cer.preload_for_settings(SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir=" /m ", recall_rerank_device="cpu"))
    assert loaded == ["/m"]
    target = SimpleNamespace(rerank_model_dir="")
    settings = SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir="  ", recall_rerank_auto_download=False)
    assert cer.start_model_fetch(settings, target) is None  # blank is unset: auto download decides


# --- F03 ---

@pytest.mark.asyncio
async def test_slot_is_taken_on_the_loop_before_a_thread_is_spent(monkeypatch):
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    to_thread_calls = []
    real = asyncio.to_thread

    class Scorer:
        def score(self, query, passages):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return [0.0] * len(passages)

    async def counting(fn, *a, **kw):
        to_thread_calls.append(fn)
        return await real(fn, *a, **kw)

    monkeypatch.setattr(asyncio, "to_thread", counting)
    kw = {"top_n": 5, "model_dir": "m", "device": "cpu", "loader": lambda d, dev: Scorer()}
    first = asyncio.create_task(cer.rerank_scores("q", _rows(("a", "A")), {}, **kw))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(cer.rerank_scores("q", _rows(("b", "B")), {}, **kw))
    await asyncio.sleep(0.1)
    assert len(to_thread_calls) == 1  # the waiting recall holds no executor thread
    release.set()
    assert (await first)[0] == {"a": 0.0}
    assert (await second)[0] == {"b": 0.0}
    assert len(to_thread_calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("end_wait", ["timeout", "cancel"])
async def test_scoring_slot_outlives_abandoned_waiter(end_wait):
    entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    calls = []

    class Scorer:
        def score(self, query, passages):
            calls.append(query)
            if query == "first":
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                raise RuntimeError("late failure after caller left")
            return [1.0]

    async def score(query, budget=None):
        return await cer.rerank_scores(
            query, _rows(("a", "A")), {}, top_n=1, model_dir="m", device="cpu",
            loader=lambda *_: Scorer(), timeout_s=budget,
        )

    first = asyncio.create_task(score("first", 0.25 if end_wait == "timeout" else None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if end_wait == "cancel":
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            result, note = await first
            assert result is None and "timed out" in note

        # While the first worker is still alive the next request must time out
        # in the queue, never submit another scoring job, and not run later.
        result, note = await score("queued", 0.05)
        assert result is None and "timed out" in note
        assert calls == ["first"]
    finally:
        release.set()
    assert await asyncio.wait_for(score("after"), 2) == ({"a": 1.0}, None)
    assert calls == ["first", "after"]


# --- F04 ---

def _fake_ort(monkeypatch, tmp_path, active):
    model, tok = b"pinned onnx", b'{"t": 1}'
    (tmp_path / "model.onnx").write_bytes(model)
    (tmp_path / "tokenizer.json").write_bytes(tok)
    key = hashlib.sha256(model).hexdigest()
    monkeypatch.setattr(cer, "PINNED_MODELS", {key: "fake"})
    monkeypatch.setattr(cer, "PINNED_TOKENIZERS", {key: hashlib.sha256(tok).hexdigest()})

    class Session:
        def __init__(self, *a, **k):
            pass

        def get_providers(self):
            return active

        def get_inputs(self):
            return [SimpleNamespace(name="input_ids")]

    ort = SimpleNamespace(
        SessionOptions=lambda: SimpleNamespace(), InferenceSession=Session,
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"])

    class Tok:
        @classmethod
        def from_str(cls, text):
            return cls()

        def enable_truncation(self, *a, **k):
            pass

        def no_padding(self):
            pass

    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(Tokenizer=Tok))


def test_cuda_requested_but_session_on_cpu_raises_and_is_not_cached(monkeypatch, tmp_path):
    _fake_ort(monkeypatch, tmp_path, ["CPUExecutionProvider"])
    with pytest.raises(cer.RerankUnavailable, match="cuda never falls back"):
        cer.load_reranker(str(tmp_path), "cuda")
    assert cer._CACHE == {}


def test_auto_reports_cpu_when_only_cpu_is_active(monkeypatch, tmp_path):
    _fake_ort(monkeypatch, tmp_path, ["CPUExecutionProvider"])
    assert cer.load_reranker(str(tmp_path), "auto").device == "cpu"


def test_cuda_active_is_reported_as_cuda(monkeypatch, tmp_path):
    _fake_ort(monkeypatch, tmp_path, ["CUDAExecutionProvider", "CPUExecutionProvider"])
    assert cer.load_reranker(str(tmp_path), "cuda").device == "cuda"


# --- F05 ---

@pytest.mark.asyncio
async def test_logit_count_mismatch_degrades():
    class Short:
        def score(self, q, p):
            return [1.0]

    out, note = await cer.rerank_scores(
        "q", _rows(("a", "A"), ("b", "B")), {}, top_n=5, model_dir="m", device="cpu",
        loader=lambda d, dev: Short())
    assert out is None and "RRF floor applied" in note


@pytest.mark.asyncio
async def test_non_string_metadata_is_coerced_not_fatal():
    seen = []

    class Scorer:
        def score(self, q, passages):
            seen.extend(passages)
            return [0.5] * len(passages)

    out, note = await cer.rerank_scores(
        "q", _rows(("a", "A")), {"a": {"summary": 42}}, top_n=5, model_dir="m", device="cpu",
        loader=lambda d, dev: Scorer())
    assert note is None and out == {"a": 0.5} and seen == ["A: 42"]


@pytest.mark.asyncio
async def test_unfloatable_logit_degrades():
    class Bad:
        def score(self, q, p):
            return ["x"]

    out, note = await cer.rerank_scores(
        "q", _rows(("a", "A")), {}, top_n=1, model_dir="m", device="cpu", loader=lambda d, dev: Bad())
    assert out is None and note


# --- F06 ---

def test_nan_scores_are_ranked_last_and_final_scores_do_not_rise():
    from dataclasses import dataclass

    @dataclass
    class Item:
        uuid: str
        final_score: float

    items = [Item(u, s) for u, s in (("a", 0.9), ("b", 0.8), ("c", 0.7))]
    out = cer.order_by_rerank(items, {"a": float("nan"), "b": 1.0, "c": -1.0})
    assert [i.uuid for i in out] == ["b", "c", "a"]
    scores = [i.final_score for i in out]
    assert scores == sorted(scores, reverse=True)


# --- F07 ---

def test_query_over_512_tokens_does_not_raise():
    tokenizers = pytest.importorskip("tokenizers")
    from tokenizers import models, pre_tokenizers, processors

    vocab = {"[UNK]": 0, "[CLS]": 1, "[SEP]": 2, "w": 3}
    tok = tokenizers.Tokenizer(models.WordLevel(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.Whitespace()
    tok.post_processor = processors.TemplateProcessing(
        single="[CLS] $A [SEP]", pair="[CLS] $A [SEP] $B:1 [SEP]:1",
        special_tokens=[("[CLS]", 1), ("[SEP]", 2)])
    tok.enable_truncation(cer.MAX_LENGTH, strategy="only_second")
    # the old strategy, kept here to prove the fixture is faithful (tokenizers raises a bare Exception)
    with pytest.raises(Exception, match="Truncation error"):  # noqa: B017
        tok.encode(" ".join(["w"] * 600), "short passage w")
    # What load_reranker now configures:
    tok.enable_truncation(cer.MAX_LENGTH, strategy="longest_first")
    assert len(tok.encode(" ".join(["w"] * 600), "short passage w").ids) <= cer.MAX_LENGTH


def test_load_configures_a_truncation_strategy_that_trims_the_query(monkeypatch, tmp_path):
    _fake_ort(monkeypatch, tmp_path, ["CPUExecutionProvider"])
    calls = []
    tok_cls = sys.modules["tokenizers"].Tokenizer
    monkeypatch.setattr(tok_cls, "enable_truncation", lambda self, n, strategy: calls.append((n, strategy)))
    cer.load_reranker(str(tmp_path), "cpu")
    assert calls == [(cer.MAX_LENGTH, "longest_first")]


# --- F08 ---

def test_transient_boot_failure_is_retried_after_the_backoff(monkeypatch, tmp_path):
    clock = [1000.0]
    monkeypatch.setattr(cer, "_now", lambda: clock[0])
    outcomes = [OSError("offline"), None]
    loaded = []

    def fetch(**kw):
        if outcomes[0] is not None:
            raise cer.RerankUnavailable("could not download")
        return str(tmp_path)

    monkeypatch.setattr(cer, "fetch_pinned_model", lambda **kw: fetch(**kw))
    monkeypatch.setattr(cer, "load_reranker", lambda d, dev: loaded.append(d) or SimpleNamespace(device="cuda"))
    settings = SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir="", recall_rerank_auto_download=True,
        recall_rerank_device="auto")
    target = SimpleNamespace(rerank_model_dir="")
    cer.start_model_fetch(settings, target).join(10)
    assert target.rerank_model_dir == ""
    assert cer.retry_model_fetch_if_due(target) is False  # backoff has not passed
    clock[0] += cer.FETCH_RETRY_BACKOFF_S + 1
    outcomes[0] = None
    assert cer.retry_model_fetch_if_due(target) is True
    thread = cer._fetch_thread
    if thread is not None:
        thread.join(10)
    assert target.rerank_model_dir == str(tmp_path)
    assert cer.retry_model_fetch_if_due(target) is False  # nothing left to retry


def test_pin_failure_is_not_retried(monkeypatch):
    monkeypatch.setattr(cer, "_now", lambda: 0.0)

    def fetch(**kw):
        raise cer.RerankDigestMismatch("bad")

    monkeypatch.setattr(cer, "fetch_pinned_model", fetch)
    settings = SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir="", recall_rerank_auto_download=True)
    target = SimpleNamespace(rerank_model_dir="")
    cer.start_model_fetch(settings, target).join(10)
    assert cer._fetch_retries == {}


def test_ready_log_names_the_scorer_device_not_auto(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(cer, "fetch_pinned_model", lambda **kw: str(tmp_path))
    monkeypatch.setattr(cer, "load_reranker", lambda d, dev: SimpleNamespace(device="cpu"))
    settings = SimpleNamespace(
        recall_rerank_enabled=True, recall_rerank_model_dir="", recall_rerank_auto_download=True,
        recall_rerank_device="auto")
    with caplog.at_level(logging.INFO, logger=cer.__name__):
        cer.start_model_fetch(settings, SimpleNamespace(rerank_model_dir="")).join(10)
    ready = [r.getMessage() for r in caplog.records if "rerank ready" in r.getMessage()]
    assert ready and " on cpu," in ready[0] and "auto" not in ready[0]


# --- F10 ---

def test_candidate_text_does_not_repeat_identical_name_and_body():
    assert cer.candidate_text("likes tea", None, "likes tea") == "likes tea"
    assert cer.candidate_text("a", "b", None) == "a: b"


@pytest.mark.asyncio
async def test_slow_rerank_times_out_and_degrades():
    class Slow:
        def score(self, q, p):
            threading.Event().wait(0.5)
            return [0.0] * len(p)

    out, note = await cer.rerank_scores(
        "q", _rows(("a", "A")), {}, top_n=1, model_dir="m", device="cpu",
        loader=lambda d, dev: Slow(), timeout_s=0.05)
    assert out is None and "timed out" in note


# --- F11 ---

def _scorer(batches):
    import numpy as np

    class Session:
        def run(self, _out, feed):
            ids = feed["input_ids"]
            batches.append(len(ids))
            # logit = first non-pad length of the row, so each passage has a distinct, checkable value
            return [np.array([[float((row > 0).sum())] for row in ids])]

    class Tok:
        def encode(self, query, passage):
            return _Enc(int(passage))

    return cer.OnnxCrossEncoder(
        session=Session(), tokenizer=Tok(), input_names=frozenset({"input_ids"}), label="t", device="cpu")


def test_multi_batch_scoring_keeps_passage_order():
    batches = []
    lengths = [(i * 7) % 40 + 1 for i in range(40)]  # unsorted, with repeats
    out = _scorer(batches)._score("q", [str(n) for n in lengths])
    assert out == [float(n) for n in lengths]
    assert batches == [16, 16, 8]


@pytest.mark.asyncio
async def test_oracle_evaluate_batch_and_failure():
    class Scorer:
        def score(self, q, passages):
            return [float(len(p)) for p in passages]

    cands = [CandidateMemory(id="a", content="x", metadata={"name": "n", "summary": "s"}),
             CandidateMemory(id="b", content="y", metadata={"name": "n", "summary": "ss"})]
    oracle = CrossEncoderRerankOracle(model_dir="m", device="cpu", top_n=1, loader=lambda d, dev: Scorer())
    results = await oracle.evaluate_batch(QueryContext(text="q"), cands)
    assert results["a"].log_odds == 4.0 and results["b"].log_odds is None  # b is past top_n

    def broken(d, dev):
        raise cer.RerankUnavailable("nope")

    bad = CrossEncoderRerankOracle(model_dir="m", device="cpu", top_n=1, loader=broken)
    with pytest.raises(RerankFailed):
        await bad.evaluate_batch(QueryContext(text="q"), cands)


@pytest.mark.asyncio
async def test_precomputed_oracle_replays_only_requested_ids():
    r = OracleResult.neutral("x")
    oracle = PrecomputedBatchOracle("rerank", {"a": r, "b": r})
    got = await oracle.evaluate_batch(
        QueryContext(text="q"),
        [CandidateMemory(id="a", content="", metadata={}), CandidateMemory(id="z", content="", metadata={})])
    assert list(got) == ["a"] and oracle.name == "rerank"


# --- review round 1: F06 through the real oracle_combined frontier path ---

def _frontier_scored(uuid, final, content):
    from menhir.domain.recall import ScoredMemory
    from menhir.domain.retrieval_tuning import RetrievalScoreKind
    from menhir.domain.retrieval_trace_models import RelevanceBreakdown

    bd = RelevanceBreakdown(
        semantic_similarity=0.5, adjacency_bonus=0.0, recency_bonus=0.0, prominence_bonus=0.0,
        conflict_bonus=0.0, type_boost=1.0, preset="default", alpha=1.0, beta=0.0, gamma=0.0, delta=0.0,
    )
    return ScoredMemory(
        uuid=uuid, name=uuid, content=content, scope="PERSISTENT", memory_type="SEMANTIC",
        final_score=final, breakdown=bd, retrieval_score=final,
        retrieval_score_kind=RetrievalScoreKind.SOURCE_PRIOR,
    )


def _rerank_result(logit):
    import math

    from menhir.domain.oracles import OraclePolarity, OracleTarget
    from menhir.services.rerank_oracle import RERANK_ORACLE_NAME, RERANK_SOURCE_FAMILY

    return OracleResult(
        oracle=RERANK_ORACLE_NAME, probability=0.5 if not math.isfinite(logit) else 1 / (1 + math.exp(-logit)),
        polarity=OraclePolarity.SUPPORT, target=OracleTarget.RELEVANCE,
        source_family=RERANK_SOURCE_FAMILY, log_odds=logit,
    )


async def _combined(scored, logits):
    from menhir.domain.retrieval_tuning import RetrievalTuningConfig
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    recall = RecallService(graphiti_client=SimpleNamespace(), graph_adapter=SimpleNamespace(),
                           scoring_service=ScoringService(), read_only=True)
    tuning = RetrievalTuningConfig(enable_assertion_shadow=False)
    # Direct frontier tests bypass graph hydration; stamp the requested tenant on these rows.
    metadata = {row.uuid: {"namespace": "tenant"} for row in scored}
    out = await recall._apply_frontier(
        "which memory is relevant", "tenant", scored, metadata, tuning,
        rerank_results={k: v if isinstance(v, OracleResult) else _rerank_result(v) for k, v in logits.items()},
    )
    return out[0] if isinstance(out, tuple) else out


@pytest.mark.asyncio
async def test_oracle_combined_final_score_never_rises_and_dedup_keeps_the_higher_ranked():
    from menhir.services.context_builder import _deduplicate

    scored = [
        _frontier_scored("high_final_low_rerank", 0.9, "the deploy key rotates every ninety days on the vps host"),
        _frontier_scored("low_final_high_rerank", 0.3, "the deploy key rotates every ninety days on the vps hosts"),
        _frontier_scored("other", 0.5, "completely unrelated lunch menu"),
    ]
    out = await _combined(scored, {"high_final_low_rerank": -6.0, "low_final_high_rerank": 6.0, "other": 0.0})
    ids = [m.uuid for m in out]
    assert ids.index("low_final_high_rerank") < ids.index("high_final_low_rerank")
    finals = [m.final_score for m in out]
    assert finals == sorted(finals, reverse=True)
    kept = {m.uuid for m in _deduplicate(out)}
    assert "low_final_high_rerank" in kept and "high_final_low_rerank" not in kept


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
async def test_oracle_combined_non_finite_logit_is_unscored_not_fatal(bad):
    import math

    scored = [
        _frontier_scored("bad", 0.9, "alpha beta gamma"),
        _frontier_scored("good", 0.4, "delta epsilon zeta"),
    ]
    out = await _combined(scored, {"bad": bad, "good": 1.0})
    assert [m.uuid for m in out] == ["good", "bad"]
    assert all(math.isfinite(m.final_score) for m in out)


@pytest.mark.asyncio
async def test_oracle_combined_ineligible_finite_logit_stays_in_the_tail():
    scored = [
        _frontier_scored("not-relevance", 0.9, "alpha beta gamma"),
        _frontier_scored("relevance", 0.4, "delta epsilon zeta"),
    ]
    ineligible = replace(_rerank_result(6.0), target=OracleTarget.SCOPE)
    out = await _combined(scored, {"not-relevance": ineligible, "relevance": -1.0})
    assert [memory.uuid for memory in out] == ["relevance", "not-relevance"]
    assert out[0].final_score >= out[1].final_score
