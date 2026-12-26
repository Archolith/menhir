"""Source-text patterns and canonicalization helpers (regexes, ended-state, frequency).

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal

from menhir.services.typed_scalar_rules_temporal import _CURRENT_RE


#: canonical snake_case for the REQUIRED `attribute` (state family): lowercase start letter, then
#: lowercase/digits/underscores. It must match or the proposal fails closed — we never silently
#: normalize a malformed state-family key, because it would fork durable slot identity. `scope` and
#: `unit` are OPTIONAL modifiers and are instead DETERMINISTICALLY normalized by `_canon_modifier`
#: (lowercase; runs of whitespace/hyphens -> single underscore), so "work days", "work-days" and
#: "work_days" collapse to ONE durable slot rather than three.
_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_MODIFIER_SEP_RE = re.compile(r"[\s\-]+")
_DURATION_M_SS_RE = re.compile(
    r"^(?P<sign>[+-]?)(?P<minutes>\d+):(?P<seconds>[0-5]\d(?:\.\d+)?)$"
)
_DURATION_H_MM_SS_RE = re.compile(
    r"^(?P<sign>[+-]?)(?P<hours>\d+):(?P<minutes>[0-5]\d):"
    r"(?P<seconds>[0-5]\d(?:\.\d+)?)$"
)
_TEMPORAL_ATTRIBUTE_PREFIXES: dict[str, tuple[str, ...]] = {
    "current": ("current", "currently"),
    "latest": ("latest",),
    "previous": ("previous", "previously"),
    "prior": ("prior",),
}
_FREQUENCY_NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "once": 1,
    "twice": 2,
    "thrice": 3,
}
_FREQUENCY_NUMBER_PATTERN = (
    r"(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"once|twice|thrice)"
)
# Any number-like word or digit run. A value token glued to one of these by whitespace or a hyphen
# is only part of a longer number ("twenty-five", "two hundred", "2 thousand"), so it must not be
# read on its own (#200).
_NUMBERISH_PATTERN = (
    r"(?:\d[\d,]*(?:\.\d+)?|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|"
    r"sixty|seventy|eighty|ninety|hundred|thousand|million|billion|dozen)"
)
_NUMBERISH_BEFORE_RE = re.compile(rf"(?<![\w.]){_NUMBERISH_PATTERN}[\s-]+$", re.IGNORECASE)
_NUMBERISH_AFTER_RE = re.compile(rf"^[\s-]+{_NUMBERISH_PATTERN}(?![\w.])", re.IGNORECASE)


def _joined_to_number(text: str, start: int, end: int) -> bool:
    """True when text[start:end] is glued to another number word or digit run."""
    return bool(_NUMBERISH_BEFORE_RE.search(text[:start]) or _NUMBERISH_AFTER_RE.match(text[end:]))


_FREQUENCY_INTERVAL_RE = re.compile(
    rf"\b(?:(?P<count>{_FREQUENCY_NUMBER_PATTERN})(?:\s+times?)?\s+)?"
    rf"every\s+(?:(?P<interval>other|{_FREQUENCY_NUMBER_PATTERN})\s+)?"
    r"(?P<period>day|week|month|year)s?\b",
    re.IGNORECASE,
)
_DURATION_UNIT_SECONDS: dict[str, Decimal] = {
    "second": Decimal("1"), "seconds": Decimal("1"), "sec": Decimal("1"), "secs": Decimal("1"),
    "minute": Decimal("60"), "minutes": Decimal("60"), "min": Decimal("60"), "mins": Decimal("60"),
    "hour": Decimal("3600"), "hours": Decimal("3600"), "hr": Decimal("3600"), "hrs": Decimal("3600"),
}
_MEASUREMENT_UNIT_ALIASES: dict[str, str] = {
    "kg": "kg", "kilo": "kg", "kilos": "kg",
    "kilogram": "kg", "kilograms": "kg",
    "cm": "cm", "centimeter": "cm", "centimeters": "cm",
    "centimetre": "cm", "centimetres": "cm",
    "km": "km", "kilometer": "km", "kilometers": "km",
    "kilometre": "km", "kilometres": "km",
    "mi": "miles", "mile": "miles", "miles": "miles",
    "lb": "lb", "lbs": "lb", "pound": "lb", "pounds": "lb",
    "%": "percent", "percent": "percent", "percentage": "percent",
}
_SOURCE_NUMBER = r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_MEASUREMENT_AMOUNT_UNIT_RE = re.compile(
    rf"(?<![\w.]){_SOURCE_NUMBER}\s*(?:(?P<symbol>%)|(?P<word>[A-Za-z]+)\b)",
    re.IGNORECASE,
)
_CLOCK_SOURCE_RE = re.compile(
    r"(?<!\d)(?P<hour>\d{1,2}):(?P<minute>[0-5]\d)(?!\d)",
    re.IGNORECASE,
)
# Consume a possible meridiem-like token as a whole; an invalid spelling must not leave a
# valid-looking bare clock prefix behind for the source-value override.
_CLOCK_MERIDIEM_RE = re.compile(r"^\s*(?P<suffix>[ap](?:[.\s/:-]?m)[\w.]*)", re.IGNORECASE)
_CLOCK_SUPPORTED_MERIDIEM_RE = re.compile(r"[ap]\.?m\.?", re.IGNORECASE)
_USD_SOURCE_RE = re.compile(r"\$|\b(?:usd|dollars?)\b", re.IGNORECASE)
_BOOLEAN_UNCERTAIN_RE = re.compile(
    r"\b(?:did(?:\s+not|n't)\s+use\s+to|might|may|could|perhaps)\b|"
    r"\b(?:do\s+not|don't)\s+think\b|\bnot\s+sure\b",
    re.IGNORECASE,
)
_BOOLEAN_NEGATIVE_RE = re.compile(
    r"\b(?:do\s+not|don't|does\s+not|doesn't)\b|\b(?:am|is|are)\s+not\b",
    re.IGNORECASE,
)
#: ENDED-STATE framing: the quoted state held before and does not hold now ("I quit smoking",
#: "I no longer have 3 cars", "I don't drive anymore", "I used to live in Dallas"). The extraction
#: contract represents an ended value as operation=expire (or boolean false), so an ended-state quote
#: must never yield a CURRENT value: booleans read false, absolute/delta values are dropped.
_ENDED_STATE_RE = re.compile(
    r"\b(?:no\s+longer|any\s*more|quit|quits|stopped|gave\s+up|given\s+up|used\s+to)\b",
    re.IGNORECASE,
)
#: the habit idiom "I'm used to X" / "got used to X" is a CURRENT state, not an ended one.
_USED_TO_HABIT_RE = re.compile(
    r"(?:\b(?:am|is|are|was|were|be|been|being|get|gets|got|getting|become|became)|'(?:m|re|s))"
    r"\s+used\s+to\b",
    re.IGNORECASE,
)
#: restoration: the ended state came back ("I quit, but started again").
_RESTORATION_RE = re.compile(
    r"\b(?:again|resumed|started\s+back|back\s+to)\b",
    re.IGNORECASE,
)


def _ended_state(stated_span: str) -> bool:
    """True when the quote frames its state as ended, with no current or restoration cue."""
    span = _USED_TO_HABIT_RE.sub(" ", stated_span or "")
    if not _ENDED_STATE_RE.search(span):
        return False
    return not (_CURRENT_RE.search(span) or _RESTORATION_RE.search(span))


#: A negated "have" is not a positive statement; the per-word source check decides it (#1505).
_BOOLEAN_POSITIVE_RE = re.compile(
    r"\b(?:i|we|you|they|he|she|it)\s+(?:have|has)\b"
    r"(?!\s+(?:(?:still|also|really|actually)\s+)?(?:not(?!\s+only)|no(?!\s+doubt)|never)\b)",
    re.IGNORECASE,
)


def _canon_modifier(s: str) -> str:
    """Deterministic canonical form for an optional slot modifier (scope/unit): trim, lowercase, and
    collapse any run of whitespace or hyphens to a single underscore. Idempotent; '' stays ''."""
    return _MODIFIER_SEP_RE.sub("_", s.strip().lower())


def _canon_attribute(attribute: str, stated_span: str) -> str:
    """Remove an ungrounded source-time prefix from a stable state-family name.

    Scalar history carries *when* a value held, so model-invented names such as
    ``previous_account_balance`` must not fork a second slot when the grounded quote merely says
    ``account balance``. A prefix that is actually present in the quote is preserved: it may classify
    a distinct population (for example ``previous employers``) rather than version the state.
    """
    prefix, separator, base = attribute.partition("_")
    cues = _TEMPORAL_ATTRIBUTE_PREFIXES.get(prefix)
    if not separator or not base or cues is None:
        return attribute
    cue_re = re.compile(rf"\b(?:{'|'.join(re.escape(cue) for cue in cues)})\b", re.IGNORECASE)
    return attribute if cue_re.search(stated_span or "") else base


def _frequency_number(text: str | None, *, default: float) -> float:
    if not text:
        return default
    token = text.strip().lower()
    if token == "other":
        return 2.0
    if token in _FREQUENCY_NUMBER_WORDS:
        return float(_FREQUENCY_NUMBER_WORDS[token])
    return float(token)


def _normalize_interval_frequency(stated_span: str) -> tuple[int | float, str] | None:
    """Normalize exact interval wording to a rate per one base period.

    The model often emits ``1/week`` for both "every week" and "every other week". The source text
    is authoritative and deterministic here: ``every other week`` is ``0.5/week``,
    ``every three days`` is ``1/3/day``, and ``twice every three months`` is ``2/3/month``.
    Multiple interval phrases are left untouched because one row would not identify which one it
    describes.
    """
    matches = list(_FREQUENCY_INTERVAL_RE.finditer(stated_span or ""))
    if len(matches) != 1:
        return None
    match = matches[0]
    count_text = match.group("count")
    interval = _frequency_number(match.group("interval"), default=1.0)
    if interval <= 0:
        return None
    if count_text is None:
        # The count group requires its number to sit IMMEDIATELY before "every", so an
        # intervening noun defeats it -- "I read 2 books every week" captures no count, and
        # the fabricated 1 below then OVERWRITES the model's own extracted 2 at
        # `parse_scalar_row` (there is no fallback and no drop; the wrong number is persisted).
        #
        # Abstain when the source carries a number ahead of "every" that we could not
        # attribute: returning None leaves the model's value intact, which is strictly better
        # than asserting a guess. A phrase with no number at all ("every week", "every other
        # week", "every three days") is genuinely count-1 and still normalizes as before.
        if re.search(
            rf"\b(?:{_FREQUENCY_NUMBER_PATTERN}|{_NUMBERISH_PATTERN})\b",
            stated_span[: match.start()],
            re.IGNORECASE,
        ):
            return None
    elif _joined_to_number(stated_span, match.start("count"), match.end("count")):
        return None
    count = _frequency_number(count_text, default=1.0)
    rate = count / interval
    value: int | float = int(rate) if rate.is_integer() else rate
    return value, match.group("period").lower()

# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.services.typed_scalar_rules")
