"""Reusable Graphiti client wrapper for cth.mcp.memory.

Split into topic modules (graphiti_client_core and the graphiti_client_<topic>
mixins); this facade owns the dataclass fields, construction state, and breaker
properties, and re-exports the original module surface so imports are unchanged.
"""

from __future__ import annotations

from dataclasses import (
    dataclass,
    field,
)
from typing import Any

import asyncio
from menhir.infrastructure.circuit_breaker import CircuitBreaker
from menhir.infrastructure.providers import reset_client_cache
from menhir.infrastructure.graphiti_client_breakers import (
    BreakerGuardedEmbedder,
    BreakerGuardedCrossEncoder,
)
from menhir.infrastructure.graphiti_client_core import (
    Graphiti,
    _schedule_client_close,
)

from menhir.infrastructure.graphiti_client_core import (
    logger,
    _ENTITY_TYPES_UNSUPPORTED_WARNED,
    _SELF_ENTITY_ROLES,
    EmbedderClient,
    CrossEncoderClient,
    OpenAIRerankerClient,
    OpenAIEmbedder,
    OpenAIEmbedderConfig,
    LLMConfig,
    _GRAPHITI_IMPORT_ERROR,
    EMBED_PROBE_WAIT_S,
    _self_bind_reserved_uuids,
    _quiet_equivalent_index_errors,
    _is_vector_dimension_mismatch_error,
    FORK_HOOK_PARAMETERS,
    FORK_PUBLISH_PARAMETERS,
    _signature_params,
    require_graphiti_fork_hooks,
    edge_expiry_hook_kwargs,
    preserved_edge_attributes_kwargs,
)
from menhir.infrastructure.graphiti_client_breakers import (
    _embed_identity,
    _record_embeds,
    _record_embed_failure,
    sync_client_breakers,
    _circuit_open_cause,
)
from menhir.infrastructure.graphiti_client_construction import ConstructionMixin
from menhir.infrastructure.graphiti_client_add_episode import AddEpisodeMixin
from menhir.infrastructure.graphiti_client_search import SearchMixin
from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
from menhir.infrastructure.observability import build_async_openai_client

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.graphiti_client.
__all__ = [
    'AddEpisodeMixin',
    'BreakerGuardedCrossEncoder',
    'BreakerGuardedEmbedder',
    'ConstructionMixin',
    'CrossEncoderClient',
    'EMBED_PROBE_WAIT_S',
    'EmbedderClient',
    'FORK_HOOK_PARAMETERS',
    'FORK_PUBLISH_PARAMETERS',
    'Graphiti',
    'GraphitiClient',
    'LLMConfig',
    'MenhirOpenAIGenericClient',
    'OpenAIEmbedder',
    'OpenAIEmbedderConfig',
    'OpenAIRerankerClient',
    'SearchMixin',
    '_ENTITY_TYPES_UNSUPPORTED_WARNED',
    '_GRAPHITI_IMPORT_ERROR',
    '_SELF_ENTITY_ROLES',
    '_circuit_open_cause',
    '_embed_identity',
    '_is_vector_dimension_mismatch_error',
    '_quiet_equivalent_index_errors',
    '_record_embed_failure',
    '_record_embeds',
    '_schedule_client_close',
    '_self_bind_reserved_uuids',
    '_signature_params',
    'build_async_openai_client',
    'edge_expiry_hook_kwargs',
    'logger',
    'preserved_edge_attributes_kwargs',
    'require_graphiti_fork_hooks',
    'sync_client_breakers',
]


@dataclass
class GraphitiClient(ConstructionMixin, AddEpisodeMixin, SearchMixin):
    """Thin wrapper around a configured Graphiti client instance."""

    client: Graphiti
    llm_base_url: str = ""
    embed_base_url: str = ""
    reranker_base_url: str = ""
    llm_provider_kind: str = ""
    embed_provider_kind: str = ""
    reranker_provider_kind: str = ""
    entity_types_mode: str = "off"
    entity_mention_surfaces_mode: str = "off"
    identity_match_mode: str = "off"
    fact_ended_by_mode: str = "off"
    graph_backend: Any | None = field(default=None, repr=False)
    llm_client_ref: Any | None = field(default=None, repr=False)
    embedder_ref: Any | None = field(default=None, repr=False)
    reranker_ref: Any | None = field(default=None, repr=False)
    embedding_cache: Any | None = field(default=None, repr=False)
    _indices_ready: bool = field(default=False, init=False, repr=False)
    _llm_breaker: CircuitBreaker = field(default=None, init=False, repr=False)  # type: ignore[assignment]
    _embed_breaker: CircuitBreaker = field(default=None, init=False, repr=False)  # type: ignore[assignment]
    _reranker_breaker: CircuitBreaker = field(default=None, init=False, repr=False)  # type: ignore[assignment]
    _pending_client_closes: list[asyncio.Task] = field(default_factory=list, init=False, repr=False)

    def __post_init__(self) -> None:
        self._llm_breaker = CircuitBreaker(name=f"llm:{self.llm_base_url or 'default'}")
        self._embed_breaker = CircuitBreaker(name=f"embed:{self.embed_base_url or 'default'}")
        self._reranker_breaker = CircuitBreaker(name=f"reranker:{self.reranker_base_url or 'default'}")
        guarded = getattr(self.client, "embedder", None)
        if isinstance(guarded, BreakerGuardedEmbedder):
            guarded.breaker = self._embed_breaker
        guarded_rerank = getattr(self.client, "cross_encoder", None)
        if isinstance(guarded_rerank, BreakerGuardedCrossEncoder):
            guarded_rerank.breaker = self._reranker_breaker

    @property
    def llm_breaker(self) -> CircuitBreaker:
        """The breaker for the Graphiti LLM provider at ``llm_base_url``."""
        return self._llm_breaker

    @property
    def embed_breaker(self) -> CircuitBreaker:
        """The breaker for the Graphiti embed provider at ``embed_base_url``."""
        return self._embed_breaker

    def breaker_for(self, kind: str, base_url: str) -> CircuitBreaker | None:
        """The ``llm`` or ``embed`` breaker when it guards ``base_url``, else None (#639).

        A client for another endpoint must not be stopped, or trip, by this provider's breaker.
        """
        breaker, own_url = {
            "llm": (self._llm_breaker, self.llm_base_url),
            "embed": (self._embed_breaker, self.embed_base_url),
        }[kind]
        if (base_url or "").strip().rstrip("/") != (own_url or "").strip().rstrip("/"):
            return None
        return breaker

    def _referenced_clients(self) -> list[Any]:
        """Clients still held by live llm/embed/reranker refs, for close-safety checks."""
        clients: list[Any] = []
        for ref in (self.llm_client_ref, self.embedder_ref, self.reranker_ref):
            if ref is None:
                continue
            client = getattr(ref, "client", None)
            if client is not None:
                clients.append(client)
        return clients

    def _schedule_close_replaced(self, old: Any) -> None:
        """Close a client being replaced by a rebind, unless a sibling ref still uses it.

        llm/embed/reranker share one client when their base URLs match, so an old client may
        still be the live client of a sibling ref. Closing it there would strand that sibling
        on a closed connection pool, so we skip clients that remain referenced.
        """
        if old is None:
            return
        if any(client is old for client in self._referenced_clients()):
            return
        task = _schedule_client_close(old)
        if task is not None:
            # Prune finished tasks first: rebinds happen on every endpoint rotation, so an
            # append-only list is a slow leak of completed task objects in a long-lived process.
            self._pending_client_closes = [
                t for t in self._pending_client_closes if not t.done()
            ]
            self._pending_client_closes.append(task)

    def _reset_and_close_cached_chat_clients(self) -> None:
        """Evict the shared chat-client cache on a rebind AND close what was evicted.

        `reset_client_cache` returns the clients it dropped precisely so they can be closed
        here: clearing the dict alone would trade CF-177's per-call construction for a pool
        leak on every rotation, which is CF-161's defect wearing a different hat.
        """
        for evicted in reset_client_cache():
            self._schedule_close_replaced(evicted)
