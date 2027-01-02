"""Bootstrap helpers for connecting services and services assembly."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from menhir.config import MemorySettings
from menhir.config.authority_gates import scalar_history_recall_effective, scalar_view_authority_effective
from menhir.config.feature_flags import (
    warn_removed_surfaces_enabled,
    warn_retired_settings_set_false,
)
from menhir.config.result_settings import result_settings_sha256
from menhir.core.runtime_preflight import RuntimeCapabilities
from menhir.extensions import RuntimeExtensions, resolve_graph_extensions
from menhir.infrastructure import GraphitiClient, LLMAdapter, MemoryGraphAdapter
from menhir.infrastructure.embedding_dimensions import expected_graphiti_embedding_dimension
from menhir.infrastructure.graph_backend import (
    GraphBackend,
    GraphOperationNotImplemented,
    build_graph_backend,
    open_graph_store,
    release_graph_store,
    runtime_graph_backend,
)
from menhir.infrastructure.view_embedder import view_embedder_version
from menhir.services import CandidateService, ContextBuilderService, IngestService, RecallService, ScoringService, LifecycleService
from menhir.services.projection_reconciliation import ProjectionWorkerRegistration

logger = logging.getLogger(__name__)


class UnavailableGraphitiClient:
    """Sentinel collaborator that reports Graphiti-backed features as unavailable."""

    #: Distinguishes this sentinel from a real client without an isinstance import
    #: at every call site. A real GraphitiClient does not set this, so
    #: ``getattr(client, "available", True)`` is True only for real clients.
    available = False

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.llm_client_ref = None
        self.embedder_ref = None
        self.reranker_ref = None

    def _raise(self) -> RuntimeError:
        raise RuntimeError(self.reason)

    async def build_indices_and_constraints(
        self, *, force: bool = False, timeout: int = 15  # noqa: ASYNC109 -- client API
    ) -> None:
        self._raise()

    async def add_episode(self, **kwargs: Any) -> Any:
        self._raise()

    async def search(self, query: str, **kwargs: Any) -> Any:
        self._raise()

    async def search_scored(
        self,
        query: str,
        *,
        num_results: int = 50,
        group_ids: list[str] | None = None,
    ) -> list[tuple[str, str, float]]:
        self._raise()

    async def embed_query(self, query: str) -> list[float]:
        self._raise()

    async def count_similar_by_cosine(
        self,
        query: str,
        *,
        exclude_uuid: str,
        min_cosine: float,
        limit: int = 50,
        group_ids: list[str] | None = None,
    ) -> int:
        self._raise()

    def circuit_breaker_snapshots(self) -> dict[str, dict[str, Any]]:
        return {
            "llm": {"state": "unavailable", "failures": 0},
            "embed": {"state": "unavailable", "failures": 0},
            "reranker": {"state": "unavailable", "failures": 0},
        }

    def embedding_cache_stats(self) -> dict[str, int]:
        return {"hits": 0, "misses": 0, "size": 0}

    async def close(self) -> None:
        return None


class UnavailableLLMAdapter:
    """Sentinel LLM collaborator for degraded startup."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        self.base_url = ""
        self.api_key = ""
        self.chat_model = ""
        self.embed_model = ""
        self.backend = None

    def _raise(self) -> RuntimeError:
        raise RuntimeError(self.reason)

    def chat_model_name(self) -> str:
        return ""

    def embed_model_name(self) -> str:
        return ""

    async def compress_content(self, content: str) -> str | None:
        self._raise()

    async def merge_content(self, existing_content: str, new_context: str) -> str | None:
        self._raise()

    async def confirm_contradiction(
        self,
        *,
        name_a: str,
        content_a: str,
        name_b: str,
        content_b: str,
    ) -> bool | None:
        self._raise()

    async def repair_edge_facts(
        self,
        episode_content: str,
        edges: list[dict[str, str]],
    ) -> list[str | None]:
        self._raise()


@dataclass
class BuildArtifacts:
    """Container for assembled runtime collaborators."""

    settings: MemorySettings
    capabilities: RuntimeCapabilities | None
    neo4j: Any
    graphiti_client: GraphitiClient | UnavailableGraphitiClient
    llm: LLMAdapter | UnavailableLLMAdapter
    graph_adapter: MemoryGraphAdapter
    ingest_service: IngestService
    recall_service: RecallService
    scoring_service: ScoringService
    lifecycle_service: LifecycleService
    context_builder: ContextBuilderService
    candidate_service: CandidateService
    projection_registrations: tuple[ProjectionWorkerRegistration, ...] = ()


def build_graph_adapter(
    neo4j: Any,
    settings: MemorySettings,
    *,
    extensions: RuntimeExtensions | None = None,
    embedding_dimensions: int | None = None,
) -> MemoryGraphAdapter:
    registry = resolve_graph_extensions(extensions, bind=True)
    return MemoryGraphAdapter(
        neo4j=neo4j,
        counting_enabled=bool(
            getattr(settings, "personal_memory_counting_enabled", False)
            and getattr(settings, "personal_memory_scalar_state_enabled", False)
        ),
        scalar_history_enabled=scalar_history_recall_effective(settings),
        **({"embedding_dimensions": embedding_dimensions} if embedding_dimensions is not None else {}),
        **({"extensions": registry} if registry else {}),
    )


def build_memory_services(
    settings: MemorySettings | None = None,
    *,
    capabilities: RuntimeCapabilities | None = None,
    read_only: bool = False,
    require_scheduler_lease: bool = False,
    projection_registrations: tuple[ProjectionWorkerRegistration, ...] = (),
    extensions: RuntimeExtensions | None = None,
    graph_repository: Any = None,
    _partial_resources: dict[str, Any] | None = None,
    preload_rerank: bool = True,
) -> BuildArtifacts:
    """Build collaborators for the v1 memory pipeline.

    ``preload_rerank=False`` skips the synchronous rerank model load (it hashes ~90 MB and builds an
    ONNX session); async callers then run ``preload_for_settings`` in a worker thread themselves.

    Optional ``graph_repository`` injection is an unreleased integration seam. The caller owns an
    injected Lite repository and must close its Graphiti client first.
    """
    proposed = resolve_graph_extensions(extensions)
    if proposed and projection_registrations:
        raise ValueError("supply runtime extensions or direct worker registrations")
    if read_only and (proposed or projection_registrations):
        raise ValueError("projection workers require a writable runtime")
    settings = settings or MemorySettings.from_env()
    warn_retired_settings_set_false()
    warn_removed_surfaces_enabled()
    extensions = resolve_graph_extensions(extensions, bind=True)
    if extensions:
        if projection_registrations:
            raise ValueError("supply runtime extensions or direct worker registrations")
        projection_registrations = extensions.projection_workers()
    if read_only and projection_registrations:
        raise ValueError("projection workers require a writable runtime")
    owns_store = graph_repository is None
    graph_store = graph_repository if graph_repository is not None else open_graph_store(settings)
    if _partial_resources is not None and owns_store:
        _partial_resources["neo4j"] = graph_store
    graphiti_client: GraphitiClient | UnavailableGraphitiClient | None = None
    try:
        backend = build_graph_backend(graph_store)
        if _partial_resources is not None and owns_store:
            _partial_resources["graph_adapter"] = type("_PartialAdapter", (), {"backend": backend})()
        graphiti_reason = "Graphiti-backed features are unavailable in the current startup mode."
        llm_reason = "LLM-backed features are unavailable in the current startup mode."
        llm: LLMAdapter | UnavailableLLMAdapter
        if capabilities is None or capabilities.reads_ready:
            try:
                graphiti_client = GraphitiClient.from_settings_with_capabilities(
                    settings,
                    llm_enabled=(capabilities.llm_ready if capabilities is not None else True),
                    reranker_enabled=(capabilities.reranker_ready if capabilities is not None else True),
                    graph_driver_factory=backend.build_graphiti_driver,
                    graph_backend=backend,
                )
            except GraphOperationNotImplemented:
                raise
            except Exception as exc:
                if graph_repository is not None:
                    # An injected backend must not silently lose its matching policy/Graphiti client.
                    # Its caller owns cleanup if assembly fails before BuildArtifacts is returned.
                    raise
                import logging
                logging.getLogger(__name__).warning("Graphiti client creation failed, degrading: %s", exc)
                graphiti_client = UnavailableGraphitiClient(f"{graphiti_reason} ({exc})")
        else:
            graphiti_client = UnavailableGraphitiClient(graphiti_reason)
        if _partial_resources is not None and owns_store:
            _partial_resources["graphiti_client"] = graphiti_client
        if capabilities is None or capabilities.llm_ready:
            try:
                llm = LLMAdapter.from_settings(settings)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("LLM adapter creation failed, degrading: %s", exc)
                llm = UnavailableLLMAdapter(f"{llm_reason} ({exc})")
        else:
            llm = UnavailableLLMAdapter(llm_reason)
        graph_adapter = build_graph_adapter(
            backend,
            settings,
            embedding_dimensions=expected_graphiti_embedding_dimension(settings),
            extensions=extensions,
        )
        scoring_service = ScoringService()
        lifecycle_service = LifecycleService(
            graph_adapter=graph_adapter,
            graphiti_client=graphiti_client,
            llm=llm,
            settings=settings,
        )
        ingest_service = IngestService(
            graphiti_client=graphiti_client,
            graph_adapter=graph_adapter,
            llm=llm,
            lifecycle_service=lifecycle_service,
            require_scheduler_lease=require_scheduler_lease,
        )
        ingest_service.configure(
            graphiti_add_episode_timeout_s=float(settings.graphiti_add_episode_timeout_seconds),
            graphiti_episode_max_estimated_tokens=int(settings.graphiti_episode_max_estimated_tokens),
            canonical_self_binding_mode=str(getattr(settings, "canonical_self_binding_mode", "off")),
            inferred_self_mode=str(getattr(settings, "inferred_self_mode", "enforce")),
            max_llm_calls_per_session_window=settings.max_llm_calls_per_session_window,
            llm_session_window_seconds=settings.llm_session_window_seconds,
            max_llm_calls_per_enrichment_job=settings.max_llm_calls_per_enrichment_job,
            ingest_concurrency=settings.ingest_concurrency,
            record_detailed_revisions=settings.record_detailed_revisions,
            graphiti_replay_capture=bool(getattr(settings, "graphiti_replay_capture", False)),
            result_settings_sha256=result_settings_sha256(settings),
            enrichment_enabled=(capabilities.enrichment_ready if capabilities is not None else True),
            enrichment_disabled_reason=(
                "Graphiti/LLM enrichment is unavailable in the current startup mode."
                if capabilities is not None and not capabilities.enrichment_ready
                else ""
            ),
        )
        # Fails startup when a rerank model dir is set but cannot load (files, digest, runtime, CUDA).
        # With no model dir, core/runtime.py starts the pinned background fetch.
        from menhir.services.cross_encoder_rerank import preload_for_settings

        if preload_rerank:
            preload_for_settings(settings)
        recall_service = RecallService(
            graphiti_client=graphiti_client,
            graph_adapter=graph_adapter,
            scoring_service=scoring_service,
            # Pending-episode polling through ingest_service is read-only and remains
            # available; never hand recall a lifecycle writer in candidate-readonly mode.
            ingest_service=ingest_service,
            lifecycle_service=None if read_only else lifecycle_service,
            scalar_view_authority_enabled=scalar_view_authority_effective(settings),
            entity_profile_recall_enabled=bool(
                getattr(settings, "entity_profile_recall_enabled", False)
            ),
            scalar_history_enabled=scalar_history_recall_effective(settings),
            inferred_self_mode=str(getattr(settings, "inferred_self_mode", "enforce")),
            counting_enabled=bool(
                settings.personal_memory_counting_enabled
                and settings.personal_memory_scalar_state_enabled
            ),
            read_only=read_only,
            # Off means no model dir: tunings that default the rerank on (Lab, view-entropy) stay off.
            rerank_model_dir=(settings.recall_rerank_model_dir or "").strip() if settings.recall_rerank_enabled else "",
            rerank_device=settings.recall_rerank_device,
        )
        context_builder = ContextBuilderService(
            recall_service=recall_service,
            graph_adapter=graph_adapter,
            retrieval_tuning=settings.retrieval_tuning(),
            source_memory_limit=getattr(settings, "frontier_source_memory_limit", None),
        )
        candidate_service = CandidateService(
            graph_adapter=graph_adapter,
            lifecycle_service=lifecycle_service,
            ingest_service=ingest_service,
            assertion_embed_version=view_embedder_version(settings),
        )
        return BuildArtifacts(
            settings=settings,
            capabilities=capabilities,
            neo4j=graph_store,
            graphiti_client=graphiti_client,
            llm=llm,
            graph_adapter=graph_adapter,
            ingest_service=ingest_service,
            recall_service=recall_service,
            scoring_service=scoring_service,
            lifecycle_service=lifecycle_service,
            context_builder=context_builder,
            candidate_service=candidate_service,
            projection_registrations=tuple(projection_registrations),
        )
    except BaseException:
        # When an async caller passes `_partial_resources`, it owns awaiting `_cleanup_built_artifacts`
        # on the running event loop so async Graphiti cleanup is never discarded.
        if owns_store and _partial_resources is None:
            close_graphiti = getattr(graphiti_client, "close", None)
            if callable(close_graphiti):
                try:
                    import asyncio

                    res = close_graphiti()
                    if asyncio.iscoroutine(res):
                        asyncio.run(res)
                except Exception:
                    pass
            close_store = getattr(graph_store, "close", None)
            if callable(close_store):
                try:
                    release_graph_store(graph_store)
                except Exception:
                    logger.warning("Failed to release graph store after startup failure", exc_info=True)
        raise


async def _duplicate_values_suffix(graph_adapter: Any) -> str:
    """Name the constraints blocked by duplicate values (#742). Diagnostic only: a failure here
    must never replace the refusal it decorates."""
    probe = getattr(graph_adapter, "phase_one_constraint_duplicates", None)
    if probe is None:
        return ""
    try:
        counts = await asyncio.to_thread(probe)
    except Exception as exc:  # noqa: BLE001 - diagnostic must not mask the refusal
        return f" Duplicate-value check failed: {type(exc).__name__}."
    if not counts:
        return ""
    detail = ", ".join(f"{name}={count}" for name, count in sorted(counts.items()))
    return f" Duplicate values block uniqueness constraints (values held by more than one node): {detail}."


def _clear_old_repair_receipts(backend: GraphBackend) -> None:
    """Clear erased names older versions left on View repair receipts (#895).

    A failure is logged and does not stop startup; the next start tries again.
    """
    import logging

    log = logging.getLogger(__name__)
    try:
        cleared = backend.clear_old_repair_receipts()
    except GraphOperationNotImplemented:
        raise
    except Exception as exc:  # noqa: BLE001 - old leftovers must not keep the server down
        log.warning("Clearing old View repair receipts failed, continuing: %s", type(exc).__name__)
        return
    if cleared:
        log.info("Cleared old names or errors from %d View repair receipt(s)", cleared)


async def prepare_memory_runtime(
    artifacts: BuildArtifacts,
    *,
    force_graphiti: bool = False,
    sync_edge_counts: bool = True,
    schema_only: bool = False,
) -> dict[str, object]:
    """Prepare Graphiti and policy schema prerequisites before runtime ingestion.

    ``schema_only=True`` skips maintenance data writes for offline replay and migration.
    Recounting edge properties or sweeping reserved twins can change the candidates a resumed
    run sees (#469). ``sync_edge_counts=False`` skips just the edge-count recount.
    """

    graphiti_ready = bool(getattr(artifacts.capabilities, "graphiti_ready", True))
    # Only build Graphiti indices when the graphiti client is actually usable.
    # ``graphiti_ready`` is derived from Neo4j + embedder, but the client is a
    # sentinel (Unavailable) when the LLM is not ready — calling build on it
    # raises. Gating on the client's own availability lets the server start
    # against Neo4j alone (graph adapter works; Graphiti features degrade)
    # instead of crashing. When a real client is present this is unchanged.
    graphiti_client_available = getattr(artifacts.graphiti_client, "available", True)
    # One decision, used twice: whether Graphiti's index build runs AND whether its indexes are
    # then required. Deriving the requirement from anything else is how the degraded path came to
    # demand indexes whose only creator had just been skipped -- so the server refused to start
    # in exactly the configuration this branch exists to support.
    graphiti_in_play = bool(graphiti_ready and graphiti_client_available)
    if graphiti_in_play:
        await artifacts.graphiti_client.build_indices_and_constraints(force=force_graphiti)
    else:
        # A client that failed to build can leave its FalkorDB driver still sending index commands.
        backend = runtime_graph_backend(artifacts)
        if backend is not None:
            await backend.graphiti_schema_settled()
    # Every start, not inside the bootstrap below: that is skipped on any install whose required
    # set is online, so a drop placed there never reaches an existing graph.
    retired_index_failures = await asyncio.to_thread(artifacts.graph_adapter.retire_obsolete_indexes)
    if retired_index_failures:
        import logging
        logging.getLogger(__name__).warning(
            "Dropping retired indexes failed, continuing: %s", "; ".join(retired_index_failures)
        )
    # #574: also every start. Not part of schema readiness: a populating index must not block
    # writers, and searches scan until it is ONLINE.
    vector_indexes = await asyncio.to_thread(artifacts.graph_adapter.ensure_vector_indexes)
    schema_options = {"schema_only": True} if schema_only else {}
    schema_ready = await asyncio.to_thread(
        artifacts.graph_adapter.phase_one_schema_ready, require_graphiti=graphiti_in_play, **schema_options
    )

    if schema_ready:
        schema = {
            "status": "ok",
            "queries_executed": 0,
            "failures": [],
            "skipped": True,
        }
    else:
        # These adapter calls are synchronous and can block the event loop on startup.
        bootstrap_result = await asyncio.to_thread(
            artifacts.graph_adapter.bootstrap_phase_one, require_graphiti=graphiti_in_play, **schema_options
        )
        # Bootstrap success means only that every DDL statement returned without raising. It is
        # not proof that the required schema exists: Neo4j's IF NOT EXISTS can no-op when a
        # same-named ordinary index or wrong-shaped constraint occupies the name. Re-read the
        # exact semantic contract after the repair attempt and fail before any writer starts.
        schema_ready = await asyncio.to_thread(
            artifacts.graph_adapter.phase_one_schema_ready, require_graphiti=graphiti_in_play, **schema_options
        )
        if not schema_ready:
            failure_detail = "; ".join(str(item) for item in bootstrap_result.failures)
            suffix = f" Bootstrap failures: {failure_detail}" if failure_detail else ""
            suffix += await _duplicate_values_suffix(artifacts.graph_adapter)
            raise RuntimeError(
                "Phase-one schema remains absent or wrong-shaped after bootstrap; refusing "
                f"writer startup.{suffix}"
            )
        schema = {
            "status": "ok",
            "queries_executed": bootstrap_result.queries_executed,
            "failures": bootstrap_result.failures,
            "skipped": False,
        }

    # #603: every start, and before any writer: the fence writers' MERGE is only atomic against
    # concurrent first writers once the uniqueness constraint exists. Raises if it can't.
    evidence_lifecycle_schema = await asyncio.to_thread(
        artifacts.graph_adapter.ensure_evidence_lifecycle_schema
    )
    backend = runtime_graph_backend(artifacts)
    if backend is not None and not schema_only:
        await asyncio.to_thread(backend.prepare_runtime)
        await asyncio.to_thread(_clear_old_repair_receipts, backend)

    # Edge counts feed decay-protection thresholds; they are not required to serve
    # reads. This is a full-graph recount in one transaction, so any single damaged
    # record (e.g. a corrupt property chain) fails the whole statement. Let the
    # server start with stale counts rather than refusing to boot, matching the
    # Graphiti/LLM degradation above.
    try:
        edge_count_sync = (
            await asyncio.to_thread(artifacts.graph_adapter.sync_edge_counts)
            if sync_edge_counts and not schema_only else 0
        )
        edge_count_sync_error = None
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Edge count sync failed, degrading: %s", exc)
        edge_count_sync = 0
        edge_count_sync_error = str(exc)
    return {
        # CF-141: reports the SAME decision as the gate. It previously read
        # `"ok" if graphiti_ready else "skipped"`, so an Unavailable client -- indices not
        # built -- still reported "ok", and the repair was to repeat both conjuncts here.
        # Repeating them was still two expressions that had to be kept in agreement by hand;
        # now the build gate, both readiness calls and this status all read one flag, so
        # disagreement is unrepresentable rather than merely currently-absent.
        "graphiti": "ok" if graphiti_in_play else "skipped",
        "schema": schema,
        "retired_index_failures": retired_index_failures,
        "vector_indexes": vector_indexes,
        "evidence_lifecycle_schema": evidence_lifecycle_schema,
        "edge_count_sync": edge_count_sync,
        "edge_count_sync_error": edge_count_sync_error,
    }
