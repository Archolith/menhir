"""Breaker-guarded embedder/cross-encoder wrappers and embed recording helpers.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any

from menhir.config import MemorySettings
from menhir.infrastructure.circuit_breaker import (
    CircuitBreaker,
    circuit_open_cause,
)
from menhir.infrastructure.graphiti_replay_serving import (
    active_replay_context,
    charge_embedding_texts,
    replay_context_bound,
    serve_embeddings,
    serve_embeddings_partial,
)
from menhir.infrastructure.graphiti_request_log import (
    EMBED_SOURCE_CACHE,
    EMBED_SOURCE_NETWORK,
    active_request_log,
    mark_embed_incomplete_active,
    record_embedding,
    record_embedding_failure,
)
from menhir.infrastructure.graphiti_client_core import (
    logger,
    EmbedderClient,
    CrossEncoderClient,
    EMBED_PROBE_WAIT_S,
)


class BreakerGuardedEmbedder(EmbedderClient):  # type: ignore[misc,valid-type]
    """The embedder Graphiti is handed: every embed goes through the embed breaker.

    Graphiti embeds inside `search_` and `add_episode`, not through `embed_query`, so without
    this an open embed breaker did not stop those calls (#630), and an embedder billing
    refusal during ingest surfaced through the LLM breaker that wraps `add_episode` (#493).
    The breaker is bound by GraphitiClient.__post_init__; until then calls pass straight through.
    Vectors already in the embedding cache are served here, before the breaker: a cache hit is not
    a provider call, so it must neither be refused while the breaker is open nor count as a
    successful probe.
    """

    def __init__(self, inner: Any, cache: Any = None) -> None:
        self.inner = inner
        self.cache = cache
        self.breaker: CircuitBreaker | None = None

    def __getattr__(self, name: str) -> Any:
        # config, client and model attributes read by Graphiti and Menhir's helpers.
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    async def _guarded(self, fn: Any, *, wait_for_probe_s: float = 0.0) -> Any:
        if self.breaker is None:
            return await fn()
        return await self.breaker.call(fn, wait_for_probe_s=wait_for_probe_s)

    def _migrate_held(self, texts: Any) -> tuple[str, list[list[float] | None]] | None:
        """Migrate only: ``(model, held vector or None per text)``; None when not migrating.

        Inputs that are not a non-empty list of strings cannot be keyed or priced, so a
        migration refuses them rather than paying outside the cap.
        """
        replay = active_replay_context()
        if replay is None or not replay.migrate:
            return None
        if not isinstance(texts, list) or not texts or not all(isinstance(t, str) for t in texts):
            raise replay.miss("embed:unkeyable_input")
        model, dim, _base_url = _embed_identity(self.inner)
        held = serve_embeddings_partial(texts, model, dim)
        return None if held is None else (model, held)

    async def _migrate_batch(self, texts: Any) -> list[list[float]] | None:
        """Migrate only: serve the held vectors and pay for the rest, charged before sending."""
        migrate = self._migrate_held(texts)
        if migrate is None:
            return None
        model, vectors = migrate
        missing = [i for i, vector in enumerate(vectors) if vector is None]
        if missing:
            gap = [texts[i] for i in missing]
            charge_embedding_texts(model, gap)
            try:
                paid = await self._guarded(
                    lambda: self.inner.create_batch(gap), wait_for_probe_s=EMBED_PROBE_WAIT_S
                )
            except Exception:
                _record_embed_failure(self.inner, gap)
                raise
            for i, vector in zip(missing, paid, strict=True):
                vectors[i] = vector
        _record_embeds(self.inner, texts, vectors, EMBED_SOURCE_NETWORK)
        return vectors  # type: ignore[return-value]

    def _served(self, texts: Any) -> list[list[float]] | None:
        """Replay only: vectors from the bound observation by input sha, else None (not replaying)."""
        if not replay_context_bound() or not isinstance(texts, list) or not texts:
            return None
        if not all(isinstance(text, str) for text in texts):
            return None
        dim = getattr(getattr(self.inner, "config", None), "embedding_dim", None)
        return serve_embeddings(texts, dim)

    def _cached(self, texts: Any) -> list[list[float]] | None:
        """All vectors from the cache, cut to the embedder's dimension, or None on any miss."""
        if replay_context_bound():
            return None  # replay never reads the embedding cache
        if self.cache is None or not isinstance(texts, list) or not texts:
            return None
        if not all(isinstance(text, str) for text in texts):
            return None
        config = getattr(self.inner, "config", None)
        vectors = self.cache.get_all(texts, model=getattr(config, "embedding_model", "") or "")
        if vectors is None:
            return None
        dim = getattr(config, "embedding_dim", None)
        return [list(vector[:dim]) if dim else list(vector) for vector in vectors]

    async def create(self, input_data: Any) -> list[float]:
        # Mirrors OpenAIEmbedder.create: the first input's vector.
        texts = [input_data] if isinstance(input_data, str) else input_data
        migrate = self._migrate_held(texts)
        if migrate is not None:
            model, held = migrate
            if held[0] is not None:
                _record_embeds(self.inner, texts, held[:1], EMBED_SOURCE_NETWORK, first_only=True)
                return held[0]
            charge_embedding_texts(model, texts)  # every input is sent, so every input is paid
            try:
                vector = await self._guarded(lambda: self.inner.create(input_data))
            except Exception:
                _record_embed_failure(self.inner, texts)
                raise
            _record_embeds(self.inner, texts, [vector], EMBED_SOURCE_NETWORK, first_only=True)
            return vector
        served = self._served(texts)
        if served is not None:
            _record_embeds(self.inner, texts, served[:1], EMBED_SOURCE_NETWORK, first_only=True)
            return served[0]
        cached = self._cached(texts)
        if cached is not None:
            _record_embeds(self.inner, texts, cached[:1], EMBED_SOURCE_CACHE, first_only=True)
            return cached[0]
        try:
            vector = await self._guarded(lambda: self.inner.create(input_data))
        except Exception:
            _record_embed_failure(self.inner, texts)
            raise
        _record_embeds(self.inner, texts, [vector], EMBED_SOURCE_NETWORK, first_only=True)
        return vector

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        migrated = await self._migrate_batch(input_data_list)
        if migrated is not None:
            return migrated
        served = self._served(input_data_list)
        if served is not None:
            _record_embeds(self.inner, input_data_list, served, EMBED_SOURCE_NETWORK)
            return served
        cached = self._cached(input_data_list)
        if cached is not None:
            _record_embeds(self.inner, input_data_list, cached, EMBED_SOURCE_CACHE)
            return cached
        # add_episode embeds two batches at once: one may be the half-open probe, and the other
        # waits for its outcome rather than failing the episode after its LLM spend (#640).
        # Batches come only from ingest; recall and search embed through create(), which keeps
        # refusing at once so they fall back to keyword search without waiting.
        try:
            vectors = await self._guarded(
                lambda: self.inner.create_batch(input_data_list),
                wait_for_probe_s=EMBED_PROBE_WAIT_S,
            )
        except Exception:
            _record_embed_failure(self.inner, input_data_list)
            raise
        _record_embeds(self.inner, input_data_list, vectors, EMBED_SOURCE_NETWORK)
        return vectors


def _embed_identity(embedder: Any) -> tuple[str, int | None, str]:
    config = getattr(embedder, "config", None)
    return (
        str(getattr(config, "embedding_model", "") or ""),
        getattr(config, "embedding_dim", None),
        str(getattr(config, "base_url", "") or ""),
    )


def _record_embeds(
    embedder: Any, texts: Any, vectors: Any, source: str, *, first_only: bool = False
) -> None:
    """The one embedding record (#469): inputs with their vectors after the dimension cut.

    ``first_only`` is ``create``, which embeds a list but returns only the first vector: the
    other inputs cannot be fingerprinted, so a longer list makes the embedding log incomplete.
    """
    if active_request_log() is None:
        return
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts) or not texts:
        mark_embed_incomplete_active()
        return
    if first_only and len(texts) > 1:
        mark_embed_incomplete_active()
        texts = texts[:1]
    model, dimensions, base_url = _embed_identity(embedder)
    record_embedding(
        model=model, dimensions=dimensions, base_url=base_url,
        inputs=texts, vectors=vectors, source=source,
    )


def _record_embed_failure(embedder: Any, texts: Any) -> None:
    if active_request_log() is None:
        return
    if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts) or not texts:
        mark_embed_incomplete_active()
        return
    model, dimensions, base_url = _embed_identity(embedder)
    record_embedding_failure(model=model, dimensions=dimensions, base_url=base_url, inputs=texts)


def sync_client_breakers(
    graphiti_client: Any, settings: MemorySettings | None
) -> tuple[CircuitBreaker | None, CircuitBreaker | None]:
    """``(chat, embed)`` breakers for the sync clients (make_sync_chat, make_view_embedder) (#639).

    Each is the Graphiti breaker for the same endpoint, or None when the endpoints differ or
    there is no Graphiti client (degraded startup, test doubles).
    """
    breaker_for = getattr(graphiti_client, "breaker_for", None)
    if settings is None or not callable(breaker_for):
        return None, None
    from menhir.infrastructure.providers import ProviderConfig

    try:
        chat = breaker_for("llm", ProviderConfig.for_chat(settings).base_url)
        embed = breaker_for("embed", ProviderConfig.for_graphiti_embedder(settings).base_url)
    except Exception:
        logger.warning("sync client breakers unavailable", exc_info=True)
        return None, None
    return chat, embed


class BreakerGuardedCrossEncoder(CrossEncoderClient):  # type: ignore[misc,valid-type]
    """The cross-encoder Graphiti is handed: every rank call goes through the reranker breaker.

    Without it the reranker breaker was never called and its snapshot always read closed (#641).
    Bound by GraphitiClient.__post_init__; until then calls pass straight through.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.breaker: CircuitBreaker | None = None

    def __getattr__(self, name: str) -> Any:
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        if self.breaker is None:
            return await self.inner.rank(query, passages)
        return await self.breaker.call(lambda: self.inner.rank(query, passages))


_circuit_open_cause = circuit_open_cause
