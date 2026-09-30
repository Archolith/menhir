"""Precision-preserving money values shared by source-claim primitives.

Pure value object: :class:`MoneyValue` records a supplied finite decimal amount
preserving its spelling and scale (``"1.50"`` stays
``"1.50"``), plus the verbatim printed display, a syntactic uppercase
three-letter currency token, and opaque category/role vocabulary. No ISO-4217
membership claim, no currency conversion, no quantization, normalization or
context rounding, and no automatic aggregate-to-payment inference.

Numeric comparison uses :class:`decimal.Decimal` directly, so scale-equivalent
amounts (``"1.5"`` and ``"1.50"``) compare numerically equal while record
equality keeps the original spelling, scale and display distinct. No PI
vocabulary, no database, no transport.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

__all__ = [
    "MoneyValue",
    "parse_money_amount",
    "validate_currency_code",
]

# Strict ASCII amount grammar: optional sign, no leading zeros, no exponent.
_AMOUNT = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
_CURRENCY = re.compile(r"[A-Z]{3}")


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
    return text


def _require_amount(name: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError(f"{name} must be a decimal string, not a number or bool")
    if _AMOUNT.fullmatch(value) is None:
        raise ValueError(
            f"{name} must match -?(0|[1-9][0-9]*)(\\.[0-9]+)? exactly "
            "(no exponent, leading zeros, plus prefix or surrounding whitespace)"
        )
    # The grammar already excludes NaN/Infinity and exponents; this keeps the
    # finite-Decimal requirement explicit and independent of the pattern.
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError(f"{name} must be a finite decimal")
    return value


def _require_currency(name: str, value: object) -> str:
    text = _require_str(name, value)
    if _CURRENCY.fullmatch(text) is None:
        raise ValueError(
            f"{name} must be exactly three uppercase ASCII letters"
        )
    return text


def parse_money_amount(value: str) -> Decimal:
    """Exact finite :class:`Decimal` from the shared strict amount grammar.

    Named shared helper so sibling modules reuse the single amount grammar;
    rejects bools, numbers, exponents, leading zeros, plus prefixes and any
    surrounding whitespace. No quantization or context rounding: the returned
    Decimal is constructed exactly from the string.
    """
    return Decimal(_require_amount("value", value))


def validate_currency_code(value: str) -> str:
    """Syntactic three-uppercase-letter currency token; no ISO-4217 membership claim."""
    return _require_currency("value", value)


def _require_display(name: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    if not value.strip():
        raise ValueError(f"{name} must not be all blank")
    return value


@dataclass(frozen=True)
class MoneyValue:
    """An exact money value as stated by a source.

    ``amount`` is the exact finite decimal string with preserved spelling and
    scale; ``original_display`` preserves the source wording verbatim; the
    three-letter uppercase ``currency`` token is syntactic only and is never
    validated against an ISO-4217 registry; ``category`` and ``role`` are
    opaque extension vocabulary, preserved as given.

    Dataclass equality compares the original records field by field, so
    ``"1.50"`` and ``"1.5"`` are distinct records; numeric comparison uses
    :attr:`amount_decimal`, where scale-equivalent amounts compare equal.
    """

    amount: str
    currency: str
    original_display: str
    category: str
    role: str

    def __post_init__(self) -> None:
        _require_amount("amount", self.amount)
        _require_currency("currency", self.currency)
        _require_display("original_display", self.original_display)
        _require_nonblank("category", self.category)
        _require_nonblank("role", self.role)

    @property
    def amount_decimal(self) -> Decimal:
        """Exact numeric value of ``amount`` without scale normalization."""
        return Decimal(self.amount)
