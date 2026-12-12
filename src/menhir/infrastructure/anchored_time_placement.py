"""Placing expressions on the calendar: anchors, holidays, and windows.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import functools
import json
import math
import re
import holidays
from datetime import date, timedelta
from menhir.infrastructure.anchored_time_core import (
    _SEASONS,
    _TOL,
    _TOL_APPROX,
    _MAX_AMOUNT,
    _MONTH_NAMES,
    _MONTH_WORD,
    _HOLIDAY_ALIASES,
    _NEAR_OTHER_DAYS,
    _HOLIDAY_WHICH,
    _WHICH_RX,
)
from menhir.infrastructure.anchored_time_calendar import _shift, _this_season, _calendar, _explicit
from menhir.infrastructure.anchored_time_prompt import _swallowed

def _date_month(value: str) -> int | None:
    for pattern in (r"\d{4}-(\d{2})(?:-\d{2})?", r"--(\d{2})", r"-*(\d{1,2})-\d{1,2}"):
        m = re.fullmatch(pattern, value)
        if m:
            return int(m.group(1))
    return None


def _checked_date(item: dict) -> str | None:
    """The explicit date, checked against the one month its own expression names.

    A dropped month is put back: "on February 10th" -> ``---10`` (seen live) becomes ``--02-10``,
    and "in May 2019" -> ``2019`` becomes ``2019-05`` when the year is in the expression too. A date
    with a different month is rejected (None). No named month, or several: the date as given.
    """
    expression = str(item.get("expression") or "")
    prefixes = [n[:3] for n in _MONTH_NAMES]  # unique per month
    named = {prefixes.index(p) + 1 for p in (w.group(1).lower()[:3] for w in _MONTH_WORD.finditer(expression))
             if p in prefixes}
    value = str(item.get("date") or "").strip()
    if len(named) != 1:
        return value
    (month,) = named
    if re.fullmatch(r"\d{4}", value):
        return f"{value}-{month:02d}" if re.search(rf"\b{value}\b", expression) else value
    if re.fullmatch(r"---\d{2}", value):
        return f"--{month:02d}-{value[3:]}"
    return value if _date_month(value) == month else None


def _norm_event(text) -> str:
    """Exact-match key: "Father John's sermon" must not become Father's Day."""
    t = re.sub(r"['’.]", "", str(text or "").lower())
    t = re.sub(r"\s+", " ", t).strip()
    return t[4:] if t.startswith("the ") else t


@functools.lru_cache(maxsize=64)
def _us_holidays(year: int) -> dict[str, date]:
    """Holiday name -> actual date (observed weekday shifts dropped). US: the LME data is US-centric."""
    out: dict[str, date] = {}
    days = holidays.US(years=year, categories=(holidays.PUBLIC, holidays.UNOFFICIAL))
    for d in sorted(days):
        for name in days.get_list(d):
            if not name.endswith("(observed)"):
                out.setdefault(name, d)
    return out


def compute(ref: date, items: dict[int, dict], i: int, depth: int = 0, *, n_facts: int | None = None):
    """Window (start, end) for fact i; either bound may be None (open). None if not placeable.

    ``n_facts``: when given, fact indexes and anchors outside 0..n_facts-1 are unplaceable.
    """
    return _place(ref, items, i, n_facts, depth)[0]


def _two_options_of(cal: dict | None, w) -> str | None:
    return "two_options" if w and w[0] and w[1] and _two_options(cal, w[0], w[1]) else None


def _other_kind(kind: str) -> str:
    return "point_event" if kind == "plan" else "plan"


def _distance(ref: date, w) -> int | None:
    """Days from the speech date to a closed window (0 when it contains the speech date)."""
    if not w or w[0] is None or w[1] is None:
        return None
    if w[0] <= ref <= w[1]:
        return 0
    return (ref - w[1]).days if w[1] < ref else (w[0] - ref).days


def _year_ambiguity(ref: date, chosen, other) -> str | None:
    """"year_ambiguous" when a yearless date ("June", "Feb 5th", "on the 20th", "Thanksgiving") is
    placed by the resolver's kind (past for events/states, ahead for plans) while its other occurrence
    is nearer the speech date and within a month of it ("on February 5th" said Feb 3 as a past
    event -> 2022). The kind label alone is not trusted for that move; a far other occurrence
    ("on May 1st" said in November) leaves the kind's choice standing."""
    if not chosen or not other or chosen == other:
        return None
    dc, do = _distance(ref, chosen), _distance(ref, other)
    if dc is None or do is None:
        return None
    return "year_ambiguous" if do < dc and do <= _NEAR_OTHER_DAYS else None


def _place(ref: date, items: dict[int, dict], i: int, n_facts: int | None, depth: int = 0):
    """(window, ambiguity) for fact i; (None, None) when its dates leave the representable range."""
    try:
        return _place_unsafe(ref, items, i, n_facts, depth)
    except (OverflowError, ValueError) as exc:  # date arithmetic past date.min..date.max (date.max + 1 day)
        _swallowed("place", exc)
        return None, None


def _place_unsafe(ref: date, items: dict[int, dict], i: int, n_facts: int | None, depth: int = 0):
    """(window, ambiguity) for fact i. ambiguity: None, "two_options" (its own calendar names two
    candidate days), "year_ambiguous" (a yearless date whose other occurrence is nearer the speech
    date) or "ambiguous_anchor" (a fact it is anchored to is ambiguous)."""
    if n_facts is not None and not 0 <= i < n_facts:
        return None, None
    it = items.get(i)
    if not it or depth > 3:
        return None, None
    basis, kind = it.get("basis"), it.get("kind") or "point_event"
    off, cal = it.get("offset") or None, it.get("calendar") or None
    off, cal = (off if isinstance(off, dict) else None), (cal if isinstance(cal, dict) else None)
    if basis == "explicit_date":
        value = _checked_date(it)
        if value is None:
            return None, None
        w = _explicit(ref, value, kind)
        return w, _year_ambiguity(ref, w, _explicit(ref, value, _other_kind(kind)))
    if basis == "speech_relative":
        if cal:
            name = str(cal.get("name") or "").lower()
            if cal.get("unit") == "season" and cal.get("which") == "this" and name in _SEASONS:
                return _this_season(ref, name, kind)
            w = _calendar(ref, cal)
            return w, _two_options_of(cal, w)
        amount, sign = (_amount(off), _sign(off)) if off else (None, None)
        if amount is None or sign is None or not isinstance(off.get("unit"), str) or off["unit"] not in _TOL:
            return None, None
        c = _shift(ref, amount, off["unit"], sign)
        if c is None:
            return None, None
        tol = (_TOL_APPROX if off.get("approx") else _TOL)[off["unit"]]
        try:
            return (c - timedelta(days=tol), c + timedelta(days=tol)), None
        except OverflowError:
            return None, None
    if basis == "event_anchored":
        anchor = it.get("anchor")
        anchor = anchor if isinstance(anchor, dict) else {}
        anc = anchor.get("fact")
        if anc is None:
            w = _holiday_anchored(ref, anchor.get("event"), it.get("expression"), off, cal, kind)
            alt = _holiday_anchored(ref, anchor.get("event"), it.get("expression"), off, cal, _other_kind(kind))
            return w, (_year_ambiguity(ref, w, alt) or _two_options_of(cal, w))
        if isinstance(anc, bool) or not isinstance(anc, int) or anc == i:
            return None, None
        aw, anchor_ambiguity = _place(ref, items, anc, n_facts, depth + 1)
        if not aw or aw[0] is None or aw[1] is None:
            return None, None
        w = _from_anchor(aw, off, cal)
        if w is None:
            return None, None
        if anchor_ambiguity == "two_options" and w[0] and w[1] and w[1] - w[0] == aw[1] - aw[0] \
                and not cal and off and not off.get("approx") and off.get("unit") == "day":
            # an exact day offset from two candidate days gives two candidate days, not a span
            return w, "two_options"
        # any other derivation from an ambiguous anchor (a year-ambiguous anchor, a tolerance,
        # a calendar unit) is one of several readings: kept, never presented as the window
        return w, ("ambiguous_anchor" if anchor_ambiguity else _two_options_of(cal, w))
    return None, None


def _sign(off: dict) -> int | None:
    direction = off.get("direction")
    return {"after": 1, "before": -1}.get(direction) if isinstance(direction, str) else None


def _amount(off: dict) -> float | None:
    """A finite, non-negative offset amount; anything else is unusable (never guessed)."""
    a = off.get("amount")
    if isinstance(a, bool):
        return None
    try:
        a = float(a)
    except (TypeError, ValueError, OverflowError):  # OverflowError: an int too large for a float
        return None
    if not (math.isfinite(a) and a >= 0):
        return None
    unit = off.get("unit")
    if a > _MAX_AMOUNT.get(unit if isinstance(unit, str) else "", _MAX_AMOUNT["day"]):  # beyond the calendar
        return None
    return a


def _from_anchor(aw: tuple[date, date], off: dict | None, cal: dict | None):
    if cal:  # calendar unit relative to the anchor ("later that week", "the following month")
        w = _calendar(aw[0], cal)
        if not w:
            return None
        if cal.get("later"):
            s = aw[1] + timedelta(days=1)
            # "later that week" = the unit's days after the anchor; none left -> unplaceable
            return (s, w[1]) if w[1] >= s else None
        return w
    if not off:
        return None
    sign = _sign(off)
    if sign is None:
        return None
    if off.get("amount") is None:  # "before the trip" / "after the move": open interval
        return (aw[1], None) if sign > 0 else (None, aw[0])
    amount, unit = _amount(off), off.get("unit")
    if amount is None or not isinstance(unit, str) or unit not in _TOL:  # e.g. hours: keep Graphiti's timestamp
        return None
    tol = (_TOL_APPROX if off.get("approx") else _TOL)[unit]
    s, e = _shift(aw[0], amount, unit, sign), _shift(aw[1], amount, unit, sign)
    if s is None or e is None:
        return None
    try:
        return s - timedelta(days=tol), e + timedelta(days=tol)
    except OverflowError:
        return None


def _holiday_ref(event, expression) -> tuple[str, int, str | None, int | None] | None:
    """(holidays.US name, days after it, last/next/this or None, year or None) for an anchor event.

    "next Black Friday" / "Christmas 2022" in the event; else the same words around the holiday
    name in the expression ("a week before last Christmas").
    """
    m = re.fullmatch(rf"(?:({_WHICH_RX}) )?(.+?)(?:,? (\d{{4}}))?", _norm_event(event))
    if not m or m.group(2) not in _HOLIDAY_ALIASES:
        return None
    which, alias, year = m.groups()
    if which is None and year is None:
        expr = _norm_event(expression)
        w = re.search(rf"\b({_WHICH_RX}) {re.escape(alias)}\b", expr)
        y = re.search(rf"\b{re.escape(alias)},? (\d{{4}})\b", expr)
        which, year = (w.group(1) if w else None), (y.group(1) if y else None)
    name, days_after = _HOLIDAY_ALIASES[alias]
    return name, days_after, _HOLIDAY_WHICH.get(which) if which else None, int(year) if year else None


def _holiday_anchored(ref: date, event, expression, off: dict | None, cal: dict | None, kind: str):
    """Window for an offset from a named US holiday ("a week before Black Friday").

    "last"/"next"/"this" or a year pick the occurrence (last = latest before the speech date,
    next = earliest after it, this = the speech date's year). Otherwise the year comes from the
    speech date: the latest occurrence whose window starts on or before it, or for a plan the
    earliest whose window ends on or after it.
    """
    ref_ = _holiday_ref(event, expression)
    if ref_ is None:
        return None
    name, days_after, which, year = ref_
    days = []
    for y in (year,) if year else (ref.year - 1, ref.year, ref.year + 1):
        d = _us_holidays(y).get(name)
        if d is not None:
            days.append(d + timedelta(days=days_after))
    if which == "last":
        days = [d for d in days if d < ref][-1:]
    elif which == "next":
        days = [d for d in days if d > ref][:1]
    elif which == "this":
        days = [d for d in days if d.year == ref.year]
    wins = [w for w in (_from_anchor((d, d), off, cal) for d in days) if w]
    if year or which:
        return wins[0] if wins else None
    if kind == "plan":
        return next((w for w in wins if (w[1] or w[0]) >= ref), None)
    return next((w for w in reversed(wins) if (w[0] or w[1]) <= ref), None)


def parse_output(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    return json.loads(t)


def window_midpoint(w):
    """Midpoint of a window (the prototype's ``_mid``); an open window gives its known bound."""
    s, e = w
    if s is None and e is None:
        return None
    if s is None:
        return e
    if e is None:
        return s
    return s + (e - s) / 2


def _two_options(cal: dict | None, start: date, end: date) -> bool:
    """"last Tue" said Wed/Thu, or "next Fri": two candidate days, and the midpoint is neither."""
    return (bool(cal) and cal.get("unit") == "weekday" and cal.get("which") in ("last", "next")
            and (end - start).days == 7)
