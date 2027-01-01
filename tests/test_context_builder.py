"""Unit tests for ContextBuilderService."""

from __future__ import annotations

from dataclasses import replace
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from menhir.domain.recall import (
    QueryPreset,
    RecallResult,
    ScalarAuthorityContributor,
    ScalarAuthorityVerdict,
    ScoredMemory,
    TemporalFact,
    WardenExecutionStatus,
)
from menhir.domain.retrieval_trace_models import RelevanceBreakdown
from menhir.services.context_builder import (
    ContextBuilderService,
    _deduplicate,
    _is_structurally_dense,
    estimate_tokens,
)
from menhir.mcp.tools.recall.build_context import BuildContextTool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DEFAULT_BREAKDOWN = RelevanceBreakdown(
    semantic_similarity=0.9,
    adjacency_bonus=0.0,
    recency_bonus=0.0,
    prominence_bonus=0.0,
    conflict_bonus=0.0,
    type_boost=0.0,
    preset="knowledge",
    alpha=0.2,
    beta=0.1,
    gamma=0.1,
    delta=0.0,
)


def _mem(uuid: str, name: str, content: str, score: float) -> ScoredMemory:
    return ScoredMemory(
        uuid=uuid,
        name=name,
        content=content,
        scope="PERSISTENT",
        memory_type="SEMANTIC",
        final_score=score,
        breakdown=_DEFAULT_BREAKDOWN,
    )


def _recall_result(memories: list[ScoredMemory]) -> RecallResult:
    return RecallResult(
        query="test query",
        preset="knowledge",
        results=memories,
        candidates_evaluated=len(memories),
        nodes_touched=len(memories),
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_packs_structured_authority_before_ranked_memories() -> None:
    base = _recall_result([_mem("old", "I owned 20", "old observation", 0.9)])
    result = RecallResult(
        **{**base.__dict__, "authority_layer": (ScalarAuthorityVerdict(
            kind="current", status="leads", subject_uuid="ent-self", attribute="owned",
            scope="", value_kind="count", unit="", value=37,
            valid_at="2026-07-02T00:00:00+00:00", view_uuid="view-37",
            has_foundation=True,
            contributors=(ScalarAuthorityContributor(
                assertion_id="a37", relation="CURRENT_ANCHOR", operation="absolute",
                value=37, stated_span="I own 37 rare coins",
                valid_at="2026-07-02T00:00:00+00:00", evidence_tier="user",
                episode_uuid="ep37"),), contributors_total=1,
        ),)}
    )

    context = await _build_service(result).build_context("how many now", max_tokens=2000)

    assert context.context.index("[Scalar authority: LEADS]") < context.context.index("[Memory 1]")
    assert "CURRENT_ANCHOR: I own 37 rare coins" in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_flag_off_leaves_context_byte_identical() -> None:
    mem = _mem("old", "I bought", "old obs", 0.9)
    off_result = _recall_result([mem])
    on_result = _recall_result([mem])

    off = await _build_service(off_result).build_context("did I acquire a red notebook today?", max_tokens=2000)
    on = await _build_service(on_result).build_context("did I acquire a red notebook today?", max_tokens=2000)

    assert off.context == on.context
    assert "[Event authority:" not in off.context


def _build_service(recall_result: RecallResult) -> ContextBuilderService:
    mock_recall = AsyncMock()
    mock_recall.recall = AsyncMock(return_value=recall_result)
    return ContextBuilderService(recall_service=mock_recall)


@pytest.mark.asyncio
async def test_verifier_warning_is_atomic_with_memory_budget() -> None:
    memory = replace(_mem("review", "config", "The job is disabled.", .9), needs_review=True,
                     review_reason="verifier changed to true")
    service = _build_service(_recall_result([memory]))
    for budget in (1, 25, 1000):
        context = await service.build_context("config", max_tokens=budget)
        assert ("The job is disabled." in context.context) == ("Review required:" in context.context)
        if "review" in context.memory_ids:
            assert "Verify the source before asserting this memory as current truth." in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_includes_fresh_session_scoped_memories() -> None:
    service = _build_service(_recall_result([]))

    await service.build_context(
        "fresh tracked write",
        namespace="billing",
        preset=QueryPreset.RECENT,
        session_id="session-a",
    )

    service.recall_service.recall.assert_awaited_once_with(
        "fresh tracked write",
        preset=QueryPreset.RECENT,
        namespace="billing",
        include_session=True,
        session_id="session-a",
        include_invalidated=True,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_build_context_defaults_to_the_active_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = MagicMock()
    backend.build_context = AsyncMock(
        return_value={"context": "", "memory_count": 0, "token_estimate": 0}
    )
    tool = BuildContextTool()
    tool.get_backend = MagicMock(return_value=backend)
    monkeypatch.setattr(
        "menhir.mcp.tools.recall.build_context.get_mcp_session",
        lambda: SimpleNamespace(session_id="session-a"),
    )

    await tool.endpoint(query="fresh tracked write")

    assert backend.build_context.await_args.kwargs["session_id"] == "session-a"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_renders_source_time_for_each_memory() -> None:
    older = replace(
        _mem("ratio-6", "French press ratio", "Use 6 oz of water.", 0.9),
        temporal_facts=(TemporalFact(
            fact="French press ratio uses 6 oz of water",
            valid_at="2023-02-11T17:37:00Z",
            invalid_at="2023-06-30T11:33:00Z",
            created_at="2026-07-30T05:00:00Z",
            expired_at="2026-07-30T05:01:00Z",
            is_current_belief=False,
            temporal_role="superseded_belief",
        ),),
    )
    newer = replace(
        _mem("ratio-5", "French press ratio", "Use 5 oz of water.", 0.8),
        temporal_facts=(TemporalFact(
            fact="French press ratio uses 5 oz of water",
            valid_at="2023-06-30T11:33:00Z",
            invalid_at=None,
            created_at="2026-07-30T05:01:00Z",
            expired_at=None,
            is_current_belief=True,
            temporal_role="current_belief",
        ),),
    )

    context = await _build_service(_recall_result([older, newer])).build_context(
        "Did I switch to more or less water?", max_tokens=2000
    )

    assert (
        "2023-02-11T17:37:00Z through 2023-06-30T11:33:00Z"
        " | French press ratio uses 6 oz of water"
    ) in context.context
    assert "2023-06-30T11:33:00Z | French press ratio uses 5 oz of water" in context.context
    assert "belief: superseded belief" in context.context
    assert "belief: current belief" in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_marks_missing_source_time_unknown_without_using_belief_time() -> None:
    memory = replace(
        _mem("ratio", "French press ratio", "Use 5 oz of water.", 0.9),
        temporal_facts=(TemporalFact(
            fact="French press ratio uses 5 oz of water",
            valid_at=None,
            invalid_at=None,
            created_at="2026-07-30T05:00:00Z",
            expired_at=None,
            is_current_belief=True,
            temporal_role="current_belief",
        ),),
    )

    context = await _build_service(_recall_result([memory])).build_context(
        "When was this true?", max_tokens=2000
    )

    assert "unknown | French press ratio uses 5 oz of water" in context.context
    assert "2026-07-30T05:00:00Z" not in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_marks_memory_without_temporal_facts_source_time_unknown() -> None:
    recall_service = AsyncMock()
    recall_service.recall = AsyncMock(return_value=_recall_result([
        _mem("ratio", "French press ratio", "Use 5 oz of water.", 0.9)
    ]))
    context = await ContextBuilderService(recall_service=recall_service).build_context(
        "When was this true?", max_tokens=2000
    )

    assert "Source time: unknown." in context.context
    assert recall_service.recall.await_args.kwargs["include_invalidated"] is True


# ---------------------------------------------------------------------------
# Configured Warden profiles
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("warden,sources,expected", [
    (False, ["claude-code"], {"entity-1", "entity-2"}),
    (True, ["claude-code"], {"entity-1"}),
    (True, [], {"entity-1"}),
])
async def test_context_applies_configured_warden_profile(
    stub_graphiti_client, stub_memory_graph_adapter, warden, sources, expected,
) -> None:
    from menhir.config import MemorySettings
    from tests.test_recall_service import _build_recall_service, _two_cands

    _two_cands(
        stub_graphiti_client, stub_memory_graph_adapter,
        c1="Alice currently lives in Leeds", c2="Alice formerly lived in York",
        extra2={"expired_at": "2025-02-01", "created_at": "2025-01-01"},
    )
    for row in stub_memory_graph_adapter.candidate_metadata:
        row["namespace"] = "conversation"
    stub_memory_graph_adapter.candidate_provenance_rows = [
        {"uuid": uuid, "evidence_node_kinds": [], "anchor_projects": [], "episode_sources": sources}
        for uuid in ("entity-1", "entity-2")
    ]
    from dataclasses import replace

    tuning = replace(
        MemorySettings().retrieval_tuning(),
        enable_warden_gate=warden, enable_source_memories=False,
    )
    recall = _build_recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    recalled = await recall.recall("Where does Alice live?", namespace="conversation", tuning=tuning)
    context = await ContextBuilderService(recall_service=recall, retrieval_tuning=tuning).build_context(
        "Where does Alice live?", namespace="conversation", max_tokens=2000,
    )
    assert {row.uuid for row in recalled.results} == expected
    assert set(context.memory_ids) == expected
    assert context.memory_count == len(expected)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_without_tuning_preserves_existing_call_shape() -> None:
    recall = AsyncMock()
    recall.recall.return_value = _recall_result([])
    await ContextBuilderService(recall_service=recall).build_context("test")
    assert "tuning" not in recall.recall.await_args.kwargs


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, {}),
        ({"limit": 7}, {"limit": 7, "limit_is_explicit": True}),
        ({"counted_verdict_limit": 0}, {"counted_verdict_limit": 0}),
        (
            {"limit": 50, "counted_verdict_limit": 3},
            {"limit": 50, "limit_is_explicit": True, "counted_verdict_limit": 3},
        ),
    ],
)
async def test_context_forwards_recall_limits_only_when_set(given, expected) -> None:
    recall = AsyncMock()
    recall.recall.return_value = _recall_result([])
    await ContextBuilderService(recall_service=recall).build_context("test", **given)
    kwargs = recall.recall.await_args.kwargs
    keys = {"limit", "limit_is_explicit", "counted_verdict_limit"}
    assert {k: v for k, v in kwargs.items() if k in keys} == expected


_MCP_PAYLOAD = {"context": "packed", "memory_count": 0, "token_estimate": 1,
                "estimation_mode": "tokenizer", "memory_ids": [], "truncated": False}


def _mcp_tool(monkeypatch) -> tuple[BuildContextTool, AsyncMock]:
    monkeypatch.setattr("menhir.mcp.tools.recall.build_context._build_temporal_header", lambda _sid: None)
    monkeypatch.setattr("menhir.mcp.formatters.session_start_warning_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr("menhir.mcp.recall_query_log.log_recall_query", lambda *a, **k: None)
    backend = AsyncMock(return_value=dict(_MCP_PAYLOAD))
    tool = BuildContextTool()
    tool.get_backend = MagicMock(return_value=SimpleNamespace(build_context=backend))
    return tool, backend


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, {}),
        ({"limit": 1}, {"limit": 1}),
        ({"counted_verdict_limit": 0}, {"counted_verdict_limit": 0}),
        ({"limit": 50, "counted_verdict_limit": 50}, {"limit": 50, "counted_verdict_limit": 50}),
    ],
)
async def test_mcp_build_context_forwards_limits_only_when_set(monkeypatch, given, expected) -> None:
    tool, backend = _mcp_tool(monkeypatch)
    await tool.endpoint("q", session_id="s", **given)
    kwargs = backend.await_args.kwargs
    assert {k: v for k, v in kwargs.items() if k in {"limit", "counted_verdict_limit"}} == expected


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "field"),
    [
        ({"limit": 0}, "limit"), ({"limit": 51}, "limit"), ({"limit": True}, "limit"),
        ({"limit": "5"}, "limit"),
        ({"counted_verdict_limit": -1}, "counted_verdict_limit"),
        ({"counted_verdict_limit": 51}, "counted_verdict_limit"),
        ({"counted_verdict_limit": True}, "counted_verdict_limit"),
        ({"counted_verdict_limit": 1.5}, "counted_verdict_limit"),
    ],
)
async def test_mcp_build_context_refuses_bad_limits_without_backend_call(
    monkeypatch, given, field
) -> None:
    from menhir.mcp.telemetry.tracker import McpToolRefusal

    tool, backend = _mcp_tool(monkeypatch)
    with pytest.raises(McpToolRefusal, match=field):
        await tool.endpoint("q", session_id="s", **given)
    backend.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("given", [{}, {"limit": 12, "counted_verdict_limit": 0}])
async def test_mcp_build_context_function_passes_limits_to_the_tool(monkeypatch, given) -> None:
    from menhir.mcp.tools.recall.build_context import build_context

    execute = AsyncMock(return_value="packed")
    monkeypatch.setattr(BuildContextTool, "execute", execute)
    await build_context("q", **given)
    sent = execute.await_args.kwargs
    assert sent["limit"] == given.get("limit")
    assert sent["counted_verdict_limit"] == given.get("counted_verdict_limit")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("given", [{}, {"limit": 12}])
async def test_mcp_build_context_logs_the_limit_only_when_given(monkeypatch, given) -> None:
    tool, _backend = _mcp_tool(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr("menhir.mcp.recall_query_log.log_recall_query", log)
    await tool.endpoint("q", session_id="s", **given)
    _operation, payload, context = log.call_args.args
    assert payload["preset"] == "knowledge"
    assert context == {"namespace": None, **given}


@pytest.mark.unit
def test_mcp_build_context_schema_publishes_limit_ranges() -> None:
    from menhir.mcp.tools.recall.build_context import build_context
    from pydantic import TypeAdapter

    props = TypeAdapter(build_context).json_schema()["properties"]
    assert any(b.get("minimum") == 1 and b.get("maximum") == 50 for b in props["limit"]["anyOf"])
    assert any(
        b.get("minimum") == 0 and b.get("maximum") == 50
        for b in props["counted_verdict_limit"]["anyOf"]
    )


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------


@pytest.fixture
def special_token_encoding(monkeypatch: pytest.MonkeyPatch):
    """A one-token-per-byte tiktoken encoding, so no vocabulary download is needed."""
    tiktoken = pytest.importorskip("tiktoken")
    encoding = tiktoken.Encoding(
        "bytes", pat_str=r"(?s:.)", mergeable_ranks={bytes([i]): i for i in range(256)},
        special_tokens={"<|endoftext|>": 256})
    monkeypatch.setattr("menhir.services.context_builder._tiktoken_enc", encoding)
    monkeypatch.setattr("menhir.services.context_builder._tiktoken_available", True)


class TestTokenEstimation:
    def test_tiktoken_mode_when_available(self):
        """estimate_tokens uses tiktoken when the library is importable."""
        with patch(
            "menhir.services.context_builder._tiktoken_available", True
        ), patch(
            "menhir.services.context_builder._tiktoken_enc"
        ) as mock_enc:
            mock_enc.encode.return_value = [1, 2, 3, 4, 5]
            count, mode = estimate_tokens("hello world")
            assert mode == "tokenizer"
            assert count == 5
            mock_enc.encode.assert_called_once_with("hello world", disallowed_special=())

    def test_special_token_text_is_counted_as_ordinary_text(self, special_token_encoding):
        """Memory text may quote a tokenizer marker; tiktoken raises on it by default."""
        text = "note: <|endoftext|> marks the end"
        assert estimate_tokens(text) == (len(text), "tokenizer")

    def test_hook_lists_render_a_pinned_memory_with_a_special_token(self, special_token_encoding):
        from menhir.cli.output import format_hook_output

        pinned = [{"uuid": "p1", "name": "marker", "content": "ends with <|endoftext|> here"}]
        output = format_hook_output(
            pinned, None, None, None, None, todos=[], temporal_memories=[], max_tokens=2000)
        assert "<|endoftext|>" in output

    def test_heuristic_fallback_when_tiktoken_unavailable(self):
        """estimate_tokens falls back to len/3 heuristic when tiktoken is absent."""
        with patch(
            "menhir.services.context_builder._tiktoken_available", False
        ), patch(
            "menhir.services.context_builder._tiktoken_enc", None
        ):
            text = "a" * 30
            count, mode = estimate_tokens(text)
            assert mode == "heuristic"
            assert count == math.ceil(30 / 3)

    def test_heuristic_rounds_up(self):
        """Heuristic token estimate uses ceil so partial tokens round up."""
        with patch(
            "menhir.services.context_builder._tiktoken_available", False
        ), patch(
            "menhir.services.context_builder._tiktoken_enc", None
        ):
            text = "a" * 10  # 10 / 3 = 3.33 -> ceil = 4
            count, mode = estimate_tokens(text)
            assert mode == "heuristic"
            assert count == 4


# ---------------------------------------------------------------------------
# Deduplication
# ---------------------------------------------------------------------------


class TestDeduplication:
    def test_exact_duplicates_keep_higher_scorer(self):
        """Exact-text duplicates collapse, keeping the highest-scoring one."""
        m1 = _mem("a", "fact", "The sky is blue", 0.8)
        m2 = _mem("b", "fact", "The sky is blue", 0.9)
        result = _deduplicate([m1, m2])
        assert len(result) == 1
        assert result[0].uuid == "b"

    def test_near_duplicates_removed_by_jaccard(self):
        """Memories with Jaccard > 0.8 are treated as redundant."""
        # These share most words -- Jaccard will be high
        m1 = _mem("a", "fact", "the quick brown fox jumps over the lazy dog", 0.9)
        m2 = _mem("b", "fact", "the quick brown fox jumps over the lazy cat", 0.7)
        # word sets: {the, quick, brown, fox, jumps, over, lazy, dog}
        #        vs  {the, quick, brown, fox, jumps, over, lazy, cat}
        # intersection = 7, union = 9 -> Jaccard = 7/9 = 0.778 < 0.8
        # Need higher overlap for >0.8 -- use nearly identical text
        m1 = _mem("a", "name", "alpha beta gamma delta epsilon zeta", 0.9)
        m2 = _mem("b", "name", "alpha beta gamma delta epsilon zeta eta", 0.7)
        # words a: {alpha, beta, gamma, delta, epsilon, zeta} = 6
        # words b: {alpha, beta, gamma, delta, epsilon, zeta, eta} = 7
        # intersection = 6, union = 7 -> Jaccard = 6/7 = 0.857 > 0.8
        result = _deduplicate([m1, m2])
        assert len(result) == 1
        assert result[0].uuid == "a"

    def test_distinct_memories_kept(self):
        """Memories with low Jaccard overlap are both kept."""
        m1 = _mem("a", "weather", "The weather is sunny today", 0.9)
        m2 = _mem("b", "code", "Python uses indentation for blocks", 0.8)
        result = _deduplicate([m1, m2])
        assert len(result) == 2

    def test_empty_list(self):
        """Deduplication on an empty list returns empty."""
        assert _deduplicate([]) == []

    @pytest.mark.parametrize("first, second", [
        ("The deploy window for the billing service is Tuesday at 3pm Eastern",
         "The deploy window for the billing service is Thursday at 3pm Eastern"),
        ("the main store for the new billing service is postgres today",
         "the main store for the new billing service is mysql today"),
        ("The request timeout for the billing service in seconds is 1.5",
         "The request timeout for the billing service in seconds is 15"),
        ("The clock offset in hours for the new billing service is -5", "The clock offset in hours for the new billing service is 5"),
        ("The late payment fee for the new billing service is 5%", "The late payment fee for the new billing service is $5"),
        ("The billing service for our team must never silently drop a note", "The billing service for our team must never silently drop a not"),
        ("The billing service retries each failed call 3 times", "The billing service retries each failed call times"),
        ("The billing service is ready for the public launch", "The billing service is not ready for the public launch"),
        ("The person who owns the billing service is Dana", "The person who owns the billing service is Dana Kim"),
        ("The billing team moved from Austin to Denver last spring",
         "The billing team moved from Denver to Austin last spring"),
    ])
    def test_near_duplicates_with_different_values_are_both_kept(self, first, second):
        """The higher scorer must not hide a memory that says something else (#1905)."""
        result = _deduplicate([_mem("a", "fact", first, 0.9), _mem("b", "fact", second, 0.8)])
        assert [m.uuid for m in result] == ["a", "b"]

    @pytest.mark.parametrize("second", [
        "the deploy window for the billing service is Tuesday at 3pm Eastern.",
        "Deploy window for the billing service is Tuesday at 3pm Eastern",
        "The deploy windows for the billing service is Tuesday at 3pm Eastern",
        "The deploy window for the billing service is usually Tuesday at 3pm Eastern",
    ])
    def test_copies_that_differ_in_wording_are_still_combined(self, second):
        first = "The deploy window for the billing service is Tuesday at 3pm Eastern"
        result = _deduplicate([_mem("a", "fact", first, 0.9), _mem("b", "fact", second, 0.8)])
        assert [m.uuid for m in result] == ["a"]

    @pytest.mark.parametrize("one, many", [
        ("host", "hosts"), ("box", "boxes"), ("policy", "policies"), ("branch", "branches"), ("cache", "caches")])
    def test_copies_that_differ_in_a_plural_are_still_combined(self, one, many):
        text = "The billing service team always checks the {} by hand before every single release"
        result = _deduplicate([
            _mem("a", "fact", text.format(one), 0.9), _mem("b", "fact", text.format(many), 0.8)])
        assert [m.uuid for m in result] == ["a"]

    def test_never_dedup_across_claim_shapes(self):
        """Claim shapes (view_kind values) prevent dedup — a View never collapses against
        an episode with lexically similar content if they have different view_kinds."""
        # Counter-View surface (user metric): "user bike_spend = 185"
        view_mem = ScoredMemory(
            uuid="view-1",
            name="user bike_spend",
            content="user bike_spend = 185",
            scope="PERSISTENT",
            memory_type="VIEW",
            final_score=0.9,
            breakdown=_DEFAULT_BREAKDOWN,
            view_kind="counter_view",  # claim shape is set
        )
        # Episode narrating the same numbers
        episode_mem = ScoredMemory(
            uuid="episode-1",
            name="spending summary",
            content="user bike_spend 185 recorded today",
            scope="PERSISTENT",
            memory_type="EPISODIC",
            final_score=0.7,
            breakdown=_DEFAULT_BREAKDOWN,
            view_kind=None,  # no claim shape
        )
        result = _deduplicate([view_mem, episode_mem])
        # Both should survive because they have different claim shapes
        assert len(result) == 2
        assert {m.uuid for m in result} == {"view-1", "episode-1"}


# ---------------------------------------------------------------------------
# Budget truncation
# ---------------------------------------------------------------------------


class TestBudgetTruncation:
    @pytest.mark.asyncio
    async def test_truncation_when_budget_exceeded(self):
        """Memories that would exceed the token budget are dropped."""
        # Create several memories with lengthy, varied content so each
        # memory consumes a meaningful number of tokens regardless of mode.
        memories = [
            _mem(
                f"m{i}",
                f"Memory {i}",
                f"The quick brown fox number {i} jumps over the lazy dog repeatedly " * 10,
                1.0 - i * 0.1,
            )
            for i in range(10)
        ]
        svc = _build_service(_recall_result(memories))

        # With a small budget, not all 10 memories can fit
        result = await svc.build_context("test", max_tokens=100)
        assert result.truncated is True
        assert result.memory_count < 10

    @pytest.mark.asyncio
    async def test_no_truncation_when_within_budget(self):
        """All memories fit when the budget is generous."""
        memories = [_mem("a", "small", "hi", 0.9)]
        svc = _build_service(_recall_result(memories))

        result = await svc.build_context("test", max_tokens=5000)
        assert result.truncated is False
        assert result.memory_count == 1

    @pytest.mark.asyncio
    async def test_empty_recall_produces_empty_context(self):
        """No memories yields an explicit 'nothing found' message (abstention honesty)."""
        svc = _build_service(_recall_result([]))
        result = await svc.build_context("test")
        # Abstention honesty: when recall returns zero results, render explicit message
        assert result.context == "Memory: nothing relevant found for this query."
        # memory_count tracks actual memories, not the abstention message
        assert result.memory_count == 0
        assert result.truncated is False


# ---------------------------------------------------------------------------
# Heuristic mode budget fraction
# ---------------------------------------------------------------------------


class TestHeuristicBudgetFraction:
    @pytest.mark.asyncio
    async def test_heuristic_mode_halves_budget(self):
        """In heuristic mode the effective budget is floor(max_tokens * 0.5)."""
        memories = [
            _mem(f"m{i}", f"Memory {i}", "word " * 50, 1.0 - i * 0.1)
            for i in range(20)
        ]
        svc = _build_service(_recall_result(memories))

        with patch(
            "menhir.services.context_builder._tiktoken_available", False
        ), patch(
            "menhir.services.context_builder._tiktoken_enc", None
        ), patch(
            "menhir.services.context_builder._ESTIMATION_MODE", "heuristic"
        ):
            result = await svc.build_context("test", max_tokens=200)

        # Effective budget should be floor(200 * 0.5) = 100 heuristic tokens
        assert result.estimation_mode == "heuristic"
        assert result.token_estimate <= 100


# ---------------------------------------------------------------------------
# Dense content 1.3x token adjustment
# ---------------------------------------------------------------------------


class TestDenseContentAdjustment:
    def test_structurally_dense_detection(self):
        """Text with >15% special symbols is flagged as dense."""
        dense = "{{{[[[())]]]}}}"  # all symbols
        assert _is_structurally_dense(dense) is True

        plain = "the quick brown fox"
        assert _is_structurally_dense(plain) is False

        assert _is_structurally_dense("") is False

    @pytest.mark.asyncio
    async def test_dense_content_inflates_token_count_in_heuristic_mode(self):
        """Dense content gets 1.3x token adjustment, fitting fewer memories."""
        # Build content that is structurally dense (>15% symbols)
        # symbols = {, }, [, ], (, ), <, >, :, ;, =, `
        dense_content = '{"key": [1, 2, 3], "val": {"a": true, "b": false}}'
        plain_content = "this is a plain english sentence with no special symbols at all"

        # Ensure the dense content IS actually dense
        assert _is_structurally_dense(dense_content) is True
        assert _is_structurally_dense(plain_content) is False

        mem_dense = [_mem(f"d{i}", f"Dense {i}", dense_content, 0.9 - i * 0.05) for i in range(10)]
        mem_plain = [_mem(f"p{i}", f"Plain {i}", plain_content, 0.9 - i * 0.05) for i in range(10)]

        with patch(
            "menhir.services.context_builder._tiktoken_available", False
        ), patch(
            "menhir.services.context_builder._tiktoken_enc", None
        ), patch(
            "menhir.services.context_builder._ESTIMATION_MODE", "heuristic"
        ):
            svc_dense = _build_service(_recall_result(mem_dense))
            result_dense = await svc_dense.build_context("test", max_tokens=400)

            svc_plain = _build_service(_recall_result(mem_plain))
            result_plain = await svc_plain.build_context("test", max_tokens=400)

        # Dense memories should fit fewer items (or equal, but never more)
        assert result_dense.memory_count <= result_plain.memory_count


# ---------------------------------------------------------------------------
# include_scores flag
# ---------------------------------------------------------------------------


class TestIncludeScores:
    @pytest.mark.asyncio
    async def test_scores_included_in_output(self):
        """include_scores=True embeds the score in each memory line."""
        memories = [_mem("a", "Test Fact", "some content", 0.85)]
        svc = _build_service(_recall_result(memories))

        result = await svc.build_context("test", include_scores=True, max_tokens=5000)
        assert "(score: 0.85)" in result.context

    @pytest.mark.asyncio
    async def test_scores_excluded_by_default(self):
        """By default, scores are not shown in the context output."""
        memories = [_mem("a", "Test Fact", "some content", 0.85)]
        svc = _build_service(_recall_result(memories))

        result = await svc.build_context("test", max_tokens=5000)
        assert "(score:" not in result.context
        assert "[Memory 1]" in result.context


# ---------------------------------------------------------------------------
# ContextResult metadata
# ---------------------------------------------------------------------------


class TestContextResultMetadata:
    @pytest.mark.asyncio
    async def test_result_contains_memory_ids(self):
        """The returned result includes the UUIDs of packed memories."""
        memories = [
            _mem("uuid-1", "First", "aaa", 0.9),
            _mem("uuid-2", "Second", "bbb", 0.8),
        ]
        svc = _build_service(_recall_result(memories))

        result = await svc.build_context("test", max_tokens=5000)
        assert "uuid-1" in result.memory_ids
        assert "uuid-2" in result.memory_ids

    @pytest.mark.asyncio
    async def test_preset_propagated(self):
        """The preset value is included in the result."""
        svc = _build_service(_recall_result([]))
        result = await svc.build_context("test", preset=QueryPreset.RECENT)
        assert result.preset == "recent"

    @pytest.mark.asyncio
    async def test_query_preserved(self):
        """The original query string is preserved in the result."""
        svc = _build_service(_recall_result([]))
        result = await svc.build_context("my query")
        assert result.query == "my query"


# ---------------------------------------------------------------------------
# TODO integration — token budget contract
# ---------------------------------------------------------------------------


class TestTodoBudgetContract:
    @pytest.mark.asyncio
    async def test_todo_tokens_included_in_estimate(self):
        """token_estimate must include the TODO section — not just memories."""
        mock_adapter = MagicMock()
        mock_adapter.list_todos_matching_query.return_value = [
            {"uuid": "t1", "content": "Fix the auth middleware error handling", "priority": "high", "code_ref": "src/api.py:10"},
        ]
        mock_recall = AsyncMock()
        mock_recall.recall = AsyncMock(return_value=_recall_result([]))
        svc = ContextBuilderService(recall_service=mock_recall, graph_adapter=mock_adapter)

        result = await svc.build_context("auth middleware", max_tokens=500)

        assert "Related open TODOs" in result.context
        assert result.token_estimate > 0  # includes todo section tokens

    @pytest.mark.asyncio
    async def test_todo_tokens_reserved_from_budget(self):
        """Memories must be packed against (max_tokens - todo_tokens), not max_tokens."""
        # Use a very tight budget so that if TODOs were not pre-reserved, at least
        # one memory that should be squeezed out would fit.
        todo_content = "Fix the auth middleware error handling in the routes module"
        mock_adapter = MagicMock()
        mock_adapter.list_todos_matching_query.return_value = [
            {"uuid": "t1", "content": todo_content, "priority": "high", "code_ref": None},
        ]
        # Each memory line is ~60 chars → ~20 tokens each
        many_memories = [_mem(f"m{i}", f"Memory {i}", "x" * 50, 0.9 - i * 0.01) for i in range(20)]
        mock_recall = AsyncMock()
        mock_recall.recall = AsyncMock(return_value=_recall_result(many_memories))
        svc = ContextBuilderService(recall_service=mock_recall, graph_adapter=mock_adapter)

        result_with_todos = await svc.build_context("auth middleware", max_tokens=300)

        # Build same context without todos for comparison
        svc_no_todos = _build_service(_recall_result(many_memories))
        result_no_todos = await svc_no_todos.build_context("auth middleware", max_tokens=300)

        # With todos reserving budget, fewer memories should fit
        assert result_with_todos.memory_count <= result_no_todos.memory_count
        # Total token estimate should not exceed max_tokens (within estimation variance)
        assert result_with_todos.token_estimate <= 300 * 1.1  # 10% tolerance for estimation

    @pytest.mark.asyncio
    async def test_todo_lookup_receives_caller_namespace(self):
        """Scoped context always uses the separately verified TODO lookup."""
        mock_adapter = MagicMock()
        mock_adapter.list_scoped_context_todos.return_value = []
        mock_recall = AsyncMock()
        mock_recall.recall = AsyncMock(return_value=_recall_result([]))
        svc = ContextBuilderService(recall_service=mock_recall, graph_adapter=mock_adapter)

        await svc.build_context("auth middleware", namespace="ns-a")

        mock_adapter.list_scoped_context_todos.assert_called_once_with(
            "auth middleware", limit=3, namespace="ns-a"
        )
        mock_adapter.list_todos_matching_query.assert_not_called()

    @pytest.mark.asyncio
    async def test_scoped_todo_lookup_unavailable_does_not_fall_back(self):
        recall = AsyncMock(return_value=_recall_result([_mem("a", "Fact", "content", 0.9)]))
        legacy_lookup = MagicMock(return_value=[])
        svc = ContextBuilderService(
            recall_service=SimpleNamespace(recall=recall),
            graph_adapter=SimpleNamespace(list_todos_matching_query=legacy_lookup),
        )

        result = await svc.build_context("query", namespace="ns-a", max_tokens=500)

        assert "Fact" in result.context
        assert "Related open TODOs" not in result.context
        legacy_lookup.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_todos_no_section(self):
        """When no matching TODOs exist the section is not appended."""
        mock_adapter = MagicMock()
        mock_adapter.list_todos_matching_query.return_value = []
        mock_recall = AsyncMock()
        mock_recall.recall = AsyncMock(return_value=_recall_result([]))
        svc = ContextBuilderService(recall_service=mock_recall, graph_adapter=mock_adapter)

        result = await svc.build_context("anything", max_tokens=500)

        assert "Related open TODOs" not in result.context
        # Abstention honesty: empty results produce a "nothing found" message
        assert "nothing relevant found" in result.context
        assert result.token_estimate > 0  # message consumes tokens

    @pytest.mark.asyncio
    async def test_todo_adapter_exception_does_not_crash(self):
        """A failing graph_adapter must not propagate — context is returned without todos."""
        mock_adapter = MagicMock()
        mock_adapter.list_todos_matching_query.side_effect = RuntimeError("db down")
        mock_recall = AsyncMock()
        mock_recall.recall = AsyncMock(return_value=_recall_result([_mem("a", "Fact", "content", 0.9)]))
        svc = ContextBuilderService(recall_service=mock_recall, graph_adapter=mock_adapter)

        result = await svc.build_context("query", max_tokens=500)

        assert "Fact" in result.context
        assert "Related open TODOs" not in result.context


@pytest.mark.asyncio
@pytest.mark.parametrize("state,note", [
    ({"status": "completed"}, "not an outstanding obligation"),
    ({"artifact_status": "historical", "superseded_by": "new"}, "not current guidance"),
])
async def test_context_lifecycle_label_is_atomic_under_budget(state, note):
    memory = replace(_mem("history", "Task", "Submit report by Friday", 0.9), **state)
    builder = _build_service(_recall_result([memory]))
    for budget in (50, 100, 2000):
        result = await builder.build_context("task", max_tokens=budget)
        if "Submit report by Friday" in result.context:
            assert note in result.context
        assert result.token_estimate <= budget
    result = await builder.build_context("task", max_tokens=2000)
    assert note in result.context


@pytest.mark.parametrize("historical", [
    {"status": "completed"}, {"artifact_status": "historical"}, {"superseded_by": "new"},
])
def test_context_dedup_preserves_active_and_historical_same_instruction(historical):
    active = _mem("active", "Task", "Submit report by Friday", 0.8)
    old = replace(active, uuid="history", final_score=0.9, **historical)
    assert {m.uuid for m in _deduplicate([old, active])} == {"active", "history"}
    almost_same = replace(active, uuid="similar", content="Submit the report by Friday")
    assert {m.uuid for m in _deduplicate([old, almost_same])} == {"similar", "history"}


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, 1, 25, 100, 180, 350])
@pytest.mark.parametrize("mode", ["tokenizer", "heuristic"])
async def test_context_budget_holds_for_todos_abstention_and_notices(monkeypatch, budget, mode):
    from menhir.services import context_builder as cb

    if mode == "heuristic":
        monkeypatch.setattr(cb, "_ESTIMATION_MODE", mode)
        monkeypatch.setattr(cb, "_tiktoken_available", False)

    adapter = MagicMock()
    adapter.list_todos_matching_query.return_value = [
        {"uuid": "too-big", "content": "irrelevant", "code_ref": "wrong/" + "行字/" * 500},
        {"uuid": "bounded", "content": "format\r\n  \r\nrows", "code_ref": "tools/table.py"},
    ]
    result = replace(
        _recall_result([_mem("not-shown", "Ranked candidate", "retained content", 0.9)]),
        warden_notice="coverage " + "warning " * 800,
        query_hint="hint " + "extra " * 800,
        search_error="secret class/message should not surface",
        note="status " + "details " * 800,
    )
    service = _build_service(result)
    service.graph_adapter = adapter
    packed = await service.build_context("format rows", max_tokens=budget)

    assert packed.token_estimate == cb.estimate_tokens(packed.context)[0]
    assert packed.token_estimate <= (budget // 2 if mode == "heuristic" else budget)
    assert packed.memory_ids == []
    assert packed.truncated
    assert "not-shown" not in packed.context and "Ranked candidate" not in packed.context
    assert "secret class/message" not in packed.context and "wrong/" not in packed.context
    assert "nothing relevant found" not in packed.context
    if "Related open TODOs" in packed.context:
        assert "format\nrows" in packed.context or "format\n rows" in packed.context


@pytest.mark.asyncio
async def test_context_search_unavailable_is_not_zero_match():
    result = replace(_recall_result([]), search_error="provider context should not surface")
    packed = await _build_service(result).build_context("query")
    assert "search unavailable" in packed.context
    assert "nothing relevant found" not in packed.context
    assert "provider context" not in packed.context


def test_context_dedup_keeps_distinct_lifecycle_and_warning_annotations():
    normal = _mem("ordinary", "Task", "Submit report by Friday", 0.95)
    future = replace(normal, uuid="superseded", is_superseded_view=True, final_score=0.8)
    warning = replace(normal, uuid="review", needs_review=True, review_reason="owner changed", final_score=0.7)
    stale = replace(normal, uuid="stale", stale_anchor_info={"stale_anchor": True, "path": "src/report.py"})
    assert [m.uuid for m in _deduplicate([normal, future, warning, stale])] == [
        "ordinary", "superseded", "review", "stale",
    ]
    # The old UUID-keyed normalization overwrote one of these distinct texts.
    other = replace(normal, content="Trip to the market")
    assert len(_deduplicate([normal, other])) == 2
    punctuation = replace(normal, uuid="punctuation", content="?")
    assert len(_deduplicate([punctuation, replace(punctuation, uuid="other", content="!!!")])) == 2


def test_context_dedup_ignores_provenance_details_that_are_not_shown():
    def said(uuid: str, said_by: str, first_seen: str) -> object:
        return replace(
            _mem(uuid, "Task", "Submit report by Friday", 0.9),
            provenance={"said_by": said_by, "sources": ["chat"], "first_seen_at": first_seen,
                        "turn_evidence_ids": [f"turn-{uuid}"]},
        )

    copies = [said("a", "agent", "2024-06-01"), said("b", "agent", "2024-06-02"), said("c", "agent", "2024-06-03")]
    assert [m.uuid for m in _deduplicate(copies)] == ["a"]
    # A different visible label still keeps both rows.
    assert [m.uuid for m in _deduplicate([copies[0], said("d", "mixed", "2024-06-01")])] == ["a", "d"]


@pytest.mark.asyncio
@pytest.mark.parametrize("max_tokens", [0, 99, 10001, True])
async def test_public_mcp_budget_is_validated_before_backend(max_tokens):
    from menhir.mcp.telemetry.tracker import McpToolRefusal

    tool = BuildContextTool()
    tool.get_backend = MagicMock()
    with pytest.raises(McpToolRefusal, match="100 and 10000"):
        await tool.endpoint(query="format rows", max_tokens=max_tokens)
    tool.get_backend.assert_not_called()


@pytest.mark.asyncio
async def test_context_mcp_query_log_and_temporal_lookup_keep_session_context_off_loop(monkeypatch):
    import asyncio
    import threading
    from contextvars import ContextVar

    owner_thread = threading.get_ident()
    session = ContextVar("c22_test_session", default="missing")
    token = session.set("synthetic-session")
    calls = []

    def lookup(effective_session_id):
        assert effective_session_id == "synthetic-session"
        calls.append(("lookup", threading.get_ident(), session.get()))
        return "_synthetic header_"

    def log_query(*args, **kwargs):
        calls.append(("query_log", threading.get_ident(), session.get()))

    backend = MagicMock()
    backend.build_context = AsyncMock(return_value={"context": "synthetic context"})
    tool = BuildContextTool()
    tool.get_backend = MagicMock(return_value=backend)
    monkeypatch.setattr("menhir.mcp.tools.recall.build_context._build_temporal_header", lookup)
    monkeypatch.setattr("menhir.mcp.recall_query_log.log_recall_query", log_query)
    try:
        output = await tool.endpoint(query="format rows", max_tokens=100, session_id="synthetic-session")
    finally:
        session.reset(token)
    assert asyncio.get_running_loop().is_running()
    assert [row[0] for row in calls] == ["lookup", "query_log"]
    assert all(thread != owner_thread and name == "synthetic-session" for _, thread, name in calls)
    assert "synthetic header" in output and "synthetic context" in output


def test_rest_context_request_keeps_public_allowance():
    from pydantic import ValidationError

    from menhir.api.routes_support_context import ContextRequest

    assert ContextRequest(query="format rows").max_tokens == 2000
    for n in (100, 10_000):
        assert ContextRequest(query="format rows", max_tokens=n).max_tokens == n
    for n in (99, 10_001):
        with pytest.raises(ValidationError):
            ContextRequest(query="format rows", max_tokens=n)


@pytest.mark.asyncio
async def test_mcp_context_tool_advertises_public_bounds_and_argument_docs():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("context-schema-test")
    BuildContextTool().register(server)
    (tool,) = await server.list_tools()
    budget = tool.inputSchema["properties"]["max_tokens"]
    assert (budget["minimum"], budget["maximum"], budget["default"]) == (100, 10_000, 2000)
    assert "Token budget for the packed context" in tool.description


def test_mcp_context_temporal_header_uses_only_active_session_and_tolerates_clock_skew(monkeypatch):
    from menhir.mcp.telemetry import telemetry_store
    from menhir.mcp.tools.recall.build_context import _build_temporal_header

    monkeypatch.setattr(
        "menhir.mcp.tools.recall.build_context.get_request_session",
        lambda: SimpleNamespace(session_id="active"),
    )
    lookup = MagicMock(return_value="2999-01-01T00:00:00")
    monkeypatch.setattr(telemetry_store, "get_session_last_accessed", lookup)
    assert _build_temporal_header("other") is None
    lookup.assert_not_called()
    assert "0m since last session" in _build_temporal_header("active")
    lookup.assert_called_once_with("active")


def test_ranked_source_pack_skips_large_entries_and_preserves_atomic_display_order():
    from menhir.domain.recall import SourceMemory
    from menhir.services.context_builder import _pack_source_memories

    sources = (
        SourceMemory("old", "old\n\ntext", "2026-12-01", .8, None, rank=3),
        SourceMemory("large", "large " * 200, "2026-12-02", .9, None, rank=1),
        SourceMemory("new", "new\r\n\r\ntext", "2026-12-03", .85, None, rank=2),
    )
    section, cost, admitted = _pack_source_memories(sources, 130, len)
    assert admitted == [0, 2] and cost == len(section) <= 130
    assert "large" not in section and "\n\n" not in section
    assert section.index("old\ntext") < section.index("new\ntext")


# ---------------------------------------------------------------------------
# Entity profiles (MENHIR_ENTITY_PROFILE_RECALL)
# ---------------------------------------------------------------------------


def _profile(**over) -> dict:
    base = {
        "uuid": "ent-1", "name": "Sam", "kind": "person", "names": ["Sammy"],
        "relations": [], "state": [], "facts": [],
        "disputed": False, "state_incomplete": False,
    }
    base.update(over)
    return base


def _with_profiles(base: RecallResult, profiles: list[dict] | None) -> RecallResult:
    return replace(base, entity_profiles=profiles)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_no_profiles_is_byte_identical() -> None:
    """No entity_profiles (flag off / None / empty) -> output unchanged."""
    mem = _mem("old", "I owned 20", "old observation", 0.9)
    none_result = _recall_result([mem])
    empty_result = _with_profiles(_recall_result([mem]), [])
    on_result = _with_profiles(_recall_result([mem]), None)

    none_ctx = await _build_service(none_result).build_context("how many now", max_tokens=2000)
    empty_ctx = await _build_service(empty_result).build_context("how many now", max_tokens=2000)
    on_ctx = await _build_service(on_result).build_context("how many now", max_tokens=2000)

    assert none_ctx.context == empty_ctx.context == on_ctx.context
    assert "[Profile]" not in none_ctx.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_renders_profiles_after_authority_and_ranked_memories() -> None:
    base = _recall_result([_mem("old", "I owned 20", "old observation", 0.9)])
    result = replace(
        base,
        authority_layer=(ScalarAuthorityVerdict(
            kind="current", status="leads", subject_uuid="ent-self", attribute="owned",
            scope="", value_kind="count", unit="", value=37,
            valid_at="2026-07-02T00:00:00+00:00", view_uuid="view-37",
            has_foundation=True,
            contributors=(ScalarAuthorityContributor(
                assertion_id="a37", relation="CURRENT_ANCHOR", operation="absolute",
                value=37, stated_span="I own 37 rare coins",
                valid_at="2026-07-02T00:00:00+00:00", evidence_tier="user",
                episode_uuid="ep37"),), contributors_total=1,
        ),),
        entity_profiles=[_profile()],
    )

    context = await _build_service(result).build_context("how many now", max_tokens=2000)

    assert (
        context.context.index("[Scalar authority:")
        < context.context.index("[Memory 1]")
        < context.context.index("[Profile] Sam")
    )
    assert "family:" not in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_profile_line_content_uses_the_renderer() -> None:
    base = _recall_result([_mem("m", "note", "content", 0.9)])
    result = _with_profiles(base, [_profile(
        relations=[{"kind": "works_at", "label": "works_at", "other_name": "Acme",
                    "to_self": False, "holder_is_self_entity": True}],
        state=[{"attribute": "status", "value": "contractor", "change_kind": "corrected",
                "changed_at": None, "previous_value": "electrician"}],
    )])

    context = await _build_service(result).build_context("where does Sam work", max_tokens=2000)

    assert "[Profile] Sam (person; also \"Sammy\"): works_at Acme; " \
           "status = contractor (corrected, was electrician)" in context.context


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_profile_line_dropped_when_budget_exhausted() -> None:
    """A profile that does not fit changes nothing else: the packed lines, the
    ``truncated`` flag and the memory count are those of the profile-off context."""
    filler = _mem("filler", "Filler", "x" * 400, 0.95)
    base = _recall_result([filler])
    result = _with_profiles(base, [_profile()])

    # Very tight budget: the ranked memory cannot even fit, so nothing is packed and the
    # abstention message's flags survive; the profile line must not appear.
    tight = await _build_service(result).build_context("q", max_tokens=1)
    assert "[Profile]" not in tight.context
    assert tight.token_estimate <= 1

    # A budget that the memory fills: the profile is dropped without touching the context,
    # the memory count or the truncated flag. 67 tokens is exactly the profile-off context
    # (the memory line plus its source-time line), so no leftover budget remains for the
    # profile line.
    with_profiles = await _build_service(result).build_context("q", max_tokens=67)
    without_profiles = await _build_service(base).build_context("q", max_tokens=67)
    assert "[Profile]" not in with_profiles.context
    assert with_profiles.context == without_profiles.context
    assert with_profiles.memory_count == without_profiles.memory_count
    assert with_profiles.truncated == without_profiles.truncated


@pytest.mark.unit
@pytest.mark.asyncio
async def test_context_profiles_use_only_leftover_budget() -> None:
    """With source memories filling the budget, profiles change nothing; with room left,
    the profile-off context is a prefix of the profile-on context."""
    from menhir.domain.recall import SourceMemory

    source = SourceMemory("ep-1", "s" * 200, "2026-07-01", 0.9, None, rank=1)
    base = replace(
        _recall_result([_mem("m", "note", "content", 0.9)]),
        source_memories=(source,),
    )
    result = _with_profiles(base, [_profile()])

    # A budget the memory and the source block fill: the profile is dropped and nothing else
    # changes. 135 tokens is the smallest budget that still packs the whole profile-off
    # context (memory line, source-time line and the source block), so no leftover budget
    # remains for the profile line.
    full_on = await _build_service(result).build_context("q", max_tokens=135)
    full_off = await _build_service(base).build_context("q", max_tokens=135)
    assert "[Profile]" not in full_on.context
    assert full_on.context == full_off.context
    assert full_on.memory_count == full_off.memory_count
    assert full_on.truncated == full_off.truncated

    # With room to spare the profile is appended after everything else.
    room_on = await _build_service(result).build_context("q", max_tokens=2000)
    room_off = await _build_service(base).build_context("q", max_tokens=2000)
    assert room_on.context.startswith(room_off.context)
    assert room_on.context[len(room_off.context):].lstrip().startswith("[Profile] Sam")
    assert room_on.memory_count == room_off.memory_count
    assert room_on.truncated == room_off.truncated


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_recall_omits_entity_profiles_when_absent() -> None:
    import json

    from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool

    backend = MagicMock()
    backend.recall = AsyncMock(return_value={
        "preset": "knowledge", "results": [], "candidates_evaluated": 0,
        "entity_profiles": None,
    })
    tool = RecallMemoriesTool()
    tool.get_backend = MagicMock(return_value=backend)

    payload = json.loads(await tool.execute(query="q"))

    assert "entity_profiles" not in payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_recall_includes_entity_profiles_when_present() -> None:
    import json

    from menhir.mcp.tools.recall.recall_memories import RecallMemoriesTool

    profiles = [_profile()]
    backend = MagicMock()
    backend.recall = AsyncMock(return_value={
        "preset": "knowledge", "results": [], "candidates_evaluated": 0,
        "entity_profiles": profiles,
    })
    tool = RecallMemoriesTool()
    tool.get_backend = MagicMock(return_value=backend)

    payload = json.loads(await tool.execute(query="q"))

    assert payload["entity_profiles"] == profiles


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("show", [False, True])
async def test_context_result_carries_warden_status_only_on_request_and_notice_always(show):
    status = WardenExecutionStatus(state="failed", evaluated=3)
    result = replace(_recall_result([]), warden_status=status, warden_notice="Warden checks failed.")

    built = await _build_service(result).build_context("config", include_warden_status=show)

    assert built.warden_status == (status if show else None)
    assert built.warden_notice == "Warden checks failed."


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("show", [False, True])
async def test_context_result_warden_fields_are_none_when_recall_has_none(show):
    built = await _build_service(_recall_result([])).build_context("config", include_warden_status=show)

    assert built.warden_status is None
    assert built.warden_notice is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_context_text_ignores_warden_keys_in_backend_result(monkeypatch):
    monkeypatch.setattr("menhir.mcp.tools.recall.build_context._build_temporal_header", lambda _sid: None)
    monkeypatch.setattr("menhir.mcp.formatters.session_start_warning_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr("menhir.mcp.recall_query_log.log_recall_query", lambda *a, **k: None)
    base = {"context": "packed", "memory_count": 1, "token_estimate": 5, "estimation_mode": "tokenizer",
            "memory_ids": ["m1"], "truncated": False, "preset": "knowledge"}
    extra = {"warden_status": {"state": "SENTINEL-STATUS"}, "warden_notice": "SENTINEL-NOTICE"}
    outputs = []
    for payload in (base, {**base, **extra}):
        tool = BuildContextTool()
        tool.get_backend = MagicMock(return_value=SimpleNamespace(build_context=AsyncMock(return_value=payload)))
        outputs.append(await tool.endpoint("config", session_id="test", include_warden_status=True))

    assert outputs[0] == outputs[1]
    assert "packed" in outputs[0]
