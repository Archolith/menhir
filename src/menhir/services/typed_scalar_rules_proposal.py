"""TypedScalarProposal and value coercion / from-source value helpers.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from decimal import (
    Decimal,
    InvalidOperation,
)
from typing import (
    Any,
    Callable,
)

from menhir.domain.assertion_operations import adjusts_value
from menhir.domain.typed_assertion import (
    NUMERIC_KINDS,
    build_source_key,
    normalize_scalar,
)
from menhir.services.typed_scalar_rules_source import (
    _DURATION_M_SS_RE,
    _DURATION_H_MM_SS_RE,
    _FREQUENCY_NUMBER_WORDS,
    _joined_to_number,
    _DURATION_UNIT_SECONDS,
    _MEASUREMENT_UNIT_ALIASES,
    _SOURCE_NUMBER,
    _MEASUREMENT_AMOUNT_UNIT_RE,
    _CLOCK_SOURCE_RE,
    _CLOCK_MERIDIEM_RE,
    _CLOCK_SUPPORTED_MERIDIEM_RE,
    _USD_SOURCE_RE,
    _BOOLEAN_UNCERTAIN_RE,
    _BOOLEAN_NEGATIVE_RE,
    _ended_state,
    _BOOLEAN_POSITIVE_RE,
)
from menhir.services.typed_scalar_rules_temporal import (
    _SRC_ISO_RE,
    _SRC_MONTH_DAY_YEAR_RE,
)


@dataclass(frozen=True)
class TypedScalarProposal:
    """One UNBOUND, well-typed, grounded typed-scalar observation from a single extraction pass.

    It carries everything a `TypedAssertion` needs EXCEPT the resolved `subject_uuid` (binding is
    post-finalization, C.4.3) and the gate verdict (C.4.2). `subject_text` is the raw extracted
    subject that binding will resolve against the episode's surviving entities. A proposal only
    exists when its `stated_span` was UNIQUELY located in the episode text, so offsets are always
    known (>=0) and `claim_ordinal` is always 0 — two proposals citing the same source span share a
    `source_key` and are competing interpretations of ONE claim, never order-numbered siblings.
    `when` is the parsed/normalized ISO world-time, or None when the model gave none (C.4.3 then
    assigns an episode_reference / learned_fallback basis)."""

    subject_text: str
    attribute: str
    scope: str
    value_kind: str
    unit: str
    operation: str
    value: Any
    stated_span: str
    episode_uuid: str
    span_start: int
    span_end: int
    when: str | None = None
    display: str = ""
    claim_ordinal: int = 0
    importance: str = ""
    count_object: str = ""
    count_item: str = ""
    count_action: str = ""

    @property
    def slot_key(self) -> tuple[str, str, str, str]:
        """(attribute, scope, value_kind, unit) — the ScalarStateView slot this proposal targets,
        independent of subject (subject is resolved at binding time)."""
        return (
            self.attribute.strip().lower(),
            self.scope.strip().lower(),
            self.value_kind.strip().lower(),
            (self.unit or "").strip().lower(),
        )

    @property
    def source_key(self) -> str:
        """BINDING-STABLE claim locator, computed by the SAME domain helper the `TypedAssertion`
        persists (`build_source_key`), so the durable identity this proposal predicts cannot drift
        from the one the store writes. Independent of model output order (offsets are located, not
        counted) and of subject binding."""
        return build_source_key(
            self.episode_uuid, self.span_start, self.span_end, self.claim_ordinal)

    @property
    def normalized_value(self) -> str:
        """Stable normalized value string — the vote key the C.4.2 consistency gate concentrates on
        (mirrors `TypedAssertion` / `ScalarStateKind` normalization)."""
        return normalize_scalar(self.value)


# A whole JSON string is matched first and returned unchanged, so a quote's own ": +5" survives.
_JSON_STRING_OR_PLUS_NUMBER_RE = re.compile(r'"(?:[^"\\]|\\.)*"|(:\s*)\+(\d)')


def _drop_leading_plus(match: re.Match[str]) -> str:
    """Strip the '+' of a JSON-invalid signed number; a matched string literal stays verbatim."""
    if match.group(1) is None:
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}"


def _parse_json_array(text: str) -> "tuple[list[dict], str | None]":
    """Deterministic parse of the model's JSON response; tolerant of code fences and a leading '+'
    on numbers (LLMs emit '+1', invalid JSON).

    Returns `(rows, failure)`. `failure` is None on a clean parse -- INCLUDING a well-formed empty
    array, which is the model legitimately saying "no scalar claims here". A bare object is accepted
    ONLY when it has the episode-envelope shape (`episode` plus `observations`), because models
    commonly omit the outer array for a single input episode. Arbitrary bare observation objects
    remain invalid. A failure is `malformed_json` (truncation at max_tokens is the common cause,
    since a cut-off array never closes) or `not_a_json_array` (valid JSON of the wrong shape).

    Returning [] for BOTH cases is what the caller used to do, and it made a whole-sample parse
    failure indistinguishable from genuine model silence -- the exact ambiguity the per-row `on_drop`
    seam was added to remove, left open one level up. A truncated sample is not an abstention: it is
    k-1 effective samples, which at threshold=1.0 silently vetoes every claim in that pass."""
    text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    text = _JSON_STRING_OR_PLUS_NUMBER_RE.sub(_drop_leading_plus, text)
    try:
        # Preserve decimal tokens until their value_kind is known. Money keeps Decimal exactly;
        # other numeric kinds are converted back to their historical int/float representation in
        # `_as_number`, so this does not broaden Decimal semantics beyond currency.
        data = json.loads(text, parse_float=Decimal)
    except (json.JSONDecodeError, ValueError):
        return [], "malformed_json"
    if isinstance(data, dict) and "episode" in data and "observations" in data:
        data = [data]
    if not isinstance(data, list):
        return [], "not_a_json_array"
    return data, None


def _expand_episode_envelopes(
    rows: list[Any],
    episode_count: int,
    drop: "Callable[[str], None]",
    unclean: "Callable[[int | None], None] | None" = None,
) -> list[Any]:
    """Flatten the completeness-enforcing response shape while accepting legacy flat rows.

    Envelope mode is machine-checkable: one object per input episode, including an explicit empty
    list when no scalar exists. Legacy flat arrays remain valid for frozen captures, experiments,
    and callers using the parser boundary directly.

    `unclean` (optional) is told which episode a sample did not fully read: an index, or None for
    the whole sample. A flat array proves no per-episode coverage, so it marks the whole sample.
    """
    def _unclean(index: int | None) -> None:
        if unclean is not None:
            unclean(index)

    envelope_mode = any(isinstance(row, dict) and "observations" in row for row in rows)
    if not envelope_mode:
        _unclean(None)
        return rows

    expanded: list[Any] = []
    seen: set[int] = set()
    for envelope in rows:
        if not isinstance(envelope, dict):
            drop("bad_episode_envelope")
            _unclean(None)
            continue
        index = _req_episode_index(envelope, episode_count)
        observations = envelope.get("observations")
        if index is None or not isinstance(observations, list):
            drop("bad_episode_envelope")
            _unclean(index)
            continue
        if index in seen:
            drop("duplicate_episode_envelope")
            _unclean(index)
            continue
        seen.add(index)
        for observation in observations:
            if not isinstance(observation, dict):
                expanded.append(observation)  # parse_scalar_row records the precise row-shape drop
                continue
            row = dict(observation)
            supplied = row.get("episode")
            # JSON 0.0 parses as Decimal and booleans compare equal to 0/1; only a real int matches.
            if supplied is not None and (type(supplied) is not int or supplied != index):
                drop("episode_envelope_mismatch")
                _unclean(index)
                continue
            row["episode"] = index
            expanded.append(row)

    for _missing in range(episode_count - len(seen)):
        drop("missing_episode_envelope")
    for index in range(episode_count):
        if index not in seen:
            _unclean(index)
    return expanded


def _coerce_value(value_kind: str, operation: str, raw: Any) -> Any:
    """Light coercion of a JSON value into its kind-typed shape BEFORE `validate_value` enforces it.
    Native JSON types mostly arrive correct (bool, number, [lo, hi], string); this only rescues the
    common near-misses — a numeric kind quoted as a string, a range given as a list — and normalizes
    strings. Returns the coerced value (which `validate_value` then accepts or rejects); it never
    fabricates a value it wasn't given."""
    if value_kind == "boolean":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
            return raw.strip().lower() == "true"
        return raw  # let validate_value reject anything else
    if value_kind in NUMERIC_KINDS:
        if adjusts_value(operation):
            return _as_number(raw)
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            return [_as_number(raw[0]), _as_number(raw[1])]
        return _as_number(raw)
    # status / weekday / clock_time: string kinds
    if isinstance(raw, str):
        return raw.strip()
    return raw


def _as_number(raw: Any) -> Any:
    """Best-effort numeric coercion: an int stays int, a float stays float, a numeric string becomes
    a number; anything else is returned unchanged so `validate_value` can reject it."""
    if isinstance(raw, bool):
        return raw  # a bool is not a number here; validate_value will reject it for a numeric kind
    if isinstance(raw, (int, float)):
        return raw
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            return raw
        return int(raw) if raw == raw.to_integral_value() else float(raw)
    if isinstance(raw, str):
        s = raw.strip().replace("$", "").replace(",", "")
        try:
            f = float(s)
        except (TypeError, ValueError):
            return raw
        return int(f) if f.is_integer() else f
    return raw


def _duration_colon_seconds(raw: Any, *, allow_signed: bool = False) -> int | float | None:
    """Normalize an elapsed ``M:SS`` or ``H:MM:SS`` string to seconds.

    A colon is ambiguous in untyped prose, but it is not ambiguous after the model has classified
    the value as ``duration``. Canonicalizing here keeps the domain contract numeric, makes
    equivalent renderings vote together, and preserves the original text in ``stated_span`` for
    provenance. Seconds (and, for the three-part form, minutes) must be 00-59; malformed values
    return None and continue through the ordinary fail-closed validator.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    match = _DURATION_M_SS_RE.fullmatch(text)
    hours = 0
    if match is None:
        match = _DURATION_H_MM_SS_RE.fullmatch(text)
        if match is None:
            return None
        hours = int(match.group("hours"))
    sign = match.group("sign")
    if sign and not allow_signed:
        return None
    seconds_text = match.group("seconds")
    seconds: int | float = (
        float(seconds_text) if "." in seconds_text else int(seconds_text)
    )
    total = hours * 3600 + int(match.group("minutes")) * 60 + seconds
    if sign == "-":
        total = -total
    return int(total) if isinstance(total, float) and total.is_integer() else total


def _normalize_colon_duration_value(raw: Any, operation: str) -> tuple[Any, bool]:
    """Return ``(value, normalized)`` for a complete colon-duration value or range.

    Absolute/expire values accept an unsigned point or two-endpoint range. Deltas accept one signed
    point. A mixed range (one colon endpoint and one ordinary number) is deliberately not converted:
    changing its unit to seconds would silently reinterpret the numeric endpoint.
    """
    if not adjusts_value(operation) and isinstance(raw, (list, tuple)) and len(raw) == 2:
        normalized_range = [
            _duration_colon_seconds(endpoint, allow_signed=False) for endpoint in raw
        ]
        if all(endpoint is not None for endpoint in normalized_range):
            return normalized_range, True
        return raw, False
    normalized = _duration_colon_seconds(raw, allow_signed=adjusts_value(operation))
    return (normalized, True) if normalized is not None else (raw, False)


def _decimal_number(raw: Any) -> Decimal | None:
    """Parse one finite decimal without routing through binary float arithmetic."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw)) if math.isfinite(raw) else None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("$", "").replace(",", "")
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", cleaned):
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _money_value(raw: Any, operation: str) -> Any:
    """Return a Decimal money point/range, or the original shape for fail-closed validation."""
    if not adjusts_value(operation) and isinstance(raw, (list, tuple)) and len(raw) == 2:
        values = [_decimal_number(item) for item in raw]
        return values if all(item is not None for item in values) else raw
    parsed = _decimal_number(raw)
    return parsed if parsed is not None else raw


def _duration_value(raw: Any, unit: str, operation: str) -> tuple[Any, str] | None:
    """Canonicalize every admitted elapsed duration to numeric seconds."""
    colon_value, colon_normalized = _normalize_colon_duration_value(raw, operation)
    if colon_normalized:
        return colon_value, "seconds"

    factor = _DURATION_UNIT_SECONDS.get(unit.strip().lower())
    if factor is None:
        return None
    coerced = _coerce_value("duration", operation, raw)
    values = coerced if isinstance(coerced, (list, tuple)) else [coerced]
    converted: list[int | float] = []
    for item in values:
        number = _decimal_number(item)
        if number is None:
            return None
        seconds = number * factor
        converted.append(int(seconds) if seconds == seconds.to_integral_value() else float(seconds))
    value: Any = converted if isinstance(coerced, (list, tuple)) else converted[0]
    return value, "seconds"


def _money_currency_from_source(stated_span: str) -> str | None:
    """Return the canonical currency only when the grounded quote states one explicitly."""
    return "usd" if _USD_SOURCE_RE.search(stated_span or "") else None


def _measurement_unit_from_source(stated_span: str) -> str | None:
    """Resolve a closed lexical measurement-unit alias from the grounded quote."""
    units: list[str] = []
    for match in _MEASUREMENT_AMOUNT_UNIT_RE.finditer(stated_span or ""):
        token = match.group("symbol") or match.group("word") or ""
        token = token.lower()
        # Range connectors after the first endpoint are not units ("between 1 and 2 kg").
        if token in {"and", "or", "to"}:
            continue
        canonical = _MEASUREMENT_UNIT_ALIASES.get(token)
        if canonical is None:
            return None
        units.append(canonical)
    return units[0] if units and len(set(units)) == 1 else None


_CLOCK_PERIOD = r"(?:(?:early|late)\s+)?(?:morning|afternoon|evening|night)s?\b"
_CLOCK_DAY = r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun|week)day|weekend|other|single)"
_CLOCK_PERIOD_PHRASE = (
    rf"(?:in\s+the\s+{_CLOCK_PERIOD}|tonight\b|at\s+night\b"
    rf"|(?:on\s+)?(?:every|each|this|that|next|last|most)\s+(?:{_CLOCK_DAY}\s+)?{_CLOCK_PERIOD}"
    rf"|(?:on\s+)?{_CLOCK_DAY}\s+{_CLOCK_PERIOD}|(?:tomorrow|yesterday)\s+{_CLOCK_PERIOD})"
)
_CLOCK_PERIOD_AFTER = re.compile(rf"\s+{_CLOCK_PERIOD_PHRASE}", re.IGNORECASE)
_CLOCK_PERIOD_BEFORE = re.compile(rf"\b{_CLOCK_PERIOD_PHRASE},?\s+at\s+\Z", re.IGNORECASE)
#: The hours of the day each period can mean. An hour it leaves out is unclear, as in "5:30 at night".
_CLOCK_PERIOD_HOURS: dict[str, frozenset[int]] = {
    "morning": frozenset(range(12)),
    "late morning": frozenset(range(8, 13)),
    "afternoon": frozenset(range(12, 19)),
    "evening": frozenset(range(16, 24)),
    "night": frozenset({*range(18, 24), *range(4)}),
}


def _resolve_clock_hour(match: re.Match[str], model_value: object) -> int:
    """The 24-hour hour of a quoted clock without am or pm.

    The quoted digits stand unless a day period is next to them. "7:30 in the evening" is about the
    clock itself. Any other period can also say when something else happens ("I set my alarm for 6:30
    every night"), so there the quoted digits also stand when the model reads them as they are.
    """
    hour = int(match["hour"])
    if not 1 <= hour <= 12:
        return hour
    after = _CLOCK_PERIOD_AFTER.match(match.string, match.end())
    phrase = after or _CLOCK_PERIOD_BEFORE.search(match.string, 0, match.start())
    if phrase is None:
        return hour

    words = re.findall(r"[a-z]+", phrase.group().lower())
    about_clock = after is not None and words[:2] == ["in", "the"]
    halves = (hour % 12, hour % 12 + 12)
    model_clock = _clock_time_from_source(model_value) if isinstance(model_value, str) else None
    model_hour = next((half for half in halves if model_clock == f"{half:02d}:{match['minute']}"), None)
    if not about_clock and model_hour == hour:
        return hour

    period = next(name for name in ("morning", "afternoon", "evening", "night") if name in " ".join(words))
    if period == "morning" and "late" in words:
        period = "late morning"
    possible = [half for half in halves if half in _CLOCK_PERIOD_HOURS[period]]
    if match["hour"].startswith("0") and not about_clock and model_hour not in possible:
        return hour  # "07:30 tonight" may be 24-hour time: move it only when the model agrees.
    if len(possible) == 1:
        return possible[0]
    return hour if model_hour is None else model_hour


def _clock_time_from_source(stated_span: str, model_value: object = None) -> str | None:
    """Parse exactly one source clock and canonicalize it to 24-hour HH:MM."""
    matches = list(_CLOCK_SOURCE_RE.finditer(stated_span or ""))
    if len(matches) != 1:
        return None
    match = matches[0]
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    tail = (stated_span or "")[match.end():]
    suffix_match = _CLOCK_MERIDIEM_RE.match(tail)
    suffix = suffix_match.group("suffix") if suffix_match else ""
    if suffix and _CLOCK_SUPPORTED_MERIDIEM_RE.fullmatch(suffix) is None:
        return None
    if not suffix and tail and (tail[0].isalnum() or tail[0] == "_"):
        return None  # Never accept a bare-time prefix of a connected, unsupported token.
    meridiem = suffix.replace(".", "").lower()
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
    elif not 0 <= hour <= 23:
        return None
    else:
        hour = _resolve_clock_hour(match, model_value)
    return f"{hour:02d}:{minute:02d}"


_COUNT_WORDS: dict[str, int] = dict(_FREQUENCY_NUMBER_WORDS)
_COUNT_WORDS.update({
    "zero": 0,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
})
for _count_tens_word, _count_tens_value in (
    ("twenty", 20), ("thirty", 30), ("forty", 40), ("fifty", 50),
    ("sixty", 60), ("seventy", 70), ("eighty", 80), ("ninety", 90),
):
    _COUNT_WORDS[_count_tens_word] = _count_tens_value
    for _count_ones_word, _count_ones_value in list(_FREQUENCY_NUMBER_WORDS.items())[:9]:
        for _count_sep in ("-", " "):
            _COUNT_WORDS[f"{_count_tens_word}{_count_sep}{_count_ones_word}"] = (
                _count_tens_value + _count_ones_value
            )
# Longest first, so "twenty-five" wins over its "twenty" prefix.
_COUNT_WORD_ALT = "|".join(sorted(_COUNT_WORDS, key=len, reverse=True))
_COUNT_TOKEN_RE = re.compile(
    rf"(?<![\w.])(?P<token>{_SOURCE_NUMBER}|{_COUNT_WORD_ALT})(?![\w.])",
    re.IGNORECASE,
)
_COUNT_RANGE_RE = re.compile(
    rf"\b(?:between|from)\s+(?P<low>{_SOURCE_NUMBER}|{_COUNT_WORD_ALT})\s+"
    rf"(?:and|to)\s+(?P<high>{_SOURCE_NUMBER}|{_COUNT_WORD_ALT})\b",
    re.IGNORECASE,
)
_COUNT_NEGATIVE_DELTA_RE = re.compile(
    r"\b(?:sold|lost|removed|subtracted|decreased|gave\s+away)\b", re.IGNORECASE,
)
_COUNT_POSITIVE_DELTA_RE = re.compile(
    r"\b(?:added|gained|bought|increased|received)\b", re.IGNORECASE,
)
# A change verb whose clause runs on to the range: the range restates a move, not a bracket.
_COUNT_CHANGE_RE = re.compile(
    r"\b(?:went|gone|go|goes|going|moved|changed|switched|grew|grown|rose|risen|increased|"
    r"jumped|climbed|expanded|dropped|fell|fallen|decreased|declined|shrank|reduced|cut)\b"
    r"[^.;!?,]*$",
    re.IGNORECASE,
)


def _count_token_value(token: str) -> int | Decimal:
    normalized = token.strip().lower()
    if normalized in _COUNT_WORDS:
        return _COUNT_WORDS[normalized]
    number = Decimal(normalized.replace(",", ""))
    return int(number) if number == number.to_integral_value() else number


def _count_range_is_the_only_count(span: str, range_match: re.Match[str]) -> bool:
    """True when no count token starts outside the matched range's endpoints."""
    low_start, high_end = range_match.start("low"), range_match.end("high")
    return all(low_start <= m.start() <= high_end for m in _COUNT_TOKEN_RE.finditer(span))


def _count_range_restates_change(span: str, range_match: re.Match[str]) -> bool:
    """True for a "from X to Y" range introduced by a change verb earlier in the same clause."""
    if not range_match.group(0).lower().startswith("from"):
        return False
    return _COUNT_CHANGE_RE.search(span[:range_match.start()]) is not None


def _count_value_from_source(stated_span: str, operation: str, model_value: Any) -> Any | None:
    """Derive a discrete count from one explicit source number, failing closed on ambiguity."""
    # Calendar numbers describe validity, not quantity. Temporal resolution owns them.
    span = _SRC_ISO_RE.sub(" ", _SRC_MONTH_DAY_YEAR_RE.sub(" ", stated_span or ""))
    range_match = _COUNT_RANGE_RE.search(span)
    if not adjusts_value(operation) and range_match is not None:
        if any(
            _joined_to_number(span, range_match.start(g), range_match.end(g)) for g in ("low", "high")
        ):
            return None
        # The source must state the range alone: a stray count or a "went from" reading is ambiguous.
        if not _count_range_is_the_only_count(span, range_match):
            return None
        if _count_range_restates_change(span, range_match):
            return None
        return [
            _count_token_value(range_match.group("low")),
            _count_token_value(range_match.group("high")),
        ]

    matches = list(_COUNT_TOKEN_RE.finditer(span))
    if len(matches) != 1 or _joined_to_number(span, matches[0].start(), matches[0].end()):
        return None
    tokens = [matches[0].group("token")]
    value = _count_token_value(tokens[0])
    if not adjusts_value(operation):
        return value
    magnitude = abs(value)
    if _COUNT_NEGATIVE_DELTA_RE.search(span):
        return -magnitude
    if _COUNT_POSITIVE_DELTA_RE.search(span):
        return magnitude
    if str(tokens[0]).lstrip().startswith("-"):
        return -magnitude
    coerced_model = _as_number(model_value)
    return -magnitude if isinstance(coerced_model, (int, float)) and coerced_model < 0 else magnitude


#: a stop that only shrinks the count ("not as many cats anymore") does not state zero.
_COUNT_PARTIAL_RE = re.compile(
    r"\b(?:as\s+many|as\s+much|fewer|less|more|most|some|several|few|only|half|part)\b",
    re.IGNORECASE,
)


def _numberless_count_stop(stated_span: str) -> bool:
    """True for a stop that states no number ("I don't have cats anymore"): the count is now 0."""
    if not _ended_state(stated_span) or _COUNT_PARTIAL_RE.search(stated_span or ""):
        return False
    span = _SRC_ISO_RE.sub(" ", _SRC_MONTH_DAY_YEAR_RE.sub(" ", stated_span or ""))
    return _COUNT_TOKEN_RE.search(span) is None and _COUNT_RANGE_RE.search(span) is None


def _boolean_source_polarity(stated_span: str) -> bool | None:
    """Classify only closed, unambiguous present boolean forms; otherwise abstain."""
    span = (stated_span or "").strip()
    if not span or _BOOLEAN_UNCERTAIN_RE.search(span):
        return None
    if _ended_state(span):
        return False
    if _BOOLEAN_NEGATIVE_RE.search(span):
        return False
    if _BOOLEAN_POSITIVE_RE.search(span):
        return True
    return None

def _req_episode_index(row: dict, n: int) -> int | None:
    """The `episode` pointer must be a REAL integer in range — a bool (`true`) or a fractional number
    (`0.5`) is not a valid index and fails closed. (`bool` is a subclass of `int`, so it is excluded
    explicitly; a JSON integer parses as `int`, a JSON `0.5` as `float`.)"""
    raw = row.get("episode")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 0 <= raw < n else None
