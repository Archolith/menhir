"""Read-only extraction harness experiments for the Extraction Lab.

Phase 0 (instrumentation): Replicate production extraction pipeline in a testable,
multi-arm format to measure prompt/schema effects on entity extraction recall/precision.

Fidelity contract: identical to production extraction except for the one tuning knob
under test (prompt_variant, model, or context_episode_count). See
.agent/archive/plans/menhir-belief-supersession-code-mapped-plan.md phase-0 spec for details.
"""

from __future__ import annotations

import asyncio
import logging
from time import perf_counter

from menhir.infrastructure.graph_backend import (
    GraphBackend, GraphOperationNotImplemented, build_graph_backend, open_graph_store,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from graphiti_core.graphiti_types import GraphitiClients
    from graphiti_core.llm_client import LLMPromptOverrides

from menhir.explorer.extraction_lab_models import (  # noqa: F401
    PROMPT_VARIANTS,
    EpisodeFixture,
    ExtractionGoldScore,
    ExtractionLabArm,
    ExtractionLabArmResult,
    ExtractionLabRequest,
    ExtractionLabRunPayload,
    ExtractionLabTuning,
    ExtractionResult,
    GoldExtraction,
)
from menhir.explorer.extraction_lab_prompts import (  # noqa: F401
    _CURRENT_MESSAGE_CLOSE_MARKER,
    _MINIMAL_RECALL_PATCH_REPLACEMENT,
    _VARIANT_APPEND_SECTIONS,
    _WHEN_IN_DOUBT_SENTENCE,
    _extraction_prompt_overrides,
    _known_entities_section,
    _retrieved_context_section,
)
from menhir.explorer.extraction_lab_scoring import (  # noqa: F401
    _FUZZY_MATCH_SYSTEM_PROMPT,
    _compute_set_metrics,
    _fuzzy_match_prompt,
    _fuzzy_matched_counts,
    _normalize_text,
    _parse_fuzzy_matches,
    _score_extraction,
    _scored_set_comparison,
    _text_matches,
)

logger = logging.getLogger(__name__)


def _arm_clients(
    clients: GraphitiClients,
    tuning: ExtractionLabTuning,
    prompt_overrides: LLMPromptOverrides | None,
) -> GraphitiClients:
    """Per-arm copy of production's ``GraphitiClients`` (graphiti-core 1.0.1).

    Every request takes its model, max_tokens and prompt builders from
    ``clients.llm_runtime``, so the arm's model and prompt override live on a fresh
    ``LLMRuntime`` over the same model client; nothing global is shared between arms.
    The production transport declares only the configured model, hence a new transport
    that also declares the arm's model.

    Temperature is read by the generic client at request time, so it is set on the
    client, which ``GraphitiClient.from_settings`` built for this arm alone.
    ``client.config.model`` is kept in step for code that reads it.
    """
    from graphiti_core.llm_client import LLMRuntime, LLMTransport

    base_model = clients.llm_runtime.model
    client = base_model.transport.client
    client.temperature = tuning.temperature
    model_id = tuning.model or base_model.id
    client.config.model = model_id
    transport = LLMTransport(client, models=[model_id])
    runtime = LLMRuntime(
        transport.model(model_id, max_tokens=base_model.max_tokens),
        prompt_overrides=prompt_overrides,
    )
    return clients.model_copy(update={"llm_runtime": runtime})


async def _run_extraction_arm(
    arm: ExtractionLabArm,
    request: ExtractionLabRequest,
    *,
    llm_backend: object | None = None,
    graph_backend: GraphBackend | None = None,
) -> ExtractionLabArmResult:
    """Run a single extraction arm: build the arm's clients, extract, score."""
    started = perf_counter()
    graphiti_client = None

    try:
        from menhir.config import MemorySettings
        from menhir.infrastructure.graphiti_client import GraphitiClient
        from graphiti_core.nodes import EpisodicNode, EpisodeType
        from graphiti_core.utils.datetime_utils import utc_now
        from graphiti_core.utils.maintenance.node_operations import (
            extract_nodes,
            resolve_extracted_nodes,
        )
        from graphiti_core.edge_expiry import edge_expiry_kwargs
        from graphiti_core.edge_invalidation import edge_invalidation_kwargs
        from graphiti_core.utils.maintenance.edge_operations import (
            extract_edges,
            preserved_attributes_kwargs,
            resolve_extracted_edges,
        )
        from graphiti_core.utils.bulk_utils import resolve_edge_pointers
        from graphiti_core.utils.maintenance.dedup_helpers import normalize_string_exact
        from graphiti_core.utils.maintenance.combined_extraction import (
            extract_nodes_and_edges as extract_combined,
        )

        # Build GraphitiClient via production path.
        # MemorySettings.from_env(), NOT the bare constructor -- every other call site
        # in the codebase uses .from_env() to actually read the runtime environment
        # (provider, API keys, Neo4j URI, model). The bare constructor silently ignores
        # the environment and falls back to dataclass defaults -- found the hard way
        # during Phase 1's first live run: env-var provider/model overrides were
        # silently no-ops and the harness tried to reach a Neo4j that was never
        # configured, exactly the kind of harness/production divergence the fidelity
        # contract exists to catch.
        # CF-107: `from_settings` reads settings and builds clients synchronously; keep it off
        # the shared event loop (up to 16 arms per request).
        settings = await asyncio.to_thread(MemorySettings.from_env)
        graphiti_client = await asyncio.to_thread(GraphitiClient.from_settings, settings)
        graphiti = graphiti_client.client

        # Phase 2: candidate lookup against the real backing namespace, independent of
        # context_episode_count. No-op (empty list) unless both the arm opts in AND the
        # request carries a real source_namespace -- synthetic fixtures correctly get no
        # signal here, matching _lookup_known_entities' documented fail-safe behavior.
        known_entities: list[str] = []
        if arm.tuning.forced_known_entities is not None:
            # Ablation override -- bypass the DB lookup entirely (see field docstring).
            known_entities = list(arm.tuning.forced_known_entities)
        elif arm.tuning.enable_candidate_lookup and request.source_namespace:
            known_entities = await _lookup_known_entities(
                graph_backend, request.source_namespace, request.current_message, settings=settings
            )

        # The arm's model, temperature and prompt override live on this arm's own clients
        # (see _arm_clients); model=None means "production's resolved default", per the
        # fidelity contract. A missing prompt marker raises ValueError inside the first
        # model request, which the except below reports as ok=False.
        clients = _arm_clients(
            graphiti_client.client.clients,
            arm.tuning,
            _extraction_prompt_overrides(
                arm.tuning.prompt_variant, known_entities, arm.tuning.retrieved_context
            ),
        )

        # Build isolated EpisodicNode for current message
        now = utc_now()
        current_episode = EpisodicNode(
            name="extraction-lab-test",
            group_id="extraction-lab",
            labels=[],
            source=EpisodeType.message,
            content=request.current_message,
            source_description="extraction_lab",
            created_at=now,
            valid_at=now,
        )

        # Build previous episodes list (respecting context_episode_count limit)
        previous_episodes = []
        for episode_fixture in request.previous_episodes[-arm.tuning.context_episode_count:]:
            prev_ep = EpisodicNode(
                name="extraction-lab-previous",
                group_id="extraction-lab",
                labels=[],
                source=EpisodeType.message,
                content=episode_fixture.text,
                source_description="extraction_lab",
                created_at=episode_fixture.created_at,
                valid_at=episode_fixture.created_at,
            )
            previous_episodes.append(prev_ep)

        # Step 1: extract nodes (and, for the fallback candidate, edges in the same
        # typed response). Graphiti 0.29 ships this combined path but does not use it
        # from single-episode add_episode even though its own docstring says it avoids
        # orphaned nodes by letting the model see the proposition and entities together.
        combined_edges = None
        if arm.tuning.prompt_variant == "combined_extraction":
            extracted_nodes, combined_edges, index_map = await extract_combined(
                clients, current_episode, previous_episodes
            )
        else:
            extracted_nodes, index_map = await extract_nodes(
                clients, current_episode, previous_episodes
            )

        # Step 2: resolve_extracted_nodes
        resolved_nodes, uuid_map, duplicates = await resolve_extracted_nodes(
            clients, extracted_nodes, current_episode, previous_episodes
        )

        # Step 3: extract_edges (1.0.1 returns (edges, endpoint nodes it had to create))
        edge_type_map = {("Entity", "Entity"): []}
        extracted_edges = combined_edges
        if extracted_edges is None:
            extracted_edges, materialized_nodes = await extract_edges(
                clients,
                current_episode,
                extracted_nodes,
                previous_episodes,
                edge_type_map,
                group_id="extraction-lab",
            )
            if materialized_nodes:
                # As add_episode does: this episode's nodes are not in the graph yet, so
                # match the endpoints extract_edges created against them by name first, and
                # resolve only the rest.
                by_name = {normalize_string_exact(n.name): n.uuid for n in resolved_nodes}
                known = set(by_name.values())
                unresolved = []
                for node in materialized_nodes:
                    same_name = by_name.get(normalize_string_exact(node.name))
                    if same_name is None:
                        unresolved.append(node)
                    else:
                        uuid_map = {**uuid_map, node.uuid: same_name}
                if unresolved:
                    extra_nodes, extra_map, _ = await resolve_extracted_nodes(
                        clients, unresolved, current_episode, previous_episodes
                    )
                    resolved_nodes = resolved_nodes + [
                        n for n in extra_nodes if n.uuid not in known
                    ]
                    uuid_map = {**uuid_map, **extra_map}

        # Step 4: resolve_extracted_edges
        edges = resolve_edge_pointers(extracted_edges, uuid_map)
        # #265: pass the production Graphiti's hooks the way add_episode does, so anchored-time
        # expiry, preserved attributes and edge dedupe batching behave here as at ingest.
        resolved_edges, invalidated_edges, new_edges = await resolve_extracted_edges(
            clients, edges, current_episode, resolved_nodes, {}, edge_type_map,
            **edge_expiry_kwargs(getattr(graphiti, "edge_expiry_hook", None)),
            **edge_invalidation_kwargs(getattr(graphiti, "edge_invalidation_hook", None)),
            **preserved_attributes_kwargs(
                getattr(graphiti, "preserved_edge_attributes", frozenset())
            ),
            **({"batch_edge_dedupe": True} if getattr(graphiti, "batch_edge_dedupe", False) else {}),
        )

        # Serialize results
        mentions = [
            {
                "text": node.name,
                "labels": node.labels or [],
                "uuid": str(node.uuid),
            }
            for node in resolved_nodes
        ]

        propositions = [
            {
                "fact": edge.fact,
                "source_uuid": str(edge.source_node_uuid),
                "target_uuid": str(edge.target_node_uuid),
                "uuid": str(edge.uuid),
            }
            for edge in (resolved_edges + new_edges)
        ]

        extraction = ExtractionResult(
            mentions=mentions,
            propositions=propositions,
        )

        # Score against gold
        gold_scores = await _score_extraction(extraction, request.gold, llm_backend=llm_backend)

        return ExtractionLabArmResult(
            id=arm.id,
            label=arm.label,
            ok=True,
            enabled=arm.enabled,
            elapsed_ms=round((perf_counter() - started) * 1000, 2),
            tuning=arm.tuning.model_dump(mode="json"),
            extraction=extraction,
            gold_scores=gold_scores,
            known_entities_used=known_entities,
        )

    except GraphOperationNotImplemented:
        raise
    except Exception as exc:
        return ExtractionLabArmResult(
            id=arm.id,
            label=arm.label,
            ok=False,
            enabled=arm.enabled,
            elapsed_ms=round((perf_counter() - started) * 1000, 2),
            tuning=arm.tuning.model_dump(mode="json"),
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        # Close the Graphiti client on every exit path (it was only closed on success).
        if graphiti_client is not None:
            try:
                await graphiti_client.client.close()
            except Exception:
                logger.warning("Extraction Lab: closing the Graphiti client failed", exc_info=True)




async def _lookup_known_entities(
    backend: GraphBackend | None,
    namespace: str | None,
    message: str,
    *,
    settings: object | None = None
) -> list[str]:
    """Suggest persistent names that occur literally in the input."""
    if not namespace or (backend is None and settings is None):
        return []

    def read_names() -> list[str]:
        if backend is not None:
            return backend.extraction_candidate_names(namespace)
        with open_graph_store(settings) as store:
            return build_graph_backend(store).extraction_candidate_names(namespace)

    try:
        names = await asyncio.to_thread(read_names)
    except GraphOperationNotImplemented:
        raise
    except Exception:
        logger.warning("Extraction Lab candidate lookup failed for namespace=%s", namespace, exc_info=True)
        return []

    message_lower = message.lower()
    matched: list[str] = []
    for record in names:
        name = record.strip()
        # Skip short/generic names (e.g. "user", "it") -- a 2-3 char substring match
        # against arbitrary message text is noise, not signal, and inflates the
        # unsupported_inference_rate without helping recall.
        if len(name) >= 3 and name.lower() in message_lower:
            matched.append(name)
    return matched




async def run_extraction_lab(
    request: ExtractionLabRequest,
    *,
    graph_backend: GraphBackend | None = None,
) -> ExtractionLabRunPayload:
    """Run all enabled extraction arms.

    Sequential, to keep the load on the provider and the per-arm timings simple. Arms no
    longer share prompt state: each arm gets its own clients, with its own model, prompt
    override and temperature (see _arm_clients), so concurrent arms are safe
    (test_cf88_prompt_patch_serialization.py runs two at once). It costs latency (arms x
    LLM call time instead of max(arms)), which is acceptable for a lab tool that is not on
    any user-facing request path.

    Builds one shared chat backend for gold-scoring's fuzzy-match tier (see
    _score_extraction), reused across every arm in this run rather than rebuilt per
    arm -- this is scoring infrastructure, not part of the per-arm extraction call, so
    it sits outside the fidelity contract entirely. Falls back to exact-match-only
    scoring (llm_backend=None) if the backend can't be built; never fatal.
    """
    enabled = [arm for arm in request.arms if arm.enabled]

    llm_backend: object | None = None
    try:
        from menhir.config import MemorySettings
        from menhir.infrastructure.providers import build_chat_backend

        llm_backend = build_chat_backend(MemorySettings.from_env())
    except Exception:
        logger.warning(
            "Extraction Lab: could not build a scoring LLM backend; "
            "falling back to exact-match-only gold scoring",
            exc_info=True,
        )

    arm_results = [
        await _run_extraction_arm(arm, request, llm_backend=llm_backend, graph_backend=graph_backend)
        for arm in enabled
    ]

    return ExtractionLabRunPayload(
        current_message=request.current_message,
        arms=arm_results,
    )
