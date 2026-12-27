"""Span grounding: stated numbers, value positions, and source-mismatch checks.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import re
from datetime import (
    datetime,
    timezone,
)
from decimal import (
    Decimal,
    InvalidOperation,
)
from typing import (
    Any,
    Callable,
    Collection,
)

from menhir.domain.assertion_operations import (
    adjusts_value,
    approximates_value,
    sets_value,
)
from menhir.services.typed_scalar_rules_binding import _is_self_reference
from menhir.services.typed_scalar_rules_proposal import (
    _duration_colon_seconds,
    _decimal_number,
)
from menhir.services.typed_scalar_rules_source import (
    _BOOLEAN_POSITIVE_RE,
    _FREQUENCY_INTERVAL_RE,
    _DURATION_UNIT_SECONDS,
    _ended_state,
)


def _req_str(row: dict, key: str) -> str | None:
    """A REQUIRED field: return the trimmed string only if the raw value is an actual non-blank
    string. A missing key, a blank string, or a non-string (object/list/number/bool) fails closed to
    None so the caller drops the row — a required field must never acquire a coerced or default
    meaning in this precision-first boundary."""
    raw = row.get(key)
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    return s or None


def _opt_str(row: dict, key: str) -> str | None:
    """An OPTIONAL textual field: '' when absent/null, the trimmed string when a string is present,
    or None (drop signal) when present-but-non-string. So an omitted `scope` is fine, but a
    list/object `scope` fails closed rather than being stringified into a bogus value."""
    if key not in row or row.get(key) is None:
        return ""
    raw = row.get(key)
    if not isinstance(raw, str):
        return None
    return raw.strip()

def _parse_iso_strict(s: str) -> datetime | None:
    """STRICT ISO parse for the precision-first boundary — deliberately NOT the tolerant fold reader
    (`fold_algebra._parse`, which truncates to the first 10 chars and stringifies non-strings for
    historical data). Normalizes a trailing 'Z' and slash dates, then requires the WHOLE string to
    parse via `datetime.fromisoformat` (no prefix fallback), so 'valid-date + garbage suffix' or an
    impossible time is rejected, not silently clamped to midnight. Naive -> UTC (matches the
    comparison basis the fold uses at read time)."""
    t = s.strip().replace("Z", "+00:00").replace("/", "-")
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d


def _normalize_when(row: dict) -> tuple[bool, str | None]:
    """Validate/normalize the optional world-time. Returns (ok, when):
      * absent/blank -> (True, None): C.4.3 assigns an episode_reference / learned_fallback basis;
      * a REAL string that parses in full as ISO -> (True, normalized-isoformat);
      * present but non-string, or a string that does not fully parse -> (False, None): DROP the row
        (a malformed date must not reach `valid_at`, where it would corrupt LWW ordering)."""
    raw = row.get("when")
    if raw is None:
        return (True, None)
    if not isinstance(raw, str):
        return (False, None)  # a numeric/structured date is not a valid explicit time -> drop
    if not raw.strip():
        return (True, None)
    dt = _parse_iso_strict(raw)
    if dt is None:
        return (False, None)
    return (True, dt.isoformat())


def _ground_span(content: str, stated_span: str) -> tuple[int, int] | None:
    """Locate the quote in the episode text and return (span_start, span_end) char offsets, or None
    when it does NOT occur EXACTLY ONCE. Zero matches -> ungrounded (drop); multiple matches ->
    ambiguous which occurrence is meant (drop). Case-insensitive, but matched via regex over the
    ORIGINAL text (not `content.lower()`), so the returned offsets stay correct even where
    lowercasing would change string length (some Unicode)."""
    quote = (stated_span or "").strip()
    if not quote or not content:
        return None
    matches = list(re.finditer(re.escape(quote), content, re.IGNORECASE))
    if len(matches) != 1:
        return None
    m = matches[0]
    return (m.start(), m.end())


#: #89 semantic grounding for money and measurement: the number alone must be in the quote. Counts
#: and clock times are derived from the span; the kinds in `_SOURCE_CHECKED_KINDS` have their own
#: checks (#411).
_VALUE_IN_SPAN_KINDS = frozenset({"money", "measurement"})
_ONES_WORDS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen",
)
_TENS_WORDS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_WORD_NUMBERS: dict[str, Decimal] = {w: Decimal(i) for i, w in enumerate(_ONES_WORDS)}
for _tens_word, _tens_value in _TENS_WORDS.items():
    _WORD_NUMBERS[_tens_word] = Decimal(_tens_value)
    for _i in range(1, 10):
        for _sep in ("-", " "):
            _WORD_NUMBERS[f"{_tens_word}{_sep}{_ONES_WORDS[_i]}"] = Decimal(_tens_value + _i)
_WORD_NUMBERS["hundred"] = Decimal(100)
_WORD_NUMBERS["dozen"] = Decimal(12)
_WORD_NUMBERS["half"] = Decimal("0.5")
_SCALE_WORDS = {
    "k": Decimal(1_000), "thousand": Decimal(1_000),
    "m": Decimal(1_000_000), "mm": Decimal(1_000_000), "million": Decimal(1_000_000),
    "b": Decimal(1_000_000_000), "bn": Decimal(1_000_000_000), "billion": Decimal(1_000_000_000),
}
_SCALE_RE = r"(?:\s*(?P<scale>k|mm|m|bn|b|thousand|million|billion)\b)?"
_DIGIT_NUMBER_RE = re.compile(r"(?<![\w.])(?P<num>\d[\d,]*(?:\.\d+)?|\.\d+)" + _SCALE_RE, re.IGNORECASE)
_WORD_NUMBER_RE = re.compile(
    r"\b(?P<num>" + "|".join(re.escape(w) for w in sorted(_WORD_NUMBERS, key=len, reverse=True))
    + r")\b" + _SCALE_RE,
    re.IGNORECASE,
)


def _stated_numbers(stated_span: str) -> set[Decimal]:
    """Every number the quote states: digits (thousands separators, decimals, optional k/million
    style scale) and English number words 0-100 plus dozen/half. Loose words such as "a" or
    "a couple" are deliberately not numbers."""
    found: set[Decimal] = set()
    text = stated_span or ""
    for pattern, lookup in ((_DIGIT_NUMBER_RE, None), (_WORD_NUMBER_RE, _WORD_NUMBERS)):
        for match in pattern.finditer(text):
            raw = match.group("num")
            try:
                base = lookup[raw.lower()] if lookup else Decimal(raw.replace(",", ""))
            except (InvalidOperation, KeyError):
                continue
            scale = match.group("scale")
            # "$5k" states 5000, not 5: a scaled number counts only at its scaled value.
            found.add(base * _SCALE_WORDS[scale.lower()] if scale else base)
    return found


def _span_states_value(value: Any, stated_span: str) -> bool:
    """#89: True when the quote states every numeric component of `value` (a [lo, hi] range needs
    both ends). A negative value also matches its magnitude, since deltas carry direction in words."""
    components = list(value) if isinstance(value, (list, tuple)) else [value]
    stated = _stated_numbers(stated_span)
    for component in components:
        if isinstance(component, bool) or not isinstance(component, (int, float, Decimal)):
            return False
        try:
            number = Decimal(str(component))
        except InvalidOperation:
            return False
        if number not in stated and -number not in stated:
            return False
    return True


# Source grounding for the kinds the model reads directly (#411). A value must be stated in its own
# quote and not be negated or hedged in the clause leading up to it. Anything these patterns cannot
# read is dropped: a missed fact is safe, a wrong current View is not.
_SOURCE_CHECKED_KINDS = frozenset({"duration", "frequency", "weekday", "status", "boolean"})
_SOURCE_NUMBER_WORDS = "|".join(re.escape(w) for w in sorted(_WORD_NUMBERS, key=len, reverse=True))
_SOURCE_DIGITS = r"\d[\d,]*(?:\.\d+)?"
_CLAUSE_BOUNDARY_RE = re.compile(r"[.?!;,:\n]|\b(?:but|though|although|however)\b", re.IGNORECASE)
_SENTENCE_BOUNDARY_RE = re.compile(r"[.?!\n]")
_SOURCE_NEGATION_RE = re.compile(r"\b(?:not|never|no|without|cannot|except)\b|n['’]t\b", re.IGNORECASE)
# "may" is a modal only after its subject, so "in May" is not a hedge.
_SOURCE_UNCERTAIN_RE = re.compile(
    r"\b(?:might|could|would|perhaps|maybe|possibly|probably|if|unless)\b"
    r"|\b(?:i|we|you|he|she|they|it)\s+may\b|\b\w+['’]d\b|\bnot\s+sure\b"
    r"|\b(?:do\s+not|don['’]t)\s+think\b",
    re.IGNORECASE,
)
_SOURCE_ASPIRATION_RE = re.compile(r"\b(?:wish|wishing|hope|hopes|hoping)\b", re.IGNORECASE)
# "hoping to beat my best time of 25:50" wants a new result, but 25:50 is a real record (LME 6a1eabeb).
_STATED_RECORD_RE = re.compile(r"\b(?:my|our)\b[^.,;]*\b(?:of|was|is)\s+$", re.IGNORECASE)
_PAST_STATE_RE = re.compile(r"\b(?:was|were|had\s+been)\b", re.IGNORECASE)
_THIRD_PARTY_CLAUSE_RE = re.compile(r"\b(?:who|whose)\b", re.IGNORECASE)
_FIRST_PERSON_RE = re.compile(r"\b(?:i|we)\b", re.IGNORECASE)
_DURATION_PHRASE_RE = re.compile(
    rf"(?<![\w.:])(?:(?P<half>half\s+an?)|(?P<num>{_SOURCE_DIGITS}|{_SOURCE_NUMBER_WORDS}|an?))"
    r"(?P<and_half>\s+and\s+a\s+half)?[\s-]*"
    r"(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?)\b"
    r"(?P<trailing_half>\s+and\s+a\s+half)?",
    re.IGNORECASE,
)
_DURATION_RANGE_RE = re.compile(
    rf"(?<![\w.:])(?P<low>{_SOURCE_DIGITS}|{_SOURCE_NUMBER_WORDS})\s*(?:-|–|to\b|and\b)\s*"
    rf"(?P<high>{_SOURCE_DIGITS}|{_SOURCE_NUMBER_WORDS})[\s-]*"
    r"(?P<unit>seconds?|secs?|minutes?|mins?|hours?|hrs?)\b",
    re.IGNORECASE,
)
_DURATION_COLON_RE = re.compile(r"(?<![\w:.])\d+:\d{2}(?::\d{2})?(?:\.\d+)?(?![\w:])")
_FREQUENCY_COUNT_WORDS = f"{_SOURCE_NUMBER_WORDS}|once|twice|thrice"
_FREQUENCY_PHRASE_RE = re.compile(
    rf"(?<![\w.])(?P<count>{_SOURCE_DIGITS}|{_FREQUENCY_COUNT_WORDS})(?:[\s-]+[a-z]+){{0,2}}?[\s-]+"
    r"(?:(?:a|an|per|each|every)\s+(?P<period>day|week|month|year)s?\b"
    r"|(?P<adverb>daily|weekly|monthly|yearly|annually)\b)",
    re.IGNORECASE,
)
_FREQUENCY_ADVERB_RE = re.compile(r"\b(?P<adverb>daily|weekly|monthly|yearly|annually)\b", re.IGNORECASE)
_FREQUENCY_ADVERB_PERIOD = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year",
                            "annually": "year"}
_FREQUENCY_UNIT_PERIOD_RE = re.compile(r"day|week|month|year|daily|annual", re.IGNORECASE)
_WORD_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
#: attribute and status words that carry no claim of their own ("is_vegetarian", "has_cats").
_SOURCE_NEUTRAL_TOKENS = frozenset({
    "a", "an", "the", "of", "to", "in", "on", "at", "for", "with", "is", "are", "am", "was", "be",
    "has", "have", "had", "does", "do", "did", "can", "own", "owns", "like", "likes", "love",
    "loves", "want", "wants", "use", "uses", "currently", "current", "user", "status",
})


def _source_number(text: str) -> Decimal | None:
    token = text.strip().lower()
    if token in ("once", "a", "an"):
        return Decimal(1)
    if token == "twice":
        return Decimal(2)
    if token == "thrice":
        return Decimal(3)
    if token in _WORD_NUMBERS:
        return _WORD_NUMBERS[token]
    return _decimal_number(token)


def _source_decimals(value: Any) -> list[Decimal] | None:
    """The magnitudes of a numeric point or [lo, hi] value, or None when it is not numeric."""
    components = list(value) if isinstance(value, (list, tuple)) else [value]
    numbers = [_decimal_number(item) for item in components]
    return None if any(number is None for number in numbers) else [abs(n) for n in numbers]


def _duration_unit_seconds(unit: str) -> Decimal:
    return _DURATION_UNIT_SECONDS[unit.strip().lower()]


def _duration_positions(value: Any, quote: str) -> list[int]:
    """Where the quote states this duration (a value already normalized to seconds)."""
    wanted = _source_decimals(value)
    if wanted is None:
        return []
    if len(wanted) == 2:
        positions = []
        for match in _DURATION_RANGE_RE.finditer(quote):
            low, high = _source_number(match.group("low")), _source_number(match.group("high"))
            if low is not None and high is not None:
                factor = _duration_unit_seconds(match.group("unit"))
                if [low * factor, high * factor] == wanted:
                    positions.append(match.start())
        colons = [
            (match.start(), _duration_colon_seconds(match.group()))
            for match in _DURATION_COLON_RE.finditer(quote)
        ]
        for (start, low_seconds), (_, high_seconds) in zip(colons, colons[1:]):
            if low_seconds is None or high_seconds is None:
                continue
            if [Decimal(str(low_seconds)), Decimal(str(high_seconds))] == wanted:
                positions.append(start)
        return positions
    target = wanted[0]
    positions = []
    previous: tuple[int, int, Decimal] | None = None  # start, end, seconds of the prior phrase
    for match in _DURATION_PHRASE_RE.finditer(quote):
        number = Decimal("0.5") if match.group("half") else _source_number(match.group("num"))
        if number is None:
            previous = None
            continue
        if match.group("and_half") or match.group("trailing_half"):
            number += Decimal("0.5")
        seconds = number * _duration_unit_seconds(match.group("unit"))
        if seconds == target:
            positions.append(match.start())
        # "1 hour and 30 minutes" states the sum of its parts.
        if previous is not None and re.fullmatch(r"\s*(?:,|and|,\s*and)?\s*", quote[previous[1]:match.start()]):
            if previous[2] + seconds == target:
                positions.append(previous[0])
        previous = (match.start(), match.end(), seconds)
    for match in _DURATION_COLON_RE.finditer(quote):
        seconds_value = _duration_colon_seconds(match.group())
        if seconds_value is not None and Decimal(str(seconds_value)) == target:
            positions.append(match.start())
    return positions


def _frequency_positions(value: Any, unit: str, quote: str) -> list[int]:
    """Where the quote states this count per period. A stated period must agree with the unit."""
    wanted = _source_decimals(value)
    if wanted is None:
        return []
    unit_match = _FREQUENCY_UNIT_PERIOD_RE.search(unit or "")
    unit_period = None
    if unit_match:
        word = unit_match.group().lower()
        unit_period = {"daily": "day", "annual": "year"}.get(word, word)

    def period_ok(period: str) -> bool:
        return unit_period is None or period == unit_period

    positions = []
    for match in _FREQUENCY_PHRASE_RE.finditer(quote):
        adverb = match.group("adverb")
        period = _FREQUENCY_ADVERB_PERIOD[adverb.lower()] if adverb else match.group("period").lower()
        count = _source_number(match.group("count"))
        if count is None or not period_ok(period):
            continue
        if len(wanted) == 1 and count == wanted[0]:
            positions.append(match.start())
        elif len(wanted) == 2 and count == wanted[1] and _span_states_value(wanted[0], quote):
            positions.append(match.start())
    if len(wanted) == 1 and wanted[0] == 1:
        for match in _FREQUENCY_ADVERB_RE.finditer(quote):
            if period_ok(_FREQUENCY_ADVERB_PERIOD[match.group("adverb").lower()]):
                positions.append(match.start())
    return positions


def _weekday_positions(value: Any, quote: str) -> list[int]:
    day = str(value).strip().lower()
    return [m.start() for m in re.finditer(rf"\b{re.escape(day)}s?\b", quote, re.IGNORECASE)]


def _token_stem(token: str) -> str:
    word = token.lower()
    for suffix in ("ies", "ing", "es", "ed", "er", "ic", "y", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def _attribute_positions(attribute: str, quote: str) -> list[int]:
    """Where the quote first names each meaningful word of this attribute, in reading order. Every
    such word must appear."""
    tokens = [t for t in attribute.lower().split("_") if t and t not in _SOURCE_NEUTRAL_TOKENS]
    if not tokens:
        return []
    words = [(m.start(), _token_stem(m.group())) for m in _WORD_TOKEN_RE.finditer(quote)]
    first_matches = []
    for token in tokens:
        stem = _token_stem(token)
        found = [
            start for start, word in words
            if word == stem or (len(stem) >= 4 and word.startswith(stem))
            or (len(word) >= 4 and stem.startswith(word))
        ]
        if not found:
            return []
        first_matches.append(min(found))
    return sorted(set(first_matches))


def _status_positions(value: Any, quote: str) -> list[int]:
    """Where the quote states this status. Exact words only, so 'unemployed' never reads as 'employed'."""
    tokens = [t for t in _WORD_TOKEN_RE.findall(str(value).lower()) if t not in _SOURCE_NEUTRAL_TOKENS]
    if not tokens:
        return []
    first_matches = []
    for token in tokens:
        match = re.search(rf"\b{re.escape(token)}(?:s|es)?\b", quote, re.IGNORECASE)
        if match is None and token.endswith("s"):
            match = re.search(rf"\b{re.escape(token[:-1])}\b", quote, re.IGNORECASE)
        if match is None:
            return []
        first_matches.append(match.start())
    return [min(first_matches)]


def _clause_before(text: str) -> str:
    last = None
    for last in _CLAUSE_BOUNDARY_RE.finditer(text):
        pass
    return text[last.end():] if last else text


#: Between a negation or hedge and a later attribute word it governs: filler, then at most one other
#: word ("no dog allergy"). "Not only French" and "no doubt" deny nothing.
_GOVERNED_GAP_RE = re.compile(
    r"(?:\s+(?:a|an|any|the|my|have|has|had|got|be|been|really|yet|ever))*"
    r"(?:\s+(?!(?:only|just|merely|simply|doubt)\b)[\w'\u2019]+)?\s+",
    re.IGNORECASE,
)
#: The start of a sentence that denies the very next word: "I have no", "She has never had a".
_NEGATED_HAVE_RE = re.compile(
    r"\s*(?:i|we|you|they|he|she|it)\s+(?:have|has)\s+(?:(?:still|also|really|actually)\s+)?"
    r"(?:not|no|never)(?:\s+(?:yet|ever|been|had|got|a|an|any|the))*\s+",
    re.IGNORECASE,
)
_ATTRIBUTE_WORD_GAP_RE = re.compile(r"\s+(?:(?:a|an|any|the|my|to|in|of)\s+)*", re.IGNORECASE)
#: The end of that sentence. A comma does not end it: "I have no allergies, except to penicillin".
_DENIAL_END_RE = re.compile(
    r"(?:\s+(?:yet|anymore|now|right\s+now|currently|at\s+the\s+moment|at\s+all))?"
    r"\s*(?:$|[.!](?!\S))",
    re.IGNORECASE,
)


def _governs(cue: re.Pattern[str], text: str, position: int, own: Collection[int]) -> bool:
    """Whether ``cue`` stands right before the word at ``position``. A cue that is itself one of the
    attribute's words (``own``) does not count: "I have never smoked" states ``never_smoked``."""
    clause = _clause_before(text[:position])
    start = position - len(clause)
    return any(
        start + match.start() not in own and _GOVERNED_GAP_RE.fullmatch(clause, match.end())
        for match in cue.finditer(clause)
    )


def _later_word_mismatch(text: str, positions: list[int]) -> str | None:
    """Why a yes named by several words does not hold: a later word is hedged or negated (#1506)."""
    for position in positions[1:]:
        if _governs(_SOURCE_UNCERTAIN_RE, text, position, positions):
            return "hedged_value"
        if _governs(_SOURCE_NEGATION_RE, text, position, positions):
            return "negated_value"
    return None


def _denied_by_have(attribute: str, content: str, quote: str) -> bool:
    """Whether the quote is from a source sentence that says only "I have no/not/never <attribute>" (#1505).

    Any other word in the sentence can change what is denied ("no car insurance", "not been married
    long", "She thinks I have no car"), so the check reads the source, not just the model's quote.
    """
    span = _ground_span(content, quote)
    if span is None or len(_BOOLEAN_POSITIVE_RE.findall(quote)) != 1:
        return False
    words = [span[0] + p for p in _attribute_positions(attribute, content[span[0]:span[1]])]
    if not words or not _NEGATED_HAVE_RE.fullmatch(_sentence_before(content[:words[0]])):
        return False
    end = words[0]
    for start in words:
        if start != words[0] and not _ATTRIBUTE_WORD_GAP_RE.fullmatch(content, end, start):
            return False
        word = _WORD_TOKEN_RE.match(content, start)
        end = word.end() if word else start
    return _DENIAL_END_RE.match(content, end) is not None


def _sentence_before(text: str) -> str:
    last = None
    for last in _SENTENCE_BOUNDARY_RE.finditer(text):
        pass
    return text[last.end():] if last else text


def _scalar_source_mismatch(
    *, value_kind: str, operation: str, value: Any, unit: str, attribute: str, subject_text: str,
    content: str, span_start: int, span_end: int, value_from_source: bool,
) -> str | None:
    """Return the drop reason when the source does not support this current value, else None.

    An `expire` row is exempt: it ends a value the quote need not restate ("I quit my job" ends
    `employed`), and dropping it would leave the stale value current.
    """
    if value_kind not in _SOURCE_CHECKED_KINDS or not (
        sets_value(operation) or adjusts_value(operation) or approximates_value(operation)
    ):
        return None
    quote = content[span_start:span_end]
    words: list[int] = []
    if value_kind == "duration":
        positions = _duration_positions(value, quote)
    elif value_kind == "frequency":
        if value_from_source:
            match = _FREQUENCY_INTERVAL_RE.search(quote)
            positions = [match.start()] if match else []
        else:
            positions = _frequency_positions(value, unit, quote)
    elif value_kind == "weekday":
        positions = _weekday_positions(value, quote)
    elif value_kind == "status":
        positions = _status_positions(value, quote)
    else:
        words = _attribute_positions(attribute, quote)
        positions = words[:1]
    if not positions:
        return "value_not_in_span"
    # A question asserts nothing: "Am I married?", "Is 7 hours enough?".
    sentence_end = _SENTENCE_BOUNDARY_RE.search(content, max(span_end - 1, span_start))
    if sentence_end is not None and sentence_end.group() == "?":
        return "hedged_value"

    hedged = negated = False
    for position in positions:
        # Read back past the quote's own start: a model can quote "a vegetarian" from
        # "I'm not a vegetarian".
        leading = content[: span_start + position]
        clause = _clause_before(leading)
        is_hedged = bool(_SOURCE_UNCERTAIN_RE.search(clause)) or bool(
            _SOURCE_ASPIRATION_RE.search(clause) and not _STATED_RECORD_RE.search(clause)
        )
        is_negated = bool(_SOURCE_NEGATION_RE.search(clause))
        if value_kind in ("boolean", "status") and _is_self_reference(subject_text):
            sentence = _sentence_before(leading)
            if _THIRD_PARTY_CLAUSE_RE.search(sentence) or (
                value_kind == "boolean" and not _FIRST_PERSON_RE.search(sentence)
            ):
                return "value_not_in_span"
        # "I was married" is not "I am married". Numeric kinds are exempt: "my best was 25:50" stands.
        if value_kind in ("boolean", "status") and value is not False and _PAST_STATE_RE.search(clause):
            is_negated = True
        if value_kind == "boolean":
            # False needs a stated negative or ended state; true needs neither.
            if value is False:
                is_negated = not (is_negated or _ended_state(quote))
        if not is_hedged and not is_negated:
            # False rests on its first word: "I own cats but have no dog allergy" denies no cat allergy.
            return _later_word_mismatch(content, [span_start + w for w in words]) if value is True else None
        hedged = hedged or is_hedged
        negated = negated or is_negated
    return "hedged_value" if hedged else "negated_value"


#: drop reasons that judge a well-formed row's quoted span (temporal and shape drops stay unclean).
_SPAN_JUDGEMENT_DROPS = frozenset({"occurrence_not_happened", "hedged_value", "ended_state"})


def _attributed_drop(
    drop: "Callable[[str], None]", unclean: "Callable[[int | None], None]", index: int | None,
) -> "Callable[[str], None]":
    """A row's drop seam that also marks its episode as not fully read, except for a rejection the
    rules make on the quoted span itself: the sample did read the turn, and the new version says
    nothing countable is there, so a re-version may retire an old row it covers."""
    def _row_drop(reason: str) -> None:
        drop(reason)
        if reason not in _SPAN_JUDGEMENT_DROPS:
            unclean(index)
    return _row_drop
