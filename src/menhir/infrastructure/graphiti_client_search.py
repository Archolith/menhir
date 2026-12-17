"""Search, embed-query, ranking, breaker snapshots, cache stats, and close.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any

import asyncio
from collections.abc import Coroutine, Iterable
from datetime import UTC, datetime

from menhir.domain.namespace import graphiti_search_scope_params
from menhir.domain.temporal import search_valid_at_allows
from menhir.infrastructure.base.graph_reads import ENTITY_SEARCH_ADMISSION_QUERY

from menhir.domain.query_privacy import query_ref, withheld_exc_info
from menhir.infrastructure.circuit_breaker import breaker_origin
from menhir.infrastructure.embedding_cache import get_embedding_cache
from menhir.infrastructure.graphiti_request_log import (
    EMBED_SOURCE_NETWORK,
    active_request_log,
    mark_embed_incomplete_active,
)
from menhir.infrastructure.graphiti_client_breakers import (
    BreakerGuardedEmbedder,
    _record_embeds,
    _record_embed_failure,
    _circuit_open_cause,
)
from menhir.infrastructure.graphiti_client_core import (
    logger,
    _is_vector_dimension_mismatch_error,
)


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


class SearchMixin:
    """Search, embed-query, ranking, breaker snapshots, cache stats, and close."""

    async def search(self, query: str, **kwargs: Any) -> Any:
        """Delegate graph search to Graphiti."""

        return await self.client.search(query, **kwargs)

    async def embed_query(self, query: str) -> list[float]:
        """Embed a retrieval query with Graphiti's already-resolved embedder."""
        if self.embedder_ref is None:
            raise RuntimeError("Graphiti embedder is unavailable")
        guarded = getattr(self.client, "embedder", None)
        if isinstance(guarded, BreakerGuardedEmbedder) and guarded.breaker is self._embed_breaker:
            # Cache first, then the breaker: the same path Graphiti's own embeds take.
            vector = await guarded.create(query)
        else:
            # The normal branch records inside ``guarded.create``; only this one records here.
            try:
                vector = await self._embed_breaker.call(
                    lambda: self.embedder_ref.create(query)
                )
            except Exception:
                _record_embed_failure(self.embedder_ref, [query])
                raise
            _record_embeds(self.embedder_ref, [query], [vector], EMBED_SOURCE_NETWORK)
        return [float(value) for value in vector]

    def _note_embedder_bypass(self) -> None:
        """Mark the bound log's embeddings incomplete when Graphiti's embedder skips the choke point."""
        if active_request_log() is not None and not isinstance(
            getattr(self.client, "embedder", None), BreakerGuardedEmbedder
        ):
            mark_embed_incomplete_active()

    def _embed_unavailable(self, exc: BaseException) -> str | None:
        """Why the embed breaker stopped this call, or None if the failure is something else.

        Covers both a refusal (CircuitOpenError) and the embed provider's own error, which is
        what the call that trips the breaker, and every failed probe, raise.
        """
        refusal = _circuit_open_cause(exc)
        if refusal is not None:
            return (refusal.snapshot or {}).get("reason") or "open"
        name = getattr(getattr(self, "_embed_breaker", None), "name", None)
        if name is not None and breaker_origin(exc) == name:
            return "embed_provider_error"
        return None

    async def _verified_entity_names(
        self, uuids: Iterable[str], group_ids: list[str] | None,
    ) -> dict[str, str]:
        """One backend admission read over returned IDs. Never return pre-check names."""
        candidates = list(dict.fromkeys(uuids))
        if not candidates:
            return {}
        now = datetime.now(UTC)
        records, _, _ = await self.client.driver.execute_query(
            ENTITY_SEARCH_ADMISSION_QUERY, uuids=candidates, **graphiti_search_scope_params(group_ids),
        )
        eligible: dict[str, str] = {}
        requested = set(candidates)
        for row in records:
            uuid = row.get("uuid")
            if not isinstance(uuid, str) or uuid not in requested:
                continue
            if not search_valid_at_allows(row.get("valid_at"), now=now):
                continue
            eligible[uuid] = str(row.get("name") or uuid)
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
        if group_ids == []:
            return []

        from graphiti_core.search.search_config import (
            NodeSearchConfig,
            NodeSearchMethod,
            NodeReranker,
            SearchConfig,
        )

        config = SearchConfig(
            node_config=NodeSearchConfig(
                search_methods=[
                    NodeSearchMethod.bm25,
                    NodeSearchMethod.cosine_similarity,
                ],
                reranker=NodeReranker.rrf,
            ),
            limit=num_results,
        )
        try:
            results = await self.client.search_(
                query,
                config,
                group_ids=group_ids,
            )
        except Exception as exc:
            embed_down = self._embed_unavailable(exc)
            if embed_down is not None or _is_vector_dimension_mismatch_error(exc):
                # The embed breaker reports its own state (#630): degrade to keyword-only quietly,
                # without logging the query or a traceback, and without embedding again.
                if embed_down is not None:
                    logger.info(
                        "Graphiti search_scored using bm25-only: embedding unavailable (%s)",
                        embed_down,
                    )
                else:
                    logger.warning(
                        "Graphiti search_scored falling back to bm25-only after vector dimension mismatch: %s",
                        exc.__class__.__name__,
                    )
                fallback_config = SearchConfig(
                    node_config=NodeSearchConfig(
                        search_methods=[NodeSearchMethod.bm25],
                        reranker=NodeReranker.rrf,
                    ),
                    limit=num_results,
                )
                results = await self.client.search_(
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
                ranked = await self.search_ranked_by_method(
                    query,
                    methods=["bm25", "cosine_similarity"],
                    num_results=num_results,
                    group_ids=group_ids,
                )
                from graphiti_core.search.search_utils import rrf

                lane_order = ["bm25", "cosine_similarity"]
                names = {
                    uuid: name
                    for method in lane_order
                    for uuid, name in ranked.get(method, [])
                }
                uuids, scores = rrf([
                    [uuid for uuid, _name in ranked.get(method, [])]
                    for method in lane_order
                    if ranked.get(method)
                ])
                return [
                    (uuid, names.get(uuid, uuid), float(score))
                    for uuid, score in zip(uuids[:num_results], scores[:num_results])
                ]

        scored: list[tuple[str, float]] = []
        for node, score in zip(results.nodes, results.node_reranker_scores):
            try:
                uuid = _search_entity_uuid(node)
                if uuid is not None:
                    scored.append((uuid, float(score)))
                elif not getattr(node, "uuid", None):
                    logger.error("Graphiti search_scored skipped malformed result (no UUID)")
            except (TypeError, ValueError, OverflowError) as exc:
                logger.error("Graphiti search_scored skipped malformed result: %s", type(exc).__name__)

        names = await self._verified_entity_names((uuid for uuid, _ in scored), group_ids)
        return [(uuid, names[uuid], score) for uuid, score in scored if uuid in names]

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
        by uuid, excluding `exclude_uuid` and Episodic nodes. Returns -1 if the similarity search is
        unavailable (advisory, not critical — mirrors the -1 contract _count_similar_nodes has today).

        The cap (limit+1 requested, up to limit counted) is intentional: compute_sharpness =
        1/(1+count) saturates below 0.1 by ~9 neighbors and below 0.2 by ~4, so any cap >= ~10
        cannot change a decision — the cap is immaterial to the gates.
        """
        if group_ids == []:
            return 0

        from graphiti_core.search.search_config import (
            NodeSearchConfig,
            NodeSearchMethod,
            NodeReranker,
            SearchConfig,
        )

        config = SearchConfig(
            node_config=NodeSearchConfig(
                search_methods=[NodeSearchMethod.cosine_similarity],
                reranker=NodeReranker.rrf,
                sim_min_score=min_cosine,
            ),
            limit=limit + 1,
        )
        try:
            results = await self.client.search_(
                query,
                config,
                group_ids=group_ids,
            )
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
            discovered = list(dict.fromkeys(
                uuid for node in results.nodes
                if (uuid := _search_entity_uuid(node)) is not None and uuid != exclude_uuid
            ))
            verified = await self._verified_entity_names(discovered, group_ids)
            # The initial extra slot is reserved for the known self exclusion. If a full
            # probe loses any other results, the real neighborhood size is unknown.
            if len(results.nodes) >= config.limit and len(verified) != len(discovered):
                return -1
            return len(verified)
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
        separate so the caller can attribute a candidate's source and blend on
        rank (see ``services/hybrid_retrieval.py``).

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

        # Only None means an unscoped read. An empty allowlist authorizes no candidates.
        if group_ids == []:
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

            ranked[method] = [uuid for node in nodes if (uuid := _search_entity_uuid(node)) is not None]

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
        return {
            method: [(uuid, names[uuid]) for uuid in lane if uuid in names]
            for method, lane in ranked.items()
        }

    def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        """Return state snapshots for all circuit breakers."""

        return {
            "llm": self._llm_breaker.state_snapshot(),
            "embed": self._embed_breaker.state_snapshot(),
            "reranker": self._reranker_breaker.state_snapshot(),
        }

    def embedding_cache_stats(self) -> dict[str, int]:
        """Return embedding cache hit/miss/size stats."""

        return get_embedding_cache().stats()

    async def close(self) -> None:
        """Close the underlying Graphiti client."""

        await self.client.close()
