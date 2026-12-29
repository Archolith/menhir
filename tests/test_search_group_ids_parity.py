"""Offline parity for multi-group searches with the default and empty group ids.

A real Graphiti's decorated search methods run one search per group on FalkorDB while
Neo4j runs one search over all groups. Menhir owns one graph, so both backends must
return the same ordered rows for ``group_ids=['default', '']``.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from graphiti_core.driver.driver import GraphDriver, GraphProvider
from graphiti_core.driver.operations.search_ops import SearchOperations
from graphiti_core.graphiti_types import GraphitiClients
from graphiti_core.search.search import search
from graphiti_core.search.search_config import SearchConfig, SearchResults
from graphiti_core.search.search_filters import SearchFilters

from menhir.infrastructure.graphiti_client import GraphitiClient

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class _Row:
    uuid: str
    name: str
    group_id: str
    strength: int


class _FakeDriver:
    """Applies the Cypher group filter and a deterministic ranking in Python."""

    def __init__(self, provider: GraphProvider, rows: list[_Row]) -> None:
        self.provider = provider
        self._database = ""
        self.rows = rows

    @property
    def search_ops(self) -> SearchOperations:
        """The stock operations: this fake emulates the engine, not Menhir's keyword ranking."""
        return SearchOperations()
    def build_fulltext_query(
        self, query: str, group_ids: list[str] | None = None, max_query_length: int = 128
    ) -> str:
        return f"({query})"

    async def execute_query(
        self, cypher_query_: str, **kwargs: object
    ) -> tuple[list[dict[str, object]], None, None]:
        if "AS valid_at" in cypher_query_:
            return self._admit(kwargs), None, None
        return self._search(kwargs), None, None

    def _admit(self, kwargs: dict[str, object]) -> list[dict[str, object]]:
        uuids = kwargs.get("uuids")
        allowed = kwargs.get("tenant_namespaces")
        if not isinstance(uuids, list):
            return []
        rows: list[dict[str, object]] = []
        for row in self.rows:
            if row.uuid not in uuids:
                continue
            if isinstance(allowed, list) and row.group_id not in allowed:
                continue
            rows.append({"uuid": row.uuid, "name": row.name, "valid_at": None})
        return rows

    def _search(self, kwargs: dict[str, object]) -> list[dict[str, object]]:
        group_ids = kwargs.get("group_ids")
        limit = kwargs.get("limit")
        matched = [
            row
            for row in self.rows
            if not isinstance(group_ids, list) or row.group_id in group_ids
        ]
        matched.sort(key=lambda row: (-row.strength, row.uuid))
        bounded = matched[:limit] if isinstance(limit, int) else matched
        return [self._record(row) for row in bounded]

    @staticmethod
    def _record(row: _Row) -> dict[str, object]:
        return {
            "uuid": row.uuid,
            "name": row.name,
            "group_id": row.group_id,
            "labels": ["Entity"],
            "created_at": "2025-03-01T12:00:00+00:00",
            "summary": f"{row.name} summary",
            "attributes": {},
            "name_embedding": None,
        }


class _FakeEmbedder:
    async def create(self, input_data: list[str]) -> list[float]:
        return [0.1, 0.2]


class _GraphitiLikeClient:
    """Has a real ``GraphitiClients`` bundle and emulates the FalkorDB decorator."""

    def __init__(self, provider: GraphProvider, rows: list[_Row]) -> None:
        self.driver = _FakeDriver(provider, rows)
        self.embedder = _FakeEmbedder()
        self.clients = GraphitiClients.model_construct(
            driver=self.driver,
            embedder=self.embedder,
            cross_encoder=object(),
            llm_client=object(),
            tracer=None,
        )
        self.per_group_calls: list[list[str]] = []

    async def search_(
        self,
        query: str,
        config: SearchConfig = SearchConfig(),
        group_ids: list[str] | None = None,
        center_node_uuid: str | None = None,
        search_filter: SearchFilters | None = None,
        driver: GraphDriver | None = None,
        **_ignored: object,
    ) -> SearchResults:
        self.per_group_calls.append(list(group_ids) if group_ids is not None else [])
        filters = search_filter if search_filter is not None else SearchFilters()
        if (
            self.driver.provider == GraphProvider.FALKORDB
            and group_ids
            and len(group_ids) > 1
        ):
            results = [
                await search(
                    self.clients,
                    query,
                    group_ids=[group_id],
                    config=config,
                    search_filter=filters,
                    center_node_uuid=center_node_uuid,
                    driver=driver,
                )
                for group_id in group_ids
            ]
            return SearchResults.merge(results)
        return await search(
            self.clients,
            query,
            group_ids=group_ids,
            config=config,
            search_filter=filters,
            center_node_uuid=center_node_uuid,
            driver=driver,
        )


def _rows() -> list[_Row]:
    weak = _Row(uuid="weak-default", name="alpha weak", group_id="default", strength=1)
    strong = [
        _Row(
            uuid=f"strong-{index}",
            name=f"alpha strong {index}",
            group_id="",
            strength=100 - index,
        )
        for index in range(6)
    ]
    return [weak, *strong]


_STRONG_FIRST_FIVE = [f"strong-{index}" for index in range(5)]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [GraphProvider.NEO4J, GraphProvider.FALKORDB])
async def test_search_scored_orders_strong_empty_group_rows_first(
    provider: GraphProvider,
) -> None:
    client = _GraphitiLikeClient(provider, _rows())

    results = await GraphitiClient(client=client).search_scored(
        "alpha", num_results=5, group_ids=["default", ""]
    )

    assert [uuid for uuid, _name, _score in results] == _STRONG_FIRST_FIVE
    assert client.per_group_calls == []


@pytest.mark.asyncio
async def test_search_scored_ordered_results_are_identical_for_both_providers() -> None:
    ordered: dict[GraphProvider, list[str]] = {}
    for provider in (GraphProvider.NEO4J, GraphProvider.FALKORDB):
        client = _GraphitiLikeClient(provider, _rows())
        results = await GraphitiClient(client=client).search_scored(
            "alpha", num_results=5, group_ids=["default", ""]
        )
        ordered[provider] = [uuid for uuid, _name, _score in results]

    assert ordered[GraphProvider.NEO4J] == ordered[GraphProvider.FALKORDB]
    assert ordered[GraphProvider.FALKORDB] == _STRONG_FIRST_FIVE
    assert ordered[GraphProvider.FALKORDB][0] != "weak-default"


@pytest.mark.asyncio
async def test_search_and_cosine_count_make_one_search_with_both_group_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str] | None] = []

    async def _recording_search(
        clients: GraphitiClients,
        query: str,
        group_ids: list[str] | None,
        config: SearchConfig,
        search_filter: SearchFilters,
        center_node_uuid: str | None = None,
        bfs_origin_node_uuids: list[str] | None = None,
        query_vector: list[float] | None = None,
        driver: GraphDriver | None = None,
    ) -> SearchResults:
        calls.append(group_ids)
        return SearchResults()

    monkeypatch.setattr("graphiti_core.search.search.search", _recording_search)
    client = _GraphitiLikeClient(GraphProvider.FALKORDB, [])
    wrapper = GraphitiClient(client=client)

    edges = await wrapper.search("alpha", group_ids=["default", ""])
    count = await wrapper.count_similar_by_cosine(
        "alpha",
        exclude_uuid="self",
        min_cosine=0.5,
        limit=5,
        group_ids=["default", ""],
    )

    assert edges == []
    assert count == 0
    assert calls == [["default", ""], ["default", ""]]
    assert client.per_group_calls == []
