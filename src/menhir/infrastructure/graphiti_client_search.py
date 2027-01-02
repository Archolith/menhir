"""Search, embed-query, ranking, breaker snapshots, cache stats, and close.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, cast

import asyncio
import math
from collections.abc import Coroutine, Iterable, Sequence
from functools import partial

import httpx
import openai

if TYPE_CHECKING:
    from graphiti_core.driver.driver import GraphDriver
    from graphiti_core.graphiti import Graphiti
    from graphiti_core.graphiti_types import GraphitiClients
    from graphiti_core.search.search_config import SearchConfig, SearchResults
    from graphiti_core.search.search_filters import SearchFilters

from menhir.domain.namespace import graphiti_search_scope_params
from menhir.domain.retrieval_tuning import KeywordOnlyEntityHits
from menhir.domain.temporal import search_valid_at_allows
from menhir.infrastructure.base.graph_reads import ENTITY_SEARCH_ADMISSION_QUERY

from menhir.domain.query_privacy import query_ref, withheld_exc_info
from menhir.infrastructure.circuit_breaker import (
    CircuitOpenError,
    breaker_failure,
    should_trip_circuit,
)
from menhir.infrastructure.graphiti_request_log import (
    active_request_log,
    mark_embed_incomplete_active,
)
from menhir.infrastructure.graphiti_client_breakers import BreakerGuardedEmbedder
from menhir.infrastructure.graphiti_client_core import (
    logger,
    _is_vector_dimension_mismatch_error,
)
from menhir.infrastructure.live_visibility_cypher import similar_count_admission_query
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    emit_search_step,
    filter_sha256,
    ranked_text_sha256,
    record_search_failure,
    search_step_sink,
    text_sha256,
)
from menhir.infrastructure.send_guard import SendRefused


# Every sharpness gate reads 1/(1+count); the lowest is 0.1, so 10 neighbors already decide
# all of them and a larger true count changes nothing.
_DECISIVE_SIMILAR_COUNT = 10


def _real_graphiti_clients(client: object) -> GraphitiClients | None:
    """The client's ``GraphitiClients`` bundle when it is a real Graphiti, else ``None``."""
    clients = getattr(client, "clients", None)
    if clients is None:
        return None
    try:
        from graphiti_core.graphiti_types import GraphitiClients
    except ImportError:
        return None
    return clients if isinstance(clients, GraphitiClients) else None


async def _unscoped_search(
    clients: GraphitiClients,
    query: str,
    config: SearchConfig,
    search_filter: SearchFilters | None,
    *,
    center_node_uuid: str | None = None,
    driver: GraphDriver | None = None,
) -> SearchResults:
    """The node and edge scopes over every group, as ``search`` runs them without group ids.

    ``graphiti_core``'s ``search`` requires a non-empty ``group_ids``, so an unscoped read runs
    the two scope searches directly here, embedding on the same terms as ``search``.
    """
    from graphiti_core.embedder.client import EMBEDDING_DIM
    from graphiti_core.helpers import semaphore_gather
    from graphiti_core.search.search import edge_search, node_search
    from graphiti_core.search.search_config import Reranker, SearchMethod, SearchResults
    from graphiti_core.search.search_filters import SearchFilters

    if query.strip() == "":
        return SearchResults()
    edge_config, node_config, community_config = (
        config.edge_config,
        config.node_config,
        config.community_config,
    )
    needs_embedding = any(
        scope is not None
        and (
            SearchMethod.cosine_similarity in scope.search_methods
            or scope.reranker == Reranker.mmr
        )
        for scope in (edge_config, node_config, community_config)
    )
    vector = (
        await clients.embedder.create(input_data=[query.replace("\n", " ")])
        if needs_embedding
        else [0.0] * EMBEDDING_DIM
    )
    search_filter = search_filter if search_filter is not None else SearchFilters()
    driver = driver or clients.driver
    tracer = getattr(clients, "tracer", None)
    max_coroutines = getattr(clients, "max_coroutines", None)
    (edges, edge_reranker_scores), (nodes, node_reranker_scores) = await semaphore_gather(
        edge_search(
            driver,
            clients.cross_encoder,
            query,
            vector,
            None,
            edge_config,
            search_filter,
            center_node_uuid,
            None,
            config.limit,
            config.reranker_min_score,
            tracer,
            max_coroutines=max_coroutines,
        ),
        node_search(
            driver,
            clients.cross_encoder,
            query,
            vector,
            None,
            node_config,
            search_filter,
            center_node_uuid,
            None,
            config.limit,
            config.reranker_min_score,
            tracer,
            max_coroutines=max_coroutines,
        ),
        max_coroutines=max_coroutines,
    )
    return SearchResults(
        edges=edges,
        edge_reranker_scores=edge_reranker_scores,
        nodes=nodes,
        node_reranker_scores=node_reranker_scores,
    )


async def _real_search(
    clients: GraphitiClients,
    query: str,
    config: SearchConfig,
    *,
    group_ids: list[str] | None,
    search_filter: SearchFilters | None = None,
    center_node_uuid: str | None = None,
    driver: GraphDriver | None = None,
) -> SearchResults:
    """One scoped search for a real Graphiti, dispatching on the group id allowlist.

    No group ids is an unscoped read over every group, and an empty allowlist authorizes no
    candidate at all -- neither may reach ``search``, which rejects both.
    """
    if group_ids is None:
        return await _unscoped_search(
            clients,
            query,
            config,
            search_filter,
            center_node_uuid=center_node_uuid,
            driver=driver,
        )
    if group_ids == []:
        from graphiti_core.search.search_config import SearchResults

        return SearchResults()
    from graphiti_core.search.search import search

    return await search(
        clients,
        query,
        group_ids=group_ids,
        config=config,
        search_filter=search_filter,
        center_node_uuid=center_node_uuid,
        driver=driver,
    )


async def _search_nodes(
    client: Graphiti,
    query: str,
    config: SearchConfig,
    *,
    group_ids: list[str] | None = None,
) -> SearchResults:
    """One search over every group id, for both databases.

    Graphiti's public ``search`` returns facts and refuses an unscoped read, so call the inner
    search directly for both backends. Graphiti 1.0 has no ``search_``: only test stand-ins,
    which carry no real ``GraphitiClients``, reach that call.
    """
    clients = _real_graphiti_clients(client)
    if clients is None:
        return await client.search_(query, config, group_ids=group_ids)
    return await _real_search(clients, query, config, group_ids=group_ids)


async def _search_edges(client: Graphiti, query: str, **kwargs: object) -> object:
    """One edge search over every group id; stand-ins keep their own method and kwargs."""
    clients = _real_graphiti_clients(client)
    if clients is None:
        return await client.search(query, **kwargs)
    from graphiti_core.search.search_config import DEFAULT_SEARCH_LIMIT
    from graphiti_core.search.search_config_recipes import (
        EDGE_HYBRID_SEARCH_NODE_DISTANCE,
        EDGE_HYBRID_SEARCH_RRF,
    )

    center_node_uuid = cast("str | None", kwargs.pop("center_node_uuid", None))
    group_ids = cast("list[str] | None", kwargs.pop("group_ids", None))
    num_results = cast("int", kwargs.pop("num_results", DEFAULT_SEARCH_LIMIT))
    search_filter = cast("SearchFilters | None", kwargs.pop("search_filter", None))
    driver = cast("GraphDriver | None", kwargs.pop("driver", None))
    if kwargs:
        name = next(iter(kwargs))
        raise TypeError(f"search() got an unexpected keyword argument {name!r}")
    recipe = (
        EDGE_HYBRID_SEARCH_RRF
        if center_node_uuid is None
        else EDGE_HYBRID_SEARCH_NODE_DISTANCE
    )
    search_config = recipe.model_copy(update={"limit": num_results})
    results = await _real_search(
        clients,
        query,
        search_config,
        group_ids=group_ids,
        search_filter=search_filter,
        center_node_uuid=center_node_uuid,
        driver=driver,
    )
    return results.edges


def _search_driver(wrapper: object) -> object | None:
    """The driver behind the wrapper's client, for a failure's backend, or ``None``; never raises."""
    try:
        client = getattr(wrapper, "client", None)
        return getattr(client, "driver", None)
    except Exception:
        return None


async def _run_lanes(lanes: list[Coroutine[object, object, None]]) -> None:
    """Run lanes together; no lane outlives this call, whatever ends it.

    Plain ``gather`` leaves the siblings running when one lane raises. Not a ``TaskGroup``: that
    would wrap the lane's exception in an ``ExceptionGroup``.
    """
    tasks = [asyncio.ensure_future(lane) for lane in lanes]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _search_entity_uuid(node: object) -> str | None:
    labels = getattr(node, "labels", None)
    if labels is not None and (not isinstance(labels, (list, tuple, set, str)) or "Episodic" in labels):
        return None
    uuid = getattr(node, "uuid", None)
    return uuid.strip() if isinstance(uuid, str) and uuid.strip() else None


class _EntityRows(Protocol):
    @property
    def nodes(self) -> Sequence[object]: ...

    @property
    def node_reranker_scores(self) -> Sequence[float]: ...


def _scored_entity_rows(results: _EntityRows) -> dict[str, float]:
    nodes, scores = results.nodes, results.node_reranker_scores
    if len(nodes) != len(scores):
        logger.warning("Graphiti search_scored returned misaligned node and score counts")
    scored: dict[str, float] = {}
    for node, raw_score in zip(nodes, scores, strict=False):
        try:
            uuid = _search_entity_uuid(node)
            if uuid is None:
                if not getattr(node, "uuid", None):
                    logger.error("Graphiti search_scored skipped malformed result (no UUID)")
                continue
            score = float(raw_score)
            if not math.isfinite(score):
                raise ValueError("non-finite score")
            scored.setdefault(uuid, score)
        except (TypeError, ValueError, OverflowError) as exc:
            logger.error("Graphiti search_scored skipped malformed result: %s", type(exc).__name__)
    return scored


def _live_names(rows: dict[str, Any]) -> dict[str, str]:
    """Checked names of the admitted rows that ``resolve_conflict`` has not removed."""
    return {
        uuid: str(row.get("name") or uuid) for uuid, row in rows.items() if not row.get("removed")
    }


class _RankedEntityLanes(dict[str, list[tuple[str, str]]]):
    """Keep the dict contract while distinguishing an empty lane from an unavailable one."""

    def __init__(
        self, lanes: dict[str, list[tuple[str, str]]], *, cosine_unavailable: bool,
        incomplete: bool = False,
    ) -> None:
        super().__init__(lanes)
        self.cosine_unavailable = cosine_unavailable
        self.incomplete = incomplete


class _HitsBesideRemoved(list[tuple[str, str, float]]):
    """Live hits of a search that also ranked a removed memory, so their rank scores are too low."""

    ranked_removed = True


_SCORED_LANES = ("bm25", "cosine_similarity")


def _fuse_lanes(
    ranked: dict[str, list[tuple[str, str]]], num_results: int,
) -> list[tuple[str, str, float]]:
    """Fuse the scored lanes by rank, as Graphiti's own fused search does."""
    from graphiti_core.search.search_utils import rrf

    names = {uuid: name for method in _SCORED_LANES for uuid, name in ranked.get(method, [])}
    uuids, scores = rrf([
        [uuid for uuid, _name in ranked[method]]
        for method in _SCORED_LANES if ranked.get(method)
    ])
    return [
        (uuid, names[uuid], float(score))
        for uuid, score in zip(uuids[:num_results], scores[:num_results], strict=True)
    ]


def _fused_step_record(
    query: str,
    group_ids: list[str] | None,
    limit: int,
    hits: Sequence[tuple[str, str, float]],
) -> SearchStepRecord:
    """The fused search's record: it passes no filter, so the default filter's hash."""
    from graphiti_core.search.search_filters import SearchFilters

    return SearchStepRecord(
        lane="fused_entity",
        query_sha256=text_sha256(query),
        group_ids=None if group_ids is None else tuple(group_ids),
        limit=limit,
        filter_sha256=filter_sha256(SearchFilters()),
        total=None,
        candidates=None,
        results=tuple(
            (uuid, ranked_text_sha256(name), score) for uuid, name, score in hits
        ),
        database_ms=None,
        ranking_ms=None,
    )


class SearchMixin:
    """Search, embed-query, ranking, breaker snapshots, cache stats, and close."""

    async def search(self, query: str, **kwargs: Any) -> Any:
        """Delegate raw Graphiti search; recall uses the checked entity search below."""
        self._note_embedder_bypass()
        return await _search_edges(self.client, query, **kwargs)

    def _attached_guarded_embedder(self) -> BreakerGuardedEmbedder | None:
        guarded = getattr(self.client, "embedder", None)
        if isinstance(guarded, BreakerGuardedEmbedder) and guarded.breaker is self._embed_breaker:
            return guarded
        return None

    async def embed_query(self, query: str) -> list[float]:
        """Embed through the same replay, cache, breaker and logging path in both branches."""
        if self.embedder_ref is None:
            raise RuntimeError("Graphiti embedder is unavailable")
        guarded = self._attached_guarded_embedder()
        if guarded is None:
            guarded = BreakerGuardedEmbedder(self.embedder_ref, cache=self.embedding_cache)
            guarded.breaker = self._embed_breaker
        return [float(value) for value in await guarded.create(query)]

    def _note_embedder_bypass(self) -> None:
        """Mark the bound log's embeddings incomplete when Graphiti's embedder skips the choke point."""
        if active_request_log() is not None and self._attached_guarded_embedder() is None:
            mark_embed_incomplete_active()

    def _embed_unavailable(self, exc: BaseException) -> str | None:
        """Why the embed breaker stopped this call, or None if the failure is something else.

        Covers both a refusal (CircuitOpenError) and the embed provider's own error, which is
        what the call that trips the breaker, and every failed probe, raise.
        """
        failure = self._embed_failure(exc)
        if isinstance(failure, CircuitOpenError):
            return (failure.snapshot or {}).get("reason") or "open"
        if isinstance(failure, Exception) and (
            isinstance(failure, (httpx.HTTPError, openai.APIError)) or should_trip_circuit(failure)
        ):
            return "embed_provider_error"
        return None

    def _embed_failure(self, exc: BaseException) -> BaseException | None:
        failure = breaker_failure(exc, include_context=True)
        name = getattr(self._embed_breaker, "name", None)
        return failure[1] if failure is not None and failure[0] == name else None

    async def _verified_entity_names(
        self, uuids: Iterable[str], group_ids: list[str] | None,
    ) -> dict[str, str]:
        """One backend admission read over returned IDs. Never return pre-check names.

        A memory removed by ``resolve_conflict`` is left out: recall would drop it anyway, and the
        correlation scan would pair it with a live memory or stop at it (#1976).
        """
        rows = await self._admitted_entity_rows(ENTITY_SEARCH_ADMISSION_QUERY, uuids, group_ids)
        return _live_names(rows)

    async def _admitted_entity_rows(
        self, admission_query: str, uuids: Iterable[str], group_ids: list[str] | None,
    ) -> dict[str, Any]:
        """Run one admission query over ``uuids``; keep requested rows with a readable date."""
        candidates = list(dict.fromkeys(uuids))
        if not candidates:
            return {}
        records, _, _ = await self.client.driver.execute_query(
            admission_query, uuids=candidates, **graphiti_search_scope_params(group_ids),
        )
        eligible: dict[str, Any] = {}
        requested = set(candidates)
        for row in records:
            uuid = row.get("uuid")
            if not isinstance(uuid, str) or uuid not in requested:
                continue
            if not search_valid_at_allows(row.get("valid_at")):
                continue
            eligible[uuid] = row
        return eligible

    async def search_scored(
        self,
        query: str,
        *,
        num_results: int = 50,
        group_ids: list[str] | None = None,
    ) -> list[tuple[str, str, float]]:
        """Vector + fulltext search returning entity nodes with similarity scores.

        Returns a list of (node_uuid, node_name, similarity_score) tuples.
        Episode nodes are excluded: Graphiti's SearchResults.nodes is typed
        list[EntityNode] (separate from .episodes), and we additionally skip
        any node whose labels include 'Episodic' as a defensive check.
        """
        sink = search_step_sink()
        # Only a failure record names the backend, so the driver is read only when one is wanted.
        driver = _search_driver(self) if sink is not None else None
        async with record_search_failure("fused_entity", driver):
            hits = await self._search_scored(query, num_results=num_results, group_ids=group_ids)
        if sink is not None:
            emit_search_step(
                sink,
                partial(_fused_step_record, query, group_ids, num_results, hits),
            )
        return hits

    async def _search_scored(
        self,
        query: str,
        *,
        num_results: int = 50,
        group_ids: list[str] | None = None,
    ) -> list[tuple[str, str, float]]:
        """The fused search itself; ``search_scored`` records its one step."""
        if group_ids == [] or num_results <= 0:
            return []

        from graphiti_core.search.search_config import (
            NodeSearchConfig,
            Reranker,
            SearchConfig,
            SearchMethod,
        )

        config = SearchConfig(
            node_config=NodeSearchConfig(
                search_methods=[
                    SearchMethod.bm25,
                    SearchMethod.cosine_similarity,
                ],
                reranker=Reranker.rrf,
            ),
            limit=num_results,
        )
        keyword_only = False
        try:
            self._note_embedder_bypass()
            results = await _search_nodes(
                self.client,
                query,
                config,
                group_ids=group_ids,
            )
        except SendRefused:
            raise
        except Exception as exc:
            embed_down = self._embed_unavailable(exc)
            embed_bug = embed_down is None and self._embed_failure(exc) is not None
            if embed_down is not None or embed_bug or _is_vector_dimension_mismatch_error(exc):
                # The embed breaker reports its own state (#630): degrade to keyword-only quietly,
                # without logging the query or a traceback, and without embedding again.
                if embed_down is not None:
                    logger.info(
                        "Graphiti search_scored using bm25-only: embedding unavailable (%s)",
                        embed_down,
                    )
                elif embed_bug:
                    # A deterministic embedder bug is logged loudly, but the lexical lane needs no
                    # embedding, so recall keeps its keyword hits without a second provider call.
                    logger.error(
                        "Graphiti search_scored using bm25-only after embedder error: %s",
                        exc.__class__.__name__,
                        exc_info=withheld_exc_info(exc),
                    )
                else:
                    logger.warning(
                        "Graphiti search_scored falling back to bm25-only after vector dimension mismatch: %s",
                        exc.__class__.__name__,
                    )
                keyword_only = True
                fallback_config = SearchConfig(
                    node_config=NodeSearchConfig(
                        search_methods=[SearchMethod.bm25],
                        reranker=Reranker.rrf,
                    ),
                    limit=num_results,
                )
                results = await _search_nodes(
                    self.client,
                    query,
                    fallback_config,
                    group_ids=group_ids,
                )
            else:
                logger.error(
                    "Graphiti fused node search failed query=%s; retrying isolated BM25/cosine lanes: %s",
                    query_ref(query),
                    exc.__class__.__name__,
                    exc_info=withheld_exc_info(exc),
                )
                return await self._search_scored_isolated(query, num_results, group_ids)

        scored = _scored_entity_rows(results)
        rows = await self._admitted_entity_rows(ENTITY_SEARCH_ADMISSION_QUERY, scored, group_ids)
        names = _live_names(rows)
        admitted = [(uuid, names[uuid], score) for uuid, score in scored.items() if uuid in names]
        bounded = admitted[:num_results]
        if keyword_only:
            return KeywordOnlyEntityHits(bounded)
        return _HitsBesideRemoved(bounded) if len(names) < len(rows) else bounded

    async def search_scored_without_removed(
        self, query: str, *, num_results: int, group_ids: list[str] | None = None,
    ) -> list[tuple[str, str, float]] | None:
        """``search_scored`` with removed memories left out before ranking, for the correlation scan.

        A score is a rank, so a removed memory above a live one lowers it below the conflict band
        and takes one of the ``num_results`` places (#1976). Recall keeps the first ranks, since a
        second search on every question costs more than a small shift in order. ``None`` when a
        lane failed: the first ranks are then better.
        """
        ranked = await self.search_ranked_by_method(
            query, methods=list(_SCORED_LANES), num_results=2 * num_results, group_ids=group_ids,
        )
        if isinstance(ranked, _RankedEntityLanes) and ranked.incomplete:
            return None
        return _fuse_lanes(ranked, num_results)

    async def _search_scored_isolated(
        self, query: str, num_results: int, group_ids: list[str] | None,
    ) -> list[tuple[str, str, float]]:
        ranked = await self.search_ranked_by_method(
            query, methods=list(_SCORED_LANES), num_results=num_results, group_ids=group_ids,
        )
        rows = _fuse_lanes(ranked, num_results)
        if isinstance(ranked, _RankedEntityLanes) and ranked.cosine_unavailable:
            return KeywordOnlyEntityHits(rows)
        return rows

    async def count_similar_by_cosine(
        self,
        query: str,
        *,
        exclude_uuid: str,
        min_cosine: float,
        limit: int = 50,
        group_ids: list[str] | None = None,
    ) -> int:
        """Count DISTINCT entity nodes whose true cosine similarity to `query` is > min_cosine.

        Cosine-only search with sim_min_score as a genuine cosine floor (applied in the vector
        search, strict `>`, before reranking). Returns the count of qualifying neighbors — distinct
        by uuid, excluding `exclude_uuid`, Episodic nodes, and memories no longer in use (GONE,
        retired, or a replaced View version). Returns -1 if the similarity search is
        unavailable or cannot decide (advisory, not critical — mirrors the -1 contract
        _count_similar_nodes has today).

        The cap (limit+1 requested, up to limit counted) is intentional: compute_sharpness =
        1/(1+count) is below 0.1 from 10 neighbors and below 0.2 from 5, so any cap >= 10
        cannot change a decision — the cap is immaterial to the gates.

        A full probe that held rows not in use, unverified or repeated may have hidden live
        neighbors beyond the cap. Its live count is then a lower bound: returned when it already
        decides every gate, otherwise reported as -1.
        """
        if group_ids == [] or limit <= 0:
            return 0

        from graphiti_core.search.search_config import (
            NodeSearchConfig,
            Reranker,
            SearchConfig,
            SearchMethod,
        )

        config = SearchConfig(
            node_config=NodeSearchConfig(
                search_methods=[SearchMethod.cosine_similarity],
                reranker=Reranker.rrf,
                sim_min_score=min_cosine,
            ),
            limit=limit + 1,
        )
        try:
            self._note_embedder_bypass()
            results = await _search_nodes(
                self.client,
                query,
                config,
                group_ids=group_ids,
            )
        except SendRefused:
            raise
        except Exception as exc:
            # Any exception (including vector-dimension-mismatch) returns -1.
            # A dimension mismatch means the cosine index is unusable and there is no
            # lawful similarity signal. No fallback to BM25 — lexical count is not a
            # uniqueness measure and would reintroduce the scale mismatch.
            logger.warning(
                "Graphiti count_similar_by_cosine failed (cosine index unavailable): %s",
                exc.__class__.__name__,
            )
            return -1

        # Count only admitted UUIDs. Failure to verify is unavailable, not zero neighbors.
        try:
            discovered = dict.fromkeys(
                uuid for node in results.nodes if (uuid := _search_entity_uuid(node)) is not None
            )
            discovered.pop(exclude_uuid, None)
            from menhir.infrastructure.keyword_statistics import dialect_for_provider

            dialect = dialect_for_provider(getattr(_search_driver(self), "provider", None))
            verified = await self._admitted_entity_rows(
                similar_count_admission_query(dialect), discovered, group_ids,
            )
            live = sum(row.get("live") is not False for row in verified.values())
            # The extra slot is reserved for a known self exclusion. Losing any other slot in
            # a full probe (not in use, unverified, malformed or duplicate) leaves the
            # neighborhood size uncertain unless the live count already decides every gate.
            if live >= limit:
                return limit
            if len(results.nodes) >= config.limit and live < _DECISIVE_SIMILAR_COUNT:
                return -1
            return live
        except SendRefused:
            raise
        except Exception as exc:
            logger.warning("Graphiti cosine count visibility unavailable: %s", type(exc).__name__)
            return -1

    async def search_ranked_by_method(
        self,
        query: str,
        *,
        methods: list[str],
        num_results: int = 50,
        group_ids: list[str] | None = None,
    ) -> dict[str, list[tuple[str, str]]]:
        """Run each search method as its own pass; return rank-ordered hits per method.

        Unlike :meth:`search_scored` -- which fuses BM25 + cosine into one opaque
        RRF score and discards which method found what -- this keeps each method
        separate so the caller can attribute a candidate's source.

        Returns a dict keyed by the method name (``"cosine_similarity"`` /
        ``"bm25"``); each value is a list of ``(node_uuid, node_name)`` tuples in
        best-first rank order. Episode nodes are excluded, as in
        :meth:`search_scored`. If the cosine pass hits a vector-dimension
        mismatch its result is an empty list (BM25 is unaffected); any other
        method's mismatch is not silently swallowed.
        """
        from graphiti_core.search.search_filters import SearchFilters
        from graphiti_core.search.search_utils import (
            node_fulltext_search,
            node_similarity_search,
        )

        supported = {"bm25", "cosine_similarity"}
        search_filter = SearchFilters()

        # CF-175: the lanes are independent -- each writes its own `ranked`/`failures` key, the
        # query vector is read only by the cosine branch, and neither reads the other's output --
        # so total latency was bm25 + embed + cosine where it only had to be
        # max(bm25, embed + cosine). Running them concurrently is the whole fix.
        #
        # Validation is hoisted OUT of the lanes on purpose. Serially, an unsupported method
        # raised only after every earlier lane had already run its query; concurrently there is no
        # "earlier", so the check has to happen before anything is launched or the ValueError
        # would race the work it is meant to prevent. Production callers pass a fixed
        # {"bm25", "cosine_similarity"} list, so this moves the raise earlier for nobody.
        for method in methods:
            if method not in supported:
                raise ValueError(f"Unsupported search method: {method!r}")

        methods = list(dict.fromkeys(methods))
        # Only None means an unscoped read. An empty allowlist authorizes no candidates.
        if group_ids == [] or num_results <= 0:
            return {method: [] for method in methods}

        ranked: dict[str, list[str]] = {}
        failures: dict[str, Exception] = {}

        async def _run_lane(method: str) -> None:
            try:
                if method == "bm25":
                    nodes = await node_fulltext_search(
                        self.client.driver,
                        query,
                        search_filter,
                        group_ids,
                        2 * num_results,
                    )
                else:
                    query_vector = await self.embed_query(query)
                    nodes = await node_similarity_search(
                        self.client.driver,
                        query_vector,
                        search_filter,
                        group_ids,
                        2 * num_results,
                    )
                ranked[method] = list(dict.fromkeys(
                    uuid for node in nodes if (uuid := _search_entity_uuid(node)) is not None
                ))
            except SendRefused:
                raise
            except Exception as exc:
                if method == "cosine_similarity" and self._embed_unavailable(exc) is not None:
                    logger.info("Graphiti cosine pass skipped: embedding unavailable")
                    ranked[method] = []
                    failures[method] = exc
                    return
                if method == "cosine_similarity" and _is_vector_dimension_mismatch_error(exc):
                    logger.warning(
                        "Graphiti cosine pass skipped after vector dimension mismatch: %s",
                        exc.__class__.__name__,
                    )
                    ranked[method] = []
                    failures[method] = exc
                    return
                logger.error(
                    "Graphiti %s lane failed query=%s; other retrieval lanes will continue: %s",
                    method,
                    query_ref(query),
                    exc.__class__.__name__,
                    exc_info=withheld_exc_info(exc),
                )
                ranked[method] = []
                failures[method] = exc
                return

        # `_run_lane` turns every Exception into a `failures` entry; only a cancellation or another
        # BaseException gets out of a lane.
        await _run_lanes([_run_lane(method) for method in methods])

        if methods and len(failures) == len(methods):
            detail = ", ".join(
                f"{method}={exc.__class__.__name__}" for method, exc in failures.items()
            )
            raise RuntimeError(f"all requested Graphiti search lanes failed ({detail})")

        names = await self._verified_entity_names(
            (uuid for lane in ranked.values() for uuid in lane), group_ids,
        )
        return _RankedEntityLanes(
            {
                method: [(uuid, names[uuid]) for uuid in ranked[method] if uuid in names][:num_results]
                for method in methods
            },
            cosine_unavailable="cosine_similarity" in failures,
            incomplete=bool(failures),
        )

    def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        """Return state snapshots for all circuit breakers."""

        return {
            "llm": self._llm_breaker.state_snapshot(),
            "embed": self._embed_breaker.state_snapshot(),
            "reranker": self._reranker_breaker.state_snapshot(),
        }

    def embedding_cache_stats(self) -> dict[str, int]:
        """Report the cache used by this client's query embedder."""
        guarded = self._attached_guarded_embedder()
        cache = guarded.cache if guarded is not None else self.embedding_cache
        return cache.stats() if cache is not None else {"hits": 0, "misses": 0, "size": 0}

    async def close(self) -> None:
        """Close the underlying Graphiti client."""

        await self.client.close()
