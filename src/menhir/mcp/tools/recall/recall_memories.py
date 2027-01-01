"""MCP tool: recall_memories."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace

from menhir.mcp.formatters import _compact_scored_item
from menhir.mcp.formatters_memory import changed_value_labels
from menhir.mcp.service_access import get_request_session
from menhir.mcp.tools.base import BaseJsonTool
from menhir.domain.recall import InvalidQueryPresetError
from menhir.domain.temporal import InvalidTemporalCutoff, parse_iso8601
from menhir.mcp.contracts import ToolScope
from menhir.mcp.namespace_note import namespace_note
from menhir.mcp.telemetry.tracker import McpToolRefusal


def _resolve_compact(explicit: bool | None) -> bool:
    """Resolve compact mode: explicit arg wins, else env default, else False."""
    if explicit is not None:
        return explicit
    return os.environ.get("MENHIR_RECALL_COMPACT", "").lower() in ("1", "true", "yes")


_COMPACT_SOURCE_MEMORY_LIMIT = 5
_COMPACT_SOURCE_MEMORY_MAX_CHARS = 1000


def _bound_source_memories(entries: list) -> tuple[list, bool]:
    """Cut over-long compact-mode source memories; never mutates the backend's entries."""
    kept = list(entries)
    cut = False
    for i, entry in enumerate(kept):
        content = entry.get("content") if isinstance(entry, dict) else None
        if isinstance(content, str) and len(content) > _COMPACT_SOURCE_MEMORY_MAX_CHARS:
            kept[i] = {
                **entry,
                "content": content[: _COMPACT_SOURCE_MEMORY_MAX_CHARS - 1] + "…",
                "truncated": True,
            }
            cut = True
    return kept, cut


def _with_change_labels(entry: object, spelled: set[str]) -> object:
    """The entry with its changed values as sentences; without the field when there are none."""
    if not isinstance(entry, dict) or "changed_values" not in entry:
        return entry
    rest = {key: value for key, value in entry.items() if key != "changed_values"}
    return {**rest, **changed_value_labels(entry["changed_values"], spelled)}


def _is_session_neighbor(entry: object) -> bool:
    """Only explicitly marked session neighbors are exempt from the direct-hit count cap.

    Older servers omit the marker; conservatively count those entries as direct hits.
    A real search hit can have cosine 0.0, so similarity is not evidence of expansion.
    """
    return isinstance(entry, dict) and entry.get("is_session_neighbor") is True


def _compact_sources(entries: list, limit: int) -> dict:
    """Keep the closest direct hits in the backend's display order; report actual cuts only.

    The count cap applies to direct hits only: session-window neighbors stay additive to the
    source-memory limit, as documented for compact mode, and are only cut for length.
    """
    direct = [i for i, entry in enumerate(entries) if not _is_session_neighbor(entry)]
    count_reduced = len(direct) > limit
    if count_reduced:
        closest = set(sorted(
            direct, key=lambda i: -float((entries[i] or {}).get("cosine") or 0.0),
        )[:limit])
        entries = [
            entry for i, entry in enumerate(entries)
            if i in closest or _is_session_neighbor(entry)
        ]
    entries, cut = _bound_source_memories(entries)
    payload = {"source_memories": entries}
    if count_reduced or cut:
        bounds = f"at most {limit} source memories" if count_reduced else ""
        if cut:
            bounds += (
                f", each cut to {_COMPACT_SOURCE_MEMORY_MAX_CHARS} chars" if count_reduced
                else f"entries cut to {_COMPACT_SOURCE_MEMORY_MAX_CHARS} chars"
            )
        more = "more entries and longer text" if count_reduced and cut else (
            "more entries" if count_reduced else "longer text")
        payload["source_memories_note"] = (
            f"Compact mode returned {bounds}. Call recall_memories with "
            f"compact=false for {more} (up to the server's per-entry limit)."
        )
    return payload


async def _elapsed_since_last_access(now: datetime) -> str | None:
    session = get_request_session()
    if session is None or not session.session_id:
        return None
    try:
        from menhir.mcp.telemetry import telemetry_store

        last_accessed = await asyncio.to_thread(
            telemetry_store.get_session_last_accessed, session.session_id)
        last_dt = parse_iso8601(last_accessed)
    except Exception:
        # Optional telemetry cannot fail recall.
        return None
    if last_dt is None:
        return None
    delta = now - last_dt
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{max(0, int(delta.total_seconds() / 60))}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{delta.days}d"


async def recall_memories(
    query: str,
    preset: str = "knowledge",
    limit: int | None = None,
    file_context: str = "",
    file_context_project: str = "",
    namespace: str = "",
    include_invalidated: bool = False,
    compact: bool | None = None,
    trace: bool = False,
    source_memory_limit: int | None = None,
    include_warden_status: bool = False,
) -> str:
    """Search memories by semantic similarity. Returns ranked results with relevance scores.

    A memory just saved appears here once it has been processed. Recall does not wait for that; the
    note says how many memories are still being processed.

    Args:
        query: What to search for. Natural language works best.
        preset: Ranking strategy — "knowledge" (default), "recent", "connected". Also accepts "emotional" and "conflict" (partial — weight balance only, no domain signals yet).
        limit: Max results to return (default 5). An explicit limit overrides the default rerank cap, up to 50 results.
        file_context: Optional file path — boosts memories linked to this file and its structural neighbors. Accepts absolute or relative paths.
        file_context_project: Optional project name for file_context disambiguation. Auto-detected if omitted.
        namespace: Optional silo to scope this operation to. Empty = default/global behavior.
        include_invalidated: When True, a memory's facts include every superseded one. Default False = current facts first, then at most two superseded ones, labelled as such.
        compact: True to drop per-item explainability (breakdown sub-scores, type) and candidates_evaluated, keeping only the decision-relevant fields (name, scope, score, relevance, summary, uuid), and return at most 5 source memories (plus any session neighbours) of 1000 chars each by default; an explicit source_memory_limit sets the count cap. None defers to the MENHIR_RECALL_COMPACT env default (off).
        trace: Include available retrieval diagnostics, not additional source text.
        include_warden_status: Include detailed Warden execution diagnostics (default false). Brief incomplete-check notices remain visible.
        source_memory_limit: Per-call size of the additive source-memory section (raw episode memories with their time, kept NEXT TO the ranked results, never fused into them). None = deployment default (on); 0 = off for this call; 1..50 = that many entries for this call. The section carries SESSION-scoped raw episodes, so it is off whenever include_session is false (promoted knowledge only); this tool always recalls with include_session=true.

    Returns:
        Ranked memory results with scores and explainability breakdown.
    """

    return await RecallMemoriesTool().execute(
        query=query, preset=preset, limit=limit,
        file_context=file_context, file_context_project=file_context_project,
        namespace=namespace,
        include_invalidated=include_invalidated,
        compact=compact,
        include_warden_status=include_warden_status,
        trace=trace,
        source_memory_limit=source_memory_limit,
    )


class RecallMemoriesTool(BaseJsonTool):
    name = "recall_memories"
    scope = ToolScope.NAMESPACED
    required_tier = "readonly"
    title = "Recall Memories"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    open_world_hint = False
    description = (
        "Find recorded decisions, reasons, incidents, preferences and constraints using "
        "vector/full-text retrieval and contextual ranking."
    )

    async def endpoint(
        self,
        query: str,
        preset: str = "knowledge",
        limit: int | None = None,
        file_context: str = "",
        file_context_project: str = "",
        namespace: str = "",
        include_invalidated: bool = False,
        compact: bool | None = None,
        trace: bool = False,
        source_memory_limit: int | None = None,
        include_warden_status: bool = False,
    ) -> str:
        """Name the component and decision in query. Start with one focused query;
        rephrase if needed. limit defaults to 5. An explicit limit overrides the
        default rerank cap, up to 50 results. preset defaults to knowledge;
        recent and connected change ranking. emotional and conflict are also
        accepted ranking presets, not dedicated search modes.

        file_context adds file-linked context; supply file_context_project to
        identify the current project even without a file. Treat a preference with
        preference_scope.applies_here=false as context only. namespace scopes the operation,
        subject to the client's configured pin.

        Returns ranked memory summaries, UUIDs, available temporal facts and
        warnings, plus a separate source_memories section of raw source episodes
        by default. Use get_provenance(node_uuid=...) on an entity/View result
        to inspect linked source excerpts.

        changed_values, on a result or a source memory, lists a value its text
        states and the later one, with both dates. Use the later value for now and
        the earlier one for back then. A repeat names only the later value.
        later_value marks the fact it belongs to.

        Up to two superseded facts are shown in short by default, after the current
        ones, unless changed_values covers them. include_invalidated=true retains
        all of them in full on returned results; it does not search all historical
        episodes.
        compact=true omits per-item type/breakdown and candidates_evaluated, and
        returns at most 5 source memories by default (session neighbours come on
        top) without enabling the lane when disabled, and cuts each to 1000 chars, ending cut entries with "…" and
        truncated=true; an explicit source_memory_limit sets the count cap.
        Omitting compact uses the server default. trace=true requests retrieval
        diagnostics when available; it does not retrieve source text.
        include_warden_status=true shows configured versus applied guards and coverage gaps.

        Scores indicate retrieval relevance, not truth. Check dates, conflicts,
        stale-anchor warnings and response notes. Empty results do not establish
        that no relevant memory exists.
        """
        if limit is not None and limit < 1:
            # #670: limit=0 used to return an empty list with nothing said.
            raise McpToolRefusal(f"Invalid limit {limit!r}: limit must be at least 1.")
        if source_memory_limit is not None and not 0 <= source_memory_limit <= 50:
            raise McpToolRefusal("source_memory_limit must be between 0 and 50.")
        backend = self.get_backend()
        compact = _resolve_compact(compact)
        # A per-call positive limit enables the lane even when the deployment default is off.
        # Leave omitted limits omitted, then apply presentation bounds uniformly for all backends.
        try:
            result = await backend.recall(
                query,
                preset=preset,
                limit=5 if limit is None else limit,
                **({"limit_is_explicit": True} if limit is not None else {}),
                include_session=True,
                file_context=file_context or None,
                file_context_project=file_context_project or None,
                namespace=namespace or None,
                include_invalidated=include_invalidated,
                **({"include_warden_status": True} if include_warden_status else {}),
                trace=trace,
                source_memory_limit=source_memory_limit,
            )
        except (InvalidQueryPresetError, InvalidTemporalCutoff) as exc:
            raise McpToolRefusal(str(exc)) from exc
        now = datetime.now(timezone.utc)
        retrieved_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        elapsed_since_last_access = await _elapsed_since_last_access(now)

        spelled: set[str] = set()  # Changes this response has already given in full.
        payload: dict = {
            "retrieved_at": retrieved_at,
            "query": query,
            "preset": result.get("preset"),
            "count": len(result.get("results", [])),
            "items": [
                _compact_scored_item(
                    SimpleNamespace(**scored), compact=compact, spelled=spelled)
                for scored in result.get("results", [])
            ],
        }
        if not compact:
            payload["candidates_evaluated"] = result.get("candidates_evaluated", 0)
        if result.get("note"):
            payload["note"] = result.get("note")
        if result.get("query_hint"):
            payload["query_hint"] = result.get("query_hint")
        if result.get("authority_layer"):
            # Decision-relevant and already bounded by recall (7.J), so compact mode retains it.
            payload["authority_layer"] = result.get("authority_layer")
        if result.get("entity_profiles"):
            # Additive entity-profile section (MENHIR_ENTITY_PROFILE_RECALL): surfaced only when the
            # flag built profiles, so the flag-off / no-profile output is unchanged.
            payload["entity_profiles"] = result.get("entity_profiles")
        if result.get("source_memories"):
            source_memories = result["source_memories"]
            if compact:
                cap = _COMPACT_SOURCE_MEMORY_LIMIT if source_memory_limit is None else source_memory_limit
                payload.update(_compact_sources(source_memories, cap))
            else:
                payload["source_memories"] = source_memories
            # After the cut, so the full label is never on an entry that was left out.
            payload["source_memories"] = [
                _with_change_labels(entry, spelled) for entry in payload.get("source_memories") or ()]
        if include_warden_status and result.get("warden_status") is not None:
            payload["warden_status"] = result["warden_status"]
        if result.get("warden_notice"):
            payload["warden_notice"] = result["warden_notice"]
        if trace and result.get("trace") is not None:
            payload["trace"] = result.get("trace")
        if elapsed_since_last_access is not None:
            payload["elapsed_since_last_access"] = elapsed_since_last_access
        if not payload["items"] and not payload.get("source_memories"):
            # #671: an empty result under a namespace that holds nothing is not "no history".
            ns_note = await namespace_note(backend, namespace)
            if ns_note:
                payload["namespace_note"] = ns_note
        return self.render_recall_json(
            payload, log_context={"namespace": namespace or None, "limit": limit}
        )
