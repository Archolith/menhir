"""An erase that starts after a listing: its text must not reach a model, an embedder or a reply.

The graph write at the end of each of these flows is fenced already. These tests cover the step
before it, where text read from the graph leaves the process. Each has a clear row beside the
covered one, to show the step was reached.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from menhir.services import ingest_apply
from menhir.services import retire_judge
from menhir.services.lifecycle_service import LifecycleService
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals
from tests.test_decay_erasure_interleaving import _candidate, _decay_setup
from tests.test_decay_rehydrate_base import _compressed_node
from tests.test_decay_rehydrate_base import _service as _rehydrate_service
from tests.test_erase_in_progress_interleaving import _MERGE_SCORE, _Judge, _record_conflicts
from tests.test_ingest_apply_service import (
    MODEL,
    SNAP,
    Embedder,
    FakeRepo,
    _apply,
    _approve,
    _seed,
    store,  # noqa: F401 - a fixture
)
from tests.test_lifecycle_service import _FakeLLM
from tests.test_retire_judge import _cand, _Chat, _cli_app, _fake_cli_world, _resp
from tests.test_source_embedding_repair import _Graph, _run
from tests.test_source_memory_lane import _episode_row, _setup, _svc, _tuning

pytestmark = pytest.mark.unit


def _hide(graph: Any, *uuids: str) -> None:
    """From now on an erase covers ``uuids``."""
    graph.readable_ids = lambda ids, *, since: set(ids) - set(uuids)


# --------------------------------------------------------------------------- conflict review


def _conflict_group(group_id: str, *uuids: str) -> dict[str, Any]:
    return {
        "group_id": group_id,
        "created_at": "2026-03-09T00:00:00+00:00",
        "status": "pending_llm_review",
        "members": [
            {"uuid": u, "name": f"name {u}", "content": f"text {u}", "status": "pending_llm_review"}
            for u in uuids
        ],
    }


def _conflict_review(adapter: Any, graphiti: Any, verdict: Any) -> tuple[LifecycleService, Any]:
    llm = SimpleNamespace(confirm_contradiction=AsyncMock(side_effect=verdict))
    adapter.conflict_groups = {
        "g-covered": _conflict_group("g-covered", "covered", "partner"),
        "g-clear": _conflict_group("g-clear", "clear-a", "clear-b"),
    }
    return LifecycleService(graph_adapter=adapter, graphiti_client=graphiti, llm=llm), llm


@pytest.mark.parametrize("covered", ["covered", "partner"])
@pytest.mark.asyncio
async def test_conflict_review_sends_neither_half_of_a_covered_pair(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, covered: str
) -> None:
    adapter = stub_memory_graph_adapter

    async def confirm(**_pair: str) -> bool:
        return True

    service, llm = _conflict_review(adapter, stub_graphiti_client, confirm)
    listing = adapter.list_conflict_groups

    def then_erase(**kwargs: Any) -> Any:
        rows = listing(**kwargs)
        adapter.erase_covered = {covered}
        return rows

    adapter.list_conflict_groups = then_erase

    result = await service.confirm_pending_conflicts(verbose=True)

    assert [call.kwargs["name_a"] for call in llm.confirm_contradiction.await_args_list] == [
        "name clear-a"
    ]
    assert (result["confirmed"], result["errors"]) == (1, 1)
    by_group = {entry["group_id"]: entry for entry in result["details"]}
    assert by_group["g-covered"]["reason"] == "erase_in_progress"
    assert by_group["g-clear"]["snippet_a"] in ("text clear-a", "text clear-b")
    assert f"name {covered}" not in json.dumps(result)
    assert adapter.conflict_groups["g-covered"]["status"] == "pending_llm_review"


@pytest.mark.parametrize("answer", [True, False], ids=["confirmed", "cleared"])
@pytest.mark.asyncio
async def test_conflict_review_details_lose_text_covered_while_the_model_answered(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, answer: bool
) -> None:
    adapter = stub_memory_graph_adapter

    async def confirm(**pair: str) -> bool:
        if pair["name_a"] == "name covered":
            adapter.erase_covered = {"covered"}
        return answer

    service, llm = _conflict_review(adapter, stub_graphiti_client, confirm)

    result = await service.confirm_pending_conflicts(verbose=True)

    assert llm.confirm_contradiction.await_count == 2
    rendered = json.dumps(result)
    assert "name covered" not in rendered and "text covered" not in rendered
    assert "name clear-a" in rendered
    assert "_quotes" not in rendered


# --------------------------------------------------------------------------- decay and rehydrate


class _SentLLM(_FakeLLM):
    """Records what it was asked to compress."""

    def __init__(self) -> None:
        super().__init__(compress_return="gist")
        self.compressed: list[str] = []

    async def compress_content(self, content: str) -> str | None:
        self.compressed.append(content)
        return await super().compress_content(content)


_DECAY_ROWS = {"a-1": "c" * 240, "b-1": "k" * 240}


def _decay_rows() -> list[dict[str, object]]:
    return [
        _candidate(uuid=uuid, content=text, fence_key="default", fence_epoch=0)
        for uuid, text in _DECAY_ROWS.items()
    ]


@pytest.mark.asyncio
async def test_decay_neither_searches_nor_compresses_a_node_covered_after_the_listing(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Any
) -> None:
    service = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, _decay_rows())
    service.llm = llm = _SentLLM()
    stub_memory_graph_adapter.erase_covered = {"a-1"}

    await service.apply_decay()

    searched = [call["query"] for call in stub_graphiti_client.count_similar_by_cosine_calls]
    assert searched == [_DECAY_ROWS["b-1"]]
    assert llm.compressed == [_DECAY_ROWS["b-1"]]


@pytest.mark.asyncio
async def test_decay_does_not_compress_a_node_covered_during_its_similarity_search(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, _decay_rows())
    service.llm = llm = _SentLLM()
    search = stub_graphiti_client.count_similar_by_cosine

    async def then_erase(query: str, **kwargs: Any) -> int:
        found = await search(query, **kwargs)
        stub_memory_graph_adapter.erase_covered = {"a-1"}
        return found

    monkeypatch.setattr(stub_graphiti_client, "count_similar_by_cosine", then_erase)

    await service.apply_decay()

    assert len(stub_graphiti_client.count_similar_by_cosine_calls) == 2
    assert llm.compressed == [_DECAY_ROWS["b-1"]]


@pytest.mark.asyncio
async def test_decay_notices_an_erase_that_finished_after_the_listing(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Any
) -> None:
    """Nothing is fenced or marked any more: only the epoch has moved."""
    rows = [_candidate(fence_key="default", fence_epoch=1)]
    service = _decay_setup(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, rows)
    service.llm = llm = _SentLLM()
    stub_memory_graph_adapter.erasure_epochs = {"default": 2}

    await service.apply_decay()

    assert stub_graphiti_client.count_similar_by_cosine_calls == []
    assert llm.compressed == []


@pytest.mark.parametrize("covered", [None, "n-1", "ep-1"], ids=["clear", "node", "source"])
@pytest.mark.asyncio
async def test_rehydrate_sends_neither_the_node_nor_its_source_once_covered(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, tmp_path: Any, covered: str | None
) -> None:
    stub_memory_graph_adapter.candidate_metadata = [_compressed_node(original_content="body")]
    llm = _FakeLLM(merge_return="merged")
    service = _rehydrate_service(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, llm)
    stub_memory_graph_adapter.erase_covered = {covered} if covered else set()

    done = await service.rehydrate_node("n-1", new_context="Y", source_episode_uuid="ep-1")

    assert done is (covered is None)
    assert llm.merge_calls == ([] if covered else [("body", "Y")])


# --------------------------------------------------------------------------- source embeddings


def test_source_embedding_repair_does_not_embed_an_episode_covered_after_the_listing() -> None:
    graph = _Graph({"a": "erased text", "b": "beta"})
    sent: list[str] = []

    async def embed(text: str) -> list[float]:
        sent.append(text)
        return [1.0]

    _hide(graph, "a")
    result = _run(graph, embed)

    assert len(sent) == 1 and "beta" in sent[0]
    assert set(graph.written) == {"b"}
    assert (result["written"], result["failed"]) == (1, 0)
    assert graph.failures == {}, "an erase is not a failed embed"


@pytest.mark.parametrize("batched", [False, True], ids=["one-by-one", "batched"])
def test_ingest_apply_does_not_embed_an_episode_covered_after_the_listing(
    store: Any, batched: bool  # noqa: F811 - the imported fixture
) -> None:
    repo = FakeRepo()
    _seed(repo, 3)
    sha = _approve(repo, ["a"])
    _hide(repo, "u-001")
    embed = Embedder()

    if batched:
        async def embed_batch(texts: list[str]) -> list[list[float] | None]:
            return [await embed(text) for text in texts]

        report = asyncio.run(ingest_apply.apply(
            repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["a"], model=MODEL,
            embed=embed, max_embed_calls=100, owner_token="A", embed_batch=embed_batch,
        ))
        assert report.embed_calls == 2, "text that was not sent is not journaled as spend"
    else:
        report = _apply(repo, store, sha, embed)

    assert len(embed.texts) == 2 and not any("u-001" in text for text in embed.texts)
    assert (report.written, report.refused) == (2, 1)
    assert report.state != "APPLIED" and report.remaining == 1


# --------------------------------------------------------------------------- retire judge


def test_retire_judge_does_not_send_a_candidate_covered_after_nomination() -> None:
    chat = _Chat(_resp("superseded", ["E1"]))
    candidates = [_cand("gone", content="erased words"), _cand("kept", content="other words")]

    out = retire_judge.judge(
        candidates, chat, k=3, call_budget=30, readable=lambda ids: set(ids) - {"gone"}
    )

    assert (out["verdicts"]["gone"].category, out["verdicts"]["gone"].reason) == (
        "keep", "erase_in_progress",
    )
    assert out["verdicts"]["kept"].category == "superseded"
    assert chat.calls == 3 and not any("erased words" in user for _system, user in chat.prompts)


@pytest.mark.parametrize("nominate_only", [True, False])
def test_retire_report_leaves_out_a_candidate_covered_before_it_is_written(
    monkeypatch: pytest.MonkeyPatch, nominate_only: bool
) -> None:
    import menhir.infrastructure.graph_backend as graph_backend

    app = _cli_app()  # imported before the settings class is replaced
    covered: set[str] = set()

    def answer(_call: int) -> str:
        covered.add("gone")
        return _resp("superseded", ["E1"])

    _fake_cli_world(
        monkeypatch, made_chats=[], chat=_Chat(answer),
        candidates=[_cand("gone", content="erased words"), _cand("kept", content="other words")],
    )
    if nominate_only:
        covered.add("gone")
    backend = SimpleNamespace(
        namespace_erasure_epochs=lambda: [],
        readable_ids=lambda ids, *, since: set(ids) - covered,
    )
    monkeypatch.setattr(graph_backend, "build_graph_backend", lambda _store: backend)
    monkeypatch.setattr(retire_judge, "gather_evidence", lambda cands, q, namespace=None: None)

    args = ["retire", "judge", "--namespace", "ns"] + (["--nominate-only"] if nominate_only else [])
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0, result.output
    assert "erased words" not in result.output and "gone" not in result.output
    assert "kept" in result.output


# --------------------------------------------------------------------------- recall source memories


@pytest.mark.parametrize("ranked", [True, False], ids=["ranked", "no-ranked-rows"])
@pytest.mark.asyncio
async def test_recall_drops_a_source_memory_covered_after_it_was_read(
    stub_graphiti_client: Any, stub_memory_graph_adapter: Any, ranked: bool
) -> None:
    adapter = stub_memory_graph_adapter
    if ranked:
        _setup(stub_graphiti_client, adapter)
    adapter.episode_embedding_results = [
        _episode_row("ep-gone", "erased words", "2026-01-01", 0.9),
        _episode_row("ep-kept", "other words", "2026-02-01", 0.8),
    ]
    search = adapter.search_episode_embeddings

    def then_erase(*args: Any, **kwargs: Any) -> Any:
        rows = search(*args, **kwargs)
        adapter.erase_covered = {"ep-gone"}
        return rows

    adapter.search_episode_embeddings = then_erase

    response = await _svc(stub_graphiti_client, adapter).recall(
        "query", tuning=_tuning(enable_source_memories=True), include_session=True
    )

    assert bool(response.results) is ranked
    assert [memory.uuid for memory in response.source_memories or ()] == ["ep-kept"]


@pytest.mark.asyncio
async def test_recall_serves_no_source_memory_when_the_recheck_fails(
    stub_graphiti_client: Any, stub_memory_graph_adapter: Any
) -> None:
    adapter = stub_memory_graph_adapter
    _setup(stub_graphiti_client, adapter)
    adapter.episode_embedding_results = [_episode_row("ep", "words", "2026-01-01", 0.9)]

    def broken(ids: list[str], *, since: Any) -> set[str]:
        raise RuntimeError("graph unavailable")

    adapter.readable_ids = broken

    response = await _svc(stub_graphiti_client, adapter).recall(
        "query", tuning=_tuning(enable_source_memories=True), include_session=True
    )

    assert response.results
    assert not response.source_memories


# --------------------------------------------------------------------------- correlation, approval


@pytest.mark.asyncio
async def test_a_node_covered_during_its_search_is_reported_unchecked(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consolidation promotes what it finds clean, so an unchecked node must be in ``errors``."""
    written = _record_conflicts(stub_memory_graph_adapter)
    stub_graphiti_client.search_scored_results = [("other", "other name", _MERGE_SCORE)]
    judge = _Judge()
    service = LifecycleService(
        graph_adapter=stub_memory_graph_adapter, graphiti_client=stub_graphiti_client, llm=judge
    )
    search = stub_graphiti_client.search_scored

    async def then_erase(*args: Any, **kwargs: Any) -> Any:
        hits = await search(*args, **kwargs)
        stub_memory_graph_adapter.erase_covered = {"scanned"}
        return hits

    monkeypatch.setattr(stub_graphiti_client, "search_scored", then_erase)
    errors: list[str] = []

    await service._check_contradictions_batch(
        [{"uuid": "scanned", "content": "text"}], errors, since={}
    )

    assert len(stub_graphiti_client.search_scored_calls) == 1
    assert errors == ["scanned"]
    assert judge.seen == [] and written == []


@pytest.mark.asyncio
async def test_scheduler_counts_an_erased_candidate_as_skipped_not_failed() -> None:
    service = SimpleNamespace(
        approve=AsyncMock(return_value={"status": "erased"}),
        fill_missing_vectors=AsyncMock(return_value=0),
    )
    graph = MagicMock()
    graph.list_stuck_candidate_approvals.return_value = [
        {"uuid": "gone", "approval_state": "ingesting", "namespace": "ns"}
    ]

    counts = await advance_candidate_approvals(service, graph)

    assert (counts["skipped"], counts["failed"], counts["errors"]) == (1, 0, 0)


@pytest.mark.parametrize("erased_during_first", [True, False])
async def test_the_second_search_of_a_scan_is_not_sent_once_an_erase_began(erased_during_first) -> None:
    """A hit list that ranked a removed memory is searched again with the same text (#1976)."""
    from menhir.services.correlation_service_checks import scan_node

    covered: set[str] = set()
    sent: list[str] = []

    class _Hits(list):
        ranked_removed = True

    class _Search:
        async def search_scored(self, query, **_kwargs):
            sent.append("first")
            if erased_during_first:
                covered.add("n1")
            return _Hits([("n2", "x", 0.9)])

        async def search_scored_without_removed(self, query, **_kwargs):
            sent.append("second")
            return [("n2", "x", 0.9)]

    classified: list[str] = []

    async def classify(_node, other, _score):
        classified.append(other)
        return "none", None

    errors: list[str] = []
    await scan_node(classify, _Search(), "n1", "Alice", group_ids=["g"], num_results=5,
                    stop_on_drop=False, errors=errors,
                    readable_ids=lambda ids: set(ids) - covered)

    if erased_during_first:
        assert (sent, classified, errors) == (["first"], [], ["n1"])
    else:
        assert (sent, classified, errors) == (["first", "second"], ["n2"], [])
