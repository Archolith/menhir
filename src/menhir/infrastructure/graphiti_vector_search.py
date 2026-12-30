"""Menhir's search operations for Graphiti's drivers (#574, shared keyword ranking).

Graphiti routes its search primitives through the driver's ``search_ops``, one ``SearchOperations``
instance on both ``Neo4jDriver`` and ``FalkorDriver``. ``MenhirSearchOperations`` answers two of
them itself and hands everything else -- and every vector search it cannot answer from the index
-- to the base class, so the stock path runs exactly as it does without Menhir.

* The two vector searches come from a Neo4j vector index when that is safe (see
  ``vector_indexes``).
* The four keyword searches (entity, fact, episode, community) are ranked by Menhir, identically
  on Neo4j and on FalkorDB (see ``graphiti_keyword_search``), with Neo4j's BM25 formula over
  whole-database word counts this instance keeps in memory (see ``keyword_statistics``). They
  share a limiter of four concurrent searches per operations instance.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from functools import partial
from typing import Any

from graphiti_core.driver.driver import GraphDriver, GraphProvider
from graphiti_core.driver.operations.search_ops import SearchOperations
from graphiti_core.edges import get_entity_edge_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import get_entity_node_return_query
from graphiti_core.nodes import get_entity_node_from_record
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import (
    SearchFilters,
    edge_search_filter_query_constructor,
    node_search_filter_query_constructor,
)

from menhir.infrastructure import graphiti_keyword_search as keyword_search
from menhir.infrastructure.cypher_dialect import NEO4J
from menhir.infrastructure.graphiti_candidate_capture import active_candidate_capture
from menhir.infrastructure.graphiti_fulltext_ranking import (
    load_entities_by_uuid,
    load_facts_by_uuid,
    ranked_fulltext_lane,
)
from menhir.infrastructure.graphiti_keyword_search import KeywordSearchLimiter
from menhir.infrastructure.keyword_statistics import KeywordStatistics
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    emit_search_step,
    filter_sha256,
    ranked_text_sha256,
    record_search_failure,
    search_step_sink,
)
from menhir.infrastructure.vector_indexes import (
    ENTITY_NAME_EMBEDDING,
    RELATES_TO_FACT_EMBEDDING,
    SHOW_VECTOR_INDEXES,
    VectorIndexCatalog,
    VectorIndexSpec,
    VectorIndexStatus,
    ann_call,
    ann_result_complete,
    ann_stats,
    ann_stats_query,
    initial_k,
    is_vector_index_query_error,
    next_k,
)

logger = logging.getLogger(__name__)


def _where(conditions: list[str]) -> str:
    return " WHERE " + " AND ".join(conditions) if conditions else ""


def _edge_filter_is_selective(search_filter: Any) -> bool:
    """Filters that pin the result to a few known rows. The scan is exact and cheap there, while
    ANN oversampling would rarely reach them (edge dedup's endpoint-pair search is one)."""
    return bool(
        getattr(search_filter, "edge_uuids", None)
        or getattr(search_filter, "edge_source_node_uuids", None)
        or getattr(search_filter, "edge_target_node_uuids", None)
    )


def _result_uuid(item: object) -> str:
    """The item's uuid when it carries one; a plain value carries none."""
    uuid = getattr(item, "uuid", None)
    return uuid if isinstance(uuid, str) else ""


def _vector_step_record(
    lane: str,
    ranked_fields: tuple[str, ...],
    search_filter: SearchFilters,
    group_ids: list[str] | None,
    limit: int,
    results: Sequence[Any],
) -> SearchStepRecord:
    """One similarity search's record: hashes of what it returned, never the vector."""
    return SearchStepRecord(
        lane=lane,
        query_sha256=None,
        group_ids=None if group_ids is None else tuple(group_ids),
        limit=limit,
        filter_sha256=filter_sha256(search_filter),
        total=None,
        candidates=None,
        results=tuple(
            (
                _result_uuid(item),
                ranked_text_sha256(*(getattr(item, field, None) for field in ranked_fields)),
                None,
            )
            for item in results
        ),
        database_ms=None,
        ranking_ms=None,
    )


class MenhirSearchOperations(SearchOperations):
    def __init__(self) -> None:
        self._catalog = VectorIndexCatalog()
        self._keyword_limiter = KeywordSearchLimiter()
        self._keyword_statistics = KeywordStatistics()

    @property
    def catalog(self) -> VectorIndexCatalog:
        return self._catalog

    async def warm_keyword_statistics(self, driver: GraphDriver) -> None:
        """Count the whole database's words for the entity and fact lanes, one after the other."""
        await self._keyword_statistics.warm(
            driver, (keyword_search.ENTITY_LANE, keyword_search.FACT_LANE)
        )

    async def close_keyword_statistics(self) -> None:
        """Stop the statistics builds this instance started on the running loop."""
        await self._keyword_statistics.close()

    async def node_fulltext_search(
        self,
        driver: GraphDriver,
        query: str,
        search_filter: SearchFilters,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
    ) -> list[Any]:
        """Entity keyword search, ranked by Menhir on both providers.

        A bound fulltext ranking hook records the ranking, or serves a recorded one (no step record).
        """
        return await ranked_fulltext_lane(
            "node", query, search_filter, group_ids, limit,
            live=lambda: keyword_search.node_fulltext_search(
                driver, query, search_filter, group_ids, limit,
                limiter=self._keyword_limiter, statistics=self._keyword_statistics,
            ),
            load=lambda uuids: load_entities_by_uuid(driver, uuids, group_ids),
        )

    async def edge_fulltext_search(
        self,
        driver: GraphDriver,
        query: str,
        search_filter: SearchFilters,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
    ) -> list[Any]:
        """Fact keyword search, ranked by Menhir on both providers.

        A bound fulltext ranking hook records the ranking, or serves a recorded one (no step record).
        """
        return await ranked_fulltext_lane(
            "edge", query, search_filter, group_ids, limit,
            live=lambda: keyword_search.edge_fulltext_search(
                driver, query, search_filter, group_ids, limit,
                limiter=self._keyword_limiter, statistics=self._keyword_statistics,
            ),
            load=lambda uuids: load_facts_by_uuid(driver, uuids, group_ids),
        )

    async def episode_fulltext_search(
        self,
        driver: GraphDriver,
        query: str,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
    ) -> list[Any]:
        """Episode keyword search, ranked by Menhir on both providers."""
        return await keyword_search.episode_fulltext_search(
            driver, query, SearchFilters(), group_ids, limit,
            limiter=self._keyword_limiter, statistics=self._keyword_statistics,
        )

    async def community_fulltext_search(
        self,
        driver: GraphDriver,
        query: str,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
    ) -> list[Any]:
        """Community keyword search, ranked by Menhir on both providers."""
        return await keyword_search.community_fulltext_search(
            driver, query, group_ids, limit,
            limiter=self._keyword_limiter, statistics=self._keyword_statistics,
        )

    async def _usable(self, driver: Any, spec: VectorIndexSpec, vector: list[float]) -> VectorIndexStatus | None:
        if getattr(driver, "provider", None) != GraphProvider.NEO4J:
            return None
        catalog = self._catalog
        if catalog.needs_refresh():
            try:
                records, _, _ = await driver.execute_query(SHOW_VECTOR_INDEXES, routing_="r")
                catalog.update([record.data() for record in records])
            except Exception as exc:
                logger.warning("Reading vector index state failed; similarity search will scan: %s", exc)
                catalog.mark_unavailable()
        return catalog.usable(spec, len(vector))

    async def _index_search(
        self,
        driver: Any,
        spec: VectorIndexSpec,
        status: VectorIndexStatus,
        vector: list[float],
        query: str,
        filter_params: dict[str, Any],
        limit: int,
        min_score: float,
    ) -> list[Any] | None:
        """Records from the index, or None when the caller must scan."""
        k = initial_k(limit)
        try:
            while True:
                params = {"index_name": status.name, "k": k, "search_vector": vector}
                stats, _, _ = await driver.execute_query(
                    ann_stats_query(spec, "search_vector"), routing_="r", **params
                )
                raw, lowest = ann_stats(stats[0].data() if stats else None)
                records: list[Any] = []
                if raw:
                    found, _, _ = await driver.execute_query(
                        query, min_score=min_score, limit=limit, routing_="r", **params, **filter_params
                    )
                    records = list(found)
                if ann_result_complete(
                    raw_count=raw,
                    k=k,
                    lowest_index_score=lowest,
                    exact_scores=[float(r["score"]) for r in records],
                    limit=limit,
                    min_score=min_score,
                    margin=status.score_margin,
                ):
                    return records
                bigger = next_k(k)
                if bigger is None:
                    return None
                k = bigger
        except Exception as exc:
            if not is_vector_index_query_error(exc):
                raise
            logger.warning("Vector index %s query failed; scanning instead: %s", status.name, exc)
            self._catalog.invalidate()
            return None

    async def node_similarity_search(
        self,
        driver: Any,
        search_vector: list[float],
        search_filter: Any,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
        min_score: float = search_utils.DEFAULT_MIN_SCORE,
    ) -> list[Any]:
        """Entity similarity search: one step record, whichever path answered it."""
        sink = search_step_sink()
        async with record_search_failure("vector_entity", driver):
            results = await self._node_similarity_search(
                driver, search_vector, search_filter, group_ids, limit, min_score
            )
        if sink is not None:
            emit_search_step(
                sink,
                partial(
                    _vector_step_record,
                    "vector_entity",
                    ("name",),
                    search_filter,
                    group_ids,
                    limit,
                    results,
                ),
            )
        return results

    async def _node_similarity_search(
        self,
        driver: GraphDriver,
        search_vector: list[float],
        search_filter: SearchFilters,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
        min_score: float = search_utils.DEFAULT_MIN_SCORE,
    ) -> list[Any]:
        status = None
        # #469 D4: the ANN result depends on k and index state, so a bound capture scans exactly.
        if group_ids != [] and search_vector and active_candidate_capture() is None:
            status = await self._usable(driver, ENTITY_NAME_EMBEDDING, search_vector)
        if status is not None:
            filter_queries, filter_params = node_search_filter_query_constructor(search_filter)
            if group_ids is not None:
                filter_queries.append("n.group_id IN $group_ids")
                filter_params["group_ids"] = group_ids
            query = (
                ann_call(ENTITY_NAME_EMBEDDING, "n", "search_vector")
                + " WITH n"
                + _where(filter_queries)
                + " WITH n, " + NEO4J.cosine_similarity("n.name_embedding", "$search_vector")
                + " AS score WHERE score > $min_score RETURN "
                + get_entity_node_return_query(driver.provider)
                + ", score ORDER BY score DESC, n.uuid ASC LIMIT $limit"
            )
            records = await self._index_search(
                driver, ENTITY_NAME_EMBEDDING, status, search_vector, query, filter_params, limit, min_score
            )
            if records is not None:
                return [get_entity_node_from_record(r) for r in records]
        return await super().node_similarity_search(
            driver, search_vector, search_filter, group_ids, limit, min_score
        )

    async def edge_similarity_search(
        self,
        driver: Any,
        search_vector: list[float],
        search_filter: Any,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
        min_score: float = search_utils.DEFAULT_MIN_SCORE,
    ) -> list[Any]:
        """Fact similarity search: one step record, whichever path answered it."""
        sink = search_step_sink()
        async with record_search_failure("vector_fact", driver):
            results = await self._edge_similarity_search(
                driver, search_vector, search_filter, group_ids, limit, min_score
            )
        if sink is not None:
            emit_search_step(
                sink,
                partial(
                    _vector_step_record,
                    "vector_fact",
                    ("fact",),
                    search_filter,
                    group_ids,
                    limit,
                    results,
                ),
            )
        return results

    async def _edge_similarity_search(
        self,
        driver: GraphDriver,
        search_vector: list[float],
        search_filter: SearchFilters,
        group_ids: list[str] | None = None,
        limit: int = search_utils.RELEVANT_SCHEMA_LIMIT,
        min_score: float = search_utils.DEFAULT_MIN_SCORE,
    ) -> list[Any]:
        status = None
        if (
            group_ids != []
            and search_vector
            and not _edge_filter_is_selective(search_filter)
            and active_candidate_capture() is None
        ):
            status = await self._usable(driver, RELATES_TO_FACT_EMBEDDING, search_vector)
        if status is not None:
            filter_queries, filter_params = edge_search_filter_query_constructor(search_filter)
            if group_ids is not None:
                filter_queries.append("e.group_id IN $group_ids")
                filter_params["group_ids"] = group_ids
            query = (
                ann_call(RELATES_TO_FACT_EMBEDDING, "e", "search_vector")
                # e is bound: this projects its endpoints, it does not search.
                + " MATCH (n:Entity)-[e]->(m:Entity)"
                + _where(filter_queries)
                + " WITH DISTINCT e, n, m, "
                + NEO4J.cosine_similarity("e.fact_embedding", "$search_vector")
                + " AS score WHERE score > $min_score RETURN "
                + get_entity_edge_return_query(driver.provider)
                + ", score ORDER BY score DESC, e.uuid ASC LIMIT $limit"
            )
            records = await self._index_search(
                driver, RELATES_TO_FACT_EMBEDDING, status, search_vector, query, filter_params, limit, min_score
            )
            if records is not None:
                return [get_entity_edge_from_record(r) for r in records]
        return await super().edge_similarity_search(
            driver, search_vector, search_filter, group_ids, limit, min_score
        )
