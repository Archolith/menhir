"""Operator warnings, stuck counts, queue summary, and episode watch formatting.

Part of menhir.mcp.formatters; re-exported by that facade.
"""

from __future__ import annotations

import asyncio
import os
from time import monotonic
from typing import Any
from menhir.domain.models import ProcessingState
from menhir.mcp.formatters_core import logger
from menhir.mcp.formatters_episode import _episode_status_guidance

_STUCK_COUNT_TTL_S = 60.0
#: How long a saved write waits for the queue status that goes with its receipt (#1810).
QUEUE_SUMMARY_TIMEOUT_S = 5.0
_QUEUE_STATUS_UNAVAILABLE = (
    "queue_status: UNAVAILABLE (queue status could not be read after the "
    "write; the write itself is committed)"
)


_stuck_count_cache: tuple[float, int] | None = None


async def _standing_unrecallable_count(backend: object) -> int:
    """Return how many episodes are currently FAILED, hence holding content with no entities.

    A FAILED episode's text is found only by the source-memory lane (#662): it has no entities
    or facts -- and `add_memory` has already told its caller the write succeeded. Surfacing the count in
    the write's own response is the only signal that reaches EVERY client (Claude, Codex,
    opencode, Qwen); a host hook would only cover whichever harness installs it.

    Counts all FAILED, not just the never-retried ones: from the caller's side "waiting for a
    retry" and "parked forever" are the same state -- no entities or facts right now. The
    terminal/manual_review split is an operator concern and lives in the queue-health warning.

    Best-effort by construction: a failure to count must never fail the write.
    """
    global _stuck_count_cache

    now = monotonic()
    if _stuck_count_cache is not None and now < _stuck_count_cache[0]:
        return _stuck_count_cache[1]

    try:
        if hasattr(backend, "get_queue_depth"):
            overview = await backend.fetch_memory_overview()
        else:
            overview = backend.graph_adapter.fetch_memory_overview()
        count = int((overview or {}).get("failed_count") or 0)
    except Exception:  # noqa: BLE001 - advisory only; never break an ingest response
        logger.debug("could not read standing unrecallable count", exc_info=True)
        return _stuck_count_cache[1] if _stuck_count_cache is not None else 0

    _stuck_count_cache = (now + _STUCK_COUNT_TTL_S, count)
    return count


async def _legacy_operator_warnings(backend: object) -> list[dict[str, Any]]:
    """Today's computation: in-process singletons plus the standing FAILED count, all unacked."""
    from menhir.infrastructure.observability import (
        last_provider_auth_failure,
        last_provider_quota_exhaustion,
    )

    entries: list[dict[str, Any]] = []
    auth_failure = last_provider_auth_failure()
    if auth_failure is not None:
        entries.append(
            {"kind": "provider_auth", "subject": auth_failure.kind, "acked": False,
             "summary": auth_failure.summary()}
        )
    quota_exhaustion = last_provider_quota_exhaustion()
    if quota_exhaustion is not None:
        entries.append(
            {"kind": "provider_billing", "subject": quota_exhaustion.kind, "acked": False,
             "summary": quota_exhaustion.summary()}
        )
    unrecallable = await _standing_unrecallable_count(backend)
    if unrecallable > 0:
        entries.append(
            {"kind": "failed_episodes", "subject": "global", "acked": False,
             "count": unrecallable, "summary": ""}
        )
    return entries


async def _fetch_operator_warnings(backend: object) -> list[dict[str, Any]]:
    payload = await backend.get_operator_warnings()
    warnings = payload.get("warnings") if isinstance(payload, dict) else None
    if not isinstance(warnings, list):
        raise TypeError("get_operator_warnings returned an unexpected payload")
    # An older or newer serve may send entries this build cannot read; never index into them.
    return [w for w in warnings if isinstance(w, dict)]


def _caller_visible_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tool-side mirror of the backend redaction (#488 F5), for the legacy fallback path."""
    from menhir.infrastructure.telemetry.operator_warnings_store import (
        redact_operator_warnings_for_caller,
    )
    from menhir.mcp.service_access import get_pinned_namespace, get_request_tier

    return redact_operator_warnings_for_caller(
        warnings, pinned=bool(get_pinned_namespace()), tier=get_request_tier()
    )


async def _active_operator_warnings(backend: object) -> list[dict[str, Any]]:
    """All active warnings the caller may see, acknowledged ones included; legacy on failure."""
    try:
        warnings = await _fetch_operator_warnings(backend)
    except Exception:  # noqa: BLE001 - older serve / fake backend / backend error
        logger.debug("get_operator_warnings unavailable; using legacy warnings", exc_info=True)
        warnings = await _legacy_operator_warnings(backend)
    return _caller_visible_warnings(warnings)


async def _unacked_operator_warnings(backend: object) -> list[dict[str, Any]]:
    """Unacknowledged operator warnings from the backend; any failure falls back to the legacy path."""
    try:
        warnings = await _fetch_operator_warnings(backend)
    except Exception:  # noqa: BLE001 - older serve / fake backend / backend error
        logger.debug("get_operator_warnings unavailable; using legacy warnings", exc_info=True)
        return await _legacy_operator_warnings(backend)
    return [w for w in warnings if not w.get("acked")]


def _operator_warning_line(entry: Any) -> str | None:
    """One rendered warning, or None for an entry this build cannot render (never raises)."""
    if not isinstance(entry, dict):
        return None
    kind = entry.get("kind")
    summary = str(entry.get("summary") or "").strip()
    if kind in ("provider_auth", "provider_billing") and not summary:
        return None
    if kind == "provider_auth":
        text = (
            f"WARNING: {summary}. New memories are stored but cannot be "
            "enriched or recalled until the provider credential (e.g. OPENAI_API_KEY) is fixed; "
            "failed episodes are retried automatically once a call succeeds."
        )
    elif kind == "provider_billing":
        text = (
            f"WARNING: {summary}. Enrichment cannot progress until provider "
            "credits are added; stop waiting on queued episodes."
        )
    elif kind == "conflicts":
        try:
            confirmed = max(0, int(entry.get("unresolved_groups") or 0))
            stale = max(0, int(entry.get("stale_pending_groups") or 0))
        except (TypeError, ValueError, OverflowError):
            return None
        if confirmed <= 0 and stale <= 0:
            return None
        # A group can hold both a confirmed member and a stuck one, so the two counts are
        # worded per group and not summed.
        parts = []
        if confirmed:
            parts.append(
                f"{confirmed} conflict group{'' if confirmed == 1 else 's'} "
                f"{'has' if confirmed == 1 else 'have'} a confirmed contradiction nobody has "
                "decided (see review_inbox or list_conflicts)"
            )
        if stale:
            parts.append(
                f"{stale} conflict group{'' if stale == 1 else 's'} "
                f"{'has' if stale == 1 else 'have'} a possible contradiction waiting over 24h "
                "for LLM review (run_llm_conflict_review retries it)"
            )
        text = f"WARNING: {'; '.join(parts)}. Recall marks or withholds these memories until then."

    elif kind != "failed_episodes":
        # A kind from a newer serve: its own summary.
        return f"WARNING: {summary}." if summary else None
    else:
        try:
            unrecallable = int(entry.get("count") or 0)
        except (TypeError, ValueError):
            return None
        if unrecallable <= 0:
            return None
        text = (
            f"WARNING: {unrecallable} earlier "
            f"{'memory is' if unrecallable == 1 else 'memories are'} FAILED -- the text is "
            f"stored and source-memory recall can return it, but it has no entities or facts. "
            f"This write may end the same way; check get_enrichment_status(episode_id) if it matters."
        )
    # No "how to silence this" text: these lines reach models at every tier, and silencing a
    # warning is the owner's decision, not a next step to suggest to whoever reads it.
    return text


def _benchmark_mode() -> bool:
    from menhir.config.settings_helpers import parse_bool_env

    return parse_bool_env(os.getenv("MENHIR_BENCHMARK_MODE", ""))


async def session_start_operator_warnings(backend: object) -> list[dict[str, Any]]:
    """Unacked warnings for session-start surfaces; empty in benchmark mode so bench output is unchanged."""
    if _benchmark_mode():
        return []
    return _caller_visible_warnings(await _unacked_operator_warnings(backend))


async def session_start_warning_lines(backend: object) -> list[str]:
    """Rendered unacked warning lines for session-start surfaces (empty when none, never raises)."""
    try:
        entries = await session_start_operator_warnings(backend)
        return [line for line in map(_operator_warning_line, entries) if line]
    except Exception:  # noqa: BLE001 - a warning must never fail a bootstrap read
        logger.debug("could not render session-start operator warnings", exc_info=True)
        return []


async def _queue_summary(backend: object) -> str:
    # A stalled read must not run the tool out of time: that would lose the receipt.
    try:
        return await asyncio.wait_for(_read_queue_summary(backend), QUEUE_SUMMARY_TIMEOUT_S)
    except asyncio.TimeoutError:
        return _QUEUE_STATUS_UNAVAILABLE


async def _read_queue_summary(backend: object) -> str:
    # NOTE: this helper runs AFTER a durable mutation, so it must never raise --
    # its failure is cosmetic and the write is already committed. A suppressed
    # read must surface as unknown, never as a fabricated measurement.
    try:
        if hasattr(backend, "get_queue_depth"):
            queue_depth = int(await backend.get_queue_depth())
            active_rows = await backend.list_episode_processing(states=[ProcessingState.ENRICHING], limit=200)
            snapshot = await backend.scheduler_status_snapshot()
        else:
            queue_depth = int(backend.ingest_service.get_queue_depth())
            active_rows = backend.graph_adapter.list_episode_processing(
                processing_states=[ProcessingState.ENRICHING],
                limit=200,
            )
            scheduler = getattr(backend, "scheduler", None)
            snapshot = None
            if scheduler is not None and hasattr(scheduler, "status_snapshot"):
                try:
                    snapshot = scheduler.status_snapshot()
                except (AttributeError, TypeError, RuntimeError):
                    snapshot = None
    except Exception:  # noqa: BLE001 - post-write cosmetic read; the write is committed
        logger.debug("could not read queue status after durable mutation", exc_info=True)
        return _QUEUE_STATUS_UNAVAILABLE
    active_enriching = len(active_rows)
    scheduler_state = "running" if snapshot and snapshot.get("running") else "stopped" if snapshot is not None else "unknown"
    summary = (
        f"queue_depth={queue_depth}, "
        f"active_enriching={active_enriching}, "
        f"scheduler={scheduler_state}"
    )

    try:
        # Benchmark mode keeps the pre-ack text byte for byte: no backend warnings call, so an
        # ack can never move a bench transcript (#488 F13).
        entries = (
            await _legacy_operator_warnings(backend)
            if _benchmark_mode()
            else _caller_visible_warnings(await _unacked_operator_warnings(backend))
        )
        lines = [line for line in map(_operator_warning_line, entries) if line]
    except Exception:  # noqa: BLE001 - post-write cosmetic read; the write is committed
        logger.debug("could not render operator warnings after durable mutation", exc_info=True)
        lines = []
    for line in lines:
        summary += "\n" + line
    return summary


def _format_episode_watch(
    *,
    episode_uuid: str,
    row: dict[str, object] | None,
    history: list[dict[str, object]],
    timed_out: bool,
) -> str:
    lines = [f"episode_id: {episode_uuid}"]
    if row is None:
        lines.append("status: not_found")
        lines.append(_episode_status_guidance(state=None, timed_out=timed_out))
        return "\n".join(lines)

    lines.extend(
        [
            f"status: {row.get('processing_state') or 'UNKNOWN'}",
            f"stage: {row.get('processing_stage') or '(none)'}",
            f"substage: {row.get('processing_substage') or '(none)'}",
            f"progress: {float(row.get('processing_progress') or 0.0):.1f}",
            f"timed_out: {timed_out}",
            f"updates: {len(history)}",
            "deltas:",
        ]
    )
    if not history:
        lines.append("  (no updates observed)")
    else:
        for idx, entry in enumerate(history, 1):
            lines.append(
                f"  [{idx}] state={entry['state']} stage={entry.get('stage') or '(none)'} "
                f"substage={entry.get('substage') or '(none)'} "
                f"progress={float(entry.get('progress') or 0.0):.1f} "
                f"steps={int(entry.get('steps_completed') or 0)}/{int(entry.get('steps_total') or 0)} "
                f"llm_tasks={int(entry.get('llm_tasks_attempt') or 0)}/{int(entry.get('llm_tasks_total') or 0)} "
                f"attempts={entry['attempts']} queue_depth={entry['queue_depth']} "
                f"error={entry['processing_error'] or '(none)'} "
                f"llm_active_task={entry.get('llm_active_task') or '(none)'} "
                f"llm_active_endpoint={entry.get('llm_active_endpoint') or '(none)'} "
                f"heartbeat_at={entry.get('heartbeat_at') or '(none)'}"
            )
    lines.append(
        _episode_status_guidance(
            state=str(row.get("processing_state") or "UNKNOWN"), timed_out=timed_out,
        )
    )
    return "\n".join(lines)
