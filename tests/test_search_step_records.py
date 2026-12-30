"""Offline tests for per-search step records, used to compare two databases.

No database and no network: keyword searches use the scripted fake driver of
``tests/test_keyword_search_wiring.py``; vector searches stub the stock functions the way
``tests/test_vector_indexes_574.py`` does; the fused search stubs Graphiti's search config.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.operations.search_ops import SearchOperations
from graphiti_core.search.search_filters import SearchFilters

from menhir.domain.retrieval_tuning import KeywordOnlyEntityHits
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations
from menhir.infrastructure.search_step_records import (
    SearchStepFailure,
    SearchStepRecord,
    filter_sha256,
    ranked_text_sha256,
    search_step_sink,
    set_search_step_sink,
    text_sha256,
)
from menhir.infrastructure.vector_indexes import ENTITY_NAME_EMBEDDING
from tests.test_graphiti_client import (
    _AdmittingSearchDriver,
    _DummyNode,
    _DummySearchResults,
    _stub_search_config,
)
from tests.test_keyword_search_wiring import (
    _community_search,
    _edge_search,
    _episode_search,
    _node_search,
    _scripted,
    entity_row,
)
from tests.test_vector_indexes_574 import VEC, _FakeDriver, _online

CANARY = "canary-query-yawn"
MEMORY = "memory-secret-canary"


@pytest.fixture(autouse=True)
def _no_sink_left_behind() -> Iterator[None]:
    """Every test starts and ends with recording off."""
    set_search_step_sink(None)
    yield
    set_search_step_sink(None)


@pytest.fixture
def records() -> Iterator[list[SearchStepRecord]]:
    captured: list[SearchStepRecord] = []
    set_search_step_sink(captured.append)
    yield captured
    set_search_step_sink(None)


# ---------------------------------------------------------------------------
# 1. Off by default
# ---------------------------------------------------------------------------


async def test_recording_is_off_by_default() -> None:
    assert search_step_sink() is None
    driver = _scripted("node")
    found = await _node_search(MenhirSearchOperations(), driver)
    assert [node.uuid for node in found] == ["u1"]
    # Candidates and rows: the scoped count is telemetry and runs only when a sink is set.
    assert len(driver.calls) == 2


def test_the_record_helpers_hash_instead_of_keeping_text() -> None:
    assert filter_sha256(None) is None
    assert filter_sha256(SearchFilters()) == text_sha256(SearchFilters().model_dump_json())
    assert ranked_text_sha256("a", None) == ranked_text_sha256("a", "")
    assert ranked_text_sha256("a", "b") != ranked_text_sha256("a")


# ---------------------------------------------------------------------------
# 2. One keyword record per search
# ---------------------------------------------------------------------------

_LANE_CASES: list[tuple[str, Callable[..., Awaitable[list[Any]]], str, str]] = [
    ("node", _node_search, "keyword_entity", ranked_text_sha256("a", "")),
    ("edge", _edge_search, "keyword_fact", ranked_text_sha256("a", "a")),
    ("episode", _episode_search, "keyword_episode", ranked_text_sha256("doc", "a")),
    ("community", _community_search, "keyword_community", ranked_text_sha256("a")),
]


@pytest.mark.parametrize(("script", "search", "lane", "text_hash"), _LANE_CASES)
async def test_a_keyword_search_emits_one_record(
    records: list[SearchStepRecord],
    script: str,
    search: Callable[..., Awaitable[list[Any]]],
    lane: str,
    text_hash: str,
) -> None:
    driver = _scripted(script)
    found = await search(MenhirSearchOperations(), driver)

    assert len(found) == 1
    assert len(records) == 1
    record = records[0]
    assert record.failed is False
    assert record.lane == lane
    assert record.group_ids == ("g",)
    assert record.limit == 5
    if script in ("episode", "community"):
        assert record.filter_sha256 is None  # their filter is ignored
    else:
        assert record.filter_sha256 == filter_sha256(SearchFilters())
    assert record.total == 3
    assert record.candidates == 1
    assert record.results == ((found[0].uuid, text_hash, record.results[0][2]),)
    assert isinstance(record.results[0][2], float)
    assert record.database_ms is not None and record.database_ms >= 0.0
    assert record.ranking_ms is not None and record.ranking_ms >= 0.0


async def test_an_early_return_emits_one_record(records: list[SearchStepRecord]) -> None:
    driver = _scripted("node")
    found = await _node_search(MenhirSearchOperations(), driver, group_ids=[], limit=5)

    assert found == [] and driver.calls == []
    assert len(records) == 1
    record = records[0]
    assert record.lane == "keyword_entity"
    assert record.total == 0
    assert record.candidates == 0
    assert record.results == ()


async def test_a_search_that_ranks_nothing_emits_one_record(
    records: list[SearchStepRecord],
) -> None:
    driver = _scripted("node", candidates=[], rows=[])
    found = await _node_search(MenhirSearchOperations(), driver)

    assert found == []
    assert len(driver.calls) == 2  # count and candidates; no row read
    assert len(records) == 1
    record = records[0]
    assert record.total == 3
    assert record.candidates == 0
    assert record.results == ()
    assert record.database_ms is not None and record.ranking_ms is not None


class _FailingDriver:
    """A driver whose every statement fails with one exception instance."""

    provider = GraphProvider.NEO4J

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def execute_query(self, query: str, **kwargs: Any) -> Any:
        raise self.error


async def test_a_failing_keyword_search_emits_one_failure_record(
    records: list[SearchStepRecord], caplog: pytest.LogCaptureFixture
) -> None:
    error = RuntimeError(f"database is down on {CANARY}")
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            await _node_search(MenhirSearchOperations(), _FailingDriver(error), query=CANARY)

    assert raised.value is error
    assert len(records) == 1
    failure = records[0]
    assert isinstance(failure, SearchStepFailure)
    assert failure.failed is True
    assert failure.lane == "keyword_entity"
    assert failure.backend == "neo4j"
    assert failure.elapsed_ms >= 0.0
    assert failure.error_type == "RuntimeError"
    assert CANARY not in repr(failure)
    assert "database is down" not in repr(failure)
    assert CANARY not in caplog.text and "database is down" not in caplog.text


async def test_a_cancelled_keyword_search_emits_one_failure_record(
    records: list[SearchStepRecord],
) -> None:
    started = asyncio.Event()

    class _Parked:
        provider = GraphProvider.NEO4J

        async def execute_query(self, query: str, **kwargs: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(_node_search(MenhirSearchOperations(), _Parked()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(records) == 1
    failure = records[0]
    assert isinstance(failure, SearchStepFailure)
    assert failure.lane == "keyword_entity"
    assert failure.error_type == "CancelledError"


# ---------------------------------------------------------------------------
# 3. One vector record per search
# ---------------------------------------------------------------------------


def _stub_stock(monkeypatch: pytest.MonkeyPatch, nodes: Any, edges: Any) -> None:
    async def stock_nodes(ops: Any, driver: Any, *args: Any, **kwargs: Any) -> Any:
        return nodes

    async def stock_edges(ops: Any, driver: Any, *args: Any, **kwargs: Any) -> Any:
        return edges

    monkeypatch.setattr(SearchOperations, "node_similarity_search", stock_nodes)
    monkeypatch.setattr(SearchOperations, "edge_similarity_search", stock_edges)


async def test_both_vector_searches_emit_one_record_on_the_stock_path(
    monkeypatch: pytest.MonkeyPatch, records: list[SearchStepRecord]
) -> None:
    nodes = [SimpleNamespace(uuid="n1", name="alpha")]
    edges = [SimpleNamespace(uuid="e1", fact="beta")]
    _stub_stock(monkeypatch, nodes, edges)
    interface = MenhirSearchOperations()
    driver = SimpleNamespace(provider=GraphProvider.FALKORDB)

    found_nodes = await interface.node_similarity_search(
        driver, [0.1], SearchFilters(), ["g"], 5, 0.5
    )
    found_edges = await interface.edge_similarity_search(
        driver, [0.1], SearchFilters(), ["g"], 5, 0.5
    )

    assert found_nodes is nodes and found_edges is edges  # the same objects come back
    assert [record.lane for record in records] == ["vector_entity", "vector_fact"]
    entity, fact = records
    for record in (entity, fact):
        assert record.query_sha256 is None  # the interface never receives the query text
        assert record.group_ids == ("g",)
        assert record.limit == 5
        assert record.filter_sha256 == filter_sha256(SearchFilters())
        assert record.total is None and record.candidates is None
        assert record.database_ms is None and record.ranking_ms is None
    assert entity.results == (("n1", ranked_text_sha256("alpha"), None),)
    assert fact.results == (("e1", ranked_text_sha256("beta"), None),)


async def test_a_vector_search_answered_by_the_index_emits_one_record(
    monkeypatch: pytest.MonkeyPatch, records: list[SearchStepRecord]
) -> None:
    _stub_stock(monkeypatch, ["stock"], ["stock"])
    record = {
        "uuid": "n-1",
        "name": "Alice",
        "group_id": "g1",
        "created_at": datetime.now(timezone.utc),
        "summary": "s",
        "labels": ["Entity"],
        "attributes": {"uuid": "n-1", "name": "Alice"},
        "score": 0.9,
    }
    driver = _FakeDriver(show=[_online(ENTITY_NAME_EMBEDDING)], stats=(1, 0.91), search=[record])

    found = await MenhirSearchOperations().node_similarity_search(
        driver, VEC, SearchFilters(), ["g1"], 5, 0.5
    )

    assert [node.uuid for node in found] == ["n-1"]
    assert len(records) == 1
    assert records[0].lane == "vector_entity"
    assert records[0].results == (("n-1", ranked_text_sha256("Alice"), None),)


# ---------------------------------------------------------------------------
# 4. One fused record per search_scored
# ---------------------------------------------------------------------------


async def test_search_scored_emits_one_record_for_the_fused_answer(
    monkeypatch: pytest.MonkeyPatch, records: list[SearchStepRecord]
) -> None:
    class _SearchClient:
        async def search_(
            self, query: str, config: object, *, group_ids: list[str] | None = None
        ) -> _DummySearchResults:
            return _DummySearchResults(
                nodes=[_DummyNode(uuid="n3", name="node-3")], scores=[0.77]
            )

    _stub_search_config(monkeypatch)
    client = _SearchClient()
    client.driver = _AdmittingSearchDriver({"n3": "node-3"})
    wrapper = GraphitiClient(client=client)

    scored = await wrapper.search_scored("hello", num_results=5)

    assert scored == [("n3", "node-3", 0.77)]
    assert len(records) == 1
    record = records[0]
    assert record.lane == "fused_entity"
    assert record.query_sha256 == text_sha256("hello")
    assert record.group_ids is None
    assert record.limit == 5
    assert record.filter_sha256 == filter_sha256(SearchFilters())
    assert record.total is None and record.candidates is None
    assert record.results == (("n3", ranked_text_sha256("node-3"), 0.77),)


async def test_search_scored_keyword_only_fallback_keeps_its_hits_and_emits_one_record(
    monkeypatch: pytest.MonkeyPatch, records: list[SearchStepRecord]
) -> None:
    class _SearchClient:
        async def search_(
            self, query: str, config: object, *, group_ids: list[str] | None = None
        ) -> _DummySearchResults:
            if len(config.node_config.search_methods) == 2:
                raise RuntimeError(
                    "Invalid input for 'vector.similarity.cosine()': The supplied vectors do "
                    "not have the same number of dimensions."
                )
            return _DummySearchResults(
                nodes=[_DummyNode(uuid="n3", name="node-3")], scores=[0.77]
            )

    _stub_search_config(monkeypatch)
    client = _SearchClient()
    client.driver = _AdmittingSearchDriver({"n3": "node-3"})
    wrapper = GraphitiClient(client=client)

    scored = await wrapper.search_scored("hello", num_results=5)

    assert isinstance(scored, KeywordOnlyEntityHits)
    assert scored == [("n3", "node-3", 0.77)]
    assert len(records) == 1
    assert records[0].lane == "fused_entity"
    assert records[0].results == (("n3", ranked_text_sha256("node-3"), 0.77),)


async def test_search_scored_isolated_lanes_fallback_emits_one_record(
    monkeypatch: pytest.MonkeyPatch, records: list[SearchStepRecord]
) -> None:
    class _SearchClient:
        async def search_(
            self, query: str, config: object, *, group_ids: list[str] | None = None
        ) -> _DummySearchResults:
            raise ValueError("one fused record was malformed")

    async def _isolated_search(*args: object, **kwargs: object) -> dict[str, list[tuple[str, str]]]:
        return {"bm25": [("bm25-1", "surviving lexical result")], "cosine_similarity": []}

    _stub_search_config(monkeypatch)
    wrapper = GraphitiClient(client=_SearchClient())
    monkeypatch.setattr(wrapper, "search_ranked_by_method", _isolated_search)

    scored = await wrapper.search_scored("hello", num_results=5)

    assert scored == [("bm25-1", "surviving lexical result", 1.0)]
    assert len(records) == 1
    assert records[0].lane == "fused_entity"
    assert records[0].results == (
        ("bm25-1", ranked_text_sha256("surviving lexical result"), 1.0),
    )


async def test_an_early_search_scored_return_emits_one_record(
    records: list[SearchStepRecord],
) -> None:
    wrapper = GraphitiClient(client=type("Client", (), {})())

    scored = await wrapper.search_scored("hello", num_results=0)

    assert scored == []
    assert len(records) == 1
    assert records[0].lane == "fused_entity"
    assert records[0].limit == 0
    assert records[0].results == ()



async def test_a_failing_vector_search_emits_one_failure_record(
    monkeypatch: pytest.MonkeyPatch,
    records: list[SearchStepRecord],
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = RuntimeError(f"vector query failed on {CANARY}")

    async def _raise(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(SearchOperations, "node_similarity_search", _raise)
    monkeypatch.setattr(SearchOperations, "edge_similarity_search", _raise)
    driver = SimpleNamespace(provider=GraphProvider.FALKORDB)
    interface = MenhirSearchOperations()

    for call, lane in (
        (
            interface.node_similarity_search(driver, [0.1], SearchFilters(), ["g"], 5, 0.5),
            "vector_entity",
        ),
        (
            interface.edge_similarity_search(
                driver, [0.1], SearchFilters(), ["g"], 5, 0.5
            ),
            "vector_fact",
        ),
    ):
        with caplog.at_level(logging.DEBUG):
            with pytest.raises(RuntimeError) as raised:
                await call
        assert raised.value is error
        assert CANARY not in repr(records[-1])
    assert len(records) == 2
    entity, fact = records
    for failure, lane in ((entity, "vector_entity"), (fact, "vector_fact")):
        assert isinstance(failure, SearchStepFailure)
        assert failure.failed is True
        assert failure.lane == lane
        assert failure.backend == "falkordb"
        assert failure.elapsed_ms >= 0.0
        assert failure.error_type == "RuntimeError"
        assert CANARY not in repr(failure)
        assert "vector query failed" not in repr(failure)
    assert CANARY not in caplog.text and "vector query failed" not in caplog.text


async def test_a_failing_search_scored_emits_one_failure_record(
    monkeypatch: pytest.MonkeyPatch,
    records: list[SearchStepRecord],
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = RuntimeError(f"fused search failed on {CANARY}")

    async def _raise(*args: Any, **kwargs: Any) -> Any:
        raise error

    driver = SimpleNamespace(provider=GraphProvider.NEO4J)
    wrapper = GraphitiClient(client=SimpleNamespace(driver=driver))
    monkeypatch.setattr(wrapper, "_search_scored", _raise)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            await wrapper.search_scored(CANARY, num_results=5)

    assert raised.value is error
    assert len(records) == 1
    failure = records[0]
    assert isinstance(failure, SearchStepFailure)
    assert failure.failed is True
    assert failure.lane == "fused_entity"
    assert failure.backend == "neo4j"
    assert failure.elapsed_ms >= 0.0
    assert failure.error_type == "RuntimeError"
    assert CANARY not in repr(failure)
    assert "fused search failed" not in repr(failure)
    assert CANARY not in caplog.text and "fused search failed" not in caplog.text


# ---------------------------------------------------------------------------
# 5. No query or memory text, in the record or in the log
# ---------------------------------------------------------------------------


async def test_no_query_or_memory_text_appears_in_a_record_or_the_log(
    records: list[SearchStepRecord], caplog: pytest.LogCaptureFixture
) -> None:
    driver = _scripted(
        "node",
        candidates=[{"uuid": "u1", "f1": MEMORY, "f2": ""}],
        rows=[entity_row("u1", name=MEMORY, summary=MEMORY)],
    )

    with caplog.at_level(logging.DEBUG):
        found = await _node_search(MenhirSearchOperations(), driver, query=CANARY)

    assert [node.uuid for node in found] == ["u1"]
    assert len(records) == 1
    assert records[0].query_sha256 == text_sha256(CANARY)
    assert records[0].results[0][1] == ranked_text_sha256(MEMORY, MEMORY)
    assert CANARY not in repr(records[0])
    assert MEMORY not in repr(records[0])
    assert CANARY not in caplog.text and MEMORY not in caplog.text


# ---------------------------------------------------------------------------
# 6. A raising sink never breaks a search and logs only the exception type
# ---------------------------------------------------------------------------


def _raising_sink(_record: SearchStepRecord) -> None:
    raise RuntimeError(f"sink exploded on {CANARY} and {MEMORY}")


async def test_a_raising_sink_leaves_the_search_unchanged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    set_search_step_sink(_raising_sink)
    driver = _scripted("node")

    with caplog.at_level(logging.DEBUG):
        found = await _node_search(MenhirSearchOperations(), driver)

    assert [node.uuid for node in found] == ["u1"]
    assert len(driver.calls) == 3
    assert [record.getMessage() for record in caplog.records] == [
        "Search step record dropped: RuntimeError"
    ]
    assert CANARY not in caplog.text and MEMORY not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_a_raising_sink_does_not_replace_a_failing_search_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    set_search_step_sink(_raising_sink)
    error = RuntimeError(f"database is down on {CANARY}")

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(RuntimeError) as raised:
            await _node_search(MenhirSearchOperations(), _FailingDriver(error))

    assert raised.value is error
    assert [record.getMessage() for record in caplog.records] == [
        "Search step record dropped: RuntimeError"
    ]
    assert CANARY not in caplog.text
