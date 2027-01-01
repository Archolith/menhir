"""Compensating erase for Graphiti twins orphaned by an erase racing enrichment."""

from __future__ import annotations

import logging
from typing import Any, Callable

from menhir.domain.erasure import only_saved_queries_unchecked

logger = logging.getLogger(__name__)


def _default_coordinator(graph_adapter: Any) -> Any:
    from menhir.services.erasure_coordinator import ErasureCoordinator

    return ErasureCoordinator(graph_adapter=graph_adapter)


def _erase(graph_adapter: object, episode_uuid: str, factory: Callable[[Any], Any] | None) -> str:
    """Erase one episode and return the reason; raises unless the erase finished."""
    from menhir.services.erasure_coordinator import DELETION_SUCCEEDED_REASONS, NOTHING_TO_ERASE

    coordinator = (factory or _default_coordinator)(graph_adapter)
    outcome = coordinator.erase_memory(episode_uuid, include_owner=False)
    finished = outcome.get("reason") in DELETION_SUCCEEDED_REASONS or (
        only_saved_queries_unchecked(outcome)
    )
    reason = str(outcome.get("reason"))
    if not finished and reason != NOTHING_TO_ERASE:
        raise RuntimeError("Coordinator did not confirm complete twin erasure")
    return reason


def _erase_and_clear(graph_adapter: Any, episode_uuid: str, factory: Callable[[Any], Any] | None) -> None:
    from menhir.services.erasure_coordinator import NOTHING_TO_ERASE

    # The queue node itself remains, so "nothing to erase" is not proof that its twin is gone.
    if _erase(graph_adapter, episode_uuid, factory) == NOTHING_TO_ERASE:
        raise RuntimeError("Coordinator did not confirm complete twin erasure")
    getattr(graph_adapter, "clear_erasure_compensation")(episode_uuid)


def compensate_erased_enrichment(
    graph_adapter: Any,
    episode_uuid: str,
    resolved_episode_uuid: str,
    *,
    coordinator_factory: Callable[[Any], Any] | None = None,
    found_by_name: bool = False,
) -> dict:
    """Link the erased queue node to its twin, then erase it. Never raises.

    The queue node links one twin. A copy that loses that link is erased on its own (#883); it is
    marked before linking, so the sweep finishes it after a crash or a failed erase.
    ``found_by_name``: the caller matched the copy by name instead of having just written it.
    """
    try:
        marked = bool(
            getattr(graph_adapter, "mark_erasure_leftover")(
                episode_uuid, resolved_episode_uuid, require_name_proof=found_by_name
            )
        )
        linked = bool(
            getattr(graph_adapter, "link_erased_twin")(episode_uuid, resolved_episode_uuid)
        )
        if not linked:
            # A prior attempt may have linked it already; only proceed for the same twin.
            fetch = getattr(graph_adapter, "fetch_episode_processing", None)
            row = fetch(episode_uuid) if fetch is not None else None
            if not row or str(row.get("resolved_episode_uuid") or "") != resolved_episode_uuid:
                if not marked:
                    return {"linked": False, "erased": False}
                _erase(graph_adapter, resolved_episode_uuid, coordinator_factory)
                return {"linked": False, "erased": True}
        _erase_and_clear(graph_adapter, episode_uuid, coordinator_factory)
        return {"linked": True, "erased": True}
    except Exception as exc:
        # An erase's exception text can quote the content being erased: log and return the type.
        logger.warning(
            "Erasure compensation failed episode_id=%s error=%s; sweep will retry",
            episode_uuid,
            type(exc).__name__,
        )
        return {"error": type(exc).__name__}


def _erase_leftover_copies(
    graph_adapter: object,
    limit: int,
    coordinator_factory: Callable[[Any], Any] | None,
    counts: dict[str, int],
) -> None:
    """Erase marked copies a crash or a failed erase left behind (#883)."""
    try:
        leftovers = getattr(graph_adapter, "list_erasure_leftovers")(limit)
    except Exception as exc:
        logger.warning("Listing leftover erased copies failed: %s", type(exc).__name__)
        leftovers = []
        counts["errors"] += 1
    for row in leftovers:
        try:
            # Counted before the erase, so an attempt that kills the process counts too.
            getattr(graph_adapter, "count_erasure_leftover_try")(str(row["uuid"]))
            _erase(graph_adapter, str(row["uuid"]), coordinator_factory)
            counts["retried"] += 1
        except Exception as exc:
            counts["errors"] += 1
            logger.warning(
                "Leftover copy erase failed episode_id=%s error=%s",
                row.get("queue_uuid"),
                type(exc).__name__,
            )


def _mark_old_copies(graph_adapter: object, limit: int, counts: dict[str, int]) -> None:
    """Mark copies an earlier erase missed; the next sweep erases them (#883)."""
    try:
        marked = getattr(graph_adapter, "mark_old_erasure_copies")(limit)
    except Exception as exc:
        logger.warning("Marking old erased copies failed: %s", type(exc).__name__)
        counts["errors"] += 1
        return
    if marked:
        logger.info("Marked %s old copies of erased memories; the next sweep erases them", marked)


def sweep_erased_twin_compensations(
    graph_adapter: Any,
    *,
    limit: int = 50,
    coordinator_factory: Callable[[Any], Any] | None = None,
) -> dict:
    """Retry pending compensations and backstop crashed, never-linked twins."""
    counts = {"retried": 0, "compensated": 0, "ambiguous": 0, "none": 0, "errors": 0}
    try:
        rows = getattr(graph_adapter, "list_erased_twin_compensations")(limit)
    except Exception as exc:
        logger.warning("Listing erasure compensations failed: %s", type(exc).__name__)
        rows = []
        counts["errors"] += 1
    for row in rows:
        try:
            _erase_and_clear(graph_adapter, str(row["uuid"]), coordinator_factory)
            counts["retried"] += 1
        except Exception as exc:
            counts["errors"] += 1
            logger.warning(
                "Erasure compensation retry failed episode_id=%s error=%s",
                row.get("uuid"),
                type(exc).__name__,
            )

    _erase_leftover_copies(graph_adapter, limit, coordinator_factory, counts)

    try:
        unlinked = getattr(graph_adapter, "list_unlinked_erased_queue_nodes")(limit)
    except Exception as exc:
        logger.warning("Listing unlinked erased queue nodes failed: %s", type(exc).__name__)
        unlinked = []
        counts["errors"] += 1
    for uuid in unlinked:
        try:
            found = getattr(graph_adapter, "find_unlinked_erased_twin")(uuid)
            if found.get("match"):
                result = compensate_erased_enrichment(
                    graph_adapter,
                    uuid,
                    found["match"],
                    coordinator_factory=coordinator_factory,
                    found_by_name=True,
                )
                if result.get("error"):
                    counts["errors"] += 1
                elif result.get("erased"):
                    getattr(graph_adapter, "mark_compensation_checked")(uuid, "compensated")
                    counts["compensated"] += 1
                else:
                    # Linked meanwhile to another twin, and this match's name proves nothing.
                    getattr(graph_adapter, "mark_compensation_checked")(uuid, "link_conflict")
                    counts["ambiguous"] += 1
            elif found.get("ambiguous"):
                logger.warning(
                    "Ambiguous unlinked twin for erased episode_id=%s candidates=%s",
                    uuid,
                    found["ambiguous"],
                )
                getattr(graph_adapter, "mark_compensation_checked")(uuid, "ambiguous")
                counts["ambiguous"] += 1
            else:
                getattr(graph_adapter, "mark_compensation_checked")(uuid, "none")
                counts["none"] += 1
        except Exception as exc:
            counts["errors"] += 1
            logger.warning(
                "Unlinked twin backstop failed episode_id=%s error=%s", uuid, type(exc).__name__
            )

    _mark_old_copies(graph_adapter, limit, counts)
    return counts
