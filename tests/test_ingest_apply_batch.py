"""Batched embed requests in ``menhir ingest-apply`` (embeddings stage), offline.

Reuses the in-memory graph and real sqlite journal from the service tests. Pins: one request per
page, the budget journaled before each request and counted in inputs, the per-request caps, the
single-input retry when a request fails, and per-row conditioned writes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore
from menhir.services import ingest_apply as svc
from menhir.services.source_embedding_write import fitted_batch_embedder, openai_embed_texts
from tests.test_ingest_apply_service import (
    MODEL,
    SNAP,
    Embedder,
    FakeRepo,
    _approve,
    _seed,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path: Path) -> IngestApplyRunStore:
    return IngestApplyRunStore(db_path=tmp_path / "journal.db")


class BatchEmbedder:
    def __init__(self, *, fail: int = 0, short: bool = False) -> None:
        self.requests: list[list[str]] = []
        self.fail, self.short = fail, short

    async def __call__(self, texts: list[str]) -> list[list[float] | None]:
        self.requests.append(list(texts))
        if len(self.requests) <= self.fail:
            raise RuntimeError("400 one input is too long")
        vectors: list[list[float] | None] = [[2.0, 0.0] for _ in texts]
        return vectors[:-1] if self.short else vectors


def _apply(
    repo: FakeRepo, store: IngestApplyRunStore, sha: str, batch: BatchEmbedder,
    single: Embedder | None = None, *, max_calls: int = 10_000,
) -> svc.ApplyReport:
    return asyncio.run(
        svc.apply(
            repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["a"], model=MODEL,
            embed=single or Embedder(), embed_batch=batch, max_embed_calls=max_calls,
            owner_token="A",
        )
    )


def test_each_page_goes_out_as_one_request_and_every_row_is_written(store) -> None:
    repo = FakeRepo()
    _seed(repo, svc.PAGE_SIZE + 5)
    batch, single = BatchEmbedder(), Embedder()

    report = _apply(repo, store, _approve(repo, ["a"]), batch, single)

    assert report.state == "APPLIED" and report.written == svc.PAGE_SIZE + 5
    assert [len(r) for r in batch.requests] == [svc.PAGE_SIZE, 5]
    assert single.texts == []
    assert report.embed_calls == svc.PAGE_SIZE + 5  # inputs, not requests
    assert all(e["receipt"] and e["vec"] == [2.0, 0.0] for e in repo.eps.values())


def test_the_budget_cuts_a_request_short_and_is_journaled_before_it(store) -> None:
    repo = FakeRepo()
    _seed(repo, 10)
    sha = _approve(repo, ["a"])
    seen: list[int] = []
    batch = BatchEmbedder()
    inner = batch.__call__

    async def journaled_first(texts: list[str]) -> list[list[float] | None]:
        seen.append(int(store.get(sha)["embed_calls"]))
        return await inner(texts)

    report = asyncio.run(
        svc.apply(
            repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["a"], model=MODEL,
            embed=Embedder(), embed_batch=journaled_first, max_embed_calls=4, owner_token="A",
        )
    )

    assert [len(r) for r in batch.requests] == [4]
    assert seen == [4]  # the spend was on the journal before the request went out
    assert report.state == "INCOMPLETE" and report.stopped == "call_budget"
    assert report.written == 4 and report.remaining == 6


def test_a_failed_request_is_retried_one_input_at_a_time(store) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    batch, single = BatchEmbedder(fail=1), Embedder()

    report = _apply(repo, store, _approve(repo, ["a"]), batch, single)

    assert len(batch.requests) == 1 and len(single.texts) == 3
    assert report.state == "APPLIED" and report.written == 3
    assert report.embed_calls == 6  # three sent in the failed request, three again singly
    assert int(store.get(report.manifest_sha256)["embed_calls"]) == 6


def test_a_short_response_is_a_failed_request_not_a_misaligned_write(store) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    single = Embedder()

    report = _apply(repo, store, _approve(repo, ["a"]), BatchEmbedder(short=True), single)

    assert len(single.texts) == 3 and report.written == 3
    assert all(e["vec"] == [1.0, 0.0] for e in repo.eps.values())  # from the single retries


def test_the_retry_stops_at_the_budget(store) -> None:
    repo = FakeRepo()
    _seed(repo, 5)
    single = Embedder()

    report = _apply(repo, store, _approve(repo, ["a"]), BatchEmbedder(fail=1), single,
                    max_calls=7)

    assert len(single.texts) == 2  # 5 spent on the failed request, 2 left
    assert report.stopped == "call_budget" and report.embed_calls == 7


def test_a_dead_embedder_stops_the_run(store) -> None:
    repo = FakeRepo()
    _seed(repo, 20)

    def down(_n: int, _t: str) -> list[float] | None:
        raise RuntimeError("down")

    report = _apply(repo, store, _approve(repo, ["a"]), BatchEmbedder(fail=99), Embedder(down))

    assert report.stopped == "embedder_failing"
    assert report.failed == svc.MAX_CONSECUTIVE_FAILURES and report.state == "INCOMPLETE"


def test_writes_stay_conditioned_per_row(store) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])

    def edit_first(uuid: str) -> None:
        if uuid == "u-000":
            repo.eps[uuid]["content"] = "edited after listing"

    repo.before_write = edit_first
    report = _apply(repo, store, sha, BatchEmbedder())

    assert report.refused == 1 and report.written == 2
    assert repo.eps["u-000"]["vec"] is None


def test_a_request_holds_no_more_than_the_character_cap(monkeypatch) -> None:
    monkeypatch.setattr(svc, "BATCH_MAX_CHARS", 25)
    rows = [{"content": "x" * 10} for _ in range(5)]
    assert len(svc.take_batch(rows, room=100)) == 2
    assert len(svc.take_batch([{"content": "x" * 40}], room=100)) == 1  # never empty
    assert len(svc.take_batch(rows, room=1)) == 1


def test_openai_batch_returns_vectors_in_input_order_and_rejects_a_short_reply() -> None:
    class Embeddings:
        def __init__(self, count: int | None = None) -> None:
            self.count, self.sent = count, []

        async def create(self, **kwargs: Any):
            self.sent.append(kwargs)
            items = [
                SimpleNamespace(index=i, embedding=[float(i), 0.5])
                for i in range(len(kwargs["input"]))
            ][: self.count]
            return SimpleNamespace(data=list(reversed(items)))

    ok = Embeddings()
    client = SimpleNamespace(embeddings=ok)
    vectors = asyncio.run(openai_embed_texts(client, model="m", texts=["a", "b", "c"]))
    assert vectors == [[0.0, 0.5], [1.0, 0.5], [2.0, 0.5]]
    assert ok.sent == [{"model": "m", "input": ["a", "b", "c"]}]

    short = SimpleNamespace(embeddings=Embeddings(count=2))
    with pytest.raises(RuntimeError, match="2 vectors for 3 inputs"):
        asyncio.run(openai_embed_texts(short, model="m", texts=["a", "b", "c"]))

    async def raw(texts: list[str]) -> list[list[float]]:
        return [[1.0, 2.0, 3.0], [1.0]]

    fitted = asyncio.run(fitted_batch_embedder(raw, 2)(["a", "b"]))
    assert fitted == [[1.0, 2.0], None]
