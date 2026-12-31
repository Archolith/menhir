"""Bitemporal fact metadata (R3 rung B / Chronostratum Rung 1).

menhir facts (graphiti :RELATES_TO edges) carry four timestamps that must NOT be
collapsed into "fact + timestamp":

    world time  -- when the fact was true:        valid_at / invalid_at
    belief time -- when menhir knew it:           created_at / expired_at

The clock model (menhir-temporal-chronostratum-plan.md), as deterministic filters:

    current belief recall:   expired_at IS NULL
    history / belief-drift:  include expired_at IS NOT NULL
    as-of (world time):      valid_at <= as_of   AND (invalid_at IS NULL OR invalid_at > as_of)
    what-did-we-know-then:   created_at <= known_as_of AND (expired_at IS NULL OR expired_at > known_as_of)

This is the deterministic temporal substrate. It is the single PRODUCER of the
current/superseded/validity signal; the belief currentness policy (belief.py) is the
CONSUMER that turns it into an assertion decision. Keeping production here (deterministic,
git-groundable) and policy there avoids two copies of supersession logic drifting apart.

Pure functions over ISO-8601 timestamps; no graph access.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any


def parse_iso8601(value: Any) -> datetime | None:
    """Canonical tolerant parse for a timestamp read back out of Neo4j. Returns None if absent or
    unparseable (never raises); a naive result is treated as UTC so callers may always compare.

    `toString(n.valid_at)` renders as ``2026-07-21T19:13:04.572Z[UTC]`` -- a trailing zone-id
    suffix that ``datetime.fromisoformat`` rejects. Stripping it is the whole point of this
    function: without it every read-back timestamp parses to None and each caller then fails in
    its own way (the fold collapsed to its _EPOCH fallback and abstained; the LWW guard fell open
    and stopped firing). That bug was found and fixed three separate times in three copies of this
    parser, so it lives here once now. Anything parsing a Neo4j timestamp MUST use this."""
    if not value:
        return None
    text = str(value).strip()
    bracket = text.find("[")
    if bracket != -1:                       # drop a trailing zone-id suffix like "[UTC]"
        text = text[:bracket]
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


_EARLIEST_SORT_TIME = datetime.min.replace(tzinfo=timezone.utc)


def iso8601_sort_key(value: object) -> tuple[bool, datetime]:
    """Order known read-back timestamps by instant, grouping invalid ones with missing.

    Ascending callers keep unknown times first; descending callers keep them last.
    This is a sort key only: it does not rewrite timestamps or decide as-of eligibility.
    """
    parsed = parse_iso8601(value)
    if parsed is None:
        return False, _EARLIEST_SORT_TIME
    return True, parsed


#: CF-55: the bitemporal filters below now use the canonical parser, as its own docstring says
#: everything reading a Neo4j timestamp must.
#:
#: There WAS a 4th copy here that did not strip the zone-id suffix, kept separate on the
#: reasoning that switching it "would change what the bitemporal filters consider parseable,
#: i.e. real recall-behaviour change -- so it is a decision, not a cleanup." That was right about
#: the risk and silent about the current behaviour already being wrong: `toString()` is exactly
#: the format recall projects these fields in, the old parser returned None for it, and an
#: unparseable bound is SKIPPED rather than raised (`if va is not None and va > pivot`). So every
#: bound silently stopped constraining and every filter returned True. Fail-open by construction,
#: on the one format production actually produces.
#:
#: Results on any enabled path will change: inputs that were passing incorrectly will start being
#: excluded. That is the fix, not a regression.
#:
#: A second defect goes with it. The old parser returned NAIVE datetimes for unsuffixed input,
#: while a pivot parsed from an offset-bearing string is aware -- comparing the two raises
#: TypeError. `parse_iso8601` treats a naive result as UTC, so every comparison below is now
#: between two aware values.
_parse = parse_iso8601


def search_valid_at_allows(value: object) -> bool:
    """An absent legacy bound is unknown and kept; a present bound must parse.

    A future bound is kept: future facts are labelled ``future`` downstream by the recall
    warden, never refused at search.
    """
    if value is None:
        return True
    return parse_iso8601(value) is not None


@dataclass(frozen=True)
class FactTemporal:
    """The four bitemporal stamps on a fact (any may be absent)."""

    valid_at: str | None = None      # world: became true
    invalid_at: str | None = None    # world: stopped being true
    created_at: str | None = None    # belief: menhir learned it
    expired_at: str | None = None    # belief: menhir stopped believing it


class TemporalRole(str, Enum):
    """How a fact relates to the query's time — surfaced to the agent, not collapsed."""

    CURRENT = "current"              # current belief, valid at the reference time
    HISTORICAL = "historical"       # belief expired (superseded in belief time)
    NOT_YET_VALID = "not_yet_valid" # world-validity starts after the reference time
    EXPIRED_WORLD = "expired_world" # no longer true in the world (invalid_at passed)
    NOT_YET_KNOWN = "not_yet_known" # learned AFTER the as-of point (temporal leakage)
    UNKNOWN = "unknown"
    INVALID_BOUNDS = "invalid_bounds"
    FUTURE = "future"


class TemporalQuery(str, Enum):
    """The temporal lens a recall applies."""

    CURRENT_BELIEF = "current_belief"  # what menhir currently believes (expired_at IS NULL)
    AS_OF_WORLD = "as_of_world"        # what was true in the world at as_of
    AS_KNOWN_AT = "as_known_at"        # what menhir knew at known_as_of


class InvalidTemporalCutoff(ValueError):
    """A caller explicitly requested a cutoff that is not a valid ISO date/time."""


def temporal_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_temporal_cutoff(value: str) -> datetime:
    """UTC calendar dates include their entire day; explicit offsets remain intact."""
    if not isinstance(value, str):
        raise InvalidTemporalCutoff("Invalid temporal cutoff; use an ISO date or timestamp")
    text = value.strip()
    if len(text) == 10:
        try:
            return datetime.combine(date.fromisoformat(text), time.max, timezone.utc)
        except ValueError:
            pass
    pivot = _parse(text)
    if pivot is None:
        raise InvalidTemporalCutoff("Invalid temporal cutoff; use an ISO date or timestamp")
    return pivot


@dataclass(frozen=True)
class RecallTemporalContext:
    """One immutable recall clock and, when provided, the explicit as-of cutoff."""

    now: datetime
    cutoff: datetime | None = None
    world_only: bool = False
    cutoff_text: str | None = None
    knowledge_only: bool = False

    @classmethod
    def capture(cls, as_of: str | None = None, *, world_only: bool = False,
                knowledge_only: bool = False, now: datetime | None = None) -> "RecallTemporalContext":
        return cls(now if now is not None else temporal_now(),
                   parse_temporal_cutoff(as_of) if as_of is not None else None, world_only, as_of,
                   knowledge_only)

    @property
    def pivot(self) -> datetime:
        return self.cutoff if self.cutoff is not None else self.now


def temporal_fact_metadata(metadata: Mapping[str, Any]) -> FactTemporal:
    def _read(name: str) -> str | None:
        value = metadata.get(name)
        return None if value is None else str(value)

    expired = _read("expired_at")
    if not expired and metadata.get("superseded"):
        expired = "superseded"
    return FactTemporal(_read("valid_at"), _read("invalid_at"), _read("created_at"), expired)


def holds_until_change(row: Mapping[str, Any], context: RecallTemporalContext) -> bool:
    """True for a fact edge withdrawn only because a replacement that starts later is known.

    Graphiti sets ``expired_at`` when it learns of a replacement, even one dated ahead, and ends
    the old fact at that date, so the old fact is still true until its ``invalid_at``. For fact
    edges only: a node's ``expired_at`` is a real withdrawal.
    """
    if not row.get("expired_at") or row.get("ended_by_reason") == "own_end":
        return False
    start, end = _parse(row.get("valid_at")), _parse(row.get("invalid_at"))
    return start is not None and end is not None and start < end and end > max(context.pivot, context.now)


def fact_edge_temporal(row: Mapping[str, Any], context: RecallTemporalContext) -> FactTemporal:
    """The stamps of a fact edge, without the withdrawal while the fact still holds."""
    stamps = temporal_fact_metadata(row)
    return replace(stamps, expired_at=None) if holds_until_change(row, context) else stamps


def _bound(value: str | None) -> datetime | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    parsed = _parse(value)
    if parsed is None:
        raise ValueError("unparseable fact bound")
    return parsed


def is_current_belief(fact: FactTemporal, *, now: datetime | None = None) -> bool:
    """No temporal contradiction to current belief; wholly undated legacy rows stay eligible."""
    return temporal_role(fact, now=now) in (TemporalRole.CURRENT, TemporalRole.UNKNOWN)


def is_valid_at(fact: FactTemporal, as_of: str) -> bool:
    """World-time only: valid_at <= as_of < invalid_at."""
    pivot = parse_temporal_cutoff(as_of)
    try:
        start, end = _bound(fact.valid_at), _bound(fact.invalid_at)
    except ValueError:
        return False
    return (start is None or start <= pivot) and (end is None or end > pivot)


def was_known_at(fact: FactTemporal, known_as_of: str) -> bool:
    """Knowledge-time only: created_at <= as_of < expired_at."""
    pivot = parse_temporal_cutoff(known_as_of)
    try:
        learned, expired = _bound(fact.created_at), _bound(fact.expired_at)
    except ValueError:
        return False
    return (learned is None or learned <= pivot) and (expired is None or expired > pivot)


def matches_query(fact: FactTemporal, query: TemporalQuery, *,
                  as_of: str | None = None, now: datetime | None = None) -> bool:
    if as_of is None:
        return is_current_belief(fact, now=now)
    if query is TemporalQuery.AS_OF_WORLD:
        return is_valid_at(fact, as_of)
    if query is TemporalQuery.AS_KNOWN_AT:
        return was_known_at(fact, as_of)
    return temporal_role(fact, as_of=as_of, now=now) in (TemporalRole.CURRENT, TemporalRole.UNKNOWN)


def temporal_role(
    fact: FactTemporal,
    *,
    as_of: str | None = None,
    check_known_at: bool = True,
    now: datetime | None = None,
    context: RecallTemporalContext | None = None,
) -> TemporalRole:
    """Distinguish world validity from when the belief was learned or withdrawn.

    Retrospective world-time questions may use later evidence, but do not reassert a
    currently withdrawn belief as valid. Historical belief uses its own cutoff for BOTH
    learning and withdrawal; a later correction cannot erase what was known then.
    """
    ctx = context or RecallTemporalContext.capture(as_of, world_only=not check_known_at, now=now)
    pivot = ctx.pivot
    sentinel = isinstance(fact.expired_at, str) and fact.expired_at.strip().casefold() == "superseded"
    try:
        start = _bound(fact.valid_at)
        # A world end may have been recorded by a later correction. Historical knowledge
        # uses its own learned/withdrawn bounds and cannot retroactively consume that end.
        end = None if ctx.knowledge_only else _bound(fact.invalid_at)
        learned = None if ctx.world_only else _bound(fact.created_at)
        expired = None if sentinel else _bound(fact.expired_at)
    except ValueError:
        return TemporalRole.INVALID_BOUNDS
    if learned is not None and learned > min(pivot, ctx.now):
        return TemporalRole.NOT_YET_KNOWN
    if sentinel:
        return TemporalRole.INVALID_BOUNDS if ctx.cutoff is not None and not ctx.world_only else TemporalRole.HISTORICAL
    knowledge_pivot = ctx.now if ctx.world_only else pivot
    if expired is not None and expired <= knowledge_pivot:
        return TemporalRole.HISTORICAL
    if start is not None and start > pivot:
        # Ordinary recall (no explicit cutoff): a future-dated memory is labeled, not refused.
        return TemporalRole.FUTURE if ctx.cutoff is None else TemporalRole.NOT_YET_VALID
    if end is not None and end <= pivot:
        return TemporalRole.EXPIRED_WORLD
    if start is not None and start > ctx.now:
        return TemporalRole.FUTURE
    return TemporalRole.CURRENT if any((start, end, learned, expired)) else TemporalRole.UNKNOWN


_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


def world_time_key(fact: FactTemporal) -> tuple[tuple[bool, datetime], tuple[bool, datetime]]:
    """Sort key by world time (valid_at), then belief time (created_at); missing sorts last.

    Ordering keys on when a fact was TRUE, not when menhir learned it — so a memory
    ingested late still threads into its correct chronological place (Chronostratum Rung 3,
    ingestion-order independence)."""
    valid, created = _parse(fact.valid_at), _parse(fact.created_at)
    return (valid is None, valid or _FAR_FUTURE), (created is None, created or _FAR_FUTURE)


def order_by_world_time(facts: list[tuple[str, FactTemporal]]) -> list[str]:
    """Return fact ids ordered by world time, independent of the input (ingestion) order.

    The keystone of ingestion-order independence: feed facts in any order (scrambled
    ingestion) and get the true chronological timeline back, because ordering uses
    valid_at, not created_at/insertion order. Deterministic (id breaks ties)."""
    return [fid for fid, _ in sorted(facts, key=lambda pair: (*world_time_key(pair[1]), pair[0]))]


def format_temporal_provenance(
    fact: FactTemporal, *, as_of: str | None = None, check_known_at: bool = True,
    now: datetime | None = None,
) -> str:
    """Render a fact's happened-time vs learned-time for the agent (Chronostratum Rung 1C).

    The point is to NOT flatten world-time and belief-time into one date:
        happened  = valid_at   (when it was true in the world)
        learned   = created_at  (when menhir came to believe it)
        no longer believed since = expired_at (belief invalidation)
        stopped being true at    = invalid_at (world invalidation)

    Produces a compact, deterministic label, e.g.
        "happened 2026-01-05, learned 2026-01-07"
        "happened 2026-01-07, learned 2026-01-07, no longer believed since 2026-01-08".
    """
    parts: list[str] = []
    if fact.valid_at:
        parts.append(f"happened {fact.valid_at}")
    if fact.created_at:
        parts.append(f"learned {fact.created_at}")
    if fact.invalid_at:
        parts.append(f"stopped being true {fact.invalid_at}")
    if fact.expired_at:
        parts.append(f"no longer believed since {fact.expired_at}")
    if not parts:
        return "no temporal information"
    label = ", ".join(parts)
    role = temporal_role(fact, as_of=as_of, check_known_at=check_known_at, now=now)
    return f"{label} [{role.value}]"


def _edges_held_until_change(
    fact_temporal: Mapping[str, Any], context: RecallTemporalContext | None,
) -> list[Mapping[str, Any]]:
    """The expired edges in ``ends_later`` that are still true. The query only narrows by day."""
    ctx = context or RecallTemporalContext.capture()
    return [
        edge for edge in fact_temporal.get("ends_later") or ()
        if holds_until_change({**edge, "expired_at": True}, ctx)
    ]


def derive_edge_temporal_projection(
    fact_temporal: Mapping[str, Any] | None, *, include_replaced: bool = False,
    context: RecallTemporalContext | None = None,
) -> dict[str, Any]:
    """Conservatively project tenant-scoped RELATES_TO edge temporal state onto an :Entity (#579).

    Respects the #350 per-fact supersession invariants:
      - No same-namespace fact edges -> empty projection (fall back to node timestamps).
      - Mixed active + expired edges -> entity stays CURRENT (never marked expired/historical).
      - All same-namespace fact edges belief-expired (active == 0, expired > 0) ->
        ``all_facts_expired=True`` (flagged historical by TemporalOracle/Warden, not hard-refused).
      - Active edges -> project world-time bounds only when EVERY active edge supplies that
        bound cleanly (``valid_at`` = earliest active start; ``invalid_at`` = latest active end),
        so ``QueryContext.as_of_time`` never falsely rejects an entity with an open-bounded edge.
      - ``include_replaced`` (a past world-time date): when active and replaced edges are mixed, the
        same rule reads every edge, because a replaced fact may be the one that held on that date.
      - An edge replaced by one that starts later (``ends_later``) is active until that change.
    """
    if not fact_temporal:
        return {}
    try:
        total = int(fact_temporal.get("total") or 0)
        active = int(fact_temporal.get("active") or 0)
        expired = int(fact_temporal.get("expired") or 0)
    except (TypeError, ValueError):
        return {}  # malformed counts: fall back to node timestamps (S3.3.3/F07)
    if total <= 0:
        return {}
    held = _edges_held_until_change(fact_temporal, context)
    active, expired = active + len(held), expired - len(held)
    if active == 0 and expired > 0:
        return {"all_facts_expired": True}
    if active <= 0:
        return {}

    all_edges = include_replaced and expired > 0
    prefix, needed = ("all_", total) if all_edges else ("", active)
    extra = [] if all_edges else held
    projected: dict[str, Any] = {}
    valid_raws = [str(v) for v in (fact_temporal.get(f"{prefix}valid_ats") or ()) if v]
    valid_raws += [str(edge["valid_at"]) for edge in extra]
    if len(valid_raws) == needed:
        parsed_valid: list[tuple[datetime, str]] = []
        for raw in valid_raws:
            dt = parse_iso8601(raw)
            if dt is None:
                parsed_valid = []
                break
            parsed_valid.append((dt, raw))
        if parsed_valid:
            projected["valid_at"] = min(parsed_valid, key=lambda pair: (pair[0], pair[1]))[1]

    invalid_raws = [str(v) for v in (fact_temporal.get(f"{prefix}invalid_ats") or ()) if v]
    invalid_raws += [str(edge["invalid_at"]) for edge in extra]
    if len(invalid_raws) == needed:
        parsed_invalid: list[tuple[datetime, str]] = []
        for raw in invalid_raws:
            dt = parse_iso8601(raw)
            if dt is None:
                parsed_invalid = []
                break
            parsed_invalid.append((dt, raw))
        if parsed_invalid:
            projected["invalid_at"] = max(parsed_invalid, key=lambda pair: (pair[0], pair[1]))[1]

    return projected
