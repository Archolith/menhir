"""Tests for precision-preserving MoneyValue contracts."""

from dataclasses import FrozenInstanceError, replace
from decimal import Decimal, localcontext

import pytest

from menhir.domain.document_money import MoneyValue


def money(amount: str = "12.50", **overrides: object) -> MoneyValue:
    kwargs = {
        "amount": amount,
        "currency": "USD",
        "original_display": "$12.50",
        "category": "entry_fee",
        "role": "prize_payout",
    }
    kwargs.update(overrides)
    return MoneyValue(**kwargs)


class TestConstruction:
    def test_basic_roundtrip(self) -> None:
        value = money()
        assert value.amount == "12.50"
        assert value.currency == "USD"
        assert value.original_display == "$12.50"
        assert value.category == "entry_fee"
        assert value.role == "prize_payout"

    def test_amount_decimal(self) -> None:
        assert money("12.50").amount_decimal == Decimal("12.50")

    def test_zero(self) -> None:
        value = money("0")
        assert value.amount_decimal == Decimal(0)

    def test_zero_with_fraction(self) -> None:
        assert money("0.00").amount == "0.00"

    def test_negative(self) -> None:
        value = money("-42")
        assert value.amount_decimal == Decimal(-42)

    def test_negative_fraction(self) -> None:
        assert money("-0.75").amount_decimal == Decimal("-0.75")

    def test_integer_no_fraction(self) -> None:
        assert money("100").amount == "100"

    def test_display_internal_whitespace_allowed(self) -> None:
        value = money(original_display="USD 12,50 ")
        assert value.original_display == "USD 12,50 "

    def test_display_multiline_allowed(self) -> None:
        value = money(original_display="12.50\nUSD")
        assert value.original_display == "12.50\nUSD"

    def test_category_and_role_preserved_verbatim(self) -> None:
        value = money(category="Bulk Discount", role="  refund ")
        assert value.category == "Bulk Discount"
        assert value.role == "  refund "


class TestAmountValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            "01",
            "01.5",
            "-01.5",
            "+1.5",
            "1.",
            ".5",
            "1e5",
            "1E5",
            "1.5e-3",
            "NaN",
            "Infinity",
            "-Infinity",
            "1 000",
            " 1.5",
            "1.5 ",
            "1.5\n",
            "\t1.5",
            "1,500",
            "１２",
            "1.٥",
            "",
            "--1",
            "0x10",
            "one",
        ],
    )
    def test_invalid_amounts_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError, match="amount"):
            money(amount=bad)

    def test_float_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a decimal string"):
            money(amount=12.5)  # type: ignore[arg-type]

    def test_bool_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a decimal string"):
            money(amount=True)  # type: ignore[arg-type]

    def test_int_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a decimal string"):
            money(amount=1250)  # type: ignore[arg-type]

    def test_none_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a decimal string"):
            money(amount=None)  # type: ignore[arg-type]

    def test_large_precision_beyond_decimal_context(self) -> None:
        big = "1234567890123456789012345678901234567890.123456789012345678901234567890"
        value = money(big)
        assert value.amount == big
        assert value.amount_decimal == Decimal(big)

    def test_low_precision_local_scale(self) -> None:
        with localcontext() as context:
            context.prec = 2
            context.traps[__import__("decimal").Inexact] = True
            value = money("123456789.123456789")
            assert str(value.amount_decimal) == "123456789.123456789"

    def test_leading_zero_fraction_allowed(self) -> None:
        assert money("0.05").amount_decimal == Decimal("0.05")


class TestDisplayValidation:
    def test_empty_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            money(original_display="")

    def test_all_blank_rejected(self) -> None:
        with pytest.raises(ValueError, match="all blank"):
            money(original_display="   ")

    def test_non_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a non-empty string"):
            money(original_display=1250)  # type: ignore[arg-type]

    def test_none_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a non-empty string"):
            money(original_display=None)  # type: ignore[arg-type]


class TestCurrencyValidation:
    def test_three_uppercase_letters(self) -> None:
        assert money(currency="EUR").currency == "EUR"

    @pytest.mark.parametrize(
        "bad",
        ["usd", "US", "USDD", "US1", "us1", "U D", " U", "", "ＵＳＤ"],
    )
    def test_invalid_currencies_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError, match="three uppercase ASCII letters"):
            money(currency=bad)

    def test_non_string_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a string"):
            money(currency=123)  # type: ignore[arg-type]


class TestCategoryRoleValidation:
    @pytest.mark.parametrize("field", ["category", "role"])
    @pytest.mark.parametrize("bad", ["", "   ", "\n\t "])
    def test_blank_rejected(self, field: str, bad: str) -> None:
        with pytest.raises(ValueError, match="non-blank"):
            money(**{field: bad})

    @pytest.mark.parametrize("field", ["category", "role"])
    def test_non_string_rejected(self, field: str) -> None:
        with pytest.raises(ValueError, match="must be a string"):
            money(**{field: 42})  # type: ignore[arg-type]


class TestNumericVsRecordEquality:
    def test_scale_equivalent_amounts_numeric_equal(self) -> None:
        assert money("1.50").amount_decimal == money("1.5").amount_decimal
        assert money("2").amount_decimal == money("2.0").amount_decimal

    def test_scale_equivalent_records_not_equal(self) -> None:
        assert money("1.50") != money("1.5")

    def test_equal_records(self) -> None:
        assert money("1.50") == money("1.50")

    def test_display_difference_breaks_record_equality(self) -> None:
        assert money(original_display="$12.50") != money(
            original_display="12.50 USD"
        )

    def test_hash_follows_record_equality(self) -> None:
        assert hash(money("1.50")) == hash(money("1.50"))

    def test_signed_zero_numeric_equal(self) -> None:
        assert money("-0").amount_decimal == money("0").amount_decimal

    def test_signed_zero_records_distinct(self) -> None:
        assert money("-0") != money("0")


class TestImmutability:
    def test_attribute_assignment_rejected(self) -> None:
        value = money()
        with pytest.raises(FrozenInstanceError):
            value.amount = "13.00"  # type: ignore[misc]

    def test_replace_validates(self) -> None:
        with pytest.raises(ValueError, match="amount"):
            replace(money(), amount="01")

    def test_replace_currency_validates(self) -> None:
        with pytest.raises(ValueError, match="three uppercase ASCII letters"):
            replace(money(), currency="usd")

    def test_replace_display_validates(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            replace(money(), original_display="")

    def test_replace_role_validates(self) -> None:
        with pytest.raises(ValueError, match="non-blank"):
            replace(money(), role="  ")

    def test_replace_preserves_other_fields(self) -> None:
        value = replace(money(), amount="13.00")
        assert value.amount == "13.00"
        assert value.currency == "USD"
        assert value.original_display == "$12.50"
        assert value.category == "entry_fee"
        assert value.role == "prize_payout"
