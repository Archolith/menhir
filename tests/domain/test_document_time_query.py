from dataclasses import asdict

import pytest

from menhir.domain.document_time import IntervalEndpoint, TimeValue, endpoint_calendar_bounds
from menhir.domain.document_time_query import TimeFilter, classify_time_match


def query(start, end=None, precision="day"):
    return TimeFilter(IntervalEndpoint(start, precision), IntervalEndpoint(end or start, precision))


@pytest.mark.parametrize("value,window,expected", [
    (TimeValue("unknown", basis="unstated"), query("2024-03-26"), "unknown_time"),
    (TimeValue("unknown", basis="unstated"), None, "definite"),
    (TimeValue("day", day="2024-03-26", basis="minutes"), query("2024-03-26"), "definite"),
    (TimeValue("day", day="2024-03-25", basis="minutes"), query("2024-03-26"), "excluded"),
    (TimeValue("month", month="2024-03", basis="report"), query("2024-03-26"), "possible"),
    (TimeValue("month", month="2024-03", basis="report"), query("2024-03", precision="month"), "definite"),
    (TimeValue("year", year=2024, basis="report"), query("2024-03", precision="month"), "possible"),
    (TimeValue("year", year=2024, basis="report"), query("2024", precision="year"), "definite"),
    (TimeValue("day", day="2024-02-29", basis="minutes"), query("2024-02", precision="month"), "definite"),
    (TimeValue("month", month="2024-02", basis="report"), query("2024-03-01"), "excluded"),
    (TimeValue("instant", instant="2024-03-26T23:59:59.999999999999Z", basis="receipt"), query("2024-03-26"), "definite"),
    (TimeValue("instant", instant="2024-03-27T00:00:00+00:00", basis="receipt"), query("2024-03-26"), "excluded"),
    (TimeValue("year", year=1, basis="test"), query("0001", precision="year"), "definite"),
    (TimeValue("year", year=9999, basis="test"), query("9999", precision="year"), "definite"),
    (TimeValue("interval", interval_start=IntervalEndpoint("2024-02", "month"),
               interval_end=IntervalEndpoint("2024-03-26", "day"), basis="report"), query("2024-03-26"), "possible"),
    (TimeValue("interval", interval_start=IntervalEndpoint("2024-02", "month"),
               interval_end=IntervalEndpoint("2024-03-26", "day"), basis="report"), query("2024", precision="year"), "definite"),
])
def test_precision_aware_matches_preserve_source_fields(value, window, expected):
    before = asdict(value)
    assert classify_time_match(value, window) == expected
    assert asdict(value) == before


def test_definitely_reversed_filter_is_rejected():
    with pytest.raises(ValueError, match="reversed"):
        query("2025", "2024", "year")


def test_invalid_shapes_fail_cleanly():
    with pytest.raises(ValueError):
        TimeFilter("2024", IntervalEndpoint("2024", "year"))
    with pytest.raises(ValueError):
        classify_time_match("2024", None)
    with pytest.raises(ValueError):
        classify_time_match(TimeValue("unknown", basis="test"), {})
    with pytest.raises(ValueError):
        endpoint_calendar_bounds("2024")


def test_reported_fiscal_label_does_not_override_time_value():
    value = TimeValue("unknown", basis="no fiscal dates supplied", reported_label="FY 2025")
    assert classify_time_match(value, query("2025", precision="year")) == "unknown_time"
