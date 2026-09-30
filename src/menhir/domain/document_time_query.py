"""Pure inclusive documentary date matching; never world/belief-time validity."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from menhir.domain.document_time import (
    IntervalEndpoint, TimeValue, endpoint_calendar_bounds,
)

TimeMatch = Literal["definite", "possible", "unknown_time", "excluded"]


@dataclass(frozen=True)
class TimeFilter:
    """Inclusive query endpoints; partial precision includes its full calendar span."""

    period: IntervalEndpoint
    period_end: IntervalEndpoint

    def __post_init__(self) -> None:
        TimeValue(kind="interval", interval_start=self.period,
                  interval_end=self.period_end, basis="document-query-filter")


def _extent(value: TimeValue) -> tuple[date, date] | None:
    if value.kind == "unknown":
        return None
    if value.kind == "interval":
        return (endpoint_calendar_bounds(value.interval_start)[0],
                endpoint_calendar_bounds(value.interval_end)[1])
    if value.kind == "instant":
        # Filter precision is at most a calendar day. Do not parse/round subseconds.
        endpoint = IntervalEndpoint(value.instant[:10], "day")
    elif value.kind == "year":
        endpoint = IntervalEndpoint(f"{value.year:04d}", "year")
    else:
        endpoint = IntervalEndpoint(getattr(value, value.kind), value.kind)
    return endpoint_calendar_bounds(endpoint)


def classify_time_match(value: TimeValue, query: TimeFilter | None) -> TimeMatch:
    """Classify a filter match without changing any stored date or claiming truth."""
    if not isinstance(value, TimeValue):
        raise ValueError("value must be a TimeValue")
    if query is not None and not isinstance(query, TimeFilter):
        raise ValueError("query must be a TimeFilter or None")
    if query is None:
        return "definite"
    extent = _extent(value)
    if extent is None:
        return "unknown_time"
    start = endpoint_calendar_bounds(query.period)[0]
    end = endpoint_calendar_bounds(query.period_end)[1]
    first, last = extent
    if first >= start and last <= end:
        return "definite"
    if first <= end and last >= start:
        return "possible"
    return "excluded"
