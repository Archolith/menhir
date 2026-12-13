"""Anchored-time application hooks: edge-expiry and extraction hooks.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any

from graphiti_core.extraction_routing import (
    ExtractionRoute,
    SingleEpisodeExtractionResult,
)
from menhir.infrastructure.graphiti_extraction_policy_clients import (
    _run_graphiti_combined_extraction,
)
from menhir.infrastructure.graphiti_extraction_policy_core import (
    logger,
    WORLD_END_KINDS,
)
from menhir.infrastructure.graphiti_extraction_policy_receipt import (
    anchored_time_owner,
    owned_anchored_time_report,
    get_extraction_receipt,
)


class MenhirEdgeExpiryHook:
    """Menhir policy adapter on the fork's ``EdgeExpiryHook`` seam (P3, D1).

    Answers ``WORLD_END`` only when this ``add_episode`` call's own anchored-time report (owner
    check: a shared receipt can hold a concurrent call's report) ran with expiry on and
    classified the new mention as a point event or state with an item, and the resolved edge
    carries ``invalid_at``. Failing that, a stored world-end stamp on the resolved duplicate
    (P3c, D2: written by an earlier ingest) also answers ``WORLD_END``, so a restatement with no
    time evidence, a failed resolver or a ``plan`` classification does not override it.
    Anything else, including any error, answers ``EXPIRE``: upstream.
    """

    async def decide_edge_expiry(self, context: Any) -> Any:
        from graphiti_core.edge_expiry import EdgeExpiryDecision

        try:
            if getattr(context.resolved_edge, "invalid_at", None) is None:
                return EdgeExpiryDecision.EXPIRE
            report = _owned_expiry_report()
            result = None
            if report is not None:
                by_uuid = {r.edge_uuid: r for r in report.results}
                # The new mention decides; bulk dedupe can resolve to another edge of this
                # episode (fork F4), so fall back to that edge's own classification.
                result = (by_uuid.get(str(context.extracted_edge.uuid))
                          or by_uuid.get(str(context.resolved_edge.uuid)))
            if (report is not None and result is not None and result.reason != "no_item"
                    and result.kind in WORLD_END_KINDS):
                report.world_end_kept += 1
                return EdgeExpiryDecision.WORLD_END
            if _stored_world_end_matches(context):
                logger.debug("Edge-expiry hook kept a stored world end edge=%s",
                             context.resolved_edge.uuid)
                return EdgeExpiryDecision.WORLD_END
            return EdgeExpiryDecision.EXPIRE
        except Exception:
            logger.exception("Edge-expiry hook failed; upstream expiry kept")
            return EdgeExpiryDecision.EXPIRE


def _stored_world_end_matches(context: Any) -> bool:
    """True when the stored duplicate carries a world-end stamp equal to its ``invalid_at``.

    P3c: the stamp written by EXPIRY_PERSIST_CYPHER is evidence that an earlier ingest
    classified this end as world time; a later mention with no time evidence (skipped, failed
    or ``plan`` report) must not expire it. A moved ``invalid_at`` (a newer contradiction) no
    longer matches the stamp, so ``EXPIRE`` stands.
    """
    from datetime import datetime, timezone

    resolved = context.resolved_edge
    if not context.is_duplicate or str(resolved.uuid) == str(context.extracted_edge.uuid):
        return False
    attrs = getattr(resolved, "attributes", None)
    if not isinstance(attrs, dict) or attrs.get("time_expiry") != "world_end":
        return False

    def _aware(value: Any) -> datetime | None:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return None
        elif not isinstance(value, datetime) and hasattr(value, "to_native"):
            value = value.to_native()
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    stamp = _aware(attrs.get("time_world_end"))
    invalid_at = _aware(getattr(resolved, "invalid_at", None))
    return stamp is not None and invalid_at is not None and stamp == invalid_at


def _owned_expiry_report() -> Any | None:
    """This call's anchored-time report when it ran with expiry and succeeded, else ``None``."""
    report = owned_anchored_time_report(get_extraction_receipt(), anchored_time_owner.get())
    if report is None or report.status != "ok" or not report.expiry:
        return None
    return report


class MenhirExtractionHook:
    """Menhir policy adapter on the fork's ``SingleEpisodeExtractionHook`` seam.

    With no active extraction receipt the hook returns ``None`` so the fork's default
    routing applies untouched. With an active receipt it performs the combined
    extraction itself under Menhir's payload/instruction/binding policy and supplies
    the result to the fork through ``SingleEpisodeExtractionResult``; edges then flow
    into native resolution as ``precomputed_edges``. Episodes with custom edge
    schemas keep the fork's SEPARATE compatibility route.
    """

    def __init__(self, anchored_time: Any | None = None, *, anchored_time_expiry: bool = False,
                 anchored_time_attach: Any | None = None) -> None:
        #: ``AnchoredTimeResolver`` when MENHIR_ANCHORED_TIME_RESOLVER is on, else ``None``.
        self._anchored_time = anchored_time
        #: Follows MENHIR_ANCHORED_TIME_RESOLVER; only has an effect with a resolver.
        self._anchored_time_expiry = anchored_time_expiry
        #: ``AnchoredTimeAttacher`` when MENHIR_ANCHORED_TIME_RESOLVER is on; only with a resolver.
        self._anchored_time_attach = anchored_time_attach

    async def extract_single_episode(self, context: Any) -> Any:
        from menhir.infrastructure.graphiti_resolution_policy import (
            start_resolution_telemetry,
        )

        receipt = get_extraction_receipt()
        if receipt is None:
            return None
        if context.edge_types:
            return ExtractionRoute.SEPARATE
        start_resolution_telemetry()
        nodes, edges, index_map = await _run_graphiti_combined_extraction(
            context.clients,
            context.episode,
            context.previous_episodes,
            context.entity_types,
            context.excluded_entity_types,
            context.custom_extraction_instructions,
            receipt,
            anchored_time=self._anchored_time,
            anchored_time_expiry=self._anchored_time_expiry,
            anchored_time_attach=self._anchored_time_attach,
        )
        return SingleEpisodeExtractionResult(
            nodes=nodes,
            edges=edges,
            node_episode_index_map=index_map,
        )
