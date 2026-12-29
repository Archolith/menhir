"""Offline tests for the unscoped (no group ids) reads of the search entry points.

``group_ids=None`` is an unscoped read over every group and must not reach
``graphiti_core``'s ``search``, which rejects it; ``[]`` authorizes no candidate and reads
nothing at all; a non-empty list goes through the real ``search`` and reaches the Cypher
parameters unchanged, the empty-string group included.

The driver is a scripted stub whose ``search_ops`` are Menhir's keyword ranking, and the client
bundle is the real Graphiti 1.0.1 ``GraphitiClients`` from ``tests/_graphiti_clients.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.embedder.client import EMBEDDING_DIM
from graphiti_core.search.search_config import (
    NodeSearchConfig,
    Reranker,
    SearchConfig,
    SearchMethod,
)
from graphiti_core.search.search_filters import SearchFilters

from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_client_search import _search_nodes, _unscoped_search
from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations
from tests._graphiti_clients import FakeLLMClient, make_clients, scripted

pytestmark = pytest.mark.unit

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class _Rec(dict):
    """A driver record: the mapping plus the ``data()`` accessor a real record has."""

    def data(self) -> dict[str, Any]:
        return dict(self)


def _entity_row(uuid: str, *, name: str, group_id: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": name,
        "group_id": group_id,
        "created_at": _NOW,
        "summary": f"{name} alpha beta summary",
        "labels": ["Entity"],
        "attributes": {"uuid": uuid, "name": name},
    }


def _fact_row(uuid: str, *, group_id: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "source_node_uuid": "s",
        "target_node_uuid": "t",
        "group_id": group_id,
        "created_at": _NOW,
        "name": "alpha beta",
        "fact": "alpha beta",
        "episodes": ["ep"],
        "expired_at": None,
        "valid_at": None,
        "invalid_at": None,
        "reference_time": None,
        "attributes": {"uuid": uuid},
    }


class _StubDriver:
    """A Neo4j stub answering every statement of a search from a fixed two-group script.

    The script holds one row of group ``g1`` and one of group ``g2``: no statement filters on
    group, so a read that returned rows returned rows of both groups.
    """

    def __init__(self) -> None:
        self.provider = GraphProvider.NEO4J
        self._search_ops: MenhirSearchOperations | None = None
        self.entities = [
            _entity_row("u1", name="alpha one", group_id="g1"),
            _entity_row("u2", name="alpha two", group_id="g2"),
        ]
        self.facts = [_fact_row("e1", group_id="g1"), _fact_row("e2", group_id="g2")]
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
        return [_Rec(row) for row in self._rows_for(query, kwargs)], None, None

    def _rows_for(self, query: str, kwargs: dict[str, Any]) -> list[dict[str, Any]]:
        if "AS total" in query:  # the Menhir keyword lane's count
            return [{"total": 2}]
        if "$after" in query:  # the whole-database statistics page (one short page ends it)
            return self._candidates(query)
        if "$needles" in query:  # the keyword lane's candidate rows
            return self._candidates(query)
        if "$ranked_uuids" in query:  # the keyword lane's ranked rows
            ranked = set(kwargs.get("ranked_uuids") or [])
            return [row for row in self._scripted(query) if row["uuid"] in ranked]
        if "$uuids" in query:  # the entity admission read
            return self._admission(kwargs)
        if "SHOW VECTOR INDEXES" in query:  # no index is available: similarity scans
            return []
        if "$search_vector" in query:  # the stock similarity scan
            return self._scripted(query)
        raise AssertionError(f"unexpected statement: {query}")

    def _scripted(self, query: str) -> list[dict[str, Any]]:
        """The fact rows for a fact lane or a fact query, the entity rows otherwise."""
        return self.facts if "RELATES_TO" in query else self.entities

    def _candidates(self, query: str) -> list[dict[str, Any]]:
        return [
            {"uuid": row["uuid"], "f1": "alpha beta", "f2": row.get("name", "")}
            for row in self._scripted(query)
        ]

    def _admission(self, kwargs: dict[str, Any]) -> list[dict[str, Any]]:
        """Every scripted row whose uuid was asked for; the tenancy filter is not emulated."""
        requested = set(kwargs.get("uuids") or [])
        return [
            {"uuid": row["uuid"], "name": row["name"], "valid_at": None}
            for row in (*self.entities, *self.facts)
            if row["uuid"] in requested
        ]

    def queries(self) -> list[str]:
        return [query for query, _ in self.calls]

    def params(self) -> list[dict[str, Any]]:
        return [kwargs for _, kwargs in self.calls]

    def groups_of(self, uuids: list[str]) -> set[str]:
        """The group ids of the scripted rows these uuids were read from."""
        wanted = set(uuids)
        return {
            row["group_id"] for row in (*self.entities, *self.facts) if row["uuid"] in wanted
        }


class _FakeEmbedder:
    """Returns a fixed vector of Graphiti's dimension and counts the calls."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def create(self, input_data: Any) -> list[float]:
        self.calls.append(input_data)
        return [0.1] * EMBEDDING_DIM


class _Client:
    """What ``SearchMixin`` wraps: the real client bundle, its driver and its embedder."""

    def __init__(self, driver: _StubDriver, embedder: _FakeEmbedder) -> None:
        clients = make_clients(FakeLLMClient(scripted([{}])))
        clients.driver = driver
        clients.embedder = embedder
        clients.tracer = None
        self.driver = driver
        self.embedder = embedder
        self.clients = clients


def _wrapper() -> tuple[GraphitiClient, _StubDriver, _FakeEmbedder]:
    driver = _StubDriver()
    embedder = _FakeEmbedder()
    return GraphitiClient(client=_Client(driver, embedder), embedder_ref=embedder), driver, embedder


def _bm25_only_config() -> SearchConfig:
    """The fallback config of ``search_scored``: no cosine and no mmr, so no embedding."""
    return SearchConfig(
        node_config=NodeSearchConfig(search_methods=[SearchMethod.bm25], reranker=Reranker.rrf),
        limit=5,
    )


# ---------------------------------------------------------------------------
# 1. group_ids None reads every group and never calls graphiti's search
# ---------------------------------------------------------------------------


def _forbid_graphiti_search(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("graphiti_core.search.search.search was called for an unscoped read")

    monkeypatch.setattr("graphiti_core.search.search.search", _never)


@pytest.mark.asyncio
async def test_unscoped_methods_return_both_groups_without_a_group_ids_param(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_graphiti_search(monkeypatch)
    wrapper, driver, _embedder = _wrapper()

    scored = await wrapper.search_scored("alpha beta", num_results=5)
    count = await wrapper.count_similar_by_cosine(
        "alpha beta", exclude_uuid="self", min_cosine=0.5, limit=5,
    )
    ranked = await wrapper.search_ranked_by_method(
        "alpha beta", methods=["bm25", "cosine_similarity"], num_results=5,
    )
    edges = await wrapper.search("alpha beta")

    assert [(uuid, name) for uuid, name, _score in scored] == [
        ("u1", "alpha one"), ("u2", "alpha two"),
    ]
    assert driver.groups_of([uuid for uuid, _name, _score in scored]) == {"g1", "g2"}
    assert count == 2
    assert [uuid for method in ("bm25", "cosine_similarity") for uuid, _name in ranked[method]] == [
        "u1", "u2", "u1", "u2",
    ]
    assert driver.groups_of(
        [uuid for lane in ranked.values() for uuid, _name in lane]
    ) == {"g1", "g2"}
    assert [edge.uuid for edge in edges] == ["e1", "e2"]
    assert {edge.group_id for edge in edges} == {"g1", "g2"}
    assert driver.calls, "an unscoped read still reads the database"
    assert all("group_ids" not in params for params in driver.params())


@pytest.mark.asyncio
async def test_unscoped_search_nodes_runs_both_groups_without_graphiti_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_graphiti_search(monkeypatch)
    wrapper, driver, _embedder = _wrapper()
    config = SearchConfig(
        node_config=NodeSearchConfig(
            search_methods=[SearchMethod.bm25, SearchMethod.cosine_similarity],
            reranker=Reranker.rrf,
        ),
        limit=5,
    )

    results = await _search_nodes(wrapper.client, "alpha beta", config, group_ids=None)

    assert [node.uuid for node in results.nodes] == ["u1", "u2"]
    assert {node.group_id for node in results.nodes} == {"g1", "g2"}
    assert all("group_ids" not in params for params in driver.params())


# ---------------------------------------------------------------------------
# 2. A non-empty allowlist reaches the Cypher parameters unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("group_ids", [[""], ["default", ""]])
async def test_a_group_ids_list_reaches_the_cypher_params_unchanged(
    group_ids: list[str],
) -> None:
    wrapper, driver, _embedder = _wrapper()

    edges = await wrapper.search("alpha beta", group_ids=group_ids)

    assert [edge.uuid for edge in edges] == ["e1", "e2"]
    bound = [params["group_ids"] for params in driver.params() if "group_ids" in params]
    assert bound, "the real search() binds group_ids to its Cypher"
    # The empty-string group is kept: never widened to every group, never deduplicated away.
    assert all(value == group_ids for value in bound)


# ---------------------------------------------------------------------------
# 3. An empty allowlist authorizes nothing: no query, no embedding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_empty_group_ids_list_reads_nothing_at_all() -> None:
    wrapper, driver, embedder = _wrapper()

    assert await wrapper.search_scored("alpha beta", num_results=5, group_ids=[]) == []
    assert await wrapper.count_similar_by_cosine(
        "alpha beta", exclude_uuid="self", min_cosine=0.5, limit=5, group_ids=[],
    ) == 0
    assert await wrapper.search_ranked_by_method(
        "alpha beta", methods=["bm25", "cosine_similarity"], num_results=5, group_ids=[],
    ) == {"bm25": [], "cosine_similarity": []}
    assert await wrapper.search("alpha beta", group_ids=[]) == []
    results = await _search_nodes(wrapper.client, "alpha beta", SearchConfig(), group_ids=[])
    assert results.nodes == [] and results.edges == []

    assert driver.calls == []
    assert embedder.calls == []


# ---------------------------------------------------------------------------
# 4. Nothing to search: a blank query and a config that needs no vector
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_blank_query_unscoped_reads_nothing_and_does_not_embed() -> None:
    wrapper, driver, embedder = _wrapper()

    assert await wrapper.search_scored("   ", num_results=5) == []
    assert await wrapper.search("   ") == []
    assert await wrapper.count_similar_by_cosine(
        "   ", exclude_uuid="self", min_cosine=0.5, limit=5,
    ) == 0

    assert driver.calls == []
    assert embedder.calls == []


@pytest.mark.asyncio
async def test_a_bm25_only_config_does_not_embed_in_the_unscoped_path() -> None:
    driver = _StubDriver()
    embedder = _FakeEmbedder()
    clients = _Client(driver, embedder).clients

    results = await _unscoped_search(
        clients, "alpha beta", _bm25_only_config(), SearchFilters(),
    )

    assert [node.uuid for node in results.nodes] == ["u1", "u2"]
    assert {node.group_id for node in results.nodes} == {"g1", "g2"}
    assert embedder.calls == []
    assert all("group_ids" not in params for params in driver.params())
