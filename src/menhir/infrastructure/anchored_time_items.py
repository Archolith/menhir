"""Item cleaning/parsing, granularity, and graphiti date conversion.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone, tzinfo
from menhir.infrastructure.anchored_time_core import (
    _log,
    _GRANULARITY,
    _ITEM_STR_FIELDS,
    _ITEM_DICT_FIELDS,
    _NON_SCALAR,
)
from menhir.infrastructure.anchored_time_placement import _checked_date, parse_output
from menhir.infrastructure.anchored_time_prompt import _swallowed, _clean_str

def _fact_index(value) -> int | None:
    """A non-negative integer index (or its digit string); floats, bools and others are rejected."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdecimal():  # isdigit() also accepts "²", int() does not
        try:
            return int(value.strip())
        except ValueError:  # beyond the interpreter's integer-string digit limit
            return None
    return None


def _malformed(it: dict, i: int, fields: list[str]) -> dict:
    """The undated form of an item with a mistyped field: guard "malformed" (counted by the caller,
    reason ``guard``), its string ``kind`` kept, else a kind outside ``WORLD_END_KINDS``."""
    _log.warning("anchored_time: item %d malformed field(s): %s", i, ",".join(fields))
    kind = it.get("kind")
    return {"i": i, "basis": "none", "kind": _clean_str(kind) if isinstance(kind, str) else "none",
            "guard": "malformed"}


def _clean_item(it: dict, i: int) -> dict:
    """One resolver item with its field types enforced, so a malformed field makes only this item
    unusable (``_malformed``). Lone surrogates in any string are replaced (they would fail the
    Neo4j write of the whole episode). A numeric ``date`` ("in 2019": 2019) is read as its digits.
    Nested non-scalars in offset/calendar/anchor become ``_NON_SCALAR``."""
    out = dict(it)
    bad: list[str] = []
    for key in _ITEM_STR_FIELDS:
        value = out.get(key)
        if value is None:
            continue
        if key == "date" and isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            bad.append(key)
            continue
        out[key] = _clean_str(value)
    for key in _ITEM_DICT_FIELDS:
        if key not in out:
            continue
        value = out[key]
        if not isinstance(value, dict):
            if value:
                bad.append(key)
            out[key] = None
            continue
        out[key] = {
            (_clean_str(k) if isinstance(k, str) else k):
            (_clean_str(v) if isinstance(v, str) else v if v is None or isinstance(v, (int, float, bool))
             else _NON_SCALAR)
            for k, v in value.items()
        }
    return _malformed(it, i, bad) if bad else out


def parse_items(content: str) -> tuple[dict[int, dict], list]:
    """Resolver items keyed by fact index, and ``missing_events``. Raises on unparseable output."""
    out = parse_output(content)
    if not isinstance(out, dict):
        raise ValueError("resolver output is not a JSON object")
    items: dict[int, dict] = {}
    duplicated: set[int] = set()
    for it in out.get("facts") or []:
        if not isinstance(it, dict):
            continue
        i = _fact_index(it.get("i"))
        if i is None:
            continue
        if i in items:
            duplicated.add(i)  # two items for one fact: neither is trusted
        items[i] = _clean_item(it, i)
    for i in duplicated:
        del items[i]
    missing = out.get("missing_events") or []
    return items, missing if isinstance(missing, list) else []


def granularity_of(item: dict | None) -> str | None:
    if not item:
        return None
    basis = item.get("basis")
    if basis == "explicit_date":
        v = _checked_date(item) or ""
        if re.fullmatch(r"\d{4}", v):
            return "year"
        if re.fullmatch(r"\d{4}-\d{2}|--\d{2}", v):
            return "month"
        return "day" if v else None
    if basis in ("speech_relative", "event_anchored"):
        cal = item.get("calendar") or None
        if isinstance(cal, dict):
            return _GRANULARITY.get(str(cal.get("unit") or ""))
        off = item.get("offset") or None
        if isinstance(off, dict) and off.get("amount") is not None:
            return _GRANULARITY.get(str(off.get("unit") or ""))
    return None


def _utc_date(value: datetime) -> date:
    if value.tzinfo is None:
        return value.date()
    return value.astimezone(timezone.utc).date()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _graphiti_dates(value: datetime, speech_tz: tzinfo | None) -> set[date]:
    """Graphiti's value as a calendar date in UTC, in its own offset, and in the speech timezone.

    Graphiti stores UTC, so speech at 23:00-05:00 comes back dated the next day in UTC.
    """
    dates = {value.date()}
    try:
        dates.add(_utc_date(value))
        if speech_tz is not None:
            dates.add(_aware(value).astimezone(speech_tz).date())
    except (OverflowError, ValueError) as exc:  # a conversion past datetime.min/max has no such date
        _swallowed("graphiti_dates", exc)
    return dates
