"""Tests for precision-preserving TimeValue and IntervalEndpoint contracts."""

from dataclasses import FrozenInstanceError, replace

import pytest

from menhir.domain.document_time import IntervalEndpoint, TimeValue


def day_value(day: str = "2024-02-29", **overrides: object) -> TimeValue:
    kwargs = {"kind": "day", "day": day, "basis": "source:stated"}
    kwargs.update(overrides)
    return TimeValue(**kwargs)


def instant_value(instant: str = "2024-02-29T12:00:00Z", **overrides: object) -> TimeValue:
    kwargs = {"kind": "instant", "instant": instant, "basis": "source:stated"}
    kwargs.update(overrides)
    return TimeValue(**kwargs)


class TestKinds:
    def test_day(self) -> None:
        value = day_value()
        assert value.kind == "day"
        assert value.day == "2024-02-29"

    def test_instant_z(self) -> None:
        value = instant_value()
        assert value.instant == "2024-02-29T12:00:00Z"

    def test_instant_plus_zero_offset_preserved(self) -> None:
        value = instant_value("2024-02-29T12:00:00+00:00")
        assert value.instant == "2024-02-29T12:00:00+00:00"

    def test_instant_fractional_seconds(self) -> None:
        value = instant_value("2024-02-29T12:00:00.123456Z")
        assert value.instant == "2024-02-29T12:00:00.123456Z"

    def test_month(self) -> None:
        value = TimeValue(kind="month", month="2024-02", basis="b")
        assert value.month == "2024-02"

    def test_year(self) -> None:
        value = TimeValue(kind="year", year=2024, basis="b")
        assert value.year == 2024

    def test_year_boundary_one(self) -> None:
        assert TimeValue(kind="year", year=1, basis="b").year == 1

    def test_year_boundary_9999(self) -> None:
        assert TimeValue(kind="year", year=9999, basis="b").year == 9999

    def test_unknown_all_null(self) -> None:
        value = TimeValue(kind="unknown", basis="b")
        assert value.day is None
        assert value.instant is None
        assert value.month is None
        assert value.year is None
        assert value.interval_start is None
        assert value.interval_end is None


class TestKindFieldExclusivity:
    def test_extra_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="must not set"):
            day_value(month="2024-02")

    def test_missing_selected_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="requires day"):
            TimeValue(kind="day", basis="b")

    def test_unknown_with_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="all value fields null"):
            TimeValue(kind="unknown", year=2024, basis="b")

    def test_unknown_kind_invalid_string(self) -> None:
        with pytest.raises(ValueError, match="kind must be one of"):
            TimeValue(kind="decade", basis="b")

    def test_kind_must_be_string(self) -> None:
        with pytest.raises(ValueError, match="kind must be a string"):
            TimeValue(kind=5, basis="b")  # type: ignore[arg-type]


class TestDayValidation:
    def test_leap_day_accepted(self) -> None:
        assert day_value("2024-02-29").day == "2024-02-29"

    def test_non_leap_day_rejected(self) -> None:
        with pytest.raises(ValueError, match="valid calendar"):
            day_value("2023-02-29")

    def test_turn_of_century_leap(self) -> None:
        assert day_value("2000-02-29").day == "2000-02-29"

    def test_non_leap_century_rejected(self) -> None:
        with pytest.raises(ValueError, match="valid calendar"):
            day_value("1900-02-29")

    def test_unicode_digits_rejected(self) -> None:
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            day_value("2\uff1024-02-29")

    def test_newline_rejected(self) -> None:
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            day_value("2024-02-29\n")

    def test_normalized_compact_form_rejected(self) -> None:
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            day_value("20240229")

    def test_invalid_month_number(self) -> None:
        with pytest.raises(ValueError, match="valid calendar"):
            day_value("2024-13-01")

    def test_non_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a string"):
            day_value(20240229)  # type: ignore[arg-type]


class TestInstantValidation:
    def test_naive_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29T12:00:00")

    def test_space_separator_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29 12:00:00Z")

    def test_missing_seconds_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29T12:00Z")

    def test_nonzero_offset_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29T12:00:00+01:00")

    def test_date_only_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29Z")

    def test_lowercase_z_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29T12:00:00z")

    def test_hour_out_of_range_rejected(self) -> None:
        with pytest.raises(ValueError, match="out-of-range"):
            instant_value("2024-02-29T24:00:00Z")

    def test_leap_day_instant_accepted(self) -> None:
        assert instant_value("2024-02-29T23:59:59Z").instant.endswith("Z")

    def test_unicode_digit_rejected(self) -> None:
        with pytest.raises(ValueError, match="UTC instant"):
            instant_value("2024-02-29T12:00:0\uff10Z")


class TestMonthAndYearValidation:
    def test_month_boundary_december(self) -> None:
        assert TimeValue(kind="month", month="9999-12", basis="b").month == "9999-12"

    def test_month_13_rejected(self) -> None:
        with pytest.raises(ValueError, match="calendar month"):
            TimeValue(kind="month", month="2024-13", basis="b")

    def test_month_full_date_rejected(self) -> None:
        with pytest.raises(ValueError, match="YYYY-MM"):
            TimeValue(kind="month", month="2024-02-01", basis="b")

    def test_month_zero_year_rejected(self) -> None:
        with pytest.raises(ValueError, match="calendar month"):
            TimeValue(kind="month", month="0000-01", basis="b")

    def test_year_bool_rejected(self) -> None:
        with pytest.raises(ValueError, match="not a bool"):
            TimeValue(kind="year", year=True, basis="b")  # type: ignore[arg-type]

    def test_year_zero_rejected(self) -> None:
        with pytest.raises(ValueError, match="1..9999"):
            TimeValue(kind="year", year=0, basis="b")

    def test_year_10000_rejected(self) -> None:
        with pytest.raises(ValueError, match="1..9999"):
            TimeValue(kind="year", year=10000, basis="b")

    def test_year_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be an int"):
            TimeValue(kind="year", year="2024", basis="b")  # type: ignore[arg-type]


class TestBasisAndLabel:
    def test_basis_required(self) -> None:
        with pytest.raises(TypeError):
            TimeValue(kind="day", day="2024-02-29")  # type: ignore[call-arg]

    def test_basis_blank_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-blank"):
            day_value(basis="   ")

    def test_basis_non_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a string"):
            day_value(basis=123)  # type: ignore[arg-type]

    def test_label_none_default(self) -> None:
        assert day_value().reported_label is None

    def test_label_preserved_verbatim_including_whitespace_and_newlines(self) -> None:
        raw = "  filed on\n Feb 29\t"
        assert day_value(reported_label=raw).reported_label == raw

    def test_label_non_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a string"):
            day_value(reported_label=42)  # type: ignore[arg-type]


class TestIntervalEndpoint:
    def test_day_endpoint(self) -> None:
        assert IntervalEndpoint("2024-02-29", "day").value == "2024-02-29"

    def test_month_endpoint(self) -> None:
        assert IntervalEndpoint("2024-02", "month").value == "2024-02"

    def test_year_endpoint(self) -> None:
        assert IntervalEndpoint("2024", "year").value == "2024"

    def test_year_endpoint_int_rejected(self) -> None:
        with pytest.raises(ValueError, match="4-digit"):
            IntervalEndpoint(2024, "year")  # type: ignore[arg-type]

    def test_bad_precision_rejected(self) -> None:
        with pytest.raises(ValueError, match="precision must be one of"):
            IntervalEndpoint("2024", "decade")

    def test_no_normalization(self) -> None:
        assert IntervalEndpoint("2024-02", "month").value == "2024-02"
        assert IntervalEndpoint("2024-02-01", "day").value == "2024-02-01"


class TestIntervalValidation:
    def make(self, start: IntervalEndpoint, end: IntervalEndpoint) -> TimeValue:
        return TimeValue(
            kind="interval",
            interval_start=start,
            interval_end=end,
            basis="b",
        )

    def test_ambiguous_mixed_precision_preserved(self) -> None:
        start = IntervalEndpoint("2024-02", "month")
        end = IntervalEndpoint("2024-02-15", "day")
        value = self.make(start, end)
        assert value.interval_start == start
        assert value.interval_end == end

    def test_overlap_accepted_day_month(self) -> None:
        value = self.make(
            IntervalEndpoint("2024-02-15", "day"),
            IntervalEndpoint("2024-02", "month"),
        )
        assert value.interval_start.value == "2024-02-15"

    def test_equal_endpoints_accepted(self) -> None:
        value = self.make(
            IntervalEndpoint("2024-02-29", "day"),
            IntervalEndpoint("2024-02-29", "day"),
        )
        assert value.interval_end.value == "2024-02-29"

    def test_definitely_rejected_reversed_days(self) -> None:
        with pytest.raises(ValueError, match="definitely reversed"):
            self.make(
                IntervalEndpoint("2024-03-02", "day"),
                IntervalEndpoint("2024-03-01", "day"),
            )

    def test_definitely_rejected_reversed_months(self) -> None:
        with pytest.raises(ValueError, match="definitely reversed"):
            self.make(
                IntervalEndpoint("2024-03", "month"),
                IntervalEndpoint("2024-02", "month"),
            )

    def test_definitely_rejected_reversed_years(self) -> None:
        with pytest.raises(ValueError, match="definitely reversed"):
            self.make(
                IntervalEndpoint("2025", "year"),
                IntervalEndpoint("2024", "year"),
            )

    def test_definitely_rejected_mixed_precision_day_after_month_end(self) -> None:
        # March 1 is after every possible day of February 2024.
        with pytest.raises(ValueError, match="definitely reversed"):
            self.make(
                IntervalEndpoint("2024-03-01", "day"),
                IntervalEndpoint("2024-02", "month"),
            )

    def test_leap_year_month_end_boundary_accepted(self) -> None:
        # Feb 29 2024 is the latest possible day of 2024-02: exactly adjacent.
        value = self.make(
            IntervalEndpoint("2024-02", "month"),
            IntervalEndpoint("2024-02-29", "day"),
        )
        assert value is not None

    def test_invalid_non_leap_endpoint_rejected_before_interval_comparison(self) -> None:
        # February 29 is not a calendar date in a non-leap year.
        with pytest.raises(ValueError, match="valid calendar date"):
            self.make(
                IntervalEndpoint("2023-02", "month"),
                IntervalEndpoint("2023-02-29", "day"),
            )

    def test_missing_end_rejected(self) -> None:
        with pytest.raises(ValueError, match="requires interval_end"):
            TimeValue(
                kind="interval",
                interval_start=IntervalEndpoint("2024", "year"),
                basis="b",
            )

    def test_extra_day_field_rejected(self) -> None:
        with pytest.raises(ValueError, match="must not set"):
            TimeValue(
                kind="interval",
                interval_start=IntervalEndpoint("2024", "year"),
                interval_end=IntervalEndpoint("2025", "year"),
                day="2024-01-01",
                basis="b",
            )


class TestImmutabilityAndReplace:
    def test_frozen(self) -> None:
        value = day_value()
        with pytest.raises(FrozenInstanceError):
            value.day = "2024-03-01"  # type: ignore[misc]

    def test_endpoint_frozen(self) -> None:
        endpoint = IntervalEndpoint("2024-02", "month")
        with pytest.raises(FrozenInstanceError):
            endpoint.value = "2024-03"  # type: ignore[misc]

    def test_replace_same_validation(self) -> None:
        value = day_value()
        with pytest.raises(ValueError, match="valid calendar"):
            replace(value, day="2023-02-29")

    def test_replace_kind_change_validates_new_shape(self) -> None:
        value = day_value()
        with pytest.raises(ValueError, match="must not set"):
            replace(value, kind="month")

    def test_replace_to_unknown_requires_clearing_fields(self) -> None:
        value = day_value()
        cleared = replace(
            value, kind="unknown", day=None, basis="source:inferred"
        )
        assert cleared.kind == "unknown"
        assert cleared.day is None

    def test_replace_preserves_basis_and_label(self) -> None:
        value = day_value(day="2024-02-28", reported_label="late Feb")
        changed = replace(value, day="2024-02-29")
        assert changed.basis == "source:stated"
        assert changed.reported_label == "late Feb"

    def test_equality(self) -> None:
        assert day_value() == day_value()
        assert day_value() != day_value(day="2024-02-28")
