"""Background senders refuse text once an erase starts, including between retries."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest

from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore
from menhir.infrastructure.openai_rate_limit import (
    acall_with_rate_limit_backoff,
    call_with_rate_limit_backoff,
)
from menhir.services import retire_judge
from menhir.services.candidate_service import CandidateService
from menhir.services.correlation_service import CorrelationService
from menhir.services.correlation_service_checks import scan_node
from menhir.services.derived_rederive import run_derived_rederive
from menhir.services.ingest_apply import apply
from menhir.services.lifecycle_service import LifecycleService
from tests._erasure_fence_fakes import NoErase
from tests.test_decay_erasure_interleaving import _candidate
from tests.test_decay_rehydrate_base import _compressed_node
from tests.test_decay_rehydrate_base import _service as _rehydrate_service
from tests.test_ingest_apply_service import MODEL, SNAP, FakeRepo, _approve, _seed
from tests.test_retire_judge import _cand, _resp
from tests.test_source_embedding_repair import _Graph, _run

pytestmark = pytest.mark.unit


def _throttle() -> openai.RateLimitError:
    request = httpx.Request("POST", "https://example.test/v1/chat/completions")
    response = httpx.Response(429, request=request, headers={"retry-after-ms": "0"})
    return openai.RateLimitError(
        "Error code: 429", response=response, body={"code": "rate_limit_exceeded"}
    )


# --------------------------------------------------------------------------- derived rederive


class _RederiveAdapter(NoErase):
    def __init__(self, items, repairs, *, epochs=None):
        self.items = items
        self.repairs = {
            r["repair_key"]: dict(r, status=r.get("status", "pending"), attempts=0)
            for r in repairs
        }
        self.epochs = dict(epochs or {})
        self.deferred: list[str] = []
        self.failures: list[str] = []
        self.embed_failures: list[str] = []
        self.applied: list[dict[str, Any]] = []

    def namespace_erasure_epochs(self):
        return list(self.epochs.items())

    def list_pending_derived_rederive(self, limit):
        return [r for r in self.repairs.values() if r["status"] == "pending"][:limit]

    def list_embed_pending_derived_rederive(self, limit):
        return [r for r in self.repairs.values() if r["status"] == "embed_pending"][:limit]

    def load_derived_rederive_item(self, kind, uuid, namespace=None):
        return self.items.get((kind, uuid))

    def apply_derived_rederive(self, **kw):
        self.applied.append(kw)
        self.repairs[kw["repair_key"]]["status"] = "deleted" if kw.get("delete") else "done"
        return True

    def mark_derived_rederive_status(self, repair_key, status):
        self.repairs[repair_key]["status"] = status
        return True

    def record_derived_rederive_failure(self, repair_key, error_class, max_attempts):
        self.failures.append(repair_key)
        self.repairs[repair_key]["attempts"] += 1
        return self.repairs[repair_key]["status"]

    def record_derived_rederive_embed_failure(self, repair_key, error_class, max_attempts):
        self.embed_failures.append(repair_key)
        r = self.repairs[repair_key]
        r["embed_attempts"] = r.get("embed_attempts", 0) + 1
        return r["status"]

    def defer_derived_rederive(self, repair_key):
        self.deferred.append(repair_key)
        return True


def _rederive_item(name: str) -> dict[str, Any]:
    return {
        "pending": True, "flagged_at": "2026-01-01T00:00:00Z", "episodes": ["e1"],
        "text": f"text {name}", "name": name, "sources": [f"source {name}"],
        "fence_key": f"ns-{name}", "epoch": 0, "fenced": False,
    }


class _NoopLLM:
    async def rederive_from_sources(self, **_kw: Any) -> Any:
        return ("supported", "new")


@pytest.mark.asyncio
async def test_derived_rederive_llm_refusal_defers_and_continues_batch():
    adapter = _RederiveAdapter(
        {("fact", "u1"): _rederive_item("one"), ("fact", "u2"): _rederive_item("two")},
        [
            {"repair_key": "k1", "item_kind": "fact", "item_uuid": "u1", "namespace": "ns-one"},
            {"repair_key": "k2", "item_kind": "fact", "item_uuid": "u2", "namespace": "ns-two"},
        ],
    )
    sent: list[str] = []

    class _LLM:
        async def rederive_from_sources(self, **kw: Any) -> Any:
            if kw["name"] == "one":
                adapter.epochs["ns-one"] = 1

            async def send():
                sent.append(kw["name"])
                return ("supported", f"new {kw['name']}")

            return await acall_with_rate_limit_backoff(send, label="test.rederive")

    counts = await run_derived_rederive(adapter, _LLM())

    assert sent == ["two"]
    assert counts["fenced"] == 1 and counts["rewritten"] == 1 and counts["errors"] == 0
    assert adapter.deferred == ["k1"]
    assert adapter.repairs["k1"]["attempts"] == 0
    assert adapter.repairs["k1"]["status"] == "pending"


@pytest.mark.asyncio
async def test_derived_rederive_embed_refusal_writes_nothing():
    adapter = _RederiveAdapter(
        {("fact", "u1"): _rederive_item("one")},
        [{"repair_key": "k1", "item_kind": "fact", "item_uuid": "u1", "namespace": "ns-one"}],
    )
    sent_embed: list[str] = []

    class _LLM:
        async def rederive_from_sources(self, **_kw: Any) -> Any:
            async def send():
                return ("supported", "new text")

            result = await acall_with_rate_limit_backoff(send, label="test.rederive")
            adapter.epochs["ns-one"] = 1  # between the rewrite and its embed
            return result

    class _Embedder:
        async def embed_query(self, text: str) -> list[float]:
            async def send():
                sent_embed.append(text)
                return [0.5]

            return await acall_with_rate_limit_backoff(send, label="test.embed")

    counts = await run_derived_rederive(adapter, _LLM(), embedder=_Embedder())

    assert sent_embed == []
    assert counts["fenced"] == 1 and counts["rewritten"] == 0 and counts["errors"] == 0
    assert adapter.applied == [] and adapter.deferred == ["k1"]
    assert adapter.repairs["k1"]["attempts"] == 0


@pytest.mark.asyncio
async def test_derived_rederive_reembed_refusal_defers_without_embed_attempt():
    adapter = _RederiveAdapter(
        {("fact", "u1"): {**_rederive_item("one"), "pending": False}},
        [{"repair_key": "k1", "item_kind": "fact", "item_uuid": "u1", "namespace": "ns-one",
          "status": "embed_pending"}],
    )
    sent: list[str] = []

    class _Embedder:
        async def embed_query(self, text: str) -> list[float]:
            adapter.epochs["ns-one"] = 1

            async def send():
                sent.append(text)
                return [0.5]

            return await acall_with_rate_limit_backoff(send, label="test.embed")

    counts = await run_derived_rederive(adapter, _NoopLLM(), embedder=_Embedder())

    assert sent == []
    assert counts["fenced"] == 1 and counts["reembedded"] == 0
    assert adapter.deferred == ["k1"] and adapter.embed_failures == []
    assert adapter.repairs["k1"]["status"] == "embed_pending"


# --------------------------------------------------------------------------- correlation


class _MergeRepo(NoErase):
    def __init__(self) -> None:
        self.covered: set[str] = set()
        self.merged: list[Any] = []

    def namespace_erasure_epochs(self):
        return []

    def readable_ids(self, ids, *, since):
        return set(ids) - self.covered

    def fetch_pair_name_embeddings(self, _a, _b):
        return None, None

    def fetch_entity_merge_metadata(self, uuids):
        return [
            {"uuid": u, "name": u, "summary": f"text {u}", "content": "", "scope": None}
            for u in uuids
        ]

    def check_ineligible_node_veto(self, _a, _b):
        return False

    def check_co_mention_veto(self, _a, _b):
        return False

    def check_anchor_project_veto(self, _a, _b):
        return False


class _MergeJudge:
    def __init__(self, repo: _MergeRepo) -> None:
        self.repo = repo
        self.sent: list[str] = []

    async def confirm_same_entity(self, **kw: Any) -> bool:
        self.repo.covered.add("src")

        async def send():
            self.sent.append(kw["content_a"])
            return True

        return await acall_with_rate_limit_backoff(send, label="test.judge")


@pytest.mark.asyncio
async def test_correlation_merge_refusal_returns_none_reason_and_no_merge():
    repo = _MergeRepo()
    judge = _MergeJudge(repo)
    svc = CorrelationService(repo, SimpleNamespace(), llm=judge)

    result = await svc.classify_pair("src", "tgt", 0.99)

    assert result == ("none", {"reason": "erase_in_progress"})
    assert judge.sent == [] and repo.merged == []


@pytest.mark.asyncio
async def test_an_erased_merge_target_does_not_stop_the_scan():
    """Only the hit is gone; the source's next hit must still be judged."""
    repo = _MergeRepo()
    judged: list[str] = []

    class _Judge:
        async def confirm_same_entity(self, **kw: Any) -> bool:
            judged.append(kw["name_a"])
            repo.covered.add("gone")

            async def send():
                return False

            return await acall_with_rate_limit_backoff(send, label="test.judge")

    class _Search:
        async def search_scored(self, _query, **_kw):
            return [("gone", "name", 0.99), ("tgt", "name", 0.98)]

    svc = CorrelationService(repo, SimpleNamespace(), llm=_Judge())
    errors: list[str] = []
    await scan_node(
        svc.classify_pair, _Search(), "src", "source text", group_ids=None, num_results=5,
        stop_on_drop=True, errors=errors,
    )

    assert set(judged) == {"gone", "tgt"}
    assert errors == []


@pytest.mark.asyncio
async def test_correlation_refusal_is_not_a_batch_stop():
    repo = _MergeRepo()
    judge = _MergeJudge(repo)
    svc = CorrelationService(repo, SimpleNamespace(), llm=judge)

    class _Search:
        async def search_scored(self, _query, **_kw):
            return [("tgt", "name", 0.99)]

    errors: list[str] = []
    await scan_node(
        svc.classify_pair, _Search(), "src", "source text", group_ids=None, num_results=5,
        stop_on_drop=True, errors=errors,
    )

    assert errors == ["src"]
    assert judge.sent == [] and repo.merged == []


@pytest.mark.asyncio
async def test_correlation_search_refusal_reports_unchecked():
    covered: set[str] = set()
    sent: list[str] = []

    class _Search:
        async def search_scored(self, query, **_kw):
            covered.add("n1")

            async def send():
                sent.append(query)
                return [("other", "name", 0.9)]

            return await acall_with_rate_limit_backoff(send, label="test.search")

    errors: list[str] = []
    await scan_node(
        lambda *_a: (_ for _ in ()).throw(AssertionError("classify must not run")),
        _Search(), "n1", "text", group_ids=None, num_results=5, stop_on_drop=False,
        errors=errors, readable_ids=lambda ids: set(ids) - covered,
    )

    assert sent == [] and errors == ["n1"]


# --------------------------------------------------------------------------- retire judge


def test_retire_judge_refuses_retry_after_erase_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENHIR_OPENAI_RATE_LIMIT_MAX_WAIT_S", "0")
    covered: set[str] = set()
    sent: list[str] = []

    def chat(_system: str, _user: str) -> str:
        attempts: list[int] = []

        def call() -> str:
            attempts.append(1)
            sent.append("first")
            covered.add("m1")
            if len(attempts) == 1:
                raise _throttle()
            return _resp("superseded", ["E1"])

        return call_with_rate_limit_backoff(call, label="test.retire")

    out = retire_judge.judge(
        [_cand("m1", content="secret text")], chat, k=3, call_budget=30,
        readable=lambda ids: set(ids) - covered,
    )

    verdict = out["verdicts"]["m1"]
    assert (verdict.category, verdict.reason) == ("keep", "erase_in_progress")
    assert sent == ["first"] and out["llm_calls"] == 0


# --------------------------------------------------------------------------- conflicts / decay


@pytest.mark.asyncio
async def test_conflict_confirm_refusal_defers_member_without_calling_model(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any,
) -> None:
    adapter = stub_memory_graph_adapter
    adapter.conflict_groups = {
        "g1": {
            "group_id": "g1", "created_at": "2026-03-09T00:00:00+00:00",
            "status": "pending_llm_review",
            "members": [
                {"uuid": "a", "name": "name a", "content": "text a",
                 "status": "pending_llm_review"},
                {"uuid": "b", "name": "name b", "content": "text b",
                 "status": "pending_llm_review"},
            ],
        }
    }
    sent: list[str] = []

    async def confirm_contradiction(**kw: Any) -> bool:
        adapter.erase_covered = {"a"}

        async def send():
            sent.append(kw["content_a"])
            return True

        return await acall_with_rate_limit_backoff(send, label="test.conflict")

    llm = SimpleNamespace(confirm_contradiction=confirm_contradiction)
    service = LifecycleService(
        graph_adapter=adapter, graphiti_client=stub_graphiti_client, llm=llm
    )

    result = await service.confirm_pending_conflicts(verbose=True)

    assert sent == [] and result["confirmed"] == 0 and result["errors"] == 1
    assert adapter.conflict_groups["g1"]["status"] == "pending_llm_review"


@pytest.mark.asyncio
async def test_decay_rehydrate_refusal_takes_covered_path(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Path,
) -> None:
    adapter = stub_memory_graph_adapter
    adapter.candidate_metadata = [_compressed_node(original_content="body")]
    sent: list[str] = []

    class _LLM:
        async def merge_content(self, existing: str, _new: str) -> str:
            adapter.erase_covered = {"n-1"}

            async def send():
                sent.append(existing)
                return "merged"

            return await acall_with_rate_limit_backoff(send, label="test.merge")

    service = _rehydrate_service(adapter, stub_graphiti_client, tmp_path, _LLM())

    done = await service.rehydrate_node("n-1", new_context="Y", source_episode_uuid="ep-1")

    assert done is False and sent == []
    pending = service.pending_actions.fetch_pending("rehydrate")
    assert [row["failure_reason"] for row in pending] == ["erase_in_progress"]


@pytest.mark.asyncio
async def test_decay_compress_refusal_records_no_llm_failure(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Path,
) -> None:
    adapter = stub_memory_graph_adapter
    sent: list[str] = []

    class _LLM:
        async def compress_content(self, content: str) -> str:
            adapter.erase_covered = {"a-1"}

            async def send():
                sent.append(content)
                return "gist"

            return await acall_with_rate_limit_backoff(send, label="test.compress")

    service = _rehydrate_service(adapter, stub_graphiti_client, tmp_path, _LLM())
    candidate = _candidate(uuid="a-1", content="x" * 240, fence_key="default", fence_epoch=0)

    compressed, failures = await service._compress_candidate(candidate, "a-1", 0)

    assert (compressed, failures) == (False, 0)
    assert sent == [] and service.pending_actions.fetch_pending("compress") == []


# --------------------------------------------------------------------------- single checks


@pytest.mark.asyncio
async def test_ingest_apply_batch_refusal_refuses_only_covered_row(tmp_path: Path) -> None:
    repo = FakeRepo()
    _seed(repo, 2)
    sha = _approve(repo, ["a"])
    covered: set[str] = set()
    repo.readable_ids = lambda ids, *, since: set(ids) - covered
    store = IngestApplyRunStore(db_path=tmp_path / "journal.db")
    sent_batch: list[str] = []
    sent_single: list[str] = []

    async def embed_batch(texts: list[str]) -> list[list[float] | None]:
        covered.add("u-001")

        async def send():
            sent_batch.extend(texts)
            return [[1.0, 0.0] for _ in texts]

        return await acall_with_rate_limit_backoff(send, label="test.batch")

    async def embed(text: str) -> list[float] | None:
        sent_single.append(text)
        return [1.0, 0.0]

    report = await apply(
        repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["a"], model=MODEL,
        embed=embed, max_embed_calls=100, owner_token="A", embed_batch=embed_batch,
    )

    assert sent_batch == [] and sent_single == ["text u-000"]
    assert (report.written, report.refused, report.failed) == (1, 1, 0)
    # The refused batch is refunded. Each row checked alone is charged before its own check.
    assert report.embed_calls == 2
    assert store.get(sha)["embed_calls"] == 2

def test_source_embedding_repair_refusal_is_skipped_not_failed() -> None:
    graph = _Graph({"a": "erased text", "b": "beta"})
    covered: set[str] = set()
    graph.readable_ids = lambda ids, *, since: set(ids) - covered
    sent: list[str] = []

    async def embed(text: str) -> list[float]:
        covered.add("a")

        async def send():
            sent.append(text)
            return [1.0]

        return await acall_with_rate_limit_backoff(send, label="test.embed")

    result = _run(graph, embed)

    assert len(sent) == 1 and "beta" in sent[0]
    assert set(graph.written) == {"b"}
    assert (result["written"], result["failed"], result["skipped"]) == (1, 0, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("erased", [True, False])
async def test_candidate_name_embedding_refusal_returns_erase_in_progress(erased: bool) -> None:
    """A refreshed candidate's handle carries its revision; the erase check needs the node's uuid."""

    class _Adapter(NoErase):
        def __init__(self) -> None:
            self.covered: set[str] = set()
            self.promoted: list[str] = []

        def namespace_erasure_epochs(self):
            return []

        def readable_ids(self, ids, *, since):
            return set(ids) - self.covered

        def fetch_candidate(self, uuid, **_scope):
            return {"uuid": uuid.split("@")[0], "name": "candidate name", "content": "text",
                    "structured": False}

        def promote_candidate(self, uuid, **_kw):
            self.promoted.append(uuid)
            return True

    adapter = _Adapter()
    sent: list[str] = []

    class _Embedder:
        async def embed_query(self, text: str) -> list[float]:
            if erased:
                adapter.covered.add("c1")

            async def send():
                sent.append(text)
                return [0.5, 0.5]

            return await acall_with_rate_limit_backoff(send, label="test.name")

    service = CandidateService(
        graph_adapter=adapter,
        lifecycle_service=SimpleNamespace(graphiti_client=_Embedder()),
    )

    result = await service.approve("c1@rev1")

    assert (result["status"] == "erase_in_progress") is erased
    assert sent == ([] if erased else ["candidate name"])
    assert bool(adapter.promoted) is not erased


@pytest.mark.asyncio
async def test_consolidation_scan_refusal_reports_node_unchecked(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any,
) -> None:
    adapter = stub_memory_graph_adapter
    sent: list[str] = []
    search = stub_graphiti_client.search_scored

    async def then_erase(*args: Any, **kwargs: Any) -> Any:
        adapter.erase_covered = {"scanned"}

        async def send():
            sent.append("query")
            return await search(*args, **kwargs)

        return await acall_with_rate_limit_backoff(send, label="test.scan")

    stub_graphiti_client.search_scored = then_erase
    service = LifecycleService(
        graph_adapter=adapter, graphiti_client=stub_graphiti_client, llm=None
    )
    errors: list[str] = []

    await service._check_contradictions_batch(
        [{"uuid": "scanned", "content": "text"}], errors, since={}
    )

    assert sent == [] and errors == ["scanned"]


@pytest.mark.asyncio
async def test_candidate_vector_fill_refusal_skips_only_the_covered_quote() -> None:
    covered: set[str] = set()
    stored: list[str] = []
    sent: list[str] = []

    class _Embedder:
        async def embed_query(self, text: str) -> list[float]:
            if text == "first quote":
                covered.add("a-1")

            async def send():
                sent.append(text)
                return [0.5, 0.5]

            return await acall_with_rate_limit_backoff(send, label="test.fill")

    adapter = SimpleNamespace(
        namespace_erasure_epochs=lambda: [],
        readable_ids=lambda ids, *, since: set(ids) - covered,
        unembedded_candidate_assertions=lambda *, uuid, limit: [
            {"assertion_id": "a-1", "stated_span": "first quote"},
            {"assertion_id": "a-2", "stated_span": "second quote"},
        ],
        store_candidate_assertion_vectors=lambda *, rows, embed_version: (
            stored.extend(row["assertion_id"] for row in rows) or len(rows)
        ),
    )
    service = CandidateService(
        graph_adapter=adapter,
        lifecycle_service=SimpleNamespace(graphiti_client=_Embedder()),
        assertion_embed_version="v1",
    )

    assert await service.fill_missing_vectors() == 1
    assert sent == ["second quote"] and stored == ["a-2"]
