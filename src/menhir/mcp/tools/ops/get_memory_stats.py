"""MCP tool: get_memory_stats."""

from __future__ import annotations

import logging
import math
import os

from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.contracts import ToolScope

logger = logging.getLogger(__name__)

P95_TARGET_ENV = "MENHIR_ENRICHMENT_P95_TARGET_SECONDS"
DEFAULT_P95_TARGET_S = 120.0


def enrichment_p95_target_seconds() -> float:
    """Enrichment p95 target in seconds; 0 turns grading off. Never raises."""
    raw = os.environ.get(P95_TARGET_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_P95_TARGET_S
    try:
        value = float(raw.strip())
    except ValueError:
        return DEFAULT_P95_TARGET_S
    if not math.isfinite(value) or value < 0:
        return DEFAULT_P95_TARGET_S
    return value


def format_p95(p95_ms: float | None, target_s: float) -> str:
    """Render the p95 line value, graded against target_s (0 = no grade)."""
    if p95_ms is None:
        return "n/a"
    p95_s = f"{p95_ms / 1000:.1f}s"
    if target_s <= 0:
        return p95_s
    target_label = f"{target_s:g}s"
    # Grade the displayed value: 120049 ms prints as 120.0s against a 120s
    # target, so grading the unrounded value would show "120.0s: MISS".
    flag = "ok" if float(p95_s[:-1]) <= target_s else "MISS"
    return f"{p95_s}  (target {target_label}: {flag})"


async def get_memory_stats(since_hours: int = 24, namespace: str = "") -> str:
    """Return operational health summary: ingestion rate, recall latency, failure counts, enrichment queue depth.

    Args:
        since_hours: Lookback window in hours (default: 24).
        namespace: Silo to scope the Graph counts to. Empty = every silo. A pinned client has it
            forced to its own namespace. The operational sections are always deployment-wide.
    """

    return await GetMemoryStatsTool().execute(since_hours=since_hours, namespace=namespace)


# Operations that are user-facing (not scheduler background noise)
_USER_OPS = frozenset({
    "add_memory", "recall_memories", "recall_history", "recall_timeline", "get_entity_profile",
    "list_entities",
    "recall_context_memories", "build_context",
    "read_flagged_memories", "flag_memory", "delete_memory", "resolve_conflict",
    "list_conflicts", "get_enrichment_status", "force_release_enrichment_lease",
    "ingest_project", "query_structure", "get_memory_stats",
})

_SCHEDULER_PREFIX = "scheduler_"


async def _warning_section(backend: object) -> list[str]:
    """The ``### Warnings`` block. Never raises: a malformed entry must not fail the stats call.

    The caller-visible set comes from `_active_operator_warnings`, which drops
    ``failed_episodes`` for a pinned caller and the acknowledging identity below operator tier.
    """
    from menhir.mcp.formatters import _active_operator_warnings

    try:
        rendered: list[str] = []
        for w in await _active_operator_warnings(backend):
            if not isinstance(w, dict):
                continue
            if not w.get("acked"):
                status = "UNACKNOWLEDGED"
            elif w.get("acked_by"):
                status = f"acknowledged by {w.get('acked_by')} at {w.get('acked_at')}"
            else:
                status = "acknowledged"
            detail = w.get("summary") or f"{w.get('count', '?')} FAILED episode(s)"
            rendered.append(f"  {w.get('kind') or '?'}/{w.get('subject') or '?'}: {detail} [{status}]")
    except Exception:  # noqa: BLE001 - advisory section; the rest of the stats still render
        logger.debug("could not render operator warnings in get_memory_stats", exc_info=True)
        return []
    return ["### Warnings", *rendered, ""] if rendered else []


class GetMemoryStatsTool(BaseTextTool):
    name = "get_memory_stats"
    # NAMESPACED as of the owner ruling 2026-08-21 (CF-33 / CF-36).
    #
    # This tool used to be GLOBAL, and its own comment recorded the residue honestly: the Graph
    # section summed entity/episode/flagged counts across EVERY silo, so a pinned client learned
    # roughly how much data existed outside its own. That was deferred as "a feature decision, not
    # this fix". The decision has now been made, and it is the last tenant-data leak in the
    # namespace-pin cluster -- the other ten GLOBAL tools are scheduler control, client identity
    # and cross-silo maintenance, which genuinely have no tenant.
    #
    # ONLY THE GRAPH SECTION IS SCOPED, and that split is the point. Everything below it --
    # operation latencies, failure counts, enrichment rate, queue depth, circuit breakers -- comes
    # from the telemetry sidecar and process state. It is deployment-wide by nature and is LABELLED
    # as such in the output, because a scoped count printed beside an unscoped one, with nothing
    # saying which is which, is how a reader draws a false ratio between them.
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Get Memory Stats"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = "Return operational health summary."

    async def endpoint(self, since_hours: int = 24, namespace: str = "") -> str:
        backend = self.get_backend()

        # A pinned client cannot reach this with anything but its own silo: `_apply_pinned_namespace`
        # overwrites the argument before the endpoint runs. An unpinned caller passing nothing gets
        # None -> deployment-wide, which is the previous behaviour for operators.
        scope_ns = namespace.strip() or None
        overview = await backend.fetch_memory_overview(namespace=scope_ns)
        op_stats = await backend.fetch_operation_stats(since_hours=since_hours)
        failure_summary = await backend.fetch_failure_summary(since_hours=since_hours)
        enrichment = await backend.fetch_enrichment_rate(since_hours=since_hours)
        lifecycle = await backend.fetch_lifecycle_summary(since_hours=since_hours)
        queue_depth = await backend.get_queue_depth()
        breakers = await backend.circuit_breaker_snapshots()

        ops_by_name: dict[str, dict] = {s["operation"]: s for s in op_stats}

        lines: list[str] = []
        lines.append(f"## menhir — last {since_hours}h")
        lines.append("")

        # ── Warnings (active, including acknowledged ones) ──
        lines.extend(await _warning_section(backend))

        # ── Graph Overview ──
        # Labelled with the silo it covers. The sections below are deployment-wide, and saying so
        # is what stops a reader computing a ratio across the boundary.
        lines.append(f"### Graph ({scope_ns or 'all silos'})")
        lines.append(f"  Entities:    {overview.get('entity_count', '?'):>6}")
        lines.append(f"  Episodes:    {overview.get('episode_count', '?'):>6}")
        lines.append(f"  Flagged:     {overview.get('flagged_count', '?'):>6}")
        lines.append(f"  Persistent:  {overview.get('persistent_count', '?'):>6}")
        lines.append(f"  Session:     {overview.get('session_count', '?'):>6}")
        pending_conflicts = int(overview.get("pending_conflict_groups") or 0)
        lines.append(f"  Pending conflicts: {pending_conflicts:>6}  (groups awaiting LLM review)")
        oldest_pending = overview.get("oldest_pending_conflict_at")
        if pending_conflicts and oldest_pending:
            lines.append(f"  Oldest pending conflict: {oldest_pending}")
        lines.append("")

        # ── Enrichment Pipeline ──
        lines.append("### Enrichment (deployment-wide)")
        total = enrichment["total"]
        ok = enrichment["successes"]
        failed_enrichment = total - ok
        avg_s = f"{enrichment['avg_duration_ms'] / 1000:.1f}s" if enrichment["avg_duration_ms"] else "n/a"
        p95_ms = enrichment.get("p95_duration_ms")
        p95_str = format_p95(p95_ms, enrichment_p95_target_seconds())
        lines.append(f"  Queued:      {total:>6}")
        lines.append(f"  Completed:   {ok:>6}  ({enrichment['success_rate_pct']}%)")
        if failed_enrichment > 0:
            lines.append(f"  Failed:      {failed_enrichment:>6}  (in window)")
        # Standing FAILED count comes from the GRAPH, not the telemetry window: a backlog
        # older than since_hours is invisible in the line above. These episodes keep their
        # content but have no entities or facts; only the source-memory lane recalls their text
        # (#662), despite add_memory having reported success. Most are never retried
        # automatically (terminal/manual_review); the scheduler's queue-health job logs the
        # classification breakdown.
        standing_failed = int(overview.get("failed_count") or 0)
        if standing_failed > 0:
            lines.append(f"  STUCK:       {standing_failed:>6}  <- no entities/facts, mostly not auto-retried")
        lines.append(f"  Pending now: {queue_depth:>6}")
        enriching = overview.get("enriching_count", 0)
        if enriching:
            lines.append(f"  Enriching:   {enriching:>6}")
        lines.append(f"  Avg time:    {avg_s:>6}")
        lines.append(f"  p95 time:    {p95_str}")
        lines.append("")

        # ── User Operations ──
        lines.append("### Operations (deployment-wide)")
        user_ops = [(name, ops_by_name[name]) for name in sorted(ops_by_name) if name in _USER_OPS]
        if user_ops:
            for name, s in user_ops:
                calls = s["total_calls"]
                p50 = s.get("p50_ms")
                p50_str = f"{p50}ms" if p50 is not None else ""
                rate = s.get("success_rate_pct", 100)
                status = "" if rate == 100 else f"  ({rate}% ok)"
                lines.append(f"  {name}: {calls} calls  p50={p50_str}{status}")
        else:
            lines.append("  No user operations in window")
        lines.append("")

        # ── Failures ──
        # Separate enrichment failures from scheduler background noise
        enrichment_failures = failure_summary.get("by_operation", {})
        user_failures = {op: cnt for op, cnt in enrichment_failures.items() if not op.startswith(_SCHEDULER_PREFIX)}
        scheduler_failures = {op: cnt for op, cnt in enrichment_failures.items() if op.startswith(_SCHEDULER_PREFIX)}
        user_failure_total = sum(user_failures.values())
        scheduler_failure_total = sum(scheduler_failures.values())

        if user_failure_total > 0:
            lines.append("### Failures")
            for op, cnt in sorted(user_failures.items(), key=lambda x: -x[1]):
                lines.append(f"  {op}: {cnt}")
            lines.append("")

        if scheduler_failure_total > 0:
            lines.append(f"### Scheduler Issues ({scheduler_failure_total} total)")
            for op, cnt in sorted(scheduler_failures.items(), key=lambda x: -x[1]):
                short_name = op.removeprefix("scheduler_")
                lines.append(f"  {short_name}: {cnt}")
            lines.append("")

        if user_failure_total == 0 and scheduler_failure_total == 0:
            lines.append("### Failures")
            lines.append("  None")
            lines.append("")

        # ── Lifecycle ──
        compress_count = lifecycle.get("compress", {}).get("count", 0)
        rehydrate_count = lifecycle.get("rehydrate", {}).get("count", 0)
        if compress_count > 0 or rehydrate_count > 0:
            lines.append("### Lifecycle")
            if compress_count:
                lines.append(f"  Compressions:  {compress_count}")
            if rehydrate_count:
                lines.append(f"  Rehydrations:  {rehydrate_count}")
            lines.append("")

        # ── Circuit Breakers (only show if any are open/half-open) ──
        tripped = {k: v for k, v in breakers.items() if v["state"].lower() != "closed"}
        if tripped:
            lines.append("### Circuit Breakers")
            for kind, snap in tripped.items():
                reason = f" [{snap['reason']}]" if snap.get("reason") else ""
                lines.append(f"  {kind}: {snap['state'].upper()} ({snap['failures']} failures){reason}")
            lines.append("")

        return "\n".join(lines)
