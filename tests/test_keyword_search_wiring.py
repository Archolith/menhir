"""Offline tests for keyword search ranked by Menhir through the driver's search operations.

No database and no network: every driver is a scripted fake that dispatches on the statement
text, as in ``tests/test_vector_indexes_574.py``.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sys
import types
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.driver.operations.search_ops import SearchOperations
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import SearchFilters
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture, capture_candidates
from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class _Rec(dict):
    def data(self) -> dict[str, Any]:
        return dict(self)


def entity_row(uuid: str, *, name: str = "a", summary: str = "") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": name,
        "group_id": "g",
        "created_at": _NOW,
        "summary": summary,
        "labels": ["Entity"],
        "attributes": {"uuid": uuid, "name": name, "extra": 1},
    }


def fact_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "source_node_uuid": "s",
        "target_node_uuid": "t",
        "group_id": "g",
        "created_at": _NOW,
        "name": "a",
        "fact": "a",
        "episodes": ["ep"],
        "expired_at": None,
        "valid_at": None,
        "invalid_at": None,
        "reference_time": None,
        "attributes": {"uuid": uuid},
    }


def episode_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "episode",
        "group_id": "g",
        "created_at": _NOW,
        "source": "text",
        "source_description": "doc",
        "content": "a",
        "valid_at": _NOW,
        "entity_edges": [],
    }


def community_row(uuid: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": "a",
        "group_id": "g",
        "created_at": _NOW,
        "name_embedding": None,
        "summary": "",
    }


class _KeywordDriver:
    """Answers the count, candidate and row statements of one search from a script."""

    def __init__(
        self,
        *,
        total: int = 3,
        candidates: list[dict[str, Any]] | None = None,
        rows: list[dict[str, Any]] | None = None,
        provider: GraphProvider = GraphProvider.NEO4J,
    ) -> None:
        self.provider = provider
        self._search_ops: MenhirSearchOperations | None = None
        self.total = total
        self.candidates = candidates or []
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def search_ops(self) -> MenhirSearchOperations:
        """One operations instance per driver, as the real drivers install."""
        ops = self._search_ops
        if ops is None:
            ops = self._search_ops = MenhirSearchOperations()
        return ops

    async def execute_query(self, query: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        self.calls.append((query, kwargs))
        if "AS total" in query:
            return [_Rec({"total": self.total})], None, None
        if "$needles" in query:
            return [_Rec(row) for row in self.candidates], None, None
        if "$ranked_uuids" in query:
            return [_Rec(row) for row in self.rows], None, None
        raise AssertionError(f"unexpected statement: {query}")

    def queries(self) -> list[str]:
        return [query for query, _ in self.calls]

    def params(self) -> list[dict[str, Any]]:
        return [kwargs for _, kwargs in self.calls]


_SCRIPTS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "node": ({"uuid": "u1", "f1": "alpha beta", "f2": "text"}, entity_row("u1")),
    "edge": ({"uuid": "e1", "f1": "alpha beta", "f2": "text"}, fact_row("e1")),
    "episode": ({"uuid": "p1", "f1": "alpha beta", "f2": "text"}, episode_row("p1")),
    "community": ({"uuid": "c1", "f1": "alpha beta"}, community_row("c1")),
}


def _scripted(
    lane: str,
    *,
    provider: GraphProvider = GraphProvider.NEO4J,
    candidates: list[dict[str, Any]] | None = None,
    rows: list[dict[str, Any]] | None = None,
    total: int = 3,
) -> _KeywordDriver:
    candidate, row = _SCRIPTS[lane]
    return _KeywordDriver(
        total=total,
        candidates=[candidate] if candidates is None else candidates,
        rows=[row] if rows is None else rows,
        provider=provider,
    )


async def _node_search(
    operations: Any,
    driver: Any,
    query: str = "alpha beta",
    group_ids: list[str] | tuple[str, ...] | None = ("g",),
    limit: int = 5,
    search_filter: Any = None,
) -> list[Any]:
    return await operations.node_fulltext_search(
        driver,
        query,
        SearchFilters() if search_filter is None else search_filter,
        None if group_ids is None else list(group_ids),
        limit,
    )


async def _edge_search(
    operations: Any,
    driver: Any,
    query: str = "alpha beta",
    group_ids: list[str] | tuple[str, ...] | None = ("g",),
    limit: int = 5,
    search_filter: Any = None,
) -> list[Any]:
    return await operations.edge_fulltext_search(
        driver,
        query,
        SearchFilters() if search_filter is None else search_filter,
        None if group_ids is None else list(group_ids),
        limit,
    )


async def _episode_search(
    operations: Any,
    driver: Any,
    query: str = "alpha beta",
    group_ids: list[str] | tuple[str, ...] | None = ("g",),
    limit: int = 5,
) -> list[Any]:
    return await operations.episode_fulltext_search(
        driver,
        query,
        None if group_ids is None else list(group_ids),
        limit,
    )


async def _community_search(
    operations: Any,
    driver: Any,
    query: str = "alpha beta",
    group_ids: list[str] | tuple[str, ...] | None = ("g",),
    limit: int = 5,
    search_filter: Any = None,
) -> list[Any]:
    return await operations.community_fulltext_search(
        driver,
        query,
        None if group_ids is None else list(group_ids),
        limit,
    )


_LANES: dict[str, Callable[..., Awaitable[list[Any]]]] = {
    "node": _node_search,
    "edge": _edge_search,
    "episode": _episode_search,
    "community": _community_search,
}

#: The two providers' spelling of `cypher_dialect.is_string_not_null`.
_TYPE_TESTS = (
    re.compile(r"\((\w+\.\w+) IS :: STRING NOT NULL\)"),
    re.compile(r"\((\w+\.\w+) IS NOT NULL AND typeOf\(\1\) = 'String'\)"),
)


def _logical(query: str) -> str:
    """The query with either provider's string type test replaced by one placeholder."""
    for pattern in _TYPE_TESTS:
        query = pattern.sub(r"(<string \1>)", query)
    return query


# ---------------------------------------------------------------------------
# 1. One logical query on both providers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", sorted(_LANES))
async def test_both_providers_send_the_same_logical_queries(lane: str) -> None:
    sent: dict[GraphProvider, list[tuple[str, dict[str, Any]]]] = {}
    for provider in (GraphProvider.NEO4J, GraphProvider.FALKORDB):
        driver = _scripted(lane, provider=provider)
        await _LANES[lane](MenhirSearchOperations(), driver)
        assert len(driver.calls) == 3  # count, candidates, rows
        sent[provider] = driver.calls
    neo4j, falkor = sent[GraphProvider.NEO4J], sent[GraphProvider.FALKORDB]
    assert [query for query, _ in neo4j] != [query for query, _ in falkor]
    assert [(_logical(q), p) for q, p in neo4j] == [(_logical(q), p) for q, p in falkor]


# ---------------------------------------------------------------------------
# 2. Filters and groups scope every statement
# ---------------------------------------------------------------------------


async def test_node_filters_and_group_scope_every_statement() -> None:
    driver = _scripted("node")
    found = await _node_search(
        MenhirSearchOperations(),
        driver,
        search_filter=SearchFilters(node_labels=["Entity"]),
    )
    assert [node.uuid for node in found] == ["u1"]
    count_query, candidates_query, rows_query = driver.queries()
    for query in (count_query, candidates_query, rows_query):
        assert query.startswith("MATCH (n:Entity) WHERE n.group_id IN $tenant_namespaces AND ")
        assert " AND n:Entity " in query
    assert "$needles" in candidates_query and "$ranked_uuids" in rows_query
    assert all(
        params["tenant_namespaces"] == ["g"] and "group_ids" not in params
        for params in driver.params()
    )


async def test_edge_filters_and_group_scope_every_statement() -> None:
    driver = _scripted("edge")
    search_filter = SearchFilters(
        edge_types=["KNOWS"],
        edge_uuids=["e1"],
        edge_source_node_uuids=["s1"],
        edge_target_node_uuids=["t1"],
    )
    found = await _edge_search(MenhirSearchOperations(), driver, search_filter=search_filter)
    assert [edge.uuid for edge in found] == ["e1"]
    count_query, candidates_query, rows_query = driver.queries()
    for query in (count_query, candidates_query, rows_query):
        # Only the indexed conditions may come before the ends are bound: see FACT_LANE.
        before, after = query.split(" WITH e, startNode(e) AS n, endNode(e) AS m WHERE ", 1)
        assert before.startswith(
            "MATCH ()-[e:RELATES_TO]->() WHERE e.group_id IN $tenant_namespaces"
        )
        assert after.startswith("n:Entity AND m:Entity AND ")
        assert not re.search(r"\b[nm][.:]", before)
        assert "e.name in $edge_types" in query
        assert "e.uuid in $edge_uuids" in query
        assert "n.uuid IN $edge_source_node_uuids" in query
        assert "m.uuid IN $edge_target_node_uuids" in query
    assert "$needles" in candidates_query and "$ranked_uuids" in rows_query
    for params in driver.params():
        assert params["tenant_namespaces"] == ["g"]
        assert "group_ids" not in params
        assert params["edge_uuids"] == ["e1"]


async def test_group_ids_none_has_no_group_condition() -> None:
    driver = _scripted("node")
    await _node_search(MenhirSearchOperations(), driver, group_ids=None)
    assert len(driver.calls) == 3
    for query, params in driver.calls:
        assert "$tenant_namespaces" not in query
        assert "tenant_namespaces" not in params


@pytest.mark.parametrize("lane", sorted(_LANES))
async def test_group_ids_are_bound_raw_without_alias_expansion(lane: str) -> None:
    driver = _scripted(lane)
    await _LANES[lane](MenhirSearchOperations(), driver, group_ids=["default"])
    assert len(driver.calls) == 3
    for params in driver.params():
        assert params["tenant_namespaces"] == ["default"]
        assert "group_ids" not in params


# ---------------------------------------------------------------------------
# 3. Nothing to search is no database call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", sorted(_LANES))
@pytest.mark.parametrize(
    ("query", "group_ids", "limit"),
    [
        ("alpha beta", [], 5),
        ("alpha beta", ["g"], 0),
        ("alpha beta", ["g"], -3),
        ("... !? --", ["g"], 5),
    ],
)
async def test_a_search_with_nothing_to_do_makes_no_call(
    lane: str, query: str, group_ids: list[str], limit: int
) -> None:
    driver = _scripted(lane)
    found = await _LANES[lane](MenhirSearchOperations(), driver, query, group_ids, limit)
    assert found == []
    assert driver.calls == []


# ---------------------------------------------------------------------------
# 4. Ranked order, missing rows, duplicate rows, the limit
# ---------------------------------------------------------------------------

#: total 3, mean lengths (7, 60): u3 > u2 > u1 on BM25.
_RANKED_CANDIDATES = [
    {"uuid": "u1", "f1": "alpha", "f2": ""},
    {"uuid": "u2", "f1": "alpha beta", "f2": ""},
    {"uuid": "u3", "f1": "", "f2": "alpha alpha beta beta"},
]
_RANKED_ROWS = [
    entity_row("u1", name="alpha"),
    entity_row("u2", name="alpha beta"),
    entity_row("u3", summary="alpha alpha beta beta"),
]


async def test_ranked_order_is_restored_when_the_row_read_returns_another_order() -> None:
    driver = _scripted("node", candidates=_RANKED_CANDIDATES, rows=_RANKED_ROWS)
    found = await _node_search(MenhirSearchOperations(), driver)
    assert [node.uuid for node in found] == ["u3", "u2", "u1"]
    assert driver.params()[-1]["ranked_uuids"] == ["u3", "u2", "u1"]


async def test_a_uuid_the_row_read_no_longer_returns_is_dropped() -> None:
    driver = _scripted(
        "node", candidates=_RANKED_CANDIDATES, rows=[entity_row("u3"), entity_row("u1")]
    )
    found = await _node_search(MenhirSearchOperations(), driver)
    assert [node.uuid for node in found] == ["u3", "u1"]


async def test_two_rows_of_one_uuid_rank_and_return_once() -> None:
    candidates = [
        {"uuid": "dup", "f1": "alpha beta", "f2": ""},
        {"uuid": "dup", "f1": "alpha", "f2": ""},
        {"uuid": "other", "f1": "alpha", "f2": ""},
    ]
    rows = [entity_row("dup"), entity_row("other"), entity_row("dup")]
    driver = _scripted("node", candidates=candidates, rows=rows)
    found = await _node_search(MenhirSearchOperations(), driver)
    assert [node.uuid for node in found] == ["dup", "other"]
    assert driver.params()[-1]["ranked_uuids"] == ["dup", "other"]


async def test_the_limit_cuts_the_ranked_uuids_before_the_row_read() -> None:
    driver = _scripted("node", candidates=_RANKED_CANDIDATES, rows=_RANKED_ROWS)
    found = await _node_search(MenhirSearchOperations(), driver, limit=2)
    assert [node.uuid for node in found] == ["u3", "u2"]
    assert driver.params()[-1]["ranked_uuids"] == ["u3", "u2"]


# ---------------------------------------------------------------------------
# 5. Episodes and communities
# ---------------------------------------------------------------------------


async def test_episode_search_ranks_on_the_description_and_the_content() -> None:
    driver = _scripted("episode")
    found = await _episode_search(MenhirSearchOperations(), driver)
    assert [episode.uuid for episode in found] == ["p1"]
    count_query, candidates_query, rows_query = driver.queries()
    assert count_query.startswith(
        "MATCH (e:Episodic) WHERE e.group_id IN $tenant_namespaces"
    )
    assert "e.source_description" in candidates_query and "e.content" in candidates_query
    assert not re.search(r"e\.source\b(?!_)", candidates_query), "the source enum is not text"
    # Graphiti 1.0.1's episode lane takes no search filter, so no filter condition can reach its
    # query. (The old assertion passed a label filter and checked it was ignored; it cannot be
    # expressed any more, so the signature itself is pinned.)
    assert "search_filter" not in inspect.signature(
        MenhirSearchOperations.episode_fulltext_search
    ).parameters
    assert "Other" not in candidates_query
    assert "e.source_description AS source_description" in rows_query


async def test_community_search_ranks_on_the_name_only() -> None:
    driver = _scripted("community")
    found = await _community_search(MenhirSearchOperations(), driver)
    assert [community.uuid for community in found] == ["c1"]
    count_query, candidates_query, rows_query = driver.queries()
    assert count_query.startswith(
        "MATCH (c:Community) WHERE c.group_id IN $tenant_namespaces"
    )
    assert "c.name" in candidates_query and "summary" not in candidates_query
    assert "c.name AS name" in rows_query


# ---------------------------------------------------------------------------
# 6. The per-operations limiter
# ---------------------------------------------------------------------------


class _Gate:
    """A driver whose statements park until the test releases them; ``started`` counts searches."""

    provider = GraphProvider.NEO4J

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started = 0

    async def execute_query(self, query: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        if "AS total" in query:
            self.started += 1
        await self.release.wait()
        return [], None, None


class _Failing:
    provider = GraphProvider.NEO4J

    async def execute_query(self, query: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        raise RuntimeError("database is down")


async def _turns(count: int = 30) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


async def test_the_limiter_runs_four_searches_at_a_time() -> None:
    gate = _Gate()
    operations = MenhirSearchOperations()
    tasks = [asyncio.create_task(_node_search(operations, gate)) for _ in range(5)]
    await _turns()
    assert gate.started == 4
    gate.release.set()
    await asyncio.gather(*tasks)
    assert gate.started == 5


async def test_a_cancelled_search_releases_its_slot() -> None:
    gate = _Gate()
    operations = MenhirSearchOperations()
    parked = [asyncio.create_task(_node_search(operations, gate)) for _ in range(4)]
    await _turns()
    assert gate.started == 4
    parked[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await parked[0]
    extra = asyncio.create_task(_node_search(operations, gate))
    await _turns()
    assert gate.started == 5
    gate.release.set()
    await asyncio.gather(*parked[1:], extra)


async def test_an_error_propagates_unchanged_and_releases_the_slot() -> None:
    operations = MenhirSearchOperations()
    for _attempt in range(5):
        with pytest.raises(RuntimeError, match="database is down"):
            await asyncio.wait_for(_node_search(operations, _Failing()), timeout=5)


def test_one_operations_object_searches_from_two_event_loops() -> None:
    operations = MenhirSearchOperations()
    first = asyncio.run(_node_search(operations, _scripted("node")))
    second = asyncio.run(_node_search(operations, _scripted("node")))
    assert [node.uuid for node in first] == [node.uuid for node in second] == ["u1"]


# ---------------------------------------------------------------------------
# 7. The replay hook observes the call once, outside the keyword ranking
# ---------------------------------------------------------------------------


async def test_a_bound_ranking_hook_observes_a_node_search_once() -> None:
    capture = CandidateCapture()
    driver = _scripted("node")
    with capture_candidates(capture):
        found = await search_utils.node_fulltext_search(
            driver, "alpha beta", SearchFilters(), ["g"], 5
        )
    assert [node.uuid for node in found] == ["u1"]
    assert len(driver.calls) == 3
    rankings = capture.ranking_items()
    assert len(rankings) == 1 and rankings[0]["uuids"] == ["u1"]


# ---------------------------------------------------------------------------
# 8. The FalkorDB driver wiring
# ---------------------------------------------------------------------------


def _module(name: str, **attributes: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    for attribute, value in attributes.items():
        setattr(module, attribute, value)
    return module


def _package(name: str) -> types.ModuleType:
    """An empty package module, so its submodules can be faked too."""
    module = types.ModuleType(name)
    setattr(module, "__path__", [])
    return module


def _falkor_offline_pieces(monkeypatch: pytest.MonkeyPatch, seen: dict[str, Any]) -> None:
    """Stand in for the embedded server, redis and the falkordb driver the store imports."""

    class _Client:
        socket_file = "falkor.sock"

        def set_retry(self, retry: Any) -> None:
            seen["retry"] = retry

        def execute_command(self, *args: Any) -> None:
            return None

        def save(self) -> bool:
            return True

        def exists(self, *_names: str) -> int:
            return 0

        def client_kill_filter(self, **_kwargs: Any) -> None:
            return None

    class _Database:
        def __init__(self, path: str, **_kwargs: Any) -> None:
            seen["path"] = path
            self.client = _Client()

        def close(self) -> None:
            seen["closed"] = True

    class _AsyncClient:
        def __init__(self, unix_socket_path: str) -> None:
            seen["socket"] = unix_socket_path
            self.connection = SimpleNamespace(set_retry=lambda _retry: None)

    class _Driver:
        def __init__(self, falkor_db: Any, database: str) -> None:
            seen["driver"] = self
            self.falkor_db = falkor_db
            self.database = database

    class _Retry:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    class _Backoff:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    modules = {
        "redis": _package("redis"),
        "redis.asyncio": _package("redis.asyncio"),
        "redis.backoff": _module("redis.backoff", ConstantBackoff=_Backoff, NoBackoff=_Backoff),
        "redis.retry": _module("redis.retry", Retry=_Retry),
        "redis.asyncio.retry": _module("redis.asyncio.retry", Retry=_Retry),
        "redislite": _package("redislite"),
        "redislite.falkordb_client": _module("redislite.falkordb_client", FalkorDB=_Database),
        "falkordb": _package("falkordb"),
        "falkordb.asyncio": _module("falkordb.asyncio", FalkorDB=_AsyncClient),
        "graphiti_core.driver.falkordb_driver": _module(
            "graphiti_core.driver.falkordb_driver",
            FalkorDriver=_Driver,
            FalkorDriverSession=type("FalkorDriverSession", (), {}),
        ),
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_falkor_graphiti_driver_installs_the_search_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    seen: dict[str, Any] = {}
    _falkor_offline_pieces(monkeypatch, seen)
    store = FalkorLiteRepository(tmp_path / "graph.rdb", database="menhir_test")
    try:
        driver = store.graphiti_driver()
        assert isinstance(driver.search_ops, MenhirSearchOperations)
        assert driver.search_ops is driver.search_ops
        assert store.graphiti_driver() is driver
        assert seen["path"].endswith("graph.rdb") and seen["socket"] == "falkor.sock"
    finally:
        store.close()


async def test_the_scan_fallback_runs_the_base_similarity_search_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_calls: list[Any] = []
    override_calls: list[Any] = []
    override_impl = MenhirSearchOperations.node_similarity_search

    async def base(_ops: Any, driver: Any, *args: Any, **kwargs: Any) -> str:
        base_calls.append(driver)
        return "stock-node"

    async def override(_ops: Any, driver: Any, *args: Any, **kwargs: Any) -> Any:
        override_calls.append(driver)
        return await override_impl(_ops, driver, *args, **kwargs)

    monkeypatch.setattr(SearchOperations, "node_similarity_search", base)
    monkeypatch.setattr(MenhirSearchOperations, "node_similarity_search", override)
    operations = MenhirSearchOperations()
    driver = _KeywordDriver(provider=GraphProvider.FALKORDB)
    out = await operations.node_similarity_search(
        driver, [0.1, 0.2], SearchFilters(), ["g"], 5, 0.5
    )
    assert out == "stock-node"
    assert len(base_calls) == 1
    assert len(override_calls) == 1
    assert base_calls[0] is driver and override_calls[0] is driver
    assert driver.calls == []


async def test_the_edge_scan_fallback_runs_the_base_similarity_search_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_calls: list[Any] = []
    override_calls: list[Any] = []
    override_impl = MenhirSearchOperations.edge_similarity_search

    async def base(_ops: Any, driver: Any, *args: Any, **kwargs: Any) -> str:
        base_calls.append(driver)
        return "stock-edge"

    async def override(_ops: Any, driver: Any, *args: Any, **kwargs: Any) -> Any:
        override_calls.append(driver)
        return await override_impl(_ops, driver, *args, **kwargs)

    monkeypatch.setattr(SearchOperations, "edge_similarity_search", base)
    monkeypatch.setattr(MenhirSearchOperations, "edge_similarity_search", override)
    operations = MenhirSearchOperations()
    driver = _KeywordDriver(provider=GraphProvider.FALKORDB)
    out = await operations.edge_similarity_search(
        driver, [0.1, 0.2], SearchFilters(), ["g"], 5, 0.5
    )
    assert out == "stock-edge"
    assert len(base_calls) == 1
    assert len(override_calls) == 1
    assert base_calls[0] is driver and override_calls[0] is driver
    assert driver.calls == []


def test_entity_lane_uses_measured_mean_field_lengths() -> None:
    from menhir.infrastructure.graphiti_keyword_search import ENTITY_LANE

    assert ENTITY_LANE.fields == ("name", "summary")
    assert ENTITY_LANE.mean_lengths == (2.4, 32.0)
