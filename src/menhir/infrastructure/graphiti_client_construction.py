"""GraphitiClient construction from settings.

Part of menhir.infrastructure.graphiti_client; re-exported by that facade.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import os
from graphiti_core.llm_client import LLMRuntime, LLMTransport
from menhir.config import MemorySettings
from menhir.config.settings_model import parse_extra_body
from menhir.infrastructure.embedding_cache import get_embedding_cache
from menhir.infrastructure.embedding_dimensions import (
    expected_graphiti_embedding_dimension,
)
from menhir.infrastructure.graphiti_edge_invalidation import (
    guarded_preserved_edge_attributes_kwargs,
    invalidation_hook_kwargs,
)
from menhir.infrastructure.fact_ended_by import ended_by_preserved_kwargs
from menhir.infrastructure.graphiti_disabled_clients import (
    DISABLED_LLM_MODEL,
    DisabledCrossEncoder,
    DisabledLLMClient,
)
from menhir.infrastructure.graphiti_extraction_policy import MenhirExtractionHook
from menhir.infrastructure.graphiti_llm_adapter import (
    MenhirOpenAIGenericClient,
    _ProviderExtrasAsyncClient,
    build_menhir_request_guard,
)
from menhir.infrastructure.model_profiles import resolve_model_profile
from menhir.infrastructure.openai_calls import ResilientChatClient
from menhir.infrastructure.graphiti_resolution_policy import (
    MenhirCandidateFilterHook,
    MenhirIdentityGateHook,
    MenhirNodePreResolutionHook,
    install_entity_record_group_id_resolver,
)
from menhir.infrastructure.observability import build_async_openai_client
from menhir.infrastructure.providers import ProviderConfig
from menhir.infrastructure.graphiti_client_breakers import (
    BreakerGuardedEmbedder,
    BreakerGuardedCrossEncoder,
)
from menhir.infrastructure.graphiti_client_core import (
    logger,
    Graphiti,
    OpenAIRerankerClient,
    OpenAIEmbedder,
    OpenAIEmbedderConfig,
    LLMConfig,
    _GRAPHITI_IMPORT_ERROR,
    require_graphiti_fork_hooks,
    edge_expiry_hook_kwargs,
    preserved_edge_attributes_kwargs,
)

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend
    from menhir.infrastructure.graphiti_client import GraphitiClient


def _ended_by_kwargs(settings: Any, base: dict[str, Any]) -> dict[str, Any]:
    """``base`` plus the ended-by property names when MENHIR_FACT_ENDED_BY is on, else ``base``.

    Switching it off after use drops the stored names from a fact when that fact is restated.
    """
    if str(getattr(settings, "fact_ended_by_mode", "off")).strip().lower() != "on":
        return base
    return ended_by_preserved_kwargs(base)


class ConstructionMixin:
    """GraphitiClient construction from settings."""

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
        graph_driver: object | None = None,
        graph_driver_factory: Callable[[], Any] | None = None,
        graph_backend: GraphBackend | None = None,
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
                prompt_caching=True,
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
        # Identity match (MENHIR_IDENTITY_MATCH) needs a named graph backend to read candidate
        # evidence at resolution time. The driver factory is a bound ``GraphBackend`` method
        # (``backend.build_graphiti_driver``), so its ``__self__`` is that backend; prefer an
        # explicit ``graph_backend`` when the caller supplies one.
        if graph_backend is None:
            graph_backend = getattr(graph_driver_factory, "__self__", None)
        anchored_time_expiry = bool(settings.anchored_time_resolver_enabled)
        # CF-272: the graphiti fork sends PostHog telemetry per Graphiti() unless this is falsey; set after every .env loader.
        os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")
        require_graphiti_fork_hooks(Graphiti)
        # Graphiti 1.0.1 builds a default OpenAI model and reranker (API key, HTTP client) when
        # these are missing or falsy, so a disabled collaborator gets an inert, truthy stand-in.
        if llm_client is not None:
            runtime_model = llm_provider.chat_model
            llm_transport = LLMTransport(llm_client, models=[runtime_model])
        else:
            runtime_model = DISABLED_LLM_MODEL
            llm_transport = LLMTransport(DisabledLLMClient(), models=[runtime_model])
        native = Graphiti(
            graph_driver=graph_driver,
            llm_runtime=LLMRuntime(model=llm_transport.model(runtime_model)),
            embedder=BreakerGuardedEmbedder(embedder, cache=_embed_cache),
            cross_encoder=(
                BreakerGuardedCrossEncoder(cross_encoder)
                if cross_encoder is not None
                else DisabledCrossEncoder()
            ),
            batch_edge_dedupe=True,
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
            **_ended_by_kwargs(
                settings,
                guarded_preserved_edge_attributes_kwargs(
                    preserved_edge_attributes_kwargs(
                        anchored_time is not None, anchored_time_expiry, Graphiti
                    )
                ),
            ),
        )
        # Fail closed: mention surfaces trace seam is not supported under concurrent ingestion.
        if str(settings.entity_mention_surfaces_mode).strip().lower() == "on":
            if getattr(native, "concurrent_ingestion", None) is not None:
                raise ValueError(
                    "MENHIR_ENTITY_MENTION_SURFACES=on is incompatible with concurrent_ingestion; "
                    "the fork rejects trace seams under concurrent ingestion."
                )
        return cls(
            client=native,
            llm_base_url=llama_base_url,
            embed_base_url=embed_base_url,
            reranker_base_url=reranker_base_url,
            llm_provider_kind=llm_provider.kind.value,
            embed_provider_kind=embed_provider.kind.value,
            reranker_provider_kind=reranker_provider.kind.value,
            entity_types_mode=settings.entity_types_mode,
            entity_mention_surfaces_mode=settings.entity_mention_surfaces_mode,
            identity_match_mode=getattr(settings, "identity_match_mode", "off"),
            fact_ended_by_mode=settings.fact_ended_by_mode,
            graph_backend=graph_backend,
            llm_client_ref=llm_client,
            embedder_ref=embedder,
            reranker_ref=cross_encoder,
            embedding_cache=_embed_cache,
        )
