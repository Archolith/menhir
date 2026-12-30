"""Lightweight service builder for read-only hook operations."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from menhir.config import MemorySettings
from menhir.config.authority_gates import scalar_history_recall_effective, scalar_view_authority_effective
from menhir.infrastructure.graph_backend import (
    acquire_graph_store_ownership,
    build_graph_backend,
    open_graph_store,
    release_graph_store,
    runtime_graph_backend,
    selected_graph_backend,
)

if TYPE_CHECKING:
    from menhir.extensions import RuntimeExtensions
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

logger = logging.getLogger(__name__)

# Half of hook.CONTEXT_TIMEOUT_S (8 s): the rest is left for graph search and formatting.
HOOK_RERANK_TIMEOUT_S = 4.0


@dataclass
class HookServices:
    """Services available to the hook CLI.

    ``graph_adapter`` is always populated (fast path — Neo4j only).
    ``context_builder`` is ``None`` when the Graphiti stack is unavailable.
    """

    settings: MemorySettings
    neo4j: Any
    graph_adapter: Any  # MemoryGraphAdapter or online BackendContextBuilder
    context_builder: object | None  # ContextBuilderService or BackendContextBuilder or None

    def close(self) -> None:
        backend = runtime_graph_backend(self)
        if backend is not None:
            try:
                backend.close()
            except Exception:
                logger.warning("menhir hook: graph store close failed", exc_info=True)


def _release_unowned_store(store: object) -> None:
    """Close a store whose owner was never built; a release failure must not mask the error."""
    try:
        release_graph_store(store)
    except Exception:
        logger.debug("menhir hook: graph store release failed", exc_info=True)


def build_hook_services(
    settings: MemorySettings | None = None, *, extensions: RuntimeExtensions | None = None,
) -> HookServices:
    """Build minimal services for the hook CLI.

    Fast path (always): Neo4j → MemoryGraphAdapter
    Full path (best-effort): + GraphitiClient → RecallService → ContextBuilderService
    """
    from menhir.core.bootstrap import build_graph_adapter, resolve_graph_extensions

    registry = resolve_graph_extensions(extensions)
    settings = settings or MemorySettings.from_env()
    backend_url = (settings.backend_url or "").strip().rstrip("/")

    # Embedded FalkorDBLite enforces exclusive single-process ownership of the .rdb file.
    # When a Menhir server is configured (MENHIR_BACKEND_URL), hooks must act as an online HTTP
    # client against the owning runtime rather than opening a second embedded server.
    if selected_graph_backend(settings) == "falkor" and backend_url:
        from menhir.cli._backend_context import BackendContextBuilder

        client = BackendContextBuilder(
            backend_url, api_key=settings.api_key, client_name=settings.mcp_client_name
        )
        return HookServices(
            settings=settings,
            neo4j=None,
            graph_adapter=client,
            context_builder=client,
        )

    from menhir.infrastructure.graph_backend import is_store_busy_error

    neo4j: Any = None
    try:
        neo4j = open_graph_store(settings)
        if selected_graph_backend(settings) == "falkor":
            # Acquire exclusive embedded ownership eagerly so a running server triggers
            # FalkorStoreBusy here with an actionable MENHIR_BACKEND_URL diagnostic.
            acquire_graph_store_ownership(neo4j)
        graph_adapter = build_graph_adapter(neo4j, settings, extensions=registry)
    except Exception as exc:
        # An opened store without a built owner would leak the db (and its file lock).
        if neo4j is not None:
            _release_unowned_store(neo4j)
        if selected_graph_backend(settings) == "falkor" and is_store_busy_error(exc):
            raise RuntimeError(
                "Embedded FalkorDBLite store is exclusively owned by a running Menhir server. "
                "Set MENHIR_BACKEND_URL (e.g. http://127.0.0.1:8765) so CLI hooks route through "
                "the owning runtime, or stop the server for offline direct access."
            ) from exc
        raise

    # Attempt full path for context recall.
    # Always prefer the direct Graphiti path — the hook is designed to bypass HTTP.
    # Fall back to BackendContextBuilder only if Graphiti is unavailable and a backend URL is configured.
    context_builder = None
    try:
        from menhir.infrastructure.graphiti_client import GraphitiClient
        from menhir.services.context_builder import ContextBuilderService
        from menhir.services.cross_encoder_rerank import cached_model_dir_for_settings, configure_threads
        from menhir.services.recall_service import RecallService
        from menhir.services.scoring_service import ScoringService

        configure_threads(int(getattr(settings, "recall_rerank_threads", 0) or 0))
        backend = build_graph_backend(neo4j)
        graphiti_client = GraphitiClient.from_settings_with_capabilities(
            settings,
            graph_driver_factory=backend.build_graphiti_driver,
            graph_backend=backend,
        )
        scoring_service = ScoringService()
        recall_service = RecallService(
            graphiti_client=graphiti_client,
            graph_adapter=graph_adapter,
            scoring_service=scoring_service,
            ingest_service=None,
            lifecycle_service=None,
            read_only=True,
            scalar_view_authority_enabled=scalar_view_authority_effective(settings),
            scalar_history_enabled=scalar_history_recall_effective(settings),
            # Same tier view as the backend's recall (core/bootstrap.py), so hook context agrees.
            inferred_self_mode=str(getattr(settings, "inferred_self_mode", "enforce")),
            counting_enabled=graph_adapter.counting_enabled,
            # No preload or download: a hook uses the explicit or already cached model, else
            # keeps the floor.
            rerank_model_dir=cached_model_dir_for_settings(settings),
            rerank_device=str(getattr(settings, "recall_rerank_device", "auto")),
            # A cold CPU rerank (model load + 50 pairs) can eat the hook's 8 s context budget and
            # drop all context; bounded here it degrades to the unreranked floor instead.
            rerank_timeout_s=HOOK_RERANK_TIMEOUT_S,
        )
        context_builder = ContextBuilderService(
            recall_service=recall_service,
            graph_adapter=graph_adapter,
            retrieval_tuning=settings.retrieval_tuning(),
            source_memory_limit=getattr(settings, "frontier_source_memory_limit", None),
        )
    except Exception:
        logger.debug("Direct recall path unavailable, trying backend", exc_info=True)
        backend_url = (settings.backend_url or "").strip().rstrip("/")
        if backend_url:
            try:
                from menhir.cli._backend_context import BackendContextBuilder

                context_builder = BackendContextBuilder(
                    backend_url, api_key=settings.api_key, client_name=settings.mcp_client_name
                )
            except Exception:
                logger.debug("Backend context builder also unavailable", exc_info=True)
        if context_builder is None:
            print("menhir hook: full recall unavailable, flagged-only mode", file=sys.stderr)

    return HookServices(
        settings=settings,
        neo4j=neo4j,
        graph_adapter=graph_adapter,
        context_builder=context_builder,
    )
