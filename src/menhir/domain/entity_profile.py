"""Entity profile domain: pure classification and assembly for one entity.

Pure and offline: no IO, no asyncio. Plain dict rows in, frozen dataclasses
out. All date comparisons use ``parse_iso8601`` on parsed datetimes, never
string comparison. The service layer reads rows and passes them here; this
module decides current vs past facts, disputes, names, and scalar values,
and applies every output cap in ``assemble_profile`` (the one place).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from menhir.domain.assertion_operations import sets_value
from menhir.domain.profile_relations import Relation
from menhir.domain.scalar_changes import EntityValues, SlotChanges, ValueChange
from menhir.domain.scalar_state_fold import AMBIGUOUS_ANCHOR
from menhir.domain.temporal import RecallTemporalContext, holds_until_change, parse_iso8601
from menhir.domain.typed_assertion import normalize_scalar, slot_of

MAX_FACTS = 200
MAX_SURFACES = 50
MAX_NAMES = 20
#: Hard cap on the per-(episode, surface) MENTIONS rows read for name grouping and bands.
MENTION_SURFACE_ROWS = 500
LATEST_PAST_FACTS = 10
LATEST_CHANGES = 1
ALL_CHANGES = 20
LATEST_REPLACES = 1
#: Cap on a fact's distinct supporting-episode uuids (matches ``profile_relations``' default).
MAX_EPISODES = 10

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class PastFact:
    uuid: str
    text: str
    relation: str | None
    source_uuid: str
    source_name: str | None
    target_uuid: str
    target_name: str | None
    kind: str
    by_uuid: str | None
    by_text: str | None
    changed_at: str | None
    said_at: str | None
    learned_at: str | None
    tier: str | None
    #: Best identity band among this entity's MENTIONS surfaces on the fact's
    #: supporting episodes ("high"/"medium"/"low"), or ``None`` when none is scored.
    #: Additive: dropped from the payload entirely when nothing is scored anywhere.
    attribution: str | None = None
    #: Distinct supporting-episode uuids of the fact row (``r.episodes``), in order, capped at
    #: ``MAX_EPISODES``. Additive: feeds relation views only; never serialized in a fact payload.
    episodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Fact:
    uuid: str
    text: str
    relation: str | None
    source_uuid: str
    source_name: str | None
    target_uuid: str
    target_name: str | None
    valid_at: str | None
    tier: str | None
    disputed: bool = False
    replaces: tuple[PastFact, ...] = ()
    #: Best identity band among this entity's MENTIONS surfaces on the fact's
    #: supporting episodes, or ``None`` when none is scored. Additive; see ``PastFact``.
    attribution: str | None = None
    #: Distinct supporting-episode uuids of the fact row (``r.episodes``), in order, capped at
    #: ``MAX_EPISODES``. Additive: feeds relation views only; never serialized in a fact payload.
    episodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Dispute:
    kept_uuid: str
    kept_text: str
    cause_uuid: str
    cause_text: str
    kept_by: str | None
    tier: str | None


@dataclass(frozen=True)
class NameCount:
    name: str
    count: int


@dataclass(frozen=True)
class ValueView:
    attribute: str
    scope: str
    value_kind: str
    unit: str
    value: Any
    since: str | None
    evidence_tier: str
    basis: str
    tier: str | None
    changes: tuple[ValueChange, ...] = ()
    #: Date the current value was first stated, when that date is only when it was
    #: said (a non-explicit ``time_basis``), not when the value began. ``since`` is
    #: set instead only when the date is explicit; at most one of the two is set.
    since_said_at: str | None = None


@dataclass(frozen=True)
class EndedValue:
    attribute: str
    scope: str
    value_kind: str
    unit: str
    last_value: Any
    ended_at: str | None
    tier: str | None
    changes: tuple[ValueChange, ...] = ()
    #: Date the value was first said to have ended, when that date is only when it
    #: was said. Mirrors ``ValueView.since_said_at``; ``ended_at`` is set instead
    #: only when the date is explicit.
    ended_said_at: str | None = None


@dataclass(frozen=True)
class DisputedValue:
    attribute: str
    scope: str
    value_kind: str
    unit: str
    values: tuple[Any, ...]
    tier: str | None


@dataclass(frozen=True)
class IdentitySummary:
    """Per-entity identity-match roll-up over its scored MENTIONS surfaces.

    Additive and present only when at least one MENTIONS surface of the entity carries
    a match band (``b``). ``flagged_names`` lists the names whose latest band is
    ``medium``; ``proposed_merges`` lists the distinct still-existing proposed entity
    uuids (``p``) excluding the entity itself.
    """

    high: int
    medium: int
    low: int
    flagged_names: tuple[str, ...] = ()
    proposed_merges: tuple[str, ...] = ()


@dataclass(frozen=True)
class EntityProfile:
    uuid: str
    name: str
    kind: str | None = None
    is_self: bool = False
    names: tuple[NameCount, ...] = ()
    facts: tuple[Fact, ...] = ()
    past_facts: tuple[PastFact, ...] = ()
    values: tuple[ValueView, ...] = ()
    ended_values: tuple[EndedValue, ...] = ()
    disputed_facts: tuple[Dispute, ...] = ()
    disputed_values: tuple[DisputedValue, ...] = ()
    mention_count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    state_incomplete: bool = False
    truncated: tuple[str, ...] = ()
    #: Identity-match roll-up, present only when any surface is scored. Additive.
    identity: IdentitySummary | None = None
    #: True when the name-grouping read hit its newest-500-rows cap, so per-name counts
    #: cover only those rows. Additive: dropped from the payload when False.
    names_sampled: bool = False
    #: Fact- and mention-derived relation views for this entity. Additive: dropped from the
    #: payload entirely when empty.
    relations: tuple[Relation, ...] = ()
    #: Facts whose stated start is still ahead, soonest first; never also in ``facts``.
    #: Additive: dropped from the payload entirely when empty.
    upcoming_facts: tuple[Fact, ...] = ()


def _text(value: object) -> str:
    return "" if value is None else str(value)


def _opt_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def is_live(row: Mapping[str, Any], *, now: datetime) -> bool:
    """A fact row is live when it is not expired and not ended at or before ``now``."""
    if _opt_text(row.get("expired_at")) is not None:
        return False
    invalid_dt = parse_iso8601(_opt_text(row.get("invalid_at")))
    return invalid_dt is None or invalid_dt > _aware(now)


def _starts_later(row: Mapping[str, Any], *, now: datetime) -> bool:
    """True when the row's stated start is after ``now``; no readable start counts as started."""
    valid_dt = parse_iso8601(_opt_text(row.get("valid_at")))
    return valid_dt is not None and valid_dt > _aware(now)


def _holds_until_change(
    row: Mapping[str, Any], *, kind: str, invalid_dt: datetime | None, now: datetime
) -> bool:
    """True for a fact already withdrawn in the store whose stated end is still ahead.

    Recall's date rule, unless the fact is recorded as ending by itself. It needs no recorded reason: ``ended_by_*`` is off by default and never
    written on FalkorDB. A fact with no readable start also holds when its replacement is proven.
    """
    if holds_until_change(row, RecallTemporalContext.capture(now=now)):
        return True
    undated = parse_iso8601(_opt_text(row.get("valid_at"))) is None
    return kind == "replaced" and undated and invalid_dt is not None and invalid_dt > now


def fact_from_row(
    row: Mapping[str, Any], *, tier: str | None = None, attribution: str | None = None
) -> Fact:
    return Fact(
        uuid=_text(row.get("uuid")), text=_text(row.get("fact")),
        relation=_opt_text(row.get("name")),
        source_uuid=_text(row.get("source_uuid")),
        source_name=_opt_text(row.get("source_name")),
        target_uuid=_text(row.get("target_uuid")),
        target_name=_opt_text(row.get("target_name")),
        valid_at=_opt_text(row.get("valid_at")), tier=tier, attribution=attribution,
        episodes=_row_episodes(row),
    )


def _row_episodes(row: Mapping[str, Any]) -> tuple[str, ...]:
    """Distinct non-empty ``episodes`` uuids of a fact row, in order, capped at ``MAX_EPISODES``."""
    raw = row.get("episodes")
    if raw is None:
        return ()
    seen: set[str] = set()
    episodes: list[str] = []
    for item in raw:
        episode = _text(item)
        if not episode or episode in seen:
            continue
        seen.add(episode)
        episodes.append(episode)
        if len(episodes) >= MAX_EPISODES:
            break
    return tuple(episodes)


def _past_kind_for_expired(
    row: Mapping[str, Any],
    *,
    uuid: str,
    invalid_raw: str | None,
    invalid_dt: datetime | None,
    visible_by_uuid: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str | None, str | None, str | None, str | None]:
    """Return (kind, by_uuid, by_text, changed_at, said_at) for an expired fact (R2)."""
    reason = _opt_text(row.get("ended_by_reason"))
    if reason == "own_end":
        return "ended", None, None, invalid_raw, None
    if reason not in ("newer_candidate", "contradiction"):
        return "not_current", None, None, invalid_raw, None
    replacer_uuid = _opt_text(row.get("ended_by_edge"))
    if replacer_uuid is None or replacer_uuid == uuid:
        return "not_current", None, None, invalid_raw, None
    replacer = visible_by_uuid.get(replacer_uuid)
    if replacer is None:
        return "not_current", None, None, invalid_raw, None
    replacer_valid_dt = parse_iso8601(_opt_text(replacer.get("valid_at")))
    if replacer_valid_dt is None or invalid_dt is None or replacer_valid_dt != invalid_dt:
        return "not_current", None, None, invalid_raw, None
    by_text = _text(replacer.get("fact"))
    replacer_ref_dt = parse_iso8601(_opt_text(replacer.get("reference_time")))
    if replacer_ref_dt is not None and replacer_valid_dt == replacer_ref_dt:
        # The replacer's date is only when it was said, not when the change happened.
        return "replaced", replacer_uuid, by_text, None, invalid_raw
    return "replaced", replacer_uuid, by_text, invalid_raw, None


def classify_facts(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime,
    visible_by_uuid: Mapping[str, Mapping[str, Any]],
    tier_of: Callable[[Mapping[str, Any]], str | None] | None = None,
    attribution_of: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> tuple[list[Fact], list[Fact], list[PastFact]]:
    """Split fact rows into current, upcoming (soonest first) and past facts (newest first).

    A fact is upcoming when its stated start is after ``now``. A withdrawn fact whose
    end is still ahead stays current until then (``_holds_until_change``).

    ``visible_by_uuid`` maps edge uuid to row for every visible edge (the rows
    read plus replacing edges fetched by uuid). ``tier_of`` decides each row's
    tier; ``attribution_of`` decides each row's identity-band attribution (``None``
    when the row's supporting episodes carry no scored surface). A row uuid seen
    twice is classified once. A current fact's ``replaces`` lists, uncapped and
    newest first, the past facts it directly replaced, whatever their tier. Facts
    are never ``changed``/``corrected``.
    """
    now_dt = _aware(now)
    current: list[Fact] = []
    upcoming_records: list[tuple[datetime, Fact]] = []
    past_records: list[tuple[PastFact, datetime]] = []
    seen: set[str] = set()
    for row in rows:
        uuid = _text(row.get("uuid"))
        if uuid in seen:
            continue
        seen.add(uuid)
        tier = tier_of(row) if tier_of is not None else None
        attribution = attribution_of(row) if attribution_of is not None else None
        base = fact_from_row(row, tier=tier, attribution=attribution)
        invalid_raw = _opt_text(row.get("invalid_at"))
        invalid_dt = parse_iso8601(invalid_raw)
        expired_raw = _opt_text(row.get("expired_at"))
        live = is_live(row, now=now_dt)
        if expired_raw is None:
            kind, by_uuid, by_text, changed_at, said_at = "ended", None, None, invalid_raw, None
        else:
            kind, by_uuid, by_text, changed_at, said_at = _past_kind_for_expired(
                row, uuid=uuid, invalid_raw=invalid_raw, invalid_dt=invalid_dt,
                visible_by_uuid=visible_by_uuid,
            )
        if live or _holds_until_change(row, kind=kind, invalid_dt=invalid_dt, now=now_dt):
            if _starts_later(row, now=now_dt):
                upcoming_records.append((parse_iso8601(base.valid_at) or _EPOCH, base))
            else:
                current.append(base)
            continue
        past = PastFact(
            uuid=uuid, text=base.text, relation=base.relation,
            source_uuid=base.source_uuid, source_name=base.source_name,
            target_uuid=base.target_uuid, target_name=base.target_name,
            kind=kind, by_uuid=by_uuid, by_text=by_text,
            changed_at=changed_at, said_at=said_at, learned_at=expired_raw, tier=tier,
            attribution=attribution, episodes=base.episodes,
        )
        effective_dt = invalid_dt or parse_iso8601(_opt_text(row.get("created_at"))) or _EPOCH
        past_records.append((past, effective_dt))
    by_uuid_sorted = sorted(past_records, key=lambda item: item[0].uuid)
    past_list = [p for p, _dt in sorted(by_uuid_sorted, key=lambda item: item[1], reverse=True)]
    current_uuids = {fact.uuid for fact in current}
    replaced_by: dict[str, list[PastFact]] = {}
    for past_fact in past_list:
        if past_fact.by_uuid is not None and past_fact.by_uuid in current_uuids:
            replaced_by.setdefault(past_fact.by_uuid, []).append(past_fact)
    current = [
        replace(fact, replaces=tuple(replaced_by[fact.uuid])) if fact.uuid in replaced_by else fact
        for fact in current
    ]
    upcoming = [
        fact for _dt, fact in sorted(upcoming_records, key=lambda item: (item[0], item[1].uuid))
    ]
    return current, upcoming, past_list


def find_disputes(
    conflicts: Iterable[Mapping[str, Any]],
    *,
    live_by_uuid: Mapping[str, Fact],
) -> list[Dispute]:
    """Show a dispute only when both edges are live and visible (``live_by_uuid``).

    Texts come from those facts only; the dispute takes the kept fact's tier.
    """
    disputes: list[Dispute] = []
    for row in conflicts:
        kept_uuid = _text(row.get("kept_edge_uuid"))
        cause_uuid = _text(row.get("cause_edge_uuid"))
        kept = live_by_uuid.get(kept_uuid)
        cause = live_by_uuid.get(cause_uuid)
        if kept is None or cause is None:
            continue
        disputes.append(Dispute(
            kept_uuid=kept_uuid, kept_text=kept.text,
            cause_uuid=cause_uuid, cause_text=cause.text,
            kept_by=_opt_text(row.get("kept_by")), tier=kept.tier,
        ))
    return disputes


def mark_disputed_facts(
    facts: Iterable[Fact], disputes: Iterable[Dispute],
) -> list[Fact]:
    """Return facts with ``disputed=True`` for facts in a shown dispute."""
    disputed_uuids: set[str] = set()
    for dispute in disputes:
        disputed_uuids.add(dispute.kept_uuid)
        disputed_uuids.add(dispute.cause_uuid)
    return [
        replace(fact, disputed=True) if fact.uuid in disputed_uuids else fact
        for fact in facts
    ]


def _surface_name(row: Mapping[str, Any]) -> str | None:
    raw = row.get("surface")
    if isinstance(raw, str):
        try:
            payload: Any = json.loads(raw)
        except (TypeError, ValueError):
            return None
    else:
        payload = raw
    if not isinstance(payload, Mapping):
        return None
    name = payload.get("s")
    if not isinstance(name, str) or not name.strip():
        return None
    return name


def _episode_key(row: Mapping[str, Any]) -> str:
    """The distinct-episode identity of one per-(episode, surface) row.

    Rows now arrive per (episode, surface), so a name's count is the number of distinct
    episodes it appeared in. A row without an ``episode_uuid`` is its own episode (so a
    malformed row still counts once, and a legacy aggregated row is not double-counted).
    """
    raw = row.get("episode_uuid")
    if isinstance(raw, str) and raw:
        return raw
    return f"\x00row:{_text(row.get('surface'))}"


def parse_names(
    surface_rows: Iterable[Mapping[str, Any]],
    *,
    own_name: str,
) -> list[NameCount]:
    """Group per-(episode, surface) rows by exact name, counting distinct episodes.

    Each row is one observation: its parsed ``s`` name and its ``episode_uuid``. A name's
    count is the number of distinct episodes it appeared in. Malformed rows are skipped.
    Most used first, then name. The entity's own name is always present (count 0 when
    never recorded). Uncapped.
    """
    episodes_by_name: dict[str, set[str]] = {}
    for row in surface_rows:
        name = _surface_name(row)
        if name is None:
            continue
        episodes_by_name.setdefault(name, set()).add(_episode_key(row))
    counts = {name: len(episodes) for name, episodes in episodes_by_name.items()}
    if own_name and own_name not in counts:
        counts[own_name] = 0
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [NameCount(name=name, count=count) for name, count in ordered]


#: Band ranks, strongest first. Unscored/unknown bands rank 0.
_BAND_RANK: dict[str, int] = {"high": 3, "medium": 2, "low": 1}


def _surface_payload(row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    raw = row.get("surface")
    if isinstance(raw, str):
        try:
            payload: Any = json.loads(raw)
        except (TypeError, ValueError):
            return None
    else:
        payload = raw
    return payload if isinstance(payload, Mapping) else None


def _surface_band_name(row: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    """``(name, band, proposed_uuid)`` of one encoded surface, defaults for bad fields."""
    payload = _surface_payload(row)
    if payload is None:
        return (None, None, None)
    name = payload.get("s")
    name = name if isinstance(name, str) and name.strip() else None
    band = payload.get("b")
    band = band if isinstance(band, str) and band else None
    proposed = payload.get("p")
    proposed = proposed if isinstance(proposed, str) and proposed else None
    return (name, band, proposed)


def band_rank(band: str | None) -> int:
    """Rank a band for comparison (high 3, medium 2, low 1, anything else 0)."""
    return _BAND_RANK.get(band, 0)


def _stronger_band(left: str | None, right: str | None) -> str | None:
    return left if band_rank(left) >= band_rank(right) else right


def episode_bands(mention_rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Best band per episode uuid across a node's scored MENTIONS surfaces.

    ``mention_rows`` are per-(episode, surface) rows (newest first); each row's ``surface``
    encoded JSON may carry ``b``/``c``/``p``. Only episodes with at least one scored surface
    appear. Used to attribute facts to the strongest band on their supporting episodes.
    """
    bands: dict[str, str] = {}
    for row in mention_rows:
        episode = row.get("episode_uuid")
        if not isinstance(episode, str) or not episode:
            continue
        band = _surface_band_name(row)[1]
        if band is None:
            continue
        bands[episode] = _stronger_band(bands.get(episode), band) or band
    return bands


def summarize_identity(
    mention_rows: Iterable[Mapping[str, Any]],
    *,
    own_uuid: str,
    existing_uuids: Iterable[str] | None = None,
) -> IdentitySummary | None:
    """Roll up a node's scored MENTIONS surfaces (``None`` when none is scored).

    ``mention_rows`` are per-(episode, surface) rows newest first. Counts are over scored
    surfaces. ``flagged_names`` lists names whose latest band is ``medium`` (the newest row
    carrying the name decides). ``proposed_merges`` is the distinct, sorted ``p`` uuids,
    excluding ``own_uuid`` and any uuid not in ``existing_uuids`` (``None`` keeps them all).
    """
    high = medium = low = 0
    latest_band: dict[str, str] = {}
    proposals: set[str] = set()
    scored = False
    for row in mention_rows:
        name, band, proposed = _surface_band_name(row)
        if proposed is not None:
            proposals.add(proposed)
        if band is None:
            continue
        scored = True
        if band == "high":
            high += 1
        elif band == "medium":
            medium += 1
        elif band == "low":
            low += 1
        if name is not None and name not in latest_band:
            latest_band[name] = band
    if not scored:
        return None
    flagged = tuple(sorted(name for name, band in latest_band.items() if band == "medium"))
    keep = None if existing_uuids is None else {str(uuid) for uuid in existing_uuids}
    merges = tuple(sorted(
        uuid for uuid in proposals
        if uuid != own_uuid and (keep is None or uuid in keep)
    ))
    return IdentitySummary(
        high=high, medium=medium, low=low,
        flagged_names=flagged, proposed_merges=merges,
    )


def _slot_parts(slot_key: tuple[str, ...]) -> tuple[str, str, str, str]:
    """(attribute, scope, value_kind, unit) of a ``slot_of`` key."""
    return slot_key[1], slot_key[2], slot_key[3], slot_key[4]


def _tied_values(rows: Iterable[Mapping[str, Any]], slot_key: tuple[str, ...]) -> tuple[Any, ...]:
    slot_rows = [
        row for row in rows
        if slot_of(dict(row)) == slot_key and sets_value(row.get("operation"))
    ]
    if not slot_rows:
        return ()
    latest_dt = max((parse_iso8601(row.get("valid_at")) or _EPOCH) for row in slot_rows)
    distinct: dict[Any, Any] = {}
    for row in slot_rows:
        if (parse_iso8601(row.get("valid_at")) or _EPOCH) != latest_dt:
            continue
        normalized = normalize_scalar(row.get("value"))
        if normalized not in distinct:
            distinct[normalized] = row.get("value")
    return tuple(distinct[normalized] for normalized in sorted(distinct))


def _expire_row_basis(
    rows: Iterable[Mapping[str, Any]], contributor_ids: Iterable[str],
) -> str | None:
    """The ``time_basis`` of the chosen expire row for an expiry.

    The chosen row is the last by ``(learned_at, assertion_id)`` among the
    expiry's ``contributor_ids``, matching the fold's own choice. A missing row
    or missing basis is ``None`` (callers treat that as "said", never explicit).
    """
    wanted = {str(cid) for cid in contributor_ids if cid}
    candidates = [
        row for row in rows
        if str(row.get("assertion_id") or "") in wanted
    ]
    if not candidates:
        return None
    chosen = max(
        candidates,
        key=lambda r: (str(r.get("learned_at") or ""), str(r.get("assertion_id") or "")),
    )
    raw = chosen.get("time_basis")
    return str(raw) if raw else None


def build_values(
    entity_values: EntityValues,
    *,
    tier: str | None = None,
) -> tuple[list[ValueView], list[EndedValue], list[DisputedValue], bool]:
    """Build current, ended and disputed scalar values from one fold result.

    ``changes`` are uncapped here (as many as scalar_changes kept, newest
    first). The last item says whether scalar_changes itself dropped changes
    for a slot shown (an upstream cap); ``assemble_profile`` does the output
    capping.
    """
    changes_map: Mapping[tuple, SlotChanges] = entity_values.changes or {}
    upstream_cut = False
    values: list[ValueView] = []
    for state in entity_values.result.states:
        slot = changes_map.get(state.slot_key)
        if slot is not None and slot.truncated:
            upstream_cut = True
        since = slot.since if slot is not None else None
        explicit = slot is not None and slot.since_basis == "explicit"
        values.append(ValueView(
            attribute=state.attribute, scope=state.scope, value_kind=state.value_kind,
            unit=state.unit, value=state.value,
            since=since if explicit else None,
            evidence_tier=state.effective_tier, basis=state.basis, tier=tier,
            changes=tuple(slot.changes) if slot is not None else (),
            since_said_at=None if explicit else since,
        ))
    ended: list[EndedValue] = []
    for expiry in entity_values.result.expiries:
        slot = changes_map.get(expiry.slot_key)
        if slot is not None and slot.truncated:
            upstream_cut = True
        attribute, scope, value_kind, unit = _slot_parts(expiry.slot_key)
        ended_date = expiry.valid_at or None
        explicit = _expire_row_basis(entity_values.rows, expiry.contributor_ids) == "explicit"
        ended.append(EndedValue(
            attribute=attribute, scope=scope, value_kind=value_kind, unit=unit,
            last_value=expiry.expired_value,
            ended_at=ended_date if explicit else None, tier=tier,
            changes=tuple(slot.changes) if slot is not None else (),
            ended_said_at=None if explicit else ended_date,
        ))
    disputed: list[DisputedValue] = []
    for abstention in entity_values.result.abstentions:
        if abstention.reason != AMBIGUOUS_ANCHOR:
            continue
        attribute, scope, value_kind, unit = _slot_parts(abstention.slot_key)
        disputed.append(DisputedValue(
            attribute=attribute, scope=scope, value_kind=value_kind, unit=unit,
            values=_tied_values(entity_values.rows, abstention.slot_key), tier=tier,
        ))
    return values, ended, disputed, upstream_cut


def _cap_names(names: Iterable[NameCount], truncated: set[str]) -> list[NameCount]:
    """Cap the name list at ``MAX_NAMES``, recording the drop in ``truncated``."""
    names_list = list(names)
    if len(names_list) > MAX_NAMES:
        truncated.add("names")
        names_list = names_list[:MAX_NAMES]
    return names_list


def _cap_facts(
    facts: Iterable[Fact],
    past_facts: Iterable[PastFact],
    latest: bool,
    truncated: set[str],
) -> tuple[list[Fact], list[PastFact]]:
    """Cap each fact's ``replaces`` and the past facts, dropping the ones already shown."""
    facts_list: list[Fact] = []
    for fact in facts:
        if latest and len(fact.replaces) > LATEST_REPLACES:
            truncated.add("replaces")
            fact = replace(fact, replaces=tuple(fact.replaces[:LATEST_REPLACES]))
        facts_list.append(fact)
    shown = {past.uuid for fact in facts_list for past in fact.replaces}
    past_list = [past for past in past_facts if past.uuid not in shown]
    if latest and len(past_list) > LATEST_PAST_FACTS:
        truncated.add("past_facts")
        past_list = past_list[:LATEST_PAST_FACTS]
    return facts_list, past_list


def _cap_changes(
    values: Iterable[ValueView],
    ended_values: Iterable[EndedValue],
    latest: bool,
    truncated: set[str],
) -> tuple[list[ValueView], list[EndedValue]]:
    """Cap each value's change list at the mode's cap, recording the drop in ``truncated``."""
    cap = LATEST_CHANGES if latest else ALL_CHANGES
    values_list: list[ValueView] = []
    for value in values:
        if len(value.changes) > cap:
            truncated.add("changes")
            value = replace(value, changes=tuple(value.changes[:cap]))
        values_list.append(value)
    ended_list: list[EndedValue] = []
    for ended in ended_values:
        if len(ended.changes) > cap:
            truncated.add("changes")
            ended = replace(ended, changes=tuple(ended.changes[:cap]))
        ended_list.append(ended)
    return values_list, ended_list


def assemble_profile(
    *,
    uuid: str,
    name: str,
    kind: str | None = None,
    is_self: bool = False,
    names: Iterable[NameCount] = (),
    facts: Iterable[Fact] = (),
    past_facts: Iterable[PastFact] = (),
    values: Iterable[ValueView] = (),
    ended_values: Iterable[EndedValue] = (),
    disputed_facts: Iterable[Dispute] = (),
    disputed_values: Iterable[DisputedValue] = (),
    mention_count: int = 0,
    first_seen: str | None = None,
    last_seen: str | None = None,
    state_incomplete: bool = False,
    facts_more: bool = False,
    surfaces_more: bool = False,
    slot_changes_truncated: bool = False,
    changes_mode: str = "latest",
    identity: IdentitySummary | None = None,
    names_sampled: bool = False,
    relations: Iterable[Relation] = (),
    relations_truncated: bool = False,
    upcoming_facts: Iterable[Fact] = (),
) -> EntityProfile:
    """Assemble the profile from UNCAPPED pieces; cap once and set ``truncated``.

    ``truncated`` is the sorted tuple of section names ("facts", "surfaces",
    "names", "past_facts", "replaces", "changes") for any cap that dropped
    something. The service sets ``facts_more`` when it read MAX_FACTS + 1 rows
    and ``surfaces_more`` when it read MAX_SURFACES + 1 surface rows;
    ``slot_changes_truncated`` is scalar_changes' own cap (``build_values``).
    Order: ``replaces`` is capped first, then the past facts it still shows
    are removed from ``past_facts``, so a replaced fact cut from ``replaces``
    still appears in ``past_facts`` (subject to its own cap).
    """
    truncated: set[str] = set()
    if facts_more:
        truncated.add("facts")
    if surfaces_more:
        truncated.add("surfaces")
    if slot_changes_truncated:
        truncated.add("changes")
    if relations_truncated:
        truncated.add("relations")
    latest = changes_mode == "latest"

    names_list = _cap_names(names, truncated)
    facts_list, past_list = _cap_facts(facts, past_facts, latest, truncated)
    values_list, ended_list = _cap_changes(values, ended_values, latest, truncated)

    return EntityProfile(
        uuid=uuid, name=name, kind=kind, is_self=is_self,
        names=tuple(names_list), facts=tuple(facts_list), past_facts=tuple(past_list),
        values=tuple(values_list), ended_values=tuple(ended_list),
        disputed_facts=tuple(disputed_facts), disputed_values=tuple(disputed_values),
        mention_count=mention_count, first_seen=first_seen, last_seen=last_seen,
        state_incomplete=state_incomplete, truncated=tuple(sorted(truncated)),
        identity=identity, names_sampled=names_sampled,
        relations=tuple(relations), upcoming_facts=tuple(upcoming_facts),
    )
