"""Calendar arithmetic and explicit-date parsing.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import calendar
import re
from datetime import MAXYEAR, MINYEAR, date, timedelta
from menhir.infrastructure.anchored_time_core import _WD, _SEASONS, _MAX_COUNT
from menhir.infrastructure.anchored_time_prompt import _swallowed

def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _month_window(y: int, m: int) -> tuple[date, date]:
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _shift(d: date, amount: float, unit: str, sign: int) -> date | None:
    """d moved by amount units; None when the result is not a representable date."""
    try:
        return _shift_unsafe(d, amount, unit, sign)
    except (OverflowError, ValueError) as exc:
        _swallowed("shift", exc)
        return None


def _shift_unsafe(d: date, amount: float, unit: str, sign: int) -> date:
    if unit == "day":
        return d + timedelta(days=sign * amount)
    if unit == "week":
        return d + timedelta(days=sign * 7 * amount)
    if unit in ("month", "year"):
        months = amount * (12 if unit == "year" else 1)
        if float(months).is_integer():
            return _add_months(d, sign * int(months))
        # "1.5 years" is 18 months; "half a month" has no whole-month form, so shift by days
        return d + timedelta(days=sign * round(months * 30.4375))
    raise ValueError(unit)


def _season(ref: date, name: str, which: str, count: int = 1, kind: str = "point_event") -> tuple[date, date]:
    a, b = _SEASONS[name]

    def win(year: int) -> tuple[date, date]:  # season starting in `year`
        if a > b:  # winter spans years
            return date(year, a, 1), _month_window(year + 1, b)[1]
        return date(year, a, 1), _month_window(year, b)[1]

    cands = [win(y) for y in range(ref.year - 6, ref.year + 2)]
    if which == "last":
        past = [w for w in cands if w[1] < ref]
        return past[-count] if count <= len(past) else None
    if which == "next":
        return [w for w in cands if w[0] > ref][0]
    cur = [w for w in cands if w[0] <= ref <= w[1]]
    if cur:
        return cur[0]
    # "this summer" outside summer: upcoming for a plan, the last one otherwise (_this_season
    # flags the choice year_ambiguous unless it is the only occurrence in the speech year)
    if kind == "plan":
        return [w for w in cands if w[0] > ref][0]
    return [w for w in cands if w[1] < ref][-1]


def _this_season(ref: date, name: str, kind: str) -> tuple[tuple[date, date], str | None]:
    """("this <season>" window, ambiguity). The season containing the speech date; otherwise the
    occurrence in the speech year, when it is also the one the kind points to (ahead for a plan,
    past otherwise). Any other case ("this summer" said in April as a past event, or in September
    as a plan, or "this winter" said in March) keeps the kind's choice flagged year_ambiguous."""
    current = _season(ref, name, "this")
    if current[0] <= ref <= current[1]:
        return current, None
    past, ahead = _season(ref, name, "last"), _season(ref, name, "next")
    chosen = ahead if kind == "plan" else past
    in_year = [w for w in (past, ahead) if w[0].year <= ref.year <= w[1].year]
    return chosen, (None if in_year == [chosen] else "year_ambiguous")


def _calendar(ref: date, cal: dict) -> tuple[date, date] | None:
    """Calendar window; None when unusable or outside the representable date range."""
    try:
        return _calendar_unsafe(ref, cal)
    except (OverflowError, ValueError) as exc:
        _swallowed("calendar", exc)
        return None


def _calendar_unsafe(ref: date, cal: dict) -> tuple[date, date] | None:
    which, unit, name = cal.get("which"), cal.get("unit"), cal.get("name") or ""
    if not (isinstance(which, str) and isinstance(unit, str) and isinstance(name, str)):
        return None
    name = name.lower()
    step = {"last": -1, "this": 0, "next": 1, "past": -1, "upcoming": 1}.get(which)
    if step is None:
        return None
    raw = cal.get("count")
    if raw in (None, ""):
        count = 1
    elif isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        return None
    else:
        try:
            count = max(1, int(raw))
        except (TypeError, ValueError, OverflowError):  # an unreadable count is not guessed as 1
            return None
        # Only a calendar that multiplies by the count is bounded by it ("this week" ignores it).
        uses_count = (step != 0 and unit in ("quarter", "day", "week", "weekend", "month", "year")) \
            or (unit == "season" and step < 0)
        if uses_count and count > _MAX_COUNT[unit]:
            return None
    if unit == "weekday" and name in _WD and which in ("past", "upcoming"):  # bare weekday, by tense
        k = _WD.index(name)
        d = ref - timedelta(days=(ref.weekday() - k) % 7 or 7) if which == "past" \
            else ref + timedelta(days=(k - ref.weekday()) % 7 or 7)
        return d, d
    which = {"past": "last", "upcoming": "next"}.get(which, which)
    if unit == "quarter":
        q = ref.replace(day=1, month=3 * ((ref.month - 1) // 3) + 1)
        s = _add_months(q, 3 * step * (count if step else 1))
        return s, _add_months(s, 3) - timedelta(days=1)
    if unit == "season" and name in _SEASONS and which == "last" and count > 1:
        return _season(ref, name, "last", count)
    if unit in ("day", "week", "weekend", "month", "year"):
        # count = the n-th unit back or ahead, as for quarters and seasons ("the week before last"
        # = 2; "in the last six weeks" = 6 places a state's start, the prompt's duration rule)
        step *= count
    if unit == "day":
        d = ref + timedelta(days=step)
        return d, d
    monday = ref - timedelta(days=ref.weekday())
    if unit == "week":
        s = monday + timedelta(days=7 * step)
        return s, s + timedelta(days=6)
    if unit == "weekend":
        s = monday + timedelta(days=7 * step + 5)
        return s, s + timedelta(days=1)
    if unit == "weekday" and name in _WD:
        k = _WD.index(name)
        if which == "last":
            back = (ref.weekday() - k) % 7 or 7
            d = ref - timedelta(days=back)
            return (d - timedelta(days=7), d) if back <= 2 else (d, d)  # "last Fri" said on Sat/Sun is ambiguous
        if which == "next":
            fwd = (k - ref.weekday()) % 7 or 7
            d = ref + timedelta(days=fwd)
            return d, d + timedelta(days=7)  # "next Fri" may mean this coming or the one after
        d = monday + timedelta(days=k)
        return d, d
    if unit == "month":
        m = _add_months(ref.replace(day=1), step)
        return _month_window(m.year, m.month)
    if unit == "year":
        return date(ref.year + step, 1, 1), date(ref.year + step, 12, 31)
    if unit == "season" and name in _SEASONS:
        return _season(ref, name, which)
    return None


def _explicit(ref: date, value: str, kind: str) -> tuple[date, date] | None:
    v = (value or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            d = date.fromisoformat(v)
            return d, d
        if re.fullmatch(r"\d{4}-\d{2}", v):
            return _month_window(int(v[:4]), int(v[5:7]))
        if re.fullmatch(r"\d{4}", v):
            return date(int(v), 1, 1), date(int(v), 12, 31)
        m = re.fullmatch(r"--(\d{2})", v)  # month, no year
        if m:
            mo = int(m.group(1))
            for y in ((ref.year, ref.year + 1) if kind == "plan" else (ref.year, ref.year - 1)):
                w = _month_window(y, mo)
                if (kind == "plan" and w[1] >= ref) or (kind != "plan" and w[0] <= ref):
                    return w
            return None
        m = re.fullmatch(r"---(\d{2})", v)  # day of month only
        if m:
            dy, cur = int(m.group(1)), ref.replace(day=1)
            for k in range(0, 3):
                mm = _add_months(cur, k if kind == "plan" else -k)
                if dy <= calendar.monthrange(mm.year, mm.month)[1]:
                    d = mm.replace(day=dy)
                    if (kind == "plan" and d >= ref) or (kind != "plan" and d <= ref):
                        return d, d
            return None
        m = re.fullmatch(r"-*(\d{1,2})-(\d{1,2})", v)  # month-day; tolerate any dash prefix
        if m:
            mo, dy = int(m.group(1)), int(m.group(2))
            if not 1 <= mo <= 12:
                return None
            # Search year by year in the kind's direction, skipping years without the day: Feb 29
            # recurs within 8 years (1896 -> 1904), so 9 years always reach it within date range.
            step = 1 if kind == "plan" else -1
            for k in range(9):
                y = ref.year + step * k
                if not MINYEAR <= y <= MAXYEAR:
                    break
                if dy > calendar.monthrange(y, mo)[1]:
                    continue
                d = date(y, mo, dy)
                if (kind == "plan" and d >= ref) or (kind != "plan" and d <= ref):
                    return d, d
    except ValueError:
        return None
    return None
