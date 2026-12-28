"""Keyword search for Graphiti's search interface, ranked by Menhir on both graph providers.

Graphiti's stock full-text lanes let each engine's BM25 index pick and order the hits, so the
same query can return different rows in a different order on Neo4j and on FalkorDB. Here the
database only narrows the candidates -- a case-insensitive substring filter over the searched
fields -- and ``menhir.domain.keyword_ranking`` ranks them in Python, so both engines send the
same logical query and return the same rows in the same order.

One search holds a slot of the caller's limiter across its three steps:

A. the count of the rows the match and its filters select, and the candidate rows over that same
   match and those same filters whose searched fields hold a query needle;
B. the rows for the ranked uuids, over the same match and filters, so a uuid whose row left the
   scope between the two reads is dropped rather than returned.

Only the string type test differs by provider: ``cypher_dialect.is_string_not_null`` guards
``toLower`` so that a stored list or number reads as an empty field instead of failing the query.
"""

from __future__ import annotations

import asyncio
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial

from graphiti_core.driver.driver import GraphDriver, GraphProvider
from graphiti_core.edges import EntityEdge, get_entity_edge_from_record
from graphiti_core.helpers import validate_group_ids
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import (
    COMMUNITY_NODE_RETURN,
    EPISODIC_NODE_RETURN,
    get_entity_node_return_query,
)
from graphiti_core.nodes import (
    CommunityNode,
    EntityNode,
    EpisodicNode,
    get_community_node_from_record,
    get_entity_node_from_record,
    get_episodic_node_from_record,
)
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import (
    SearchFilters,
    edge_search_filter_query_constructor,
    node_search_filter_query_constructor,
)
from menhir.domain import keyword_ranking
from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    emit_search_step,
    filter_sha256,
    ranked_text_sha256,
    record_search_failure,
    search_step_sink,
    text_sha256,
)

#: The default limit of the stock search primitives.
RELEVANT_SCHEMA_LIMIT = search_utils.RELEVANT_SCHEMA_LIMIT

#: Keyword searches one interface runs at a time.
MAX_CONCURRENT_SEARCHES = 4


class KeywordSearchLimiter:
    """At most ``limit`` keyword searches at a time, per interface instance.

    A semaphore must not cross event loops, so one is kept for each running loop in a weak table
    keyed by the loop, guarded by a thread lock: the shape the reranker's scoring slot uses.
    """

    def __init__(self, limit: int = MAX_CONCURRENT_SEARCHES) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._slots: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
            weakref.WeakKeyDictionary()
        )

    def slot(self) -> asyncio.Semaphore:
        """The semaphore of the running event loop."""
        loop = asyncio.get_running_loop()
        with self._lock:
            slot = self._slots.get(loop)
            if slot is None:
                slot = asyncio.Semaphore(self._limit)
                self._slots[loop] = slot
            return slot

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        """One search slot, released on error and on cancellation."""
        async with self.slot():
            yield


#: One item a keyword lane returns: a graphiti node or edge.
KeywordItem = EntityNode | EntityEdge | EpisodicNode | CommunityNode


@dataclass(frozen=True)
class _Lane:
    """One keyword lane: what it matches, what it ranks on and how a row becomes a model."""

    name: str
    match: str
    variable: str
    fields: tuple[str, ...]
    mean_lengths: tuple[float, ...]
    filters: Callable[[SearchFilters | None, GraphProvider], tuple[list[str], dict[str, object]]]
    return_clause: Callable[[GraphProvider], str]
    hydrate: Callable[[Mapping[str, object], GraphProvider], KeywordItem]
    #: What is bound, and required, after the indexed conditions and before the filter's.
    bind: str = ""
    required: tuple[str, ...] = ()


def _entity_filters(
    search_filter: SearchFilters, provider: GraphProvider
) -> tuple[list[str], dict[str, object]]:
    return node_search_filter_query_constructor(search_filter, provider)


def _fact_filters(
    search_filter: SearchFilters, provider: GraphProvider
) -> tuple[list[str], dict[str, object]]:
    return edge_search_filter_query_constructor(search_filter, provider)


def _group_only_filters(
    _search_filter: SearchFilters | None, _provider: GraphProvider
) -> tuple[list[str], dict[str, object]]:
    """Episodes and communities are scoped by group only; stock ignores the search filter."""
    return [], {}


def _hydrate_entity(record: Mapping[str, object], provider: GraphProvider) -> EntityNode:
    return get_entity_node_from_record(record, provider)


def _hydrate_fact(record: Mapping[str, object], provider: GraphProvider) -> EntityEdge:
    return get_entity_edge_from_record(record, provider)


def _hydrate_episode(record: Mapping[str, object], _provider: GraphProvider) -> EpisodicNode:
    return get_episodic_node_from_record(record)


def _hydrate_community(record: Mapping[str, object], _provider: GraphProvider) -> CommunityNode:
    return get_community_node_from_record(record)


def _constant_clause(clause: str) -> Callable[[GraphProvider], str]:
    """A return clause that is the same for every provider, as stock uses it."""

    def clause_for(_provider: GraphProvider) -> str:
        return clause

    return clause_for


ENTITY_LANE = _Lane(
    name="keyword_entity",
    match="MATCH (n:Entity)",
    variable="n",
    fields=("name", "summary"),
    mean_lengths=(7.0, 60.0),
    filters=_entity_filters,
    return_clause=get_entity_node_return_query,
    hydrate=_hydrate_entity,
)

FACT_LANE = _Lane(
    name="keyword_fact",
    match="MATCH ()-[e:RELATES_TO]->()",
    variable="e",
    fields=("name", "fact"),
    mean_lengths=(7.0, 60.0),
    filters=_fact_filters,
    return_clause=get_entity_edge_return_query,
    hydrate=_hydrate_fact,
    # Required because an indexed fact lookup with a pattern on its ends is planned by FalkorDB
    # 0.11 as one lookup per entity and, once the database has been reopened, loses the facts
    # that start at the entity with internal id 0.
    bind=" WITH e, startNode(e) AS n, endNode(e) AS m",
    required=("n:Entity", "m:Entity"),
)

#: Episodes rank on the source description and the content, never on ``source`` (an enum name).
EPISODE_LANE = _Lane(
    name="keyword_episode",
    match="MATCH (e:Episodic)",
    variable="e",
    fields=("source_description", "content"),
    mean_lengths=(7.0, 60.0),
    filters=_group_only_filters,
    return_clause=_constant_clause(EPISODIC_NODE_RETURN),
    hydrate=_hydrate_episode,
)

COMMUNITY_LANE = _Lane(
    name="keyword_community",
    match="MATCH (c:Community)",
    variable="c",
    fields=("name",),
    mean_lengths=(7.0,),
    filters=_group_only_filters,
    return_clause=_constant_clause(COMMUNITY_NODE_RETURN),
    hydrate=_hydrate_community,
)


def dialect_for_provider(provider: GraphProvider) -> CypherDialect:
    """The Cypher dialect of the provider that will run the query."""
    return FALKOR if provider == GraphProvider.FALKORDB else NEO4J


def _where(conditions: Sequence[str]) -> str:
    return " WHERE " + " AND ".join(conditions) if conditions else ""


def _text_field(expression: str, dialect: CypherDialect) -> str:
    """The field as text: a stored value that is not a string reads as an empty field."""
    return f"CASE WHEN {dialect.is_string_not_null(expression)} THEN {expression} ELSE '' END"


@dataclass(frozen=True)
class _Scope:
    """The rows a search may see: the indexed conditions, then the search filter's."""

    lane: _Lane
    indexed: tuple[str, ...]
    filters: tuple[str, ...]

    def match(self, *indexed: str) -> str:
        """The lane's match, narrowed by the scope and by further ``indexed`` conditions."""
        lane = self.lane
        first = [*self.indexed, *indexed]
        if not lane.bind:
            return f"{lane.match}{_where([*first, *self.filters])}"
        return f"{lane.match}{_where(first)}{lane.bind}{_where([*lane.required, *self.filters])}"


def _scope(
    lane: _Lane,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    provider: GraphProvider,
) -> tuple[_Scope, dict[str, object]]:
    """The search's scope and parameters, with the group condition only when it has groups."""
    filters, params = lane.filters(search_filter, provider)
    indexed: tuple[str, ...] = ()
    if group_ids is not None:
        indexed = (
            tenant_scope_cypher(
                lane.variable, scheme=TenancyScheme.GRAPHITI_GROUP, always_scoped=True
            ),
        )
        params["tenant_namespaces"] = group_ids
    return _Scope(lane, indexed, tuple(filters)), params


def _field_names(lane: _Lane) -> list[str]:
    return [f"f{position}" for position in range(1, len(lane.fields) + 1)]


def _count_query(scope: _Scope) -> str:
    return f"{scope.match()} RETURN count({scope.lane.variable}) AS total"


def _candidates_query(scope: _Scope, dialect: CypherDialect) -> str:
    """The candidate rows: stored text is never concatenated or cut up in Cypher."""
    lane = scope.lane
    names = _field_names(lane)
    raws = ", ".join(
        f"{_text_field(f'{lane.variable}.{field}', dialect)} AS {name}"
        for field, name in zip(lane.fields, names)
    )
    lowered = ", ".join(f"toLower({name}) AS {name}l" for name in names)
    contains = " OR ".join(f"{name}l CONTAINS x" for name in names)
    return (
        f"{scope.match()} "
        f"WITH {lane.variable}, {raws} "
        f"WITH {lane.variable}, {', '.join(names)}, {lowered} "
        f"WHERE any(x IN $needles WHERE {contains}) "
        f"RETURN {lane.variable}.uuid AS uuid, {', '.join(names)}"
    )


def _rows_query(scope: _Scope, provider: GraphProvider) -> str:
    lane = scope.lane
    ranked = f"{lane.variable}.uuid IN $ranked_uuids"
    return f"{scope.match(ranked)} RETURN {lane.return_clause(provider)}"


async def _total(driver: GraphDriver, query: str, params: dict[str, object]) -> int:
    records, _, _ = await driver.execute_query(query, routing_="r", **params)
    if not records:
        return 0
    return int(records[0]["total"] or 0)


async def _candidates(
    driver: GraphDriver, lane: _Lane, query: str, params: dict[str, object]
) -> list[tuple[object, ...]]:
    records, _, _ = await driver.execute_query(query, routing_="r", **params)
    names = _field_names(lane)
    return [tuple([record["uuid"], *(record[name] for name in names)]) for record in records]


def _ranked_uuids(ranked: Sequence[tuple[str, float]], limit: int) -> list[str]:
    """Best first, one entry per uuid (two candidate rows may share one), cut to the limit."""
    return list(dict.fromkeys(uuid for uuid, _score in ranked))[:limit]


async def _rows(
    driver: GraphDriver,
    lane: _Lane,
    query: str,
    params: dict[str, object],
    uuids: Sequence[str],
) -> list[KeywordItem]:
    """The rows of the ranked uuids, in ranked order, one per uuid that is still in scope."""
    records, _, _ = await driver.execute_query(query, routing_="r", **params)
    provider = driver.provider
    found: dict[str, KeywordItem] = {}
    for record in records:
        item = lane.hydrate(record, provider)
        found.setdefault(item.uuid, item)
    return [found[uuid] for uuid in uuids if uuid in found]


def _tick(sink: Callable[[SearchStepRecord], None] | None) -> float | None:
    """A timestamp, taken only when a step record is wanted."""
    return None if sink is None else time.perf_counter()


def _since_ms(started: float | None) -> float | None:
    """Milliseconds since ``started``, or ``None`` when nothing was timed."""
    return None if started is None else (time.perf_counter() - started) * 1000.0


def _database_ms(started: float | None, ranking_ms: float | None) -> float | None:
    """Milliseconds in the database: everything since ``started`` except the ranking."""
    elapsed = _since_ms(started)
    return None if elapsed is None else elapsed - (ranking_ms or 0.0)


def _first_scores(ranked: Sequence[tuple[str, float]]) -> dict[str, float]:
    """The rank score of each uuid at its first occurrence."""
    scores: dict[str, float] = {}
    for uuid, score in reversed(ranked):
        scores[uuid] = score
    return scores


def _lane_record(
    lane: _Lane,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
    *,
    total: int,
    candidates: int,
    items: Sequence[KeywordItem],
    ranked: Sequence[tuple[str, float]],
    database_ms: float | None,
    ranking_ms: float | None,
) -> SearchStepRecord:
    """The lane's record: hashes of the query and of the ranked text, never the text."""
    scores = _first_scores(ranked)
    # Episodes and communities ignore the search filter, so their record has no filter hash.
    filter_digest = None if lane.filters is _group_only_filters else filter_sha256(search_filter)
    return SearchStepRecord(
        lane=lane.name,
        query_sha256=text_sha256(query),
        group_ids=None if group_ids is None else tuple(group_ids),
        limit=limit,
        filter_sha256=filter_digest,
        total=total,
        candidates=candidates,
        results=tuple(
            (
                item.uuid,
                ranked_text_sha256(*(getattr(item, field, None) for field in lane.fields)),
                scores.get(item.uuid),
            )
            for item in items
        ),
        database_ms=database_ms,
        ranking_ms=ranking_ms,
    )


def _emit_lane_record(
    sink: Callable[[SearchStepRecord], None] | None,
    lane: _Lane,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
    *,
    total: int,
    candidates: int,
    items: Sequence[KeywordItem],
    ranked: Sequence[tuple[str, float]],
    database_ms: float | None,
    ranking_ms: float | None,
) -> None:
    """Emit this search's one record; without a sink it does nothing at all."""
    if sink is None:
        return
    emit_search_step(
        sink,
        partial(
            _lane_record,
            lane,
            query,
            search_filter,
            group_ids,
            limit,
            total=total,
            candidates=candidates,
            items=items,
            ranked=ranked,
            database_ms=database_ms,
            ranking_ms=ranking_ms,
        ),
    )


async def _search(
    driver: GraphDriver,
    lane: _Lane,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    """One keyword search, its failure recorded under the lane's name."""
    async with record_search_failure(lane.name, driver):
        return await _run_search(driver, lane, query, search_filter, group_ids, limit, limiter)


async def _run_search(
    driver: GraphDriver,
    lane: _Lane,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    sink = search_step_sink()
    validate_group_ids(group_ids)
    query_terms, selecting = keyword_ranking.select_terms(query)
    if group_ids == [] or limit <= 0 or not selecting:
        _emit_lane_record(
            sink, lane, query, search_filter, group_ids, limit,
            total=0, candidates=0, items=(), ranked=(),
            database_ms=0.0, ranking_ms=0.0,
        )
        return []
    provider = driver.provider
    scope, params = _scope(lane, search_filter, group_ids, provider)
    needles = keyword_ranking.database_needles(selecting)
    async with limiter.hold():
        started = _tick(sink)
        total = await _total(driver, _count_query(scope), params)
        candidates = await _candidates(
            driver,
            lane,
            _candidates_query(scope, dialect_for_provider(provider)),
            {**params, "needles": needles},
        )
        ranked_at = _tick(sink)
        ranked = await asyncio.to_thread(
            keyword_ranking.rank,
            query_terms,
            selecting,
            candidates,
            total,
            lane.mean_lengths,
            len(candidates),
        )
        ranking_ms = _since_ms(ranked_at)
        uuids = _ranked_uuids(ranked, limit)
        if not uuids:
            _emit_lane_record(
                sink, lane, query, search_filter, group_ids, limit,
                total=total, candidates=len(candidates), items=(), ranked=ranked,
                database_ms=_database_ms(started, ranking_ms), ranking_ms=ranking_ms,
            )
            return []
        items = await _rows(
            driver,
            lane,
            _rows_query(scope, provider),
            {**params, "ranked_uuids": uuids},
            uuids,
        )
        _emit_lane_record(
            sink, lane, query, search_filter, group_ids, limit,
            total=total, candidates=len(candidates), items=items, ranked=ranked,
            database_ms=_database_ms(started, ranking_ms), ranking_ms=ranking_ms,
        )
        return items


async def node_fulltext_search(
    driver: GraphDriver,
    query: str,
    search_filter: SearchFilters,
    group_ids: list[str] | None = None,
    limit: int = RELEVANT_SCHEMA_LIMIT,
    *,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    """Entities ranked by keyword over their name and summary."""
    return await _search(driver, ENTITY_LANE, query, search_filter, group_ids, limit, limiter)


async def edge_fulltext_search(
    driver: GraphDriver,
    query: str,
    search_filter: SearchFilters,
    group_ids: list[str] | None = None,
    limit: int = RELEVANT_SCHEMA_LIMIT,
    *,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    """Facts ranked by keyword over the relationship's name and fact."""
    return await _search(driver, FACT_LANE, query, search_filter, group_ids, limit, limiter)


async def episode_fulltext_search(
    driver: GraphDriver,
    query: str,
    search_filter: SearchFilters,
    group_ids: list[str] | None = None,
    limit: int = RELEVANT_SCHEMA_LIMIT,
    *,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    """Episodes ranked by keyword over their source description and content."""
    return await _search(driver, EPISODE_LANE, query, search_filter, group_ids, limit, limiter)


async def community_fulltext_search(
    driver: GraphDriver,
    query: str,
    group_ids: list[str] | None = None,
    limit: int = RELEVANT_SCHEMA_LIMIT,
    *,
    limiter: KeywordSearchLimiter,
) -> list[KeywordItem]:
    """Communities ranked by keyword over their name."""
    return await _search(driver, COMMUNITY_LANE, query, None, group_ids, limit, limiter)
