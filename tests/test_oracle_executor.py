"""Tests for the bounded, deterministic OracleExecutor (R4)."""

from __future__ import annotations

import asyncio

import pytest

from menhir.domain.oracles import CandidateMemory, OracleResult, QueryContext
from menhir.services.oracle_executor import OracleExecutor


class _ScoreOracle:
    """A deterministic oracle scoring by a metadata key."""

    def __init__(self, name: str, key: str) -> None:
        self.name = name
        self.key = key

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        return OracleResult(oracle=self.name, probability=float(candidate.metadata.get(self.key, 0.0)))


class _SlowOracle:
    name = "slow"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        import time
        time.sleep(0.5)
        return OracleResult(oracle=self.name, probability=1.0)


class _BoomOracle:
    name = "boom"

    def evaluate(self, query: QueryContext, candidate: CandidateMemory) -> OracleResult:
        raise RuntimeError("kaboom")


def _candidates() -> list[CandidateMemory]:
    return [
        CandidateMemory(id="b", content="x", metadata={"rel": 0.2}),
        CandidateMemory(id="a", content="x", metadata={"rel": 0.9}),
        CandidateMemory(id="c", content="x", metadata={"rel": 0.5}),
    ]


def test_executor_requires_oracles() -> None:
    with pytest.raises(ValueError):
        OracleExecutor([])


@pytest.mark.asyncio
async def test_deterministic_grouping_and_order() -> None:
    ex = OracleExecutor([_ScoreOracle("rel", "rel"), _ScoreOracle("dup", "rel")])
    q = QueryContext(text="t")
    cands = _candidates()
    out1 = await ex.evaluate(q, cands)
    out2 = await ex.evaluate(q, list(reversed(cands)))
    # candidate iteration order is sorted + stable regardless of input order
    assert list(out1) == ["a", "b", "c"] == list(out2)
    # per-candidate oracle order follows executor priority (rel before dup)
    assert [r.oracle for r in out1["a"]] == ["rel", "dup"]
    assert out1 == out2


@pytest.mark.asyncio
async def test_empty_candidates_returns_empty() -> None:
    ex = OracleExecutor([_ScoreOracle("rel", "rel")])
    assert await ex.evaluate(QueryContext(text="t"), []) == {}


@pytest.mark.asyncio
async def test_timeout_degrades_to_neutral() -> None:
    ex = OracleExecutor([_SlowOracle()], per_oracle_timeout_s=0.05)
    out = await ex.evaluate(QueryContext(text="t"), [CandidateMemory(id="m", content="x")])
    r = out["m"][0]
    assert r.note == "timeout" and r.confidence == 0.0


@pytest.mark.asyncio
async def test_failing_oracle_degrades_to_neutral_not_crash() -> None:
    ex = OracleExecutor([_BoomOracle()])
    out = await ex.evaluate(QueryContext(text="t"), [CandidateMemory(id="m", content="x")])
    assert out["m"][0].note.startswith("error:")


@pytest.mark.asyncio
async def test_concurrency_bound_is_respected() -> None:
    """A semaphore of 2 must never allow >2 concurrent oracle evaluations."""
    active = 0
    peak = 0

    class _Tracking:
        name = "track"
        def evaluate(self, query, candidate):  # noqa: ANN001
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            import time
            time.sleep(0.02)
            active -= 1
            return OracleResult(oracle=self.name, probability=0.5)

    ex = OracleExecutor([_Tracking()], max_concurrency=2)
    cands = [CandidateMemory(id=str(i), content="x") for i in range(8)]
    await ex.evaluate(QueryContext(text="t"), cands)
    assert peak <= 2


@pytest.mark.asyncio
async def test_prefetch_seam_enriches_candidates() -> None:
    async def prefetch(query, candidates):  # noqa: ANN001
        return [CandidateMemory(id=c.id, content=c.content, metadata={"rel": 1.0}) for c in candidates]

    ex = OracleExecutor([_ScoreOracle("rel", "rel")], prefetch=prefetch)
    out = await ex.evaluate(QueryContext(text="t"), [CandidateMemory(id="m", content="x", metadata={"rel": 0.0})])
    assert out["m"][0].probability == 1.0   # prefetch overrode the metadata


class _Batch:
    name = "batch"
    source_family = "rerank"

    def __init__(self, output):
        self.calls = []
        self.output = output

    async def evaluate_batch(self, query, candidates):
        self.calls.append([candidate.id for candidate in candidates])
        return self.output


@pytest.mark.asyncio
async def test_bad_batch_rows_fail_individually_and_missing_rows_keep_family():
    batch = _Batch({"a": None, "b": OracleResult("batch", 0.7)})
    engine = OracleExecutor([_ScoreOracle("rel", "rel")], batch_oracles=[batch])
    grouped = await engine.evaluate(QueryContext("t"), _candidates())
    assert grouped["a"][-1].failed and grouped["a"][-1].confidence == 0
    assert grouped["b"][-1].probability == 0.7
    assert not grouped["c"][-1].failed and grouped["c"][-1].source_family == "rerank"


@pytest.mark.asyncio
async def test_duplicate_inputs_are_not_double_scored_and_empty_prefetch_skips_batch():
    batch = _Batch(None)
    candidates = [CandidateMemory("m", "one", {"rel": 0.7}), CandidateMemory("m", "two", {"rel": 0.1})]
    engine = OracleExecutor([_ScoreOracle("rel", "rel")], batch_oracles=[batch])
    grouped = await engine.evaluate(QueryContext("t"), candidates)
    assert batch.calls == [["m"]]
    assert [item.probability for item in grouped["m"]] == [0.7, 0.5]
    assert grouped["m"][-1].failed

    async def empty(*_args):
        return []

    engine = OracleExecutor([_ScoreOracle("rel", "rel")], batch_oracles=[batch], prefetch=empty)
    assert await engine.evaluate(QueryContext("t"), candidates) == {}
    assert batch.calls == [["m"]]


@pytest.mark.parametrize("kwargs", [
    {"max_concurrency": 0},
    {"batch_timeout_s": float("nan")},
    {"per_oracle_timeout_s": float("inf")},
    {"per_oracle_timeout_s": -1},
])
def test_executor_rejects_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        OracleExecutor([_ScoreOracle("rel", "rel")], **kwargs)


def test_executor_rejects_duplicate_names_and_snapshots_oracle_list():
    oracles = [_ScoreOracle("rel", "rel")]
    with pytest.raises(ValueError, match="unique"):
        OracleExecutor([*oracles, *oracles])
    engine = OracleExecutor(oracles)
    oracles.clear()
    assert len(engine.oracles) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [None, OracleResult("wrong-name", 0.5)])
async def test_single_oracle_bad_result_is_failed_missing(returned):
    class Broken:
        name = "broken"
        source_family = "temporal"

        def evaluate(self, query, candidate):
            return returned

    found = await OracleExecutor([Broken()]).evaluate(QueryContext("t"), [CandidateMemory("m", "x")])
    [result] = found["m"]
    assert result.failed
    assert result.oracle == "broken"
    assert result.confidence == 0.0
    assert result.source_family == "temporal"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_worker_credit_survives_timeout_or_cancel_across_executors(monkeypatch, cancel_waiter):
    import threading
    from menhir.services import oracle_executor

    assert oracle_executor._SYNC_WORKER_LIMIT == 16
    monkeypatch.setattr(oracle_executor, "_SYNC_WORKER_LIMIT", 1)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    calls = []

    class SlowExtension:
        name = "plugin"

        def evaluate(self, query, candidate):
            calls.append(candidate.id)
            loop.call_soon_threadsafe(started.set)
            if candidate.id == "first":
                assert release.wait(3)
            return OracleResult(self.name, 0.7)

    slow = SlowExtension()
    task = asyncio.create_task(OracleExecutor(
        [slow], per_oracle_timeout_s=0.5 if cancel_waiter else 0.05,
    ).evaluate(QueryContext("t"), [CandidateMemory("first", "data")]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if cancel_waiter:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert (await task)["first"][0].failed

        other = OracleExecutor([slow], per_oracle_timeout_s=0.02)
        result = await other.evaluate(QueryContext("t"), [CandidateMemory("excluded", "data")])
        assert result["excluded"][0].failed and calls == ["first"]
    finally:
        release.set()

    recovered = OracleExecutor([slow], per_oracle_timeout_s=1)
    result = await recovered.evaluate(QueryContext("t"), [CandidateMemory("after", "data")])
    assert result["after"][0].probability == 0.7 and calls == ["first", "after"]


@pytest.mark.asyncio
async def test_extension_nested_snapshots_are_isolated_from_producer_and_peers():
    import threading

    updated = threading.Event()

    class Writer:
        name = "writer"

        def evaluate(self, query, candidate):
            nested = candidate.metadata["nested"]
            assert isinstance(nested, dict) and isinstance(nested["items"], list)
            nested["items"].clear()
            updated.set()
            return OracleResult(self.name, 1.0)

    class Reader:
        name = "reader"

        def evaluate(self, query, candidate):
            assert updated.wait(2)
            return OracleResult(self.name, len(candidate.metadata["nested"]["items"]))

    data = {"nested": {"items": ["original"]}}
    original = CandidateMemory("m", "data", data)
    data["nested"]["items"].append("producer mutation")
    results = await OracleExecutor([Writer(), Reader()]).evaluate(QueryContext("q"), [original])
    assert [r.probability for r in results["m"]] == [1.0, 1.0]
    assert original.metadata["nested"]["items"] == ["original"]


@pytest.mark.asyncio
async def test_known_default_oracles_inline_but_custom_semantic_scorer_runs_on_worker():
    import threading
    from menhir.services.retrieval_oracles import SemanticOracle, default_oracles

    caller = threading.get_ident()

    class CustomScorer:
        def similarity(self, query_text, candidate_text):
            assert threading.get_ident() != caller
            return 0.65

    query = QueryContext("a query")
    candidate = CandidateMemory("m", "a candidate")
    result = await OracleExecutor(default_oracles()).evaluate(query, [candidate])
    assert all(not row.failed for row in result["m"])
    result = await OracleExecutor([SemanticOracle(CustomScorer())]).evaluate(query, [candidate])
    assert result["m"][0].probability == 0.65
