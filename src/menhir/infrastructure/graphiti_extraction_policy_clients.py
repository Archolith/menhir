"""Payload-sanitizing LLM client view and the combined-extraction runner.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from graphiti_core.utils.maintenance.combined_extraction import extract_nodes_and_edges
from menhir.domain.self_identity import SUBJECT_ENDPOINT_MARKER_PREFIX
from menhir.infrastructure.self_binding import (
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
)
from menhir.infrastructure.edge_containment import prune_contained_edges
from menhir.infrastructure.graphiti_extraction_policy_core import (
    logger,
    CombinedExtractionReceipt,
    CombinedExtractionShapeError,
    _attach_check,
    _with_world_end,
)
from menhir.infrastructure.graphiti_extraction_policy_endpoints import (
    _receipt_turn_role,
)
from menhir.infrastructure.graphiti_extraction_policy_instructions import (
    _relation_completeness_instructions,
    _relationless_repair_instructions,
    _subject_endpoint_correction_instructions,
    _unresolved_author_aliases,
    _subject_endpoint_instructions,
    _inferred_endpoint_instructions,
    _first_person_endpoint,
    _RELATIONLESS_REPAIR_CONTEXT_INSTRUCTIONS,
    _combine_extraction_instructions,
)
from menhir.infrastructure.graphiti_extraction_policy_payload import (
    _sanitize_combined_payload,
)
from menhir.infrastructure.graphiti_extraction_policy_receipt import (
    anchored_time_owner,
    anchored_time_slot,
    get_extraction_receipt,
)
from menhir.infrastructure.graphiti_extraction_policy_repair_context import (
    _model_profile_for_clients,
    _load_relationless_repair_context,
    _relationless_repair_previous_episodes,
    _needs_relationless_repair,
)
from menhir.infrastructure.graphiti_extraction_policy_self_binding import (
    _record_self_binding,
    _inferred_prefix_collides,
    _withdraw_inferred_endpoint,
    _record_inferred_binding,
)


# ---------------------------------------------------------------------------
# Menhir single-episode extraction hook (fork extension point)
# ---------------------------------------------------------------------------


class _ClientsView:
    """Per-call clients view whose ``llm_client`` is the sanitizing proxy.

    Everything else delegates to the real clients bundle. This is composition over
    a per-call argument — the real bundle is never mutated.
    """

    def __init__(self, clients: Any, llm_client: Any) -> None:
        self._clients = clients
        self.llm_client = llm_client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._clients, name)


class _PayloadSanitizingLLMClient:
    """Per-call LLM-client view that applies Menhir payload sanitation.

    The fork's ``extract_nodes_and_edges`` validates the raw model payload through
    ``CombinedExtraction``. Menhir's payload policy (marker suppression, echo
    suppression, endpoint closure, titled-list synthesis, grounding guards) must run
    BEFORE that validation, so the extraction hook passes the extractor a shallow
    per-call copy of the clients bundle whose ``llm_client`` is this proxy. The proxy
    delegates everything to the real client and rewrites only the combined-extraction
    response dict. This is composition over a per-call argument — no Graphiti symbol
    is rebound and the real clients bundle is not mutated.
    """

    def __init__(self, inner: Any, receipt: CombinedExtractionReceipt) -> None:
        self._clients = inner
        self._receipt = receipt

    @property
    def _inner(self) -> Any:
        return self._clients.llm_client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def generate_response(self, messages: Any, response_model: Any = None, **kwargs: Any) -> Any:
        response = await self._inner.generate_response(
            messages, response_model=response_model, **kwargs
        )
        if (
            response_model is not None
            and getattr(response_model, "__name__", "") == "CombinedExtraction"
        ):
            if not isinstance(response, Mapping):
                # The fork would fail at CombinedExtraction(**response) with a bare TypeError,
                # which classify_enrichment_failure files as a code bug (#483).
                raise CombinedExtractionShapeError(
                    "malformed JSON response: combined extraction expected a JSON object, got "
                    f"{type(response).__name__}"
                )
            return _sanitize_combined_payload(
                dict(response), self._receipt, self._receipt.episode_text
            )
        return response


async def _run_graphiti_combined_extraction(
    clients: Any,
    episode: Any,
    previous_episodes: list[Any],
    entity_types: Any,
    excluded_entity_types: Any,
    custom_extraction_instructions: str | None,
    receipt: CombinedExtractionReceipt | None = None,
    *,
    anchored_time: Any | None = None,
    anchored_time_expiry: bool = False,
    anchored_time_attach: Any | None = None,
) -> tuple[list[Any], list[Any], dict[str, list[int]]]:
    """Run combined extraction under the active receipt's Menhir policy."""
    if receipt is None:
        receipt = get_extraction_receipt()
    assert receipt is not None
    receipt.graphiti_episode_uuid = str(getattr(episode, "uuid", "") or "").strip()
    receipt.previous_episode_texts = tuple(
        content
        for item in (previous_episodes or [])
        if isinstance((content := getattr(item, "content", None)), str)
        and content.strip()
    )

    declared_endpoint = receipt.self_subject_endpoint
    endpoint = declared_endpoint  # Transport exists regardless of grammar or model output.
    if declared_endpoint is not None:
        # Repair context is loaded (and its turn ids recorded) only when a repair pass uses it.
        collision_texts = (
            receipt.episode_text,
            *receipt.previous_episode_texts,
        )
        if any(
            SUBJECT_ENDPOINT_MARKER_PREFIX.casefold() in text.casefold()
            for text in collision_texts
        ):
            raise InvalidSelfSubjectDeclarationError(
                "reserved self-subject marker prefix occurs in extraction text or context"
            )
    if receipt.inferred_subject_endpoint is not None and _inferred_prefix_collides(
        receipt.episode_text, *receipt.previous_episode_texts
    ):
        _withdraw_inferred_endpoint(receipt, "extraction text or context")
    endpoint_instructions = _subject_endpoint_instructions(endpoint) or _inferred_endpoint_instructions(
        receipt.inferred_subject_endpoint, receipt.turn_role
    )

    # The repair pass builds on effective_instructions, so the profile block reaches both passes.
    effective_instructions = _combine_extraction_instructions(
        custom_extraction_instructions,
        _relation_completeness_instructions(_first_person_endpoint(receipt), receipt.episode_text),
        endpoint_instructions,
        _model_profile_for_clients(clients).extraction_instructions(),
    )

    def _extract(
        previous: list[Any],
        instructions: str | None,
    ) -> Any:
        proxied_clients = _ClientsView(
            clients, _PayloadSanitizingLLMClient(clients, receipt)
        )
        return extract_nodes_and_edges(
            proxied_clients,
            episode,
            previous,
            entity_types=entity_types,
            excluded_entity_types=excluded_entity_types,
            custom_extraction_instructions=instructions,
        )

    nodes, edges, index_map = await _extract(previous_episodes, effective_instructions)
    if _needs_relationless_repair(receipt, edges):
        receipt.relationless_repair_attempted = True
        receipt.relationless_initial_entity_count = receipt.raw_entity_count
        receipt.relationless_initial_edge_count = receipt.raw_edge_count
        if not receipt.relationless_repair_context_texts:
            # The loader reads the graph synchronously; keep that off the event loop.
            receipt.relationless_repair_context_texts = await asyncio.to_thread(
                _load_relationless_repair_context, receipt
            )
        if declared_endpoint is not None and any(
            SUBJECT_ENDPOINT_MARKER_PREFIX.casefold() in text.casefold()
            for text in receipt.relationless_repair_context_texts
        ):
            raise InvalidSelfSubjectDeclarationError(
                "reserved self-subject marker prefix occurs in repair context"
            )
        if receipt.inferred_subject_endpoint is not None and _inferred_prefix_collides(
            *receipt.relationless_repair_context_texts
        ):
            _withdraw_inferred_endpoint(receipt, "repair context")
            endpoint_instructions = None
            effective_instructions = _combine_extraction_instructions(
                custom_extraction_instructions,
                _relation_completeness_instructions(None, receipt.episode_text),
                _model_profile_for_clients(clients).extraction_instructions(),
            )
        logger.warning(
            "Relationless combined extraction; running one corrective retry "
            "episode_id=%s raw_entities=%d raw_edges=%d source=%s adjacent_context_turns=%d",
            receipt.episode_key,
            receipt.raw_entity_count,
            receipt.raw_edge_count,
            receipt.source_description,
            len(receipt.relationless_repair_context_texts),
        )
        repair_instructions = _combine_extraction_instructions(
            effective_instructions,
            _relationless_repair_instructions(_first_person_endpoint(receipt), receipt.episode_text),
            (
                _RELATIONLESS_REPAIR_CONTEXT_INSTRUCTIONS
                if receipt.relationless_repair_context_texts
                else None
            ),
            endpoint_instructions,
        )
        repair_previous_episodes = _relationless_repair_previous_episodes(
            episode,
            previous_episodes,
            receipt.relationless_repair_context_texts,
        )
        nodes, edges, index_map = await _extract(
            repair_previous_episodes, repair_instructions
        )
        receipt.relationless_repair_succeeded = bool(edges)
        # Raw counts still describe the repair payload here. A non-dict response leaves the first
        # pass's nonzero counts (stays False); a dict missing both lists reads as empty.
        receipt.repair_payload_empty = (
            receipt.raw_entity_count == 0 and receipt.raw_edge_count == 0
        )
        if not edges:
            receipt.raw_entity_count = max(
                receipt.raw_entity_count,
                receipt.relationless_initial_entity_count,
            )
            receipt.raw_edge_count = max(
                receipt.raw_edge_count,
                receipt.relationless_initial_edge_count,
            )
        logger.info(
            "Relationless combined extraction repair complete "
            "episode_id=%s succeeded=%s raw_entities=%d raw_edges=%d",
            receipt.episode_key,
            receipt.relationless_repair_succeeded,
            receipt.raw_entity_count,
            receipt.raw_edge_count,
        )
    if (
        endpoint is not None
        and _unresolved_author_aliases(nodes, receipt)
    ):
        # Real models can privilege a familiar `user` convention even when a later instruction
        # declares a safer opaque endpoint. One bounded correction.
        logger.warning(
            "Eligible extraction used an undeclared self-like endpoint; running one corrective "
            "retry episode_id=%s",
            receipt.episode_key,
        )
        correction_instructions = _combine_extraction_instructions(
            effective_instructions,
            _subject_endpoint_correction_instructions(endpoint),
            (
                _RELATIONLESS_REPAIR_CONTEXT_INSTRUCTIONS
                if receipt.relationless_repair_context_texts
                else None
            ),
            endpoint_instructions,
        )
        correction_previous_episodes = _relationless_repair_previous_episodes(
            episode,
            previous_episodes,
            receipt.relationless_repair_context_texts,
        )
        nodes, edges, index_map = await _extract(
            correction_previous_episodes, correction_instructions
        )
    # Bind the proven human AFTER the repair branches above: a repair re-runs extraction and
    # replaces nodes/edges/index_map wholesale. The inferred tier binds first; its node is never
    # a self alias, so the anchored decision below cannot see it as a candidate.
    if receipt.inferred_bind_mode is SelfBindMode.ENFORCE:
        receipt.inferred_bind_result = _record_inferred_binding(nodes, edges, index_map, receipt)
    if receipt.self_identity is not None:
        receipt.self_bind_result = _record_self_binding(
            nodes, edges, index_map, receipt
        )

    receipt.resolved_node_count = len(nodes)
    receipt.resolved_edge_count = len(edges)
    surviving_inputs = (
        receipt.raw_entity_count
        - receipt.malformed_entities_dropped
        + receipt.endpoints_synthesized
    )
    receipt.orphan_nodes_dropped = max(0, surviving_inputs - len(nodes))
    if _model_profile_for_clients(clients).prune_contained_edges:
        # After binding, so the bound author node is known and never pruned as an orphan.
        protected = {
            uuid
            for uuid in (
                getattr(receipt.self_bind_result, "self_uuid", None),
                getattr(receipt.self_subject_node, "uuid", None),
                getattr(receipt.inferred_bind_result, "self_uuid", None),
            )
            if uuid
        }
        pruned, dropped = prune_contained_edges(nodes, edges, index_map, protected)
        receipt.contained_edges_pruned = pruned
        receipt.contained_orphans_dropped = dropped
        receipt.resolved_node_count = len(nodes)
        receipt.resolved_edge_count = len(edges)
        if pruned:
            logger.info(
                "Pruned contained edges episode_id=%s edges=%d orphan_nodes=%d",
                receipt.episode_key, pruned, dropped,
            )
    if anchored_time is not None:
        # Final edges only, before Graphiti's dedupe, contradiction and expiry read valid_at.
        await _apply_anchored_time(anchored_time, receipt, episode, edges,
                                   expiry=anchored_time_expiry, attacher=anchored_time_attach)
    return nodes, edges, index_map



#: Gate bounds: P0 validated chat turns of a few facts, not document-sized episodes.
ANCHORED_TIME_MAX_EDGES = 40
ANCHORED_TIME_MAX_TURN_CHARS = 4000


async def _apply_anchored_time(
    resolver: Any,
    receipt: CombinedExtractionReceipt,
    episode: Any,
    edges: list[Any],
    *,
    expiry: bool = False,
    attacher: Any | None = None,
) -> None:
    """Overlay resolver-computed ``valid_at`` on final edges. Never fails the episode.

    With ``attacher`` (built under MENHIR_ANCHORED_TIME_RESOLVER) a time is written only when the blind attach
    check agrees (``_attach_check``); a failed check writes nothing for this episode.

    With ``expiry`` (MENHIR_ANCHORED_TIME_RESOLVER) it also records, per classified point event or
    state that arrives with its own ``invalid_at`` and no ``expired_at``, that ``invalid_at`` as
    the world end. ``MenhirEdgeExpiryHook`` reads the classification so Graphiti does not expire
    the edge for that end, and the persist step stamps it (P3).

    Every failure leaves Graphiti's values in place; only cancellation propagates. New values
    are all computed before any edge is touched.
    """
    from menhir.infrastructure.anchored_time import (
        AnchoredTimeReport,
        EdgeTimeInput,
        clause_guard,
        detect,
        plan_overlay,
        state_start_guard,
    )

    report = AnchoredTimeReport(model=str(getattr(resolver, "model", "") or ""),
                                owner=anchored_time_owner.get(), expiry=expiry)
    receipt.anchored_time = report
    slot = anchored_time_slot.get()
    if slot is not None and slot.owner == report.owner:
        slot.report = report
    try:
        speech_time = getattr(episode, "valid_at", None)
        turn = receipt.episode_text or ""
        skip = (
            "no_edges" if not edges
            else "not_user_turn" if _receipt_turn_role(receipt) != "user"
            else "no_speech_time" if speech_time is None
            else "too_many_edges" if len(edges) > ANCHORED_TIME_MAX_EDGES
            else "turn_too_long" if len(turn) > ANCHORED_TIME_MAX_TURN_CHARS
            else "no_cue" if not detect(turn)
            else ""
        )
        if skip:
            report.status, report.reason = "skipped", skip
            return
        speech_date = speech_time.date()
        inputs = [
            EdgeTimeInput(
                uuid=str(getattr(edge, "uuid", "") or ""),
                fact=str(getattr(edge, "fact", "") or ""),
                valid_at=getattr(edge, "valid_at", None),
                invalid_at=getattr(edge, "invalid_at", None),
            )
            for edge in edges
        ]
        facts = [item.fact for item in inputs]
        report.facts = len(facts)
        outcome = await resolver.resolve(turn, speech_date, facts)
        report.latency_s, report.cached = outcome.latency_s, outcome.cached
        if outcome.status != "ok" or outcome.items is None:
            report.status, report.reason = outcome.status, outcome.error_class
            logger.warning(
                "Anchored-time resolver kept Graphiti times episode_id=%s status=%s error=%s",
                receipt.episode_key, outcome.status, outcome.error_class or "-",
            )
            return
        items = outcome.items
        report.missing_events = outcome.missing_events
        report.malformed_items = sum(1 for it in items.values() if it.get("guard") == "malformed")
        if report.malformed_items:
            logger.warning("Anchored-time resolver returned %d malformed item(s) episode_id=%s",
                           report.malformed_items, receipt.episode_key)
        drops = set(clause_guard(turn, facts, items)) | set(state_start_guard(turn, facts, items))
        report.guard_drops = tuple(sorted(drops))
        results = plan_overlay(inputs, items, speech_date, speech_time.tzinfo)
        if attacher is not None:
            results = await _attach_check(attacher, report, receipt, turn, speech_date, facts,
                                          inputs, items, results, speech_time.tzinfo)
        if expiry:
            results = [_with_world_end(edge, result) for edge, result in zip(edges, results)]
        for edge, result in zip(edges, results):
            if result.new_valid_at is not None:
                edge.valid_at = result.new_valid_at
        # A planning_error item (a bug, not an unplaceable time) is kept out of the report so the
        # persist step records no false outcome for it. Nothing replays it, so repairing it after a
        # fix is a manual step. The expiry hook finds no result for its edge and answers EXPIRE
        # (upstream).
        report.planning_errors = sum(r.reason == "planning_error" for r in results)
        report.results = tuple(r for r in results if r.reason != "planning_error")
        # #469 D5: the fork's uuid_seed reseed rewrites these edges' uuids in place right after
        # extraction; the results are keyed by the uuids read above, so keep the objects and re-key
        # (``_follow_uuid_reseed``) when the report is read.
        report._edge_refs = [(str(getattr(edge, "uuid", "") or ""), edge) for edge in edges]  # type: ignore[attr-defined]
        report.overridden = sum(r.written for r in results)
        report.kept_inside_window = sum(r.reason == "graphiti_inside_window" for r in results)
        report.plan_not_written = sum(r.reason == "plan" for r in results)
        report.status = "ok"
        if report.planning_errors:
            logger.warning(
                "Anchored-time planning_error items=%d of %d episode_id=%s; those facts keep Graphiti times "
                "and no contract is persisted for them (repair is manual)",
                report.planning_errors, report.facts, receipt.episode_key,
            )
        logger.info(
            "Anchored-time resolver episode_id=%s prompt=%s model=%s facts=%d overridden=%d "
            "kept_inside=%d plan_not_written=%d guard_drops=%d cached=%s latency_s=%s",
            receipt.episode_key, report.prompt_version, report.model, report.facts,
            report.overridden, report.kept_inside_window, report.plan_not_written,
            len(report.guard_drops), report.cached,
            "-" if report.latency_s is None else f"{report.latency_s:.2f}",
        )
    except Exception:
        report.status, report.reason = "internal_error", "exception"
        logger.exception(
            "Anchored-time resolver internal error; Graphiti times kept episode_id=%s",
            receipt.episode_key,
        )
