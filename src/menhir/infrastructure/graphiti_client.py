"""Reusable Graphiti client wrapper for cth.mcp.memory."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from datetime import datetime
from time import perf_counter
from typing import Any
from uuid import uuid4


logger = logging.getLogger(__name__)

_ENTITY_TYPES_UNSUPPORTED_WARNED = False
# entity_role values of the canonical ('self') and inferred ('inferred_self') self tiers.
_SELF_ENTITY_ROLES = frozenset({"self", "inferred_self"})

try:
    from graphiti_core import Graphiti
    from graphiti_core.cross_encoder.client import CrossEncoderClient
    from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
    from graphiti_core.embedder.client import EmbedderClient
    from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
    from graphiti_core.llm_client.config import LLMConfig
except ModuleNotFoundError as exc:  # pragma: no cover - import guard
    Graphiti = Any  # type: ignore[assignment]
    EmbedderClient = object  # type: ignore[assignment,misc]
    CrossEncoderClient = object  # type: ignore[assignment,misc]
    OpenAIRerankerClient = None  # type: ignore[assignment]
    OpenAIEmbedder = None  # type: ignore[assignment]
    OpenAIEmbedderConfig = None  # type: ignore[assignment]
    LLMConfig = None  # type: ignore[assignment]
    _GRAPHITI_IMPORT_ERROR = exc
except ImportError as exc:
    # Both upstream and the fork install into graphiti_core. A later upstream
    # install may overwrite fork files and fail during graphiti_core.__init__,
    # before our adapter can check the required symbol.
    if "GraphitiRequestTooLargeError" not in str(exc):
        # CF-305: uninstalling upstream after both were installed leaves a broken shared package
        # ("cannot import name 'Graphiti' from 'graphiti_core'"); name the repair, not just the symbol.
        if "graphiti_core" not in f"{exc} {getattr(exc, 'name', '') or ''}":
            raise
        raise ImportError(
            f"graphiti_core is broken or incomplete ({exc}). Menhir requires "
            "archolith-graphiti-core==0.32.1.post5, which shares the graphiti_core package with "
            "upstream graphiti-core. Use a fresh virtual environment or uninstall both "
            "graphiti-core distributions before reinstalling Menhir (see docs/post-install.md)."
        ) from exc
    raise ImportError(
        "graphiti_core is missing GraphitiRequestTooLargeError. Menhir requires "
        "archolith-graphiti-core==0.32.1.post5; an older graphiti-core install may have "
        "overwritten the fork's shared graphiti_core files. Use a fresh virtual environment "
        "or uninstall both graphiti-core distributions before reinstalling Menhir "
        "(see docs/post-install.md)."
    ) from exc
else:
    _GRAPHITI_IMPORT_ERROR = None

from menhir.config import MemorySettings  # noqa: E402
from menhir.config.settings_model import parse_extra_body  # noqa: E402
from menhir.domain.entity_kinds import ENTITY_KINDS, kind_for_labels  # noqa: E402
from menhir.infrastructure.circuit_breaker import (  # noqa: E402
    CircuitBreaker,
    CircuitOpenError,
    breaker_origin,
    circuit_open_cause,
    tag_breaker_origin,
)
from menhir.infrastructure.providers import DEFAULT_REQUEST_TIMEOUT_S  # noqa: E402

#: How long an embed refused for "probe in flight" waits for that probe's outcome (#640): the
#: probe is one embed request, which the provider client already bounds by this timeout.
EMBED_PROBE_WAIT_S = DEFAULT_REQUEST_TIMEOUT_S
from menhir.infrastructure.embedding_cache import get_embedding_cache  # noqa: E402
from menhir.infrastructure.embedding_dimensions import expected_graphiti_embedding_dimension  # noqa: E402
from menhir.infrastructure.graphiti_candidate_capture import active_candidate_capture  # noqa: E402
from menhir.infrastructure.graphiti_edge_invalidation import (  # noqa: E402
    InvalidationGuardState,
    guarded_preserved_edge_attributes_kwargs,
    invalidation_guard_state,
    invalidation_hook_kwargs,
    record_kept_conflicts,
    record_kept_conflicts_in_tx,
)
from menhir.infrastructure.graphiti_extraction_policy import (  # noqa: E402
    MenhirEdgeExpiryHook,
    MenhirExtractionHook,
)
from menhir.infrastructure.graphiti_replay_serving import (  # noqa: E402
    active_replay_context,
    charge_embedding_texts,
    replay_context_bound,
    serve_embeddings,
    serve_embeddings_partial,
)
from menhir.infrastructure.graphiti_request_log import (  # noqa: E402
    EMBED_SOURCE_CACHE,
    EMBED_SOURCE_NETWORK,
    active_request_log,
    mark_embed_incomplete_active,
    record_embedding,
    record_embedding_failure,
)
from menhir.infrastructure.graphiti_llm_adapter import (  # noqa: E402
    MenhirOpenAIGenericClient,
    _ProviderExtrasAsyncClient,
    build_menhir_request_guard,
)
from menhir.infrastructure.model_profiles import resolve_model_profile  # noqa: E402
from menhir.infrastructure.openai_calls import ResilientChatClient  # noqa: E402
from menhir.infrastructure.publish_fence import AfterWriteExtra, MenhirPublishFence  # noqa: E402
from menhir.infrastructure.graphiti_resolution_policy import (  # noqa: E402
    MenhirCandidateFilterHook,
    MenhirIdentityGateHook,
    MenhirNodePreResolutionHook,
    flush_resolution_telemetry,
    install_entity_record_group_id_resolver,
    menhir_resolution_hooks_installed,
)
from menhir.infrastructure.observability import build_async_openai_client  # noqa: E402
from menhir.infrastructure.providers import ProviderConfig, reset_client_cache  # noqa: E402
from menhir.infrastructure.telemetry import record_lifecycle_event  # noqa: E402

__all__ = ["GraphitiClient"]


def _self_bind_reserved_uuids(receipt: Any) -> frozenset[str]:
    """The reserved self uuids the extraction hook may put on an extracted node (#469 D5).

    Only a declared self-subject endpoint or an inferred endpoint lets the bind rewrite a node
    uuid (``proves_self_subject``); a trusted-turn identity alone never does. The bind assigns
    only the namespace's canonical or inferred self uuid (ADR 0010), both derived by the shared
    domain functions, so these are the uuids the seeded reseed must leave in place.
    """
    if receipt is None:
        return frozenset()
    from menhir.domain.self_identity import (
        inferred_self_uuid_for_namespace,
        self_uuid_for_namespace,
    )

    reserved: set[str] = set()
    for name in ("self_subject_endpoint", "inferred_subject_endpoint"):
        endpoint = getattr(receipt, name, None)
        if endpoint is not None:
            reserved.add(self_uuid_for_namespace(endpoint.namespace))
            reserved.add(inferred_self_uuid_for_namespace(endpoint.namespace))
    return frozenset(reserved)


@contextlib.contextmanager
def _quiet_equivalent_index_errors():
    """Kept for callers/tests; the filter itself is now installed process-wide by
    ``configure_logging`` (see ``logging_config.EquivalentIndexFilter``)."""

    from menhir.infrastructure.logging_config import install_graphiti_equivalent_index_filter

    install_graphiti_equivalent_index_filter()
    yield


def _is_vector_dimension_mismatch_error(exc: Exception) -> bool:
    """Return True when Neo4j/Graphiti failed due to mixed embedding dimensions."""

    text = str(exc).lower()
    return (
        "vector.similarity.cosine" in text
        and "dimension" in text
    ) or "do not have the same number of dimensions" in text


def _schedule_client_close(client: Any) -> asyncio.Task | None:
    """Schedule `aclose()` on a replaced OpenAI/httpx client if a loop is running.

    The three base-URL rebind paths are synchronous, so they cannot `await aclose()`. When an
    event loop is running we schedule the async close on it and return the task so the caller
    can hold a strong reference (an unreferenced task can be garbage-collected mid-flight).
    Returns None when there is nothing to close or no loop is running, in which case the caller
    leaves the close out rather than blocking or leaking an un-awaited coroutine.
    """
    if client is None:
        return None
    inner = getattr(client, "_inner", client)
    http_client = getattr(inner, "_client", None)
    if http_client is None:
        return None
    aclose = getattr(http_client, "aclose", None)
    if aclose is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return loop.create_task(aclose())


FORK_HOOK_PARAMETERS = (
    "single_episode_extraction_hook",
    "identity_gate_hook",
    "candidate_filter_hook",
    "node_pre_resolution_hook",
)


#: ``Graphiti.add_episode`` parameters of the fork's publish fence.
FORK_PUBLISH_PARAMETERS = ("publish_fence", "new_episode_uuid")


def _signature_params(fn: Any) -> dict[str, inspect.Parameter] | None:
    """Parameters of ``fn``; ``None`` for a ``**kwargs`` test double; ``{}`` when unreadable."""
    try:
        params = dict(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return None
    return params


def require_graphiti_fork_hooks(graphiti_cls: Any) -> None:
    """Refuse an installed ``graphiti_core`` whose ``Graphiti`` lacks the fork's hook parameters.

    CF-305: the fork and upstream ``graphiti-core`` share one import package, so an upstream
    install over the fork leaves no hooks and ``Graphiti(...)`` would raise a bare ``TypeError``.
    Erasure P4: an ``add_episode`` without the publish fence could publish an erased memory, so
    an older fork is refused here, at client construction, rather than at the first publish.
    A ``**kwargs`` constructor marks a test double (both checks are skipped); an unreadable
    signature counts as missing.
    """
    params = _signature_params(getattr(graphiti_cls, "__init__", None))
    if params is None:
        return
    missing = [name for name in FORK_HOOK_PARAMETERS if name not in params]
    publish = _signature_params(getattr(graphiti_cls, "add_episode", None))
    if publish is not None:
        missing += [f"add_episode({name})" for name in FORK_PUBLISH_PARAMETERS if name not in publish]
    if missing:
        raise RuntimeError(
            "The installed graphiti_core is not the required Archolith fork: Graphiti has no "
            f"{', '.join(missing)} parameter. Upstream graphiti-core shares the graphiti_core "
            "import package and may have replaced or shadowed archolith-graphiti-core, or the "
            "fork predates the publish fence. Fix: reinstall the fork in a clean virtual "
            "environment (uninstall graphiti-core and archolith-graphiti-core, then install "
            "archolith-graphiti-core==0.32.1.post5)."
        )


def edge_expiry_hook_kwargs(enabled: bool, graphiti_cls: Any) -> dict[str, Any]:
    """``Graphiti(...)`` kwargs for anchored-time expiry (MENHIR_ANCHORED_TIME_RESOLVER): none when off.

    With the switch on, an installed fork without ``edge_expiry_hook`` would silently keep
    expiring ended facts, so startup refuses it instead.
    """
    if not enabled:
        return {}
    try:
        params = inspect.signature(graphiti_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    if "edge_expiry_hook" not in params:
        raise RuntimeError(
            "MENHIR_ANCHORED_TIME_RESOLVER=true requires archolith-graphiti-core==0.30.2.post3 "
            "or later (Graphiti(edge_expiry_hook=...)); the installed graphiti_core has no "
            "edge_expiry_hook. Reinstall Menhir's pinned dependencies or turn the flag off."
        )
    return {"edge_expiry_hook": MenhirEdgeExpiryHook()}


def preserved_edge_attributes_kwargs(
    resolver_enabled: bool, expiry_enabled: bool, graphiti_cls: Any
) -> dict[str, Any]:
    """``Graphiti(...)`` kwargs that keep the anchored-time contract on duplicate restatements.

    P3c: the contract properties and the world-end stamp survive a resolved duplicate, so a
    restatement does not drop them and the expiry hook can read the stamp. With expiry on, a
    fork without ``preserved_edge_attributes`` could expire a stored ended fact, so startup
    refuses it; with only the resolver on, it warns and carries on.
    """
    if not resolver_enabled and not expiry_enabled:
        return {}
    try:
        params = inspect.signature(graphiti_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}  # unknown signature counts as missing: refuse with expiry on
    if "preserved_edge_attributes" not in params:
        if expiry_enabled:
            raise RuntimeError(
                "MENHIR_ANCHORED_TIME_RESOLVER=true requires archolith-graphiti-core==0.30.2.post6 "
                "or later (Graphiti(preserved_edge_attributes=...)); without it a restatement "
                "can expire a stored ended fact. Reinstall Menhir's pinned dependencies or "
                "turn the flag off."
            )
        logger.warning(
            "Installed graphiti_core has no preserved_edge_attributes; the anchored-time "
            "contract may be dropped by restatements. Upgrade to archolith-graphiti-core"
            "==0.30.2.post6 or later."
        )
        return {}
    from menhir.infrastructure.anchored_time_persist import PRESERVED_EDGE_ATTRIBUTES

    return {"preserved_edge_attributes": PRESERVED_EDGE_ATTRIBUTES}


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


@dataclass
class GraphitiClient:
    """Thin wrapper around a configured Graphiti client instance."""

    client: Graphiti
    llm_base_url: str = ""
    embed_base_url: str = ""
    reranker_base_url: str = ""
    llm_provider_kind: str = ""
    embed_provider_kind: str = ""
    reranker_provider_kind: str = ""
    entity_types_mode: str = "off"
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

    @classmethod
    def from_settings(cls, settings: MemorySettings) -> "GraphitiClient":
        """Build a Graphiti client from runtime settings."""
        return cls.from_settings_with_capabilities(settings)

    @classmethod
    def from_settings_with_capabilities(
        cls,
        settings: MemorySettings,
        *,
        llm_enabled: bool = True,
        reranker_enabled: bool = True,
        graph_driver: Any | None = None,
        graph_driver_factory: Callable[[], Any] | None = None,
    ) -> "GraphitiClient":
        """Build a Graphiti client from runtime settings with optional degraded collaborators."""

        if _GRAPHITI_IMPORT_ERROR is not None:
            raise ModuleNotFoundError(
                "graphiti_core is required to construct a GraphitiClient from settings."
            ) from _GRAPHITI_IMPORT_ERROR

        # Menhir policy rides entirely on the fork's explicit extension points:
        # entity-record namespace inference via the fork's startup resolver seam,
        # extraction/receipt/binding policy via SingleEpisodeExtractionHook,
        # dedupe policy via the identity-gate / candidate-filter / node
        # pre-resolution hooks, and request ceilings/telemetry via RequestGuard.
        # No Graphiti symbol is rebound at runtime.
        install_entity_record_group_id_resolver()
        llm_provider = ProviderConfig.for_graphiti_llm(settings)
        embed_provider = ProviderConfig.for_graphiti_embedder(settings)
        reranker_provider = ProviderConfig.for_graphiti_reranker(settings)
        # Make the effective provider resolution visible at startup. Provider config is
        # read straight from the environment, so an inherited/ambient var can silently
        # override the intended config; log the resolved chain (never the api keys) so a
        # misconfiguration is obvious from the logs instead of requiring a probe.
        logger.info(
            "Graphiti providers resolved: llm=%s base=%s model=%s | embed=%s base=%s model=%s | reranker=%s base=%s",
            llm_provider.kind, llm_provider.base_url, llm_provider.chat_model,
            embed_provider.kind, embed_provider.base_url, embed_provider.embed_model,
            reranker_provider.kind, reranker_provider.base_url,
        )
        if not llm_provider.supports_graphiti_openai_contract():
            raise NotImplementedError(
                "Graphiti provider must currently be openai_compat or openai. "
                "Other providers require a dedicated Graphiti bridge."
            )
        if not embed_provider.supports_graphiti_openai_contract():
            raise NotImplementedError(
                "Graphiti embed provider must currently be openai_compat or openai."
            )
        if not reranker_provider.supports_graphiti_openai_contract():
            raise NotImplementedError(
                "Graphiti reranker provider must currently be openai_compat or openai."
            )

        llama_base_url = llm_provider.base_url
        _embed_cache = get_embedding_cache()
        async_client = build_async_openai_client(
            base_url=llama_base_url,
            api_key=llm_provider.api_key,
            settings=settings,
            embedding_cache=_embed_cache,
        )

        llm_client = None
        anchored_time = None
        anchored_time_attach = None
        if llm_enabled:
            # Pin temperature=0 for deterministic extraction and dedup.
            # Graphiti's DEFAULT_TEMPERATURE is 1, which permits high sampling
            # variance — live-traced as the root cause of stochastic entity
            # conflation (e.g. "the suburbs" merged into "Chicago" at ~3% rate).
            #
            # Providers without native json_schema support run in json_object
            # mode; the fork injects the response model's schema into the prompt
            # for those instead of relying on API-side enforcement.
            raw_llm_client = async_client
            # DeepSeek is configured through the OpenAI-compatible `local` provider,
            # so provider kind alone cannot identify its JSON-mode limitation.
            model_profile = resolve_model_profile(
                llm_provider.chat_model, endpoint=llama_base_url
            )
            structured_output_mode = model_profile.structured_output_mode
            logger.info(
                "Graphiti LLM model profile: %s (model=%s, structured_output_mode=%s)",
                model_profile.name,
                llm_provider.chat_model,
                structured_output_mode,
            )
            llm_client = MenhirOpenAIGenericClient(
                config=LLMConfig(
                    api_key=llm_provider.api_key,
                    base_url=llama_base_url,
                    model=llm_provider.chat_model,
                    temperature=0,
                ),
                client=_ProviderExtrasAsyncClient(raw_llm_client, llama_base_url),
                max_tokens=settings.llm_max_tokens,
                structured_output_mode=structured_output_mode,
                request_guard=build_menhir_request_guard(
                    int(settings.graphiti_request_max_estimated_tokens)
                ),
            )
            if settings.anchored_time_resolver_enabled:
                from menhir.infrastructure.anchored_time_resolver import AnchoredTimeResolver

                # Unwrapped client: the resolver adds provider extras, shaping and the one 429
                # backoff layer itself. Not the generic client: its language instruction would
                # change the frozen prompt.
                at_client = raw_llm_client
                at_base_url = llama_base_url
                if settings.anchored_time_base_url:
                    at_base_url = settings.anchored_time_base_url
                    at_client = build_async_openai_client(
                        base_url=at_base_url,
                        api_key=settings.anchored_time_api_key,
                        settings=settings,
                    )
                at_extra_body = parse_extra_body(
                    settings.anchored_time_extra_body, env_name="MENHIR_ANCHORED_TIME_EXTRA_BODY"
                )
                anchored_time = AnchoredTimeResolver(
                    at_client,
                    base_url=at_base_url,
                    model=settings.anchored_time_resolver_model or llm_provider.chat_model,
                    timeout_s=settings.anchored_time_resolver_timeout_s,
                    extra_body=at_extra_body,
                )
                logger.info(
                    "Anchored-time resolver enabled (model=%s, timeout_s=%s, base_url=%s)",
                    anchored_time.model, settings.anchored_time_resolver_timeout_s, at_base_url,
                )
                from menhir.infrastructure.anchored_time_attach_client import AnchoredTimeAttacher

                # Blind attach check: same unwrapped client and timeout as the resolver.
                anchored_time_attach = AnchoredTimeAttacher(
                    at_client,
                    base_url=at_base_url,
                    model=settings.anchored_time_attach_model or anchored_time.model,
                    timeout_s=settings.anchored_time_resolver_timeout_s,
                    extra_body=at_extra_body,
                )
                logger.info("Anchored-time attach check enabled (model=%s)", anchored_time_attach.model)
        embed_base_url = embed_provider.base_url
        embed_dimension = expected_graphiti_embedding_dimension(settings)
        embed_client = (
            async_client
            if embed_base_url == llama_base_url
            else build_async_openai_client(
                base_url=embed_base_url,
                api_key=embed_provider.api_key,
                settings=settings,
                embedding_cache=_embed_cache,
            )
        )
        embedder = OpenAIEmbedder(
            config=OpenAIEmbedderConfig(
                api_key=embed_provider.api_key,
                base_url=embed_base_url,
                embedding_model=embed_provider.embed_model,
                **({"embedding_dim": embed_dimension} if embed_dimension is not None else {}),
            ),
            client=embed_client,
        )
        reranker_base_url = reranker_provider.base_url
        reranker_client = (
            async_client
            if reranker_base_url == llama_base_url
            else build_async_openai_client(
                base_url=reranker_base_url,
                api_key=reranker_provider.api_key,
                settings=settings,
            )
        )
        cross_encoder = None
        if reranker_enabled:
            cross_encoder = OpenAIRerankerClient(
                config=LLMConfig(
                    api_key=reranker_provider.api_key,
                    base_url=reranker_base_url,
                    model=reranker_provider.chat_model,
                ),
                client=ResilientChatClient(reranker_client, label="reranker"),
            )
        if graph_driver is None:
            if graph_driver_factory is None:
                from menhir.infrastructure.graph_backend import build_graph_backend, open_graph_store

                with open_graph_store(settings) as store:
                    graph_driver = build_graph_backend(store).build_graphiti_driver()
            else:
                graph_driver = graph_driver_factory()
        anchored_time_expiry = bool(settings.anchored_time_resolver_enabled)
        # CF-272: the graphiti fork sends PostHog telemetry per Graphiti() unless this is falsey; set after every .env loader.
        os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")
        require_graphiti_fork_hooks(Graphiti)
        return cls(
            client=Graphiti(
                graph_driver=graph_driver,
                llm_client=llm_client,
                embedder=BreakerGuardedEmbedder(embedder, cache=_embed_cache),
                cross_encoder=(
                    BreakerGuardedCrossEncoder(cross_encoder) if cross_encoder is not None else None
                ),
                single_episode_extraction_hook=MenhirExtractionHook(
                    anchored_time=anchored_time,
                    anchored_time_expiry=anchored_time_expiry,
                    anchored_time_attach=anchored_time_attach,
                ),
                identity_gate_hook=MenhirIdentityGateHook(),
                candidate_filter_hook=MenhirCandidateFilterHook(),
                node_pre_resolution_hook=MenhirNodePreResolutionHook(
                    entity_types_enabled=settings.entity_types_mode == "on"
                ),
                **edge_expiry_hook_kwargs(anchored_time_expiry, Graphiti),
                **invalidation_hook_kwargs(Graphiti, graph_driver),
                **guarded_preserved_edge_attributes_kwargs(
                    preserved_edge_attributes_kwargs(
                        anchored_time is not None, anchored_time_expiry, Graphiti
                    )
                ),
            ),
            llm_base_url=llama_base_url,
            embed_base_url=embed_base_url,
            reranker_base_url=reranker_base_url,
            llm_provider_kind=llm_provider.kind.value,
            embed_provider_kind=embed_provider.kind.value,
            reranker_provider_kind=reranker_provider.kind.value,
            entity_types_mode=settings.entity_types_mode,
            llm_client_ref=llm_client,
            embedder_ref=embedder,
            reranker_ref=cross_encoder,
            embedding_cache=_embed_cache,
        )

    async def _await_add_episode_request(self, *, awaitable: Any) -> Any:
        """Await the Graphiti request, cancelling the inner task if the outer timeout fires."""
        async def request_with_telemetry() -> Any:
            try:
                return await awaitable
            finally:
                # The extraction/resolution hooks create the ContextVar collector in
                # this task. A flush in the parent task cannot see that collector.
                flush_resolution_telemetry()

        pending = asyncio.create_task(request_with_telemetry())
        try:
            return await pending
        except BaseException:
            # Ensure the underlying OpenAI/HTTP task is cancelled when the
            # outer asyncio.wait_for timeout fires (CancelledError injection).
            # Without this, the create_task() runs as an orphan after the
            # timeout, holding connections and emitting unhandled-exception
            # warnings when it eventually completes or fails.
            if not pending.done():
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending
            raise


    async def _count_existing_indices(self) -> int:
        """Count native index records for startup diagnostics, not readiness evidence."""
        from graphiti_core.driver.driver import GraphProvider

        try:
            if getattr(self.client.driver, "provider", None) == GraphProvider.FALKORDB:
                result = await self.client.driver.execute_query("CALL db.indexes() YIELD label RETURN count(label) AS cnt")
                records = result[0] if result else []
                return int(records[0]["cnt"]) if records else 0
            result = await self.client.driver.execute_query("SHOW INDEXES YIELD name RETURN count(*) AS cnt")
            return result.records[0]["cnt"] if result.records else 0
        except (OSError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not count existing indices: %s", exc)
            return -1

    async def build_indices_and_constraints(
        self, *, force: bool = False, timeout: int = 15  # noqa: ASYNC109 -- bounds wait_for
    ) -> None:
        """Initialize Graphiti storage prerequisites once per client instance.

        Graphiti's Neo4j driver constructor schedules build_indices_and_constraints()
        as a background task. Calling it again can deadlock or stall on connection
        pool contention. We apply a short timeout — if it hangs, the background task
        from the constructor is likely handling it already.
        """

        if self._indices_ready and not force:
            return

        pre_count = await self._count_existing_indices()
        logger.info("build_indices_and_constraints starting (existing indices: %s)", pre_count)

        try:
            with _quiet_equivalent_index_errors():
                await asyncio.wait_for(self.client.build_indices_and_constraints(), timeout=timeout)
            post_count = await self._count_existing_indices()
            logger.info("build_indices_and_constraints completed (indices now: %s)", post_count)
        except asyncio.TimeoutError:
            post_count = await self._count_existing_indices()
            logger.warning(
                "build_indices_and_constraints timed out after %ds (indices now: %s) — "
                "assuming Graphiti background init is handling it",
                timeout,
                post_count,
            )
        self._indices_ready = True

    async def add_episode(
        self,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        episode_uuid: str | None = None,
        attempt: int = 1,
        group_id: str = "",
        new_episode_uuid: str | None = None,
        publish_fence: MenhirPublishFence | None = None,
    ) -> Any:
        """Delegate episode ingestion to Graphiti.

        ``new_episode_uuid`` names the :Episodic Graphiti mints (the claim's reserved twin uuid) and
        ``publish_fence`` runs inside Graphiti's publish transaction. Both are forwarded only when
        the installed native ``add_episode`` accepts them; a fence it cannot accept fails closed.
        With a fence, the anchored-time persist and the kept-conflict records run inside that
        transaction (as fence extras) instead of after it.
        """
        from menhir.infrastructure.graphiti_extraction_policy import (
            AnchoredTimeSlot,
            anchored_time_owner,
            anchored_time_slot,
            get_extraction_receipt,
        )

        native_publish_kwargs = self._native_publish_kwargs(new_episode_uuid, publish_fence)
        receipt = get_extraction_receipt()
        native_publish_kwargs.update(self._replay_kwargs(new_episode_uuid, receipt))
        native_publish_kwargs.update(self._entity_types_kwargs())
        # Only a report this invocation produced may be persisted: a reused receipt can hold an
        # earlier call's report, and a receipt shared by a concurrent call can hold that call's.
        # The per-call slot keeps this call's report even after a concurrent call replaces the
        # receipt's (P3b-3).
        owner = uuid4().hex
        owner_binding = anchored_time_owner.set(owner)
        slot_binding = anchored_time_slot.set(AnchoredTimeSlot(owner=owner))
        state = InvalidationGuardState(owner=owner, source=source_description)
        guard_binding = invalidation_guard_state.set(state)
        try:
            fenced = publish_fence is not None
            if publish_fence is not None:
                extras: list[Any] = [
                    self._anchored_time_extra(receipt, owner, group_id, reference_time),
                    self._kept_conflicts_extra(state),
                ]
                if str(self.entity_types_mode).strip().lower() == "on":
                    extras.append(self._entity_kind_extra())
                native_publish_kwargs["publish_fence"] = publish_fence.with_extras(*extras)
            owned_extra: dict[str, Any] = (
                {"native_publish_kwargs": native_publish_kwargs, "fenced": fenced}
                if native_publish_kwargs or fenced
                else {}
            )
            result = await self._add_episode_owned(
                receipt, owner,
                name=name, episode_body=episode_body, source_description=source_description,
                reference_time=reference_time, episode_uuid=episode_uuid, group_id=group_id,
                **owned_extra,
            )
            if not fenced:
                await self._record_kept_conflicts(
                    state, getattr(getattr(result, "episode", None), "uuid", None) or episode_uuid
                )
            return result
        finally:
            invalidation_guard_state.reset(guard_binding)
            anchored_time_slot.reset(slot_binding)
            anchored_time_owner.reset(owner_binding)

    def _native_publish_kwargs(
        self, new_episode_uuid: str | None, publish_fence: MenhirPublishFence | None
    ) -> dict[str, Any]:
        """Fence kwargs the installed native ``add_episode`` accepts; fail closed on a fence it cannot."""
        if new_episode_uuid is None and publish_fence is None:
            return {}
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def accepts(name: str) -> bool:
            return name in params or accepts_kwargs

        if publish_fence is not None and not accepts("publish_fence"):
            raise RuntimeError(
                "A publish fence was requested but the installed graphiti_core add_episode has no "
                "publish_fence parameter (install the pinned archolith-graphiti-core); "
                "refusing to publish unfenced."
            )
        kwargs: dict[str, Any] = {}
        if new_episode_uuid is not None and accepts("new_episode_uuid"):
            kwargs["new_episode_uuid"] = new_episode_uuid
        if publish_fence is not None:
            kwargs["publish_fence"] = publish_fence
        return kwargs

    def _replay_kwargs(self, new_episode_uuid: str | None, receipt: Any) -> dict[str, Any]:
        """#469 kwargs the installed native ``add_episode`` accepts.

        Nothing without a candidate capture: replay capture is bench-only for now. With one bound:
        ``prompt_attributes='declared'`` (D9), the capture as ``resolution_trace`` (an old fork
        leaves it ``not_captured``) and ``uuid_seed`` set to the twin uuid (D5). When the self bind
        could put a reserved uuid in the extraction, the reserved uuids go in
        ``uuid_seed_preserve`` so the reseed keeps them (the pre-resolution hook matches the bound
        node by that uuid). A fork without that parameter would replace them, so that call runs
        unseeded and its capture is incomplete.
        """
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (AttributeError, TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

        def accepts(name: str) -> bool:
            return name in params or accepts_kwargs

        kwargs: dict[str, Any] = {}
        capture = active_candidate_capture()
        if capture is None:
            return kwargs
        if accepts("prompt_attributes"):
            kwargs["prompt_attributes"] = "declared"
        if not accepts("resolution_trace"):
            capture.mark_not_captured()
            return kwargs
        kwargs["resolution_trace"] = capture
        if not accepts("uuid_seed"):
            capture.mark_incomplete("fork_without_uuid_seed")
        elif new_episode_uuid is None:
            capture.mark_incomplete("no_twin_uuid_for_seed")
        else:
            reserved = _self_bind_reserved_uuids(receipt)
            if reserved and not accepts("uuid_seed_preserve"):
                capture.mark_incomplete("uuid_seed_conflicts_with_self_bind")
            else:
                kwargs["uuid_seed"] = new_episode_uuid
                if reserved:
                    kwargs["uuid_seed_preserve"] = reserved
        return kwargs

    def _entity_types_kwargs(self) -> dict[str, Any]:
        """Typed entity extraction kwargs the installed native ``add_episode`` accepts.

        Nothing unless ``entity_types_mode`` is on: the mode is read once from
        settings at client construction and carried on the instance, so a
        mid-process environment change cannot flip extraction. With it on but no
        ``entity_types`` parameter, warn once per process and pass nothing,
        leaving the call exactly as before.
        """
        global _ENTITY_TYPES_UNSUPPORTED_WARNED
        enabled = str(self.entity_types_mode).strip().lower() == "on"
        if not enabled:
            return {}
        try:
            params = inspect.signature(self.client.add_episode).parameters
        except (AttributeError, TypeError, ValueError):
            params = {}
        accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "entity_types" not in params and not accepts_kwargs:
            if not _ENTITY_TYPES_UNSUPPORTED_WARNED:
                _ENTITY_TYPES_UNSUPPORTED_WARNED = True
                logger.warning(
                    "MENHIR_ENTITY_TYPES is on but the installed graphiti_core "
                    "add_episode has no entity_types parameter; not passing entity types."
                )
            return {}
        return {"entity_types": ENTITY_KINDS}

    def _anchored_time_extra(
        self, receipt: Any, owner: str, group_id: str, reference_time: datetime
    ) -> Any:
        """Fence extra: persist this call's anchored-time contract inside the publish transaction."""

        async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.anchored_time import _utc_date
            from menhir.infrastructure.anchored_time_persist import persist_anchored_time_in_tx
            from menhir.infrastructure.graphiti_extraction_policy import owned_anchored_time_report
            from menhir.infrastructure.publish_fence import _tx_run

            report = owned_anchored_time_report(receipt, owner)
            if report is None or report.status != "ok":
                return
            await persist_anchored_time_in_tx(
                partial(_tx_run, tx),
                report,
                episode_uuid=episode_uuid,
                group_id=group_id,
                edge_uuids=entity_edge_uuids,
                # UTC, like Graphiti's stored valid_at, so rendering can compare them exactly.
                speech_date=_utc_date(reference_time),
            )

        return extra

    def _kept_conflicts_extra(self, state: InvalidationGuardState) -> Any:
        """Fence extra: record the edges the invalidation guard kept, inside the publish transaction."""

        async def extra(tx: Any, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.publish_fence import _tx_run

            if state.kept:
                await record_kept_conflicts_in_tx(
                    partial(_tx_run, tx), state.kept, cause_episode_uuid=episode_uuid
                )

        return extra

    def _entity_kind_extra(self) -> AfterWriteExtra:
        """Fence extra: mirror each mentioned entity's kind label onto ``entity_kind``."""

        async def extra(tx: object, *, episode_uuid: str, entity_edge_uuids: Sequence[str]) -> None:
            from menhir.infrastructure.publish_fence import _tx_run

            rows = await _tx_run(
                tx,
                "MATCH (:Episodic {uuid:$episode_uuid})-[:MENTIONS]->(n:Entity) "
                "RETURN n.uuid AS uuid, labels(n) AS labels, "
                "coalesce(n.is_self, false) AS is_self, n.entity_role AS entity_role",
                {"episode_uuid": episode_uuid},
            )
            grouped: dict[str, list[str]] = {}
            for row in rows:
                # Both self tiers are people; a resolved self node need not carry a Person label.
                if row.get("is_self") is True or row.get("entity_role") in _SELF_ENTITY_ROLES:
                    kind: str | None = "person"
                else:
                    kind = kind_for_labels(row.get("labels") or [])
                uuid = row.get("uuid")
                if kind is None or not uuid:
                    continue
                grouped.setdefault(kind, []).append(str(uuid))
            for kind, uuids in grouped.items():
                await _tx_run(
                    tx,
                    "UNWIND $uuids AS u MATCH (n:Entity {uuid:u}) SET n.entity_kind = $kind",
                    {"uuids": uuids, "kind": kind},
                )

        return extra

    async def _record_kept_conflicts(
        self, state: InvalidationGuardState, cause_episode_uuid: str | None = None
    ) -> None:
        """Record unresolved conflicts for edges the guard kept; never fails the episode."""
        if not state.kept:
            return
        try:
            await record_kept_conflicts(
                self.client.driver, state.kept, cause_episode_uuid=cause_episode_uuid
            )
        except Exception:
            logger.exception("Recording kept-edge conflicts failed; edges stay kept")

    async def _add_episode_owned(
        self,
        receipt: Any,
        owner: str,
        *,
        name: str,
        episode_body: str,
        source_description: str,
        reference_time: datetime,
        episode_uuid: str | None,
        group_id: str,
        native_publish_kwargs: dict[str, Any] | None = None,
        fenced: bool = False,
    ) -> Any:
        if receipt is not None and str(receipt.self_bind_mode) == "enforce":
            # A partial construction must not reopen probabilistic self resolution.
            # Check before the native add_episode call can perform any persistence.
            if not menhir_resolution_hooks_installed(self.client):
                raise RuntimeError(
                    "canonical-self enforce requires the Menhir extraction and resolution "
                    "policy hooks to be installed on the Graphiti instance"
                )
        task = "memory: graphiti add_episode"
        # Graphiti extracts with the LLM before it embeds, so with the embed breaker refusing an
        # episode would pay for extraction on every requeue and then fail. Refuse it up front;
        # the ingest worker requeues a CircuitOpenError for the breaker's remaining cooldown.
        embed_breaker = getattr(self, "_embed_breaker", None)
        embed_refusal = embed_breaker.refusal_snapshot() if embed_breaker is not None else None
        if embed_refusal is not None:
            refused = CircuitOpenError(
                f"Circuit breaker open for {self._embed_breaker.name}; episode needs embeddings",
                snapshot=embed_refusal,
            )
            tag_breaker_origin(refused, self._embed_breaker.name)
            raise refused
        self._note_embedder_bypass()
        child_task_id = f"{(episode_uuid or name).replace('-', '')[:8]}:graphiti:add-episode:{int(perf_counter() * 1000)}"
        request_started = perf_counter()
        logger.debug("Graphiti add_episode request begin name=%s", name)
        await asyncio.to_thread(
            partial(
                record_lifecycle_event,
                component="graphiti_client",
                event="add_episode_request",
                state="started",
                episode_uuid=episode_uuid,
                details={"name": name, "task": task, "child_task_id": child_task_id},
            )
        )
        # ``episode_uuid`` is Menhir's queue-node uuid, used here for telemetry correlation. The
        # :Episodic (twin) Graphiti mints is named by ``new_episode_uuid`` (the claim's reserved
        # twin uuid) when the fork accepts it; otherwise Graphiti picks the uuid itself.
        result = await self._llm_breaker.call(
            lambda: self._await_add_episode_request(
                awaitable=self.client.add_episode(
                    name=name,
                    episode_body=episode_body,
                    source_description=source_description,
                    reference_time=reference_time,
                    group_id=group_id,
                    **(native_publish_kwargs or {}),
                ),
            )
        )
        logger.debug(
            "Graphiti add_episode request complete name=%s duration_ms=%s",
            name,
            int((perf_counter() - request_started) * 1000),
        )
        await asyncio.to_thread(
            partial(
                record_lifecycle_event,
                component="graphiti_client",
                event="add_episode_request",
                state="completed",
                episode_uuid=episode_uuid,
                details={
                    "name": name,
                    "duration_ms": int((perf_counter() - request_started) * 1000),
                    "task": task,
                    "child_task_id": child_task_id,
                },
            )
        )
        from menhir.infrastructure.graphiti_extraction_policy import owned_anchored_time_report

        report = owned_anchored_time_report(receipt, owner)
        if not fenced and report is not None and report.status == "ok":
            from menhir.infrastructure.anchored_time import _utc_date
            from menhir.infrastructure.anchored_time_persist import persist_anchored_time

            episode = getattr(result, "episode", None)
            await persist_anchored_time(
                self.client.driver,
                report,
                episode_uuid=getattr(episode, "uuid", None),
                group_id=group_id,
                edge_uuids=[getattr(e, "uuid", None) for e in (getattr(result, "edges", None) or [])],
                # UTC, like Graphiti's stored valid_at, so rendering can compare them exactly.
                speech_date=_utc_date(reference_time),
            )
        return result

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
                        exc,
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
                    "Graphiti fused node search failed query=%r; retrying isolated BM25/cosine lanes: %s: %s",
                    query,
                    exc.__class__.__name__,
                    exc,
                    exc_info=True,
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

        scored: list[tuple[str, str, float]] = []
        for node, score in zip(results.nodes, results.node_reranker_scores):
            try:
                if "Episodic" in getattr(node, "labels", []):
                    continue
                uuid = str(node.uuid or "").strip()
                if not uuid:
                    raise ValueError("candidate node has no uuid")
                scored.append((uuid, str(node.name or uuid), float(score)))
            except Exception as exc:
                logger.error(
                    "Graphiti search_scored skipped malformed result uuid=%r name=%r: %s: %s",
                    getattr(node, "uuid", None),
                    getattr(node, "name", None),
                    exc.__class__.__name__,
                    exc,
                    exc_info=True,
                )

        return scored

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
                exc,
            )
            return -1

        # Collect distinct uuids, excluding self and Episodic nodes
        seen_uuids: set[str] = set()
        for node in results.nodes:
            if "Episodic" in getattr(node, "labels", []):
                continue
            if node.uuid == exclude_uuid:
                continue
            seen_uuids.add(node.uuid)

        return len(seen_uuids)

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
        effective_group_ids = group_ids if group_ids and group_ids != [""] else None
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

        ranked: dict[str, list[tuple[str, str]]] = {}
        failures: dict[str, Exception] = {}

        async def _run_lane(method: str) -> None:
            try:
                if method == "bm25":
                    nodes = await node_fulltext_search(
                        self.client.driver,
                        query,
                        search_filter,
                        effective_group_ids,
                        2 * num_results,
                    )
                else:
                    query_vector = await self.embed_query(query)
                    nodes = await node_similarity_search(
                        self.client.driver,
                        query_vector,
                        search_filter,
                        effective_group_ids,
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
                        "Graphiti cosine pass skipped after vector dimension mismatch: %s", exc
                    )
                    ranked[method] = []
                    failures[method] = exc
                    return
                logger.error(
                    "Graphiti %s lane failed query=%r; other retrieval lanes will continue: %s: %s",
                    method,
                    query,
                    exc.__class__.__name__,
                    exc,
                    exc_info=True,
                )
                ranked[method] = []
                failures[method] = exc
                return

            hits: list[tuple[str, str]] = []
            for node in nodes:
                try:
                    if "Episodic" in getattr(node, "labels", []):
                        continue
                    uuid = str(node.uuid or "").strip()
                    if not uuid:
                        raise ValueError("candidate node has no uuid")
                    hits.append((uuid, str(node.name or uuid)))
                except Exception as exc:
                    logger.error(
                        "Graphiti %s lane skipped malformed result uuid=%r name=%r: %s: %s",
                        method,
                        getattr(node, "uuid", None),
                        getattr(node, "name", None),
                        exc.__class__.__name__,
                        exc,
                        exc_info=True,
                    )
            ranked[method] = hits

        # `_run_lane` swallows its own failures into `failures`, so nothing here can raise and
        # `return_exceptions` would only hide a genuine bug in the lane body.
        await asyncio.gather(*(_run_lane(method) for method in methods))

        if methods and len(failures) == len(methods):
            detail = ", ".join(
                f"{method}={exc.__class__.__name__}" for method, exc in failures.items()
            )
            raise RuntimeError(f"all requested Graphiti search lanes failed ({detail})")

        return ranked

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
