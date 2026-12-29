"""A seam to record and serve the ranked results of the two keyword lanes (entity and fact).

Keyword ranking depends on index statistics over rows outside the searched group, so two databases
holding the same group can order near ties differently and, with a limit, return different sets. A
replay therefore records the ranked uuids of each lane call while a candidate capture is bound, and
serves the recorded ones when it replays (``graphiti_candidate_capture`` binds the hook).

Graphiti 1.0.1 has no such seam, so it lives here and ``MenhirSearchOperations`` calls it:

* No hook bound: the lane runs live.
* A hook with no ranking for the call: the lane runs live with the hook unbound (so nothing
  inside records twice), then ``observed`` gets the uuids it returned.
* A served ranking: the items are loaded by uuid, in served order. Uuids that are not in the
  searched groups, or not in the graph, go to ``unavailable``. An empty ranking makes no query.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from graphiti_core.driver.driver import GraphDriver
from graphiti_core.edges import EntityEdge, get_entity_edge_from_record
from graphiti_core.models.edges.edge_db_queries import get_entity_edge_return_query
from graphiti_core.models.nodes.node_db_queries import get_entity_node_return_query
from graphiti_core.nodes import EntityNode, get_entity_node_from_record
from graphiti_core.search.search_filters import SearchFilters

from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher

__all__ = [
    "FulltextRanking",
    "active_fulltext_ranking",
    "fulltext_ranking",
    "fulltext_ranking_key",
    "load_entities_by_uuid",
    "load_facts_by_uuid",
    "ranked_fulltext_lane",
]


class FulltextRanking(Protocol):
    """Receives and supplies the ranked uuids of the keyword lanes.

    ``lane`` is ``node`` or ``edge``. ``key`` is a JSON-compatible map that identifies the call: the
    lane, the query, the group ids, the limit and the search filter. The same key can occur more
    than once in a run; the implementation counts the calls per key.
    """

    def ranking(self, lane: str, key: Mapping[str, Any]) -> Sequence[str] | None:
        """Return the uuids to use instead of running the search, best first, or None to run it."""
        ...

    def observed(self, lane: str, key: Mapping[str, Any], uuids: Sequence[str]) -> None:
        """Record the uuids the search returned, best first. Not called for a served ranking."""
        ...

    def unavailable(self, lane: str, key: Mapping[str, Any], missing: Sequence[str]) -> None:
        """Served uuids that are not in the searched groups. The search returns the others, in order.

        An implementation that cannot accept a partial result raises here.
        """
        ...


_ACTIVE: ContextVar[FulltextRanking | None] = ContextVar("menhir_fulltext_ranking", default=None)


@contextmanager
def fulltext_ranking(hook: FulltextRanking | None) -> Iterator[FulltextRanking | None]:
    """Bind ``hook`` for the keyword lanes of the searches run inside the block."""
    token = _ACTIVE.set(hook)
    try:
        yield hook
    finally:
        _ACTIVE.reset(token)


def active_fulltext_ranking() -> FulltextRanking | None:
    return _ACTIVE.get()


def fulltext_ranking_key(
    lane: str,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
) -> dict[str, Any]:
    """The map that identifies one keyword lane call. Group ids keep their order.

    Graphiti 0.32.1 dumped ``property_filters`` (always null in Menhir) with the filter, and stored
    recordings are keyed by a digest of that dump. 1.0.1 dropped the field, so it is added back as
    null: a recording made before the upgrade must still be found.
    """
    dump = getattr(search_filter, "model_dump", None)
    dumped = dump(mode="json") if callable(dump) else None
    if isinstance(dumped, dict) and "property_filters" not in dumped:
        dumped["property_filters"] = None
    return {
        "lane": lane,
        "query": query,
        "group_ids": list(group_ids) if group_ids is not None else None,
        "limit": int(limit),
        "filter": dumped,
    }


def _group_scope(
    variable: str, uuids: Sequence[str], group_ids: list[str] | None
) -> tuple[str, dict[str, Any]]:
    """The group condition (only when there are groups) and the parameters of a by-uuid read."""
    params: dict[str, Any] = {"uuids": list(uuids)}
    if group_ids is None:
        return "", params
    params["tenant_namespaces"] = group_ids
    scope = tenant_scope_cypher(
        variable, scheme=TenancyScheme.GRAPHITI_GROUP, always_scoped=True
    )
    return f" AND {scope}", params


async def load_entities_by_uuid(
    driver: GraphDriver, uuids: Sequence[str], group_ids: list[str] | None
) -> dict[str, EntityNode]:
    """Entities with these uuids, inside ``group_ids`` when it is not None. One read."""
    group_filter, params = _group_scope("n", uuids, group_ids)
    records, _, _ = await driver.execute_query(
        "MATCH (n:Entity) WHERE n.uuid IN $uuids"
        + group_filter
        + " RETURN "
        + get_entity_node_return_query(driver.provider),
        routing_="r",
        **params,
    )
    found: dict[str, EntityNode] = {}
    for record in records:
        node = get_entity_node_from_record(record)
        found.setdefault(node.uuid, node)
    return found


async def load_facts_by_uuid(
    driver: GraphDriver, uuids: Sequence[str], group_ids: list[str] | None
) -> dict[str, EntityEdge]:
    """Facts with these uuids, inside ``group_ids`` when it is not None. One read.

    The match is the keyword fact lane's: a directed edge lookup by uuid, then the endpoints read
    from the bound edge. A pattern with the entity labels on both ends is planned by FalkorDB as one
    lookup per entity and, after a reopen, loses the facts of the entity with internal id 0.
    """
    group_filter, params = _group_scope("e", uuids, group_ids)
    records, _, _ = await driver.execute_query(
        "MATCH ()-[e:RELATES_TO]->() WHERE e.uuid IN $uuids"
        + group_filter
        + " WITH e, startNode(e) AS n, endNode(e) AS m"
        + " WHERE n:Entity AND m:Entity RETURN "
        + get_entity_edge_return_query(driver.provider),
        routing_="r",
        **params,
    )
    found: dict[str, EntityEdge] = {}
    for record in records:
        edge = get_entity_edge_from_record(record)
        found.setdefault(edge.uuid, edge)
    return found


async def ranked_fulltext_lane(
    lane: str,
    query: str,
    search_filter: SearchFilters | None,
    group_ids: list[str] | None,
    limit: int,
    *,
    live: Callable[[], Awaitable[list[Any]]],
    load: Callable[[Sequence[str]], Awaitable[Mapping[str, Any]]],
) -> list[Any]:
    """Run one keyword lane under the bound hook, as described in the module docstring."""
    hook = active_fulltext_ranking()
    if hook is None:
        return await live()
    key = fulltext_ranking_key(lane, query, search_filter, group_ids, limit)
    served = hook.ranking(lane, key)
    if served is None:
        with fulltext_ranking(None):
            found = await live()
        hook.observed(lane, key, [item.uuid for item in found])
        return found
    uuids = list(served)
    by_uuid = dict(await load(uuids)) if uuids else {}
    missing = [uuid for uuid in uuids if uuid not in by_uuid]
    if missing:
        hook.unavailable(lane, key, missing)
    return [by_uuid[uuid] for uuid in uuids if uuid in by_uuid]
