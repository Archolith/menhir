"""Precision-preserving time values shared by source-claim primitives.

Pure value objects: :class:`TimeValue` records what a source says about time
without ever manufacturing or normalizing dates. Endpoint precision is kept
verbatim (a month stays a month), intervals are validated against the possible
calendar ranges of their endpoints only, and ambiguous mixed-precision
intervals are accepted as ambiguous rather than resolved. No PI vocabulary,
no database, no transport.

Exact kinds are ``day``, ``instant``, ``month``, ``year``, ``interval`` and
``unknown``. Exactly the fields selected by ``kind`` are present; ``unknown``
has all value fields null. ``basis`` is required and non-blank; an optional
``reported_label`` preserves the source wording verbatim.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date

__all__ = [
    "TimeValue",
    "IntervalEndpoint",
    "endpoint_calendar_bounds",
]

KINDS: frozenset[str] = frozenset(
    {"day", "instant", "month", "year", "interval", "unknown"}
)
ENDPOINT_PRECISIONS: frozenset[str] = frozenset({"day", "month", "year"})

_DAY = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$")
_MONTH = re.compile(r"^([0-9]{4})-([0-9]{2})$")
# Strict instant: T separator, seconds required, explicit Z or +00:00 only.
_INSTANT = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})"
    r"T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]+)?(Z|\+00:00)$"
)


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
    return text


def _require_calendar_date(
    name: str, year: int, month: int, day: int
) -> date:
    try:
        return date(year, month, day)
    except ValueError as error:
        raise ValueError(f"{name} is not a valid calendar date: {error}") from error


def _require_day(name: str, value: object) -> str:
    text = _require_str(name, value)
    match = _DAY.fullmatch(text)
    if match is None:
        raise ValueError(f"{name} must be an exact YYYY-MM-DD calendar date")
    year, month, day = (int(part) for part in match.groups())
    _require_calendar_date(name, year, month, day)
    return text


def _require_month(name: str, value: object) -> str:
    text = _require_str(name, value)
    match = _MONTH.fullmatch(text)
    if match is None:
        raise ValueError(f"{name} must be an exact YYYY-MM month")
    year, month = (int(part) for part in match.groups())
    if not 1 <= year <= 9999 or not 1 <= month <= 12:
        raise ValueError(f"{name} is not a valid calendar month")
    _require_calendar_date(name, year, month, 1)
    return text


def _require_year(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool")
    if not 1 <= value <= 9999:
        raise ValueError(f"{name} must be a calendar year 1..9999")
    return value


def _require_instant(name: str, value: object) -> str:
    text = _require_str(name, value)
    match = _INSTANT.fullmatch(text)
    if match is None:
        raise ValueError(
            f"{name} must be an ISO-8601 UTC instant with explicit 'T' separator, "
            "required seconds, and explicit Z or +00:00 offset"
        )
    year, month, day, hour, minute, second = (
        int(part) for part in match.groups()[:6]
    )
    _require_calendar_date(name, year, month, day)
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError(f"{name} has out-of-range time-of-day components")
    return text


def _endpoint_earliest(value: str, precision: str) -> date:
    parts = [int(part) for part in value.split("-")]
    if precision == "day":
        return date(parts[0], parts[1], parts[2])
    if precision == "month":
        return date(parts[0], parts[1], 1)
    return date(parts[0], 1, 1)


def _endpoint_latest(value: str, precision: str) -> date:
    parts = [int(part) for part in value.split("-")]
    if precision == "day":
        return date(parts[0], parts[1], parts[2])
    if precision == "month":
        last_day = calendar.monthrange(parts[0], parts[1])[1]
        return date(parts[0], parts[1], last_day)
    return date(parts[0], 12, 31)


@dataclass(frozen=True)
class IntervalEndpoint:
    """One endpoint of an interval at an exact, preserved precision.

    ``value`` must match ``precision`` exactly (``YYYY-MM-DD`` for ``day``,
    ``YYYY-MM`` for ``month``, a 4-digit year string for ``year``). No
    normalization: the supplied spelling is the stored spelling.
    """

    value: str
    precision: str

    def __post_init__(self) -> None:
        precision = _require_str("precision", self.precision)
        if precision not in ENDPOINT_PRECISIONS:
            raise ValueError(
                "precision must be one of 'day', 'month', 'year', "
                f"got {precision!r}"
            )
        if precision == "day":
            _require_day("value", self.value)
        elif precision == "month":
            _require_month("value", self.value)
        else:
            if not (
                isinstance(self.value, str)
                and re.fullmatch(r"[0-9]{4}", self.value)
            ):
                raise ValueError(
                    "year endpoint value must be an exact 4-digit YYYY string"
                )
            _require_calendar_date("value", int(self.value), 1, 1)


@dataclass(frozen=True)
class TimeValue:
    """A precision-preserving time claim from a source.

    ``kind`` selects exactly which value fields must be present and all others
    must be ``None``. ``basis`` is a required keyword-only field: every value
    must state where the time came from. Intervals are rejected only when
    definitely reversed (start's earliest possible calendar day is after the
    end's latest possible calendar day); ambiguous mixed-precision intervals
    stay preserved as constructed.
    """

    kind: str
    day: str | None = None
    instant: str | None = None
    month: str | None = None
    year: int | None = None
    interval_start: IntervalEndpoint | None = None
    interval_end: IntervalEndpoint | None = None
    basis: str = field(kw_only=True)
    reported_label: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        kind = _require_str("kind", self.kind)
        if kind not in KINDS:
            raise ValueError(
                f"kind must be one of {sorted(KINDS)}, got {kind!r}"
            )
        _require_nonblank("basis", self.basis)
        if self.reported_label is not None:
            _require_str("reported_label", self.reported_label)

        present = {
            "day": self.day is not None,
            "instant": self.instant is not None,
            "month": self.month is not None,
            "year": self.year is not None,
            "interval_start": self.interval_start is not None,
            "interval_end": self.interval_end is not None,
        }
        if kind == "unknown":
            if any(present.values()):
                raise ValueError("unknown TimeValue must have all value fields null")
            return

        selected = {
            "day": kind == "day",
            "instant": kind == "instant",
            "month": kind == "month",
            "year": kind == "year",
            "interval_start": kind == "interval",
            "interval_end": kind == "interval",
        }
        for name, is_selected in selected.items():
            if is_selected and not present[name]:
                raise ValueError(f"{kind} TimeValue requires {name}")
            if not is_selected and present[name]:
                raise ValueError(
                    f"{kind} TimeValue must not set {name}"
                )

        if kind == "day":
            _require_day("day", self.day)
        elif kind == "instant":
            _require_instant("instant", self.instant)
        elif kind == "month":
            _require_month("month", self.month)
        elif kind == "year":
            _require_year("year", self.year)
        else:
            if not isinstance(self.interval_start, IntervalEndpoint):
                raise ValueError("interval_start must be an IntervalEndpoint")
            if not isinstance(self.interval_end, IntervalEndpoint):
                raise ValueError("interval_end must be an IntervalEndpoint")
            start = self.interval_start
            end = self.interval_end
            if _endpoint_earliest(start.value, start.precision) > _endpoint_latest(
                end.value, end.precision
            ):
                raise ValueError(
                    "interval is definitely reversed: earliest possible start "
                    "is after latest possible end"
                )


def endpoint_calendar_bounds(endpoint: IntervalEndpoint) -> tuple[date, date]:
    """Possible calendar bounds for comparison only; never substitute stored dates."""
    if not isinstance(endpoint, IntervalEndpoint):
        raise ValueError("endpoint must be an IntervalEndpoint")
    return (_endpoint_earliest(endpoint.value, endpoint.precision),
            _endpoint_latest(endpoint.value, endpoint.precision))
