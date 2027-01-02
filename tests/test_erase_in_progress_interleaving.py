"""An erase that starts between two steps: the second step must not use what the first one read.

Each test reads clear, lets the erase begin, then checks that no text is sent on, served or
written. An uncovered row in the same run shows that the step was actually reached.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.scalar_state_fold import FoldedScalarState, FoldResult
from menhir.mcp.tools.ingest.review_candidate import ReviewCandidateTool
from menhir.mcp.tools.ops.get_artifact import GetArtifactTool
from menhir.mcp.tools.ops.get_todo import GetTodoTool
from menhir.services import auto_mutation_policy
from menhir.services.candidate_service import CandidateService
from menhir.services.context_builder import ContextBuilderService
from menhir.services.correlation_service import CorrelationService
from menhir.services.lifecycle_service import LifecycleService
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals
from tests.mcp.error_contract import error_of, text_of
from tests.test_recall_service import _setup_expired_slot
from tests.test_scalar_history_recall import (
    _postcard_history_view,
    _postcard_observation_hit,
    _setup_observation_lane,
    _setup_search_and_metadata,
)
from tests.test_scalar_view_collapse_drilldown import _other_slot_hit, _state_view, _svc
from tests._erasure_fence_fakes import NoErase

pytestmark = pytest.mark.unit

_CODES = ["erase_in_progress", "erased"]
_MESSAGES = {
    "erase_in_progress": "withheld while an erase is unfinished",
    "erased": "withheld because the memory was erased",
}


# --------------------------------------------------------------------------- candidate approval


def _candidate_service(*, fetched: dict[str, Any], refusal: str | None = None) -> tuple[Any, Any]:
    graph = NoErase.on(MagicMock())
    graph.fetch_candidate.return_value = fetched
    graph.promote_candidate.return_value = True
    if refusal is not None:
        graph.promote_candidate.side_effect = ErasedWriteRefusedError(refusal)
    lifecycle = MagicMock()
    lifecycle._check_contradictions_batch = AsyncMock(return_value=0)
    service = CandidateService(graph_adapter=graph, lifecycle_service=lifecycle)
    service._name_embedding = AsyncMock(return_value=[0.1])
    return service, graph


@pytest.mark.parametrize("code", _CODES)
@pytest.mark.asyncio
async def test_approve_of_a_withheld_candidate_neither_embeds_nor_promotes(code: str) -> None:
    service, graph = _candidate_service(fetched={"uuid": "c-1", "name": None, "withheld": code})

    result = await service.approve("c-1")

    assert result == {"status": code, "uuid": "c-1"}
    service._name_embedding.assert_not_called()
    graph.promote_candidate.assert_not_called()
    service.lifecycle_service._check_contradictions_batch.assert_not_called()


@pytest.mark.parametrize("code", _CODES)
@pytest.mark.asyncio
async def test_approve_reports_an_erase_that_begins_before_the_promote(code: str) -> None:
    clear = {"uuid": "c-1", "name": "candidate name", "content": "text"}
    service, graph = _candidate_service(fetched=clear, refusal=code)

    result = await service.approve("c-1")

    assert result == {"status": code, "uuid": "c-1"}
    service._name_embedding.assert_called_once()
    graph.promote_candidate.assert_called_once()
    service.lifecycle_service._check_contradictions_batch.assert_not_called()


@pytest.mark.parametrize("code", _CODES)
@pytest.mark.asyncio
async def test_review_candidate_refuses_with_the_erase_code(code: str) -> None:
    backend = MagicMock()
    backend.fetch_candidate = AsyncMock(return_value={"uuid": "c-1", "withheld": code})
    backend.approve_candidate = AsyncMock(return_value={"status": code, "uuid": "c-1"})
    backend.fetch_memory_by_uuid = AsyncMock(return_value=None)
    tool = ReviewCandidateTool()
    tool.get_backend = lambda: backend

    result = await tool.execute(uuid="c-1", decision="approve", namespace="")

    error_of(result, code=code, tool="review_candidate")
    backend.approve_candidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_scheduler_counts_an_erase_in_progress_as_skipped_not_failed() -> None:
    statuses = {"covered": "erase_in_progress", "clear": "approved", "broken": "failed"}
    service = SimpleNamespace(
        approve=AsyncMock(side_effect=lambda uuid, **_kw: {"status": statuses[uuid]}),
        fill_missing_vectors=AsyncMock(return_value=0),
    )
    graph = MagicMock()
    graph.list_stuck_candidate_approvals.return_value = [
        {"uuid": uuid, "approval_state": "ingesting", "namespace": "ns"} for uuid in statuses
    ]

    counts = await advance_candidate_approvals(service, graph)

    assert (counts["skipped"], counts["advanced"], counts["failed"], counts["errors"]) == (
        1, 1, 1, 0,
    )


# --------------------------------------------------------------------------- correlation

_MERGE_SCORE = 0.97
_RELATED_SCORE = 0.75


class _Judge:
    def __init__(self) -> None:
        self.seen: list[str] = []

    async def confirm_same_entity(self, **pair: str) -> bool:
        self.seen.extend(pair.values())
        return False


def _record_conflicts(adapter: Any) -> list[tuple[str, str]]:
    written: list[tuple[str, str]] = []

    def set_conflict(a: str, b: str, group: str, **_kw: Any) -> tuple[str, int]:
        written.append((a, b))
        return group, 2

    adapter.set_conflict = set_conflict
    return written


@pytest.mark.parametrize(
    ("covered", "details"),
    [("node-a", {"reason": "erase_in_progress"}), ("node-b", None)],
    ids=["source", "target"],
)
@pytest.mark.parametrize("score", [_MERGE_SCORE, 0.9, _RELATED_SCORE])
@pytest.mark.asyncio
async def test_classify_pair_acts_on_neither_half_of_a_covered_pair(
    stub_memory_graph_adapter: Any,
    stub_graphiti_client: Any,
    covered: str,
    details: dict[str, str] | None,
    score: float,
) -> None:
    judge = _Judge()
    service = CorrelationService(stub_memory_graph_adapter, stub_graphiti_client, llm=judge)
    clear_action, _ = await service.classify_pair("node-a", "node-b", score)
    assert clear_action == ("related" if score == _RELATED_SCORE else "conflict")
    assert bool(judge.seen) is (score == _MERGE_SCORE)
    judge.seen.clear()
    edges = len(stub_memory_graph_adapter.related_edge_calls)

    stub_memory_graph_adapter.erase_covered = {covered}
    result = await service.classify_pair("node-a", "node-b", score)

    assert result == ("none", details)
    assert judge.seen == []
    assert len(stub_memory_graph_adapter.related_edge_calls) == edges


@pytest.mark.asyncio
async def test_conflict_check_skips_a_covered_neighbour_and_keeps_the_next(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any
) -> None:
    written = _record_conflicts(stub_memory_graph_adapter)
    stub_graphiti_client.search_scored_results = [
        ("covered", "covered name", _MERGE_SCORE),
        ("clear", "clear name", _MERGE_SCORE),
    ]
    judge = _Judge()
    service = LifecycleService(
        graph_adapter=stub_memory_graph_adapter,
        graphiti_client=stub_graphiti_client,
        llm=judge,
    )
    stub_memory_graph_adapter.erase_covered = {"covered"}

    found = await service._check_contradictions_batch([{"uuid": "scanned", "content": "text"}], since={})

    assert found == 1
    assert written == [("scanned", "clear")]
    assert "clear" in judge.seen and "covered" not in judge.seen


@pytest.mark.parametrize("entry", ["enrichment", "consolidation"])
@pytest.mark.asyncio
async def test_a_covered_scanned_node_is_never_searched(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, entry: str
) -> None:
    written = _record_conflicts(stub_memory_graph_adapter)
    stub_graphiti_client.search_scored_results = [("other", "other name", _MERGE_SCORE)]
    stub_memory_graph_adapter.erase_covered = {"scanned"}
    judge = _Judge()
    errors: list[str] = []

    if entry == "enrichment":
        service = CorrelationService(stub_memory_graph_adapter, stub_graphiti_client, llm=judge)
        result = await service.check_correlation("scanned", "secret query")
        assert (result.skipped, result.conflicts, result.merged) == (1, 0, 0)
    else:
        lifecycle = LifecycleService(
            graph_adapter=stub_memory_graph_adapter,
            graphiti_client=stub_graphiti_client,
            llm=judge,
        )
        await lifecycle._check_contradictions_batch(
            [{"uuid": "scanned", "content": "secret query"}], errors, since={}
        )
        assert errors == ["scanned"], "an unchecked node must not be promoted"

    assert stub_graphiti_client.search_scored_calls == []
    assert judge.seen == [] and written == []


@pytest.mark.asyncio
async def test_a_node_read_before_a_finished_erase_is_never_searched(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any
) -> None:
    """A shared entity keeps its uuid when an erase scrubs it, so only the epoch shows the erase."""
    stub_memory_graph_adapter.erasure_epochs = {"default": 2}
    lifecycle = LifecycleService(
        graph_adapter=stub_memory_graph_adapter, graphiti_client=stub_graphiti_client
    )
    errors: list[str] = []

    await lifecycle._check_contradictions_batch(
        [{"uuid": "shared", "content": "erased text"}], errors, since={"default": 1}
    )

    assert stub_graphiti_client.search_scored_calls == []
    assert errors == ["shared"]


@pytest.mark.parametrize("entry", ["approve", "conflict_scan", "consolidation"])
@pytest.mark.asyncio
async def test_each_flow_notices_an_erase_that_finished_after_its_first_read(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any, entry: str
) -> None:
    """Each takes its epochs before it reads the rows, so no old text reaches the search."""
    adapter = stub_memory_graph_adapter
    row = {"uuid": "shared", "name": "erased name", "content": "erased text"}

    def read_then_erase(result: Any) -> Any:
        def read(*_args: Any, **_kwargs: Any) -> Any:
            adapter.erasure_epochs = {"default": 2}
            return result

        return read

    lifecycle = LifecycleService(graph_adapter=adapter, graphiti_client=stub_graphiti_client)
    if entry == "approve":
        adapter.fetch_candidate = read_then_erase(row)
        adapter.promote_candidate = lambda *_args, **_kwargs: True
        service = CandidateService(graph_adapter=adapter, lifecycle_service=lifecycle)
        service._name_embedding = AsyncMock(return_value=None)
        assert (await service.approve("shared"))["status"] == "erase_in_progress"
        service._name_embedding.assert_not_awaited()
    elif entry == "conflict_scan":
        adapter.backend = SimpleNamespace(find_conflict_scan_candidates=read_then_erase([row]))
        result = await lifecycle.scan_for_conflicts()
        assert (result["scanned"], result["skipped"]) == (0, 1)
    else:
        adapter.fetch_session_entities = read_then_erase([row])
        await lifecycle.consolidate_session("s-1")
        assert list(adapter.promoted_nodes) == []

    assert stub_graphiti_client.search_scored_calls == []
    assert stub_graphiti_client.count_similar_by_cosine_calls == []


@pytest.mark.asyncio
async def test_a_conflict_scan_counts_the_memories_whose_search_failed(
    stub_memory_graph_adapter: Any, stub_graphiti_client: Any
) -> None:
    """#1991: a scan whose every search failed must not read as a clean one."""
    adapter = stub_memory_graph_adapter
    rows = [{"uuid": u, "name": u, "content": f"text {u}"} for u in ("a", "b", "c")]
    adapter.backend = SimpleNamespace(find_conflict_scan_candidates=lambda *_a, **_k: rows)
    stub_graphiti_client.search_scored = AsyncMock(side_effect=RuntimeError("search is down"))
    lifecycle = LifecycleService(graph_adapter=adapter, graphiti_client=stub_graphiti_client)

    result = await lifecycle.scan_for_conflicts()

    assert stub_graphiti_client.search_scored.await_count == 3
    assert (result["scanned"], result["skipped"], result["new_conflicts"]) == (0, 3, 0)


# --------------------------------------------------------------------------- consolidation


def _session_entity(uuid: str, *, flagged: bool = False) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": f"name-of-{uuid}",
        "content": f"content of {uuid}",
        "user_flagged": flagged,
        "session_id": "s-1",
    }


@pytest.mark.parametrize("entry", ["consolidate_session", "recover_orphans"])
@pytest.mark.asyncio
async def test_consolidation_leaves_a_candidate_covered_after_the_listing(
    stub_memory_graph_adapter: Any,
    stub_graphiti_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
) -> None:
    monkeypatch.setattr(auto_mutation_policy, "auto_delete_mode", lambda: "on")
    adapter = stub_memory_graph_adapter
    covered = {"covered", "covered-flagged"}
    adapter.session_entities = [
        _session_entity("covered"),
        _session_entity("covered-flagged", flagged=True),
        _session_entity("clear"),
    ]
    adapter.ttl_expired_uuids = [{"uuid": "covered"}, {"uuid": "stale"}]
    list_rows = adapter.fetch_session_entities

    def list_then_erase(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = list_rows(*args, **kwargs)
        adapter.erase_covered = set(covered)
        return rows

    adapter.fetch_session_entities = list_then_erase
    progress: list[str] = []

    async def on_progress(_done: int, _total: int, label: str) -> None:
        progress.append(label)

    service = LifecycleService(graph_adapter=adapter, graphiti_client=stub_graphiti_client)
    if entry == "recover_orphans":
        result = await service.recover_orphans(on_progress=on_progress)
    else:
        result = await service.consolidate_session("s-1", on_progress=on_progress)

    embedded = [c["exclude_uuid"] for c in stub_graphiti_client.count_similar_by_cosine_calls]
    assert embedded == ["clear"]
    assert [c["query"] for c in stub_graphiti_client.search_scored_calls] == ["content of clear"]
    assert set(adapter.promoted_nodes) == {"clear"}
    assert adapter.deleted_session_nodes == ["stale"] and result.deleted == 1
    assert "name-of-clear" in progress
    reported = f"{progress} {result!r}"
    assert "name-of-covered" not in reported and "content of covered" not in reported


# --------------------------------------------------------------------------- recall recheck

_SPAN = "SECRET-SPAN-91 postcards"
_VIEW_NAME = "SECRET-VIEW-37 postcards"
_HISTORY_SPAN = "SECRET-HISTORY-17 postcards"
_UNCOVERED_SPAN = "12 coins in an uncovered jar"
_CONTRIBUTOR_SPAN = "SECRET-CONTRIBUTOR rare coins"


async def _render(response: Any) -> str:
    recall = AsyncMock()
    recall.recall = AsyncMock(return_value=response)
    built = await ContextBuilderService(recall_service=recall).build_context("q", max_tokens=4000)
    return built.context


async def _recall_while_erasing(
    client: Any, adapter: Any, lane: str, covered: set[str]
) -> tuple[Any, str]:
    """Recall in which the erase of ``covered`` begins right after the lane has read its rows."""
    _setup_search_and_metadata(client, adapter)
    observations = [
        {**_postcard_observation_hit()[0], "stated_span": _SPAN},
        {**_other_slot_hit(), "stated_span": _UNCOVERED_SPAN},
    ]
    history = _postcard_history_view() if lane == "history" else None
    if history:
        history["entries"][0]["stated_span"] = _HISTORY_SPAN
    state = {**_state_view(), "name": _VIEW_NAME} if lane == "state" else None
    _setup_observation_lane(adapter, obs_hit=observations, history_view=history, state_view=state)
    # Only the postcard slot has a View.
    adapter.fetch_current_scalar_view_for_slot = (
        lambda **slot: state if slot["attribute"] == "postcard_count" else None
    )
    adapter.fetch_scalar_history = (
        lambda **slot: history if slot["attribute"] == "postcard_count" else None
    )

    def then_erase(read: Any) -> Any:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            rows = read(*args, **kwargs)
            adapter.erase_covered = set(covered)
            return rows

        return wrapped

    for name in (
        "search_assertion_embeddings",
        "fetch_current_scalar_view_for_slot",
        "fetch_scalar_history",
    ):
        setattr(adapter, name, then_erase(getattr(adapter, name)))
    contributor = {
        "assertion_id": "assert-current",
        "relation": "CURRENT_ANCHOR",
        "operation": "absolute",
        "value": 37,
        "stated_span": _CONTRIBUTOR_SPAN,
        "valid_at": "2026-07-02T00:00:00+00:00",
        "evidence_tier": "user",
        "episode_uuid": "ep-current",
    }
    adapter.fetch_scalar_authority_contributors = lambda **_kw: {
        "contributors": [contributor], "total": 1, "next_offset": None,
    }
    service = _svc(client, adapter, scalar_history_enabled=lane == "history")
    response = await service.recall("how many postcards do I have", namespace="proj")
    return response, f"{response!r}\n{await _render(response)}"


@pytest.mark.parametrize(
    ("lane", "covered", "secret"),
    [
        pytest.param("observation", {"obs-postcards-1"}, _SPAN, id="observation"),
        pytest.param("state", {"sv-1"}, _VIEW_NAME, id="state_view"),
        pytest.param("state", {"sv-1"}, _CONTRIBUTOR_SPAN, id="state_view_contributor_text"),
        pytest.param("history", {"history-view-postcards"}, _HISTORY_SPAN, id="history_view"),
        pytest.param("state", {"assert-current"}, _CONTRIBUTOR_SPAN, id="covered_assertion_text"),
        pytest.param("state", {"assert-current"}, _VIEW_NAME, id="covered_assertion_view"),
    ],
)
@pytest.mark.asyncio
async def test_recall_drops_what_an_erase_covered_after_it_was_read(
    stub_graphiti_client: Any,
    stub_memory_graph_adapter: Any,
    lane: str,
    covered: set[str],
    secret: str,
) -> None:
    client, adapter = stub_graphiti_client, stub_memory_graph_adapter
    _, clear = await _recall_while_erasing(client, adapter, lane, set())
    assert secret in clear

    adapter.erase_covered = set()
    response, erased = await _recall_while_erasing(client, adapter, lane, covered)

    assert secret not in erased
    assert _UNCOVERED_SPAN in erased and "obs-other-1" in {row.uuid for row in response.results}


@pytest.mark.parametrize("receipts", ["listed", "unavailable"])
@pytest.mark.parametrize("erase", ["none", "running", "finished"])
@pytest.mark.parametrize("kind", ["as_of", "expired"])
@pytest.mark.asyncio
async def test_recall_keeps_or_drops_a_computed_row_with_the_assertions_behind_it(
    stub_graphiti_client: Any, stub_memory_graph_adapter: Any, kind: str, erase: str, receipts: str
) -> None:
    """Its own id is in no graph: with no erase it must stay, and its contributors decide."""
    adapter = stub_memory_graph_adapter
    _setup_expired_slot(stub_graphiti_client, adapter, founded=True)
    if kind == "as_of":
        state = FoldedScalarState(
            subject_uuid="ent-self", subject_display="user", attribute="owned", scope="",
            value_kind="count", unit="", value=20, valid_at="2026-02-01T00:00:00+00:00",
            contributor_ids=["exp-aid"], effective_tier="user", episode_uuids=[], anchor_value=20,
        )
        adapter.scalar_state_service = lambda: SimpleNamespace(
            fold_entity=lambda *_args, **_kwargs: FoldResult(states=[state]))

    def founded_then_erase(**_kwargs: Any) -> bool:
        if erase == "running":
            adapter.erase_covered = {"exp-aid"}
        elif erase == "finished":
            adapter.erasure_epochs = {"proj": 1}
        return True

    adapter.assertions_have_user_foundation = founded_then_erase
    if receipts == "unavailable":
        adapter.fetch_assertion_contributors = MagicMock(side_effect=RuntimeError("down"))
    question = (
        "how many rare coins did I own as of 2026-03-01" if kind == "as_of"
        else "how many rare coins do I own now"
    )

    response = await _svc(stub_graphiti_client, adapter).recall(question, namespace="proj")

    marker = "as of 2026-03-01 = 20" if kind == "as_of" else "EXPIRED. last known 37"
    rows = [row for row in response.results if marker in row.name]
    verdicts = [v for v in response.authority_layer or () if v.kind == kind]
    expected = 1 if erase == "none" else 0
    assert (len(rows), len(verdicts)) == (expected, expected)


@pytest.mark.parametrize("covered", [False, True], ids=["clear", "covered"])
@pytest.mark.asyncio
async def test_recall_with_no_ranked_rows_rechecks_its_verdicts(
    stub_graphiti_client: Any, stub_memory_graph_adapter: Any, covered: bool
) -> None:
    """A counted total can be answered by its verdict alone; that return path is rechecked too."""
    adapter = stub_memory_graph_adapter
    occurrence = {**_postcard_observation_hit()[0], "operation": "occurrence"}
    _setup_observation_lane(adapter, obs_hit=[occurrence], state_view=_state_view("counted"))
    read = adapter.fetch_current_scalar_view_for_slot

    def then_erase(**slot: Any) -> Any:
        adapter.erase_covered = {"sv-1"} if covered else set()
        return read(**slot)

    adapter.fetch_current_scalar_view_for_slot = then_erase

    response = await _svc(
        stub_graphiti_client, adapter, counting_enabled=True, counting_recall_authority_only=True
    ).recall("how many postcards do I have", namespace="proj")

    assert response.results == [] and response.candidates_evaluated == 0
    assert [v.view_uuid for v in response.authority_layer or ()] == ([] if covered else ["sv-1"])


# --------------------------------------------------------------------------- by-id tools


async def _run_tool(tool: Any, method: str, row: dict[str, Any], **kwargs: str) -> str:
    backend = MagicMock()
    setattr(backend, method, AsyncMock(return_value=row))
    tool.get_backend = lambda: backend
    return text_of(await tool.execute(**kwargs))


@pytest.mark.parametrize("code", _CODES)
@pytest.mark.asyncio
async def test_get_todo_says_a_withheld_todo_is_withheld(code: str) -> None:
    row = {
        "uuid": "todo-9", "status": "open", "priority": "normal", "namespace": "ns",
        "created_at": "2026-01-01T00:00:00+00:00", "content": None, "withheld": code,
        "inbound_links": [], "linked_files": [],
    }

    text = await _run_tool(GetTodoTool(), "get_todo", row, uuid="todo-9")

    assert "todo-9" in text and _MESSAGES[code] in text
    assert "(no content)" not in text


@pytest.mark.parametrize("code", _CODES)
@pytest.mark.asyncio
async def test_get_artifact_says_a_withheld_artifact_is_withheld(code: str) -> None:
    row = {
        "artifact_uuid": "art-9", "artifact_type": "implementation_plan", "status": "draft",
        "namespace": "ns", "title": None, "withheld": code,
    }

    text = await _run_tool(GetArtifactTool(), "get_artifact", row, artifact_uuid="art-9")

    assert "art-9" in text and _MESSAGES[code] in text
    assert "(untitled)" not in text
