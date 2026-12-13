"""Overlay planning: dataclasses and per-item placement.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
from typing import Mapping, Sequence
from menhir.infrastructure.anchored_time_core import (
    _log,
    PROMPT_VERSION,
    DATED_BASES,
    ATTACH_AGREE,
    ATTACH_REJECTED,
    ATTACH_UNVERIFIED,
    PLANNING_ERROR,
    GUARD_ERROR,
)
from menhir.infrastructure.anchored_time_items import granularity_of, _aware, _graphiti_dates
from menhir.infrastructure.anchored_time_placement import _place, window_midpoint
from menhir.infrastructure.anchored_time_prompt import _frames, _clean_str

@dataclass(frozen=True)
class EdgeTimeInput:
    uuid: str
    fact: str
    valid_at: datetime | None
    invalid_at: datetime | None


@dataclass(frozen=True)
class AnchoredTimeResult:
    """Per-fact resolver outcome; the in-memory data contract P2 will persist (P1 persists none)."""

    edge_uuid: str
    fact_index: int
    expression: str | None
    basis: str
    kind: str
    granularity: str | None
    window_start: date | None
    window_end: date | None
    anchor_ref: str | None
    anchor_offset: dict | None
    planned_window: tuple[date | None, date | None] | None
    guard: str | None
    written: bool
    reason: str
    graphiti_valid_at: datetime | None
    new_valid_at: datetime | None
    #: From the window placement: "two_options", "year_ambiguous", "ambiguous_anchor" or None.
    ambiguity: str | None = None
    #: P3: the edge's own ``invalid_at`` at extraction time, set only when
    #: the anchored-time switch (MENHIR_ANCHORED_TIME_RESOLVER) is on and the edge is a classified point event or state.
    world_end: datetime | None = None


@dataclass
class AnchoredTimeReport:
    """Per-episode telemetry on the extraction receipt."""

    status: str = "pending"
    reason: str = ""
    prompt_version: str = PROMPT_VERSION
    model: str = ""
    facts: int = 0
    overridden: int = 0
    kept_inside_window: int = 0
    plan_not_written: int = 0
    #: Items whose planning or guard raised (reason ``planning_error``, a coding bug); kept out of
    #: ``results`` so no false outcome is persisted for them. Nothing replays them: repairing one
    #: after a fix is a manual step.
    planning_errors: int = 0
    #: Items the resolver returned with a mistyped field (guard "malformed", reason ``guard``): bad
    #: model output, distinct from "no time stated".
    malformed_items: int = 0
    guard_drops: tuple[int, ...] = ()
    missing_events: int = 0
    latency_s: float | None = None
    cached: bool = False
    results: tuple[AnchoredTimeResult, ...] = field(default_factory=tuple)
    #: P2 persist step outcome (anchored_time_persist): "" not attempted, else ok/error/no_rows/...
    persist: str = ""
    persisted: int = 0
    #: The add_episode invocation that produced this report (graphiti_extraction_policy
    #: anchored_time_owner); only that invocation may persist it.
    owner: str | None = None
    #: P3: world-end expiry (MENHIR_ANCHORED_TIME_RESOLVER) was on for this episode. ``world_end_kept`` counts the
    #: ``WORLD_END`` answers MenhirEdgeExpiryHook gave; ``stamped`` counts the edges the persist
    #: step labelled ``time_expiry = 'world_end'``.
    expiry: bool = False
    world_end_kept: int = 0
    stamped: int = 0
    #: Attach check (MENHIR_ANCHORED_TIME_RESOLVER): set when the blind check ran for this episode's decisions
    #: (``attach_model`` non-empty means the persisted contract is ``at2``). ``attach_status`` is
    #: "" (check off), "no_candidates", "ok", or the check call's failure status.
    attach_prompt_version: str = ""
    attach_model: str = ""
    attach_status: str = ""
    attach_candidates: int = 0
    attach_rejected: int = 0
    attach_unverified: int = 0
    attach_latency_s: float | None = None


def plan_overlay(
    edges: Sequence[EdgeTimeInput],
    items: dict[int, dict],
    speech_date: date,
    speech_tz: tzinfo | None = None,
    attach: Mapping[int, str] | None = None,
    *,
    log_errors: bool = True,
) -> list[AnchoredTimeResult]:
    """Decide the ``valid_at`` overlay for every edge. Pure: same inputs, same decisions.

    An item whose planning raises gets reason ``planning_error`` (nothing written) and one warning
    with the item index, the exception class and its frames, never its message; the other items
    are planned as usual. ``log_errors=False`` silences that warning for a repeat call.

    ``attach`` (the blind check under MENHIR_ANCHORED_TIME_RESOLVER) maps fact index to the blind check's decision. When
    given, a fact that would be written is written only on ``ATTACH_AGREE``; otherwise its reason
    is the decision (a missing index is ``ATTACH_UNVERIFIED``), and a state window past the speech
    date gets its own reason ``state_future``. ``None`` is exactly the behavior without the check.

    ``valid_at`` = window midpoint at 00:00 UTC, written only when the basis is dated, the window
    is closed, the fact is not a plan, Graphiti's value is missing or its speech-date default and
    outside the window, neither the window nor any anchor it derives from is two candidate days,
    every fact index and anchor is within ``edges``, the item has no ``state_start`` guard, a state's
    window does not reach past the speech date, and the edge's ``invalid_at`` would stay after it.
    Everything else keeps Graphiti's value: a date Graphiti resolved itself is never overridden.
    """
    results: list[AnchoredTimeResult] = []
    for i, edge in enumerate(edges):
        if (items.get(i) or {}).get("guard") == GUARD_ERROR:  # a guard already failed on this item
            results.append(_planning_error(i, edge))
            continue
        try:
            results.append(_plan_item(edges, items, i, edge, speech_date, speech_tz, attach))
        except Exception as exc:  # one item's failure never takes the batch with it
            if log_errors:
                _log.warning("anchored_time: item %d edge %s planning_error %s at %s", i, edge.uuid,
                             type(exc).__name__, _frames(exc))
            results.append(_planning_error(i, edge))
    return results


def _planning_error(i: int, edge: EdgeTimeInput) -> AnchoredTimeResult:
    """The result of an item whose planning raised: unresolved, nothing written, and a distinct
    reason so a coding bug is not mistaken for an unplaceable time. The caller keeps it out of the
    persisted contract."""
    return AnchoredTimeResult(
        edge_uuid=edge.uuid, fact_index=i, expression=None, basis="none", kind="none", granularity=None,
        window_start=None, window_end=None, anchor_ref=None, anchor_offset=None, planned_window=None,
        guard=None, written=False, reason=PLANNING_ERROR, graphiti_valid_at=None, new_valid_at=None,
    )


def _plan_item(
    edges: Sequence[EdgeTimeInput],
    items: dict[int, dict],
    i: int,
    edge: EdgeTimeInput,
    speech_date: date,
    speech_tz: tzinfo | None,
    attach: Mapping[int, str] | None,
) -> AnchoredTimeResult:
    item = items.get(i) or {}
    basis = _clean_str(str(item.get("basis") or "none"))
    kind = _clean_str(str(item.get("kind") or "point_event"))
    window, ambiguity = (_place(speech_date, items, i, len(edges)) if basis in DATED_BASES
                         else (None, None))
    start, end = window if window else (None, None)
    anchor = item.get("anchor") if isinstance(item.get("anchor"), dict) else None
    anchor_ref = None
    if anchor:
        idx = anchor.get("fact")
        if isinstance(idx, int) and 0 <= idx < len(edges) and idx != i:
            anchor_ref = edges[idx].uuid
        elif anchor.get("event"):
            anchor_ref = _clean_str(str(anchor.get("event")))
    offset = item.get("offset") if isinstance(item.get("offset"), dict) else None
    cal = item.get("calendar") if isinstance(item.get("calendar"), dict) else None
    new_valid_at = None
    if not item:
        reason = "no_item"
    elif basis not in DATED_BASES:
        reason = "guard" if item.get("guard") else "undated"
    elif window is None or start is None or end is None:
        reason = "open_or_unplaceable"
    elif kind == "plan":
        reason = "plan"
    else:
        mid = window_midpoint((start, end))
        candidate = datetime(mid.year, mid.month, mid.day, tzinfo=timezone.utc)
        g_dates = _graphiti_dates(edge.valid_at, speech_tz) if edge.valid_at is not None else set()
        if item.get("guard") == "state_start" or (kind == "state" and end > speech_date):
            # The time dates another event, or a state not begun when it was said, so its window
            # is not this fact's start even when Graphiti's date falls inside it.
            reason = ("state_future" if attach is not None and item.get("guard") != "state_start"
                      else "state_start")
        elif any(start <= d <= end for d in g_dates):
            reason = "graphiti_inside_window"
        elif g_dates and speech_date not in g_dates:
            # Offline over 18 runs: overriding Graphiti's own dates only ever lost facts.
            reason = "graphiti_resolved"
        elif ambiguity:  # "two_options", "year_ambiguous", or "ambiguous_anchor" from an anchor
            reason = ambiguity
        elif edge.invalid_at is not None and _aware(edge.invalid_at) <= candidate:
            reason = "would_invert_interval"
        elif attach is not None and attach.get(i) != ATTACH_AGREE:
            # V1-V3: the blind check did not point at the same words with the right relation.
            reason = ATTACH_REJECTED if attach.get(i) == ATTACH_REJECTED else ATTACH_UNVERIFIED
        else:
            reason = "written"
            new_valid_at = candidate
    expression = item.get("expression")
    return AnchoredTimeResult(
        edge_uuid=edge.uuid,
        fact_index=i,
        expression=_clean_str(expression) if isinstance(expression, str) else None,
        basis=basis,
        kind=kind,
        granularity=granularity_of(item) if basis in DATED_BASES else None,
        window_start=start,
        window_end=end,
        anchor_ref=anchor_ref,
        anchor_offset=offset or cal,
        planned_window=(start, end) if kind == "plan" and window else None,
        guard=item.get("guard") if isinstance(item.get("guard"), str) else None,
        written=new_valid_at is not None,
        reason=reason,
        graphiti_valid_at=edge.valid_at,
        new_valid_at=new_valid_at,
        ambiguity=ambiguity,
    )
