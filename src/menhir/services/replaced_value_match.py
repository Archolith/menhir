"""Does a recalled memory say nothing but the outdated value of a slot? (#568, #1253)

The suppression read links a memory to an outdated typed assertion through a shared source message.
A message names many things, so that link alone does not show that the memory is about the value.
These checks read the memory's own text. They can only keep a memory: a word that neither the
slot, its old value nor a one-clause quote accounts for is taken as something else it says, and so is
a number outside the value and the slot. The gates in :func:`menhir.domain.scalar_view_authority.decide_view_authority` still have to pass.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any

from menhir.domain.identity_match import _KIN_ROLES
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.domain.typed_assertion import normalize_scalar
from menhir.services.typed_scalar_rules_binding import SELF_TOKENS
from menhir.services.typed_scalar_rules_grounding import (
    _PAST_STATE_RE,
    _SOURCE_NEGATION_RE,
    _SOURCE_NUMBER_WORDS,
    _WORD_TOKEN_RE,
    _attribute_positions,
    _clause_before,
    _duration_positions,
    _frequency_positions,
    _span_states_value,
    _stated_numbers,
    _status_positions,
    _token_stem,
    _weekday_positions,
)
from menhir.services.typed_scalar_rules_proposal import _CLOCK_SOURCE_RE, _clock_time_from_source
from menhir.services.typed_scalar_rules_source import _MEASUREMENT_UNIT_ALIASES

__all__ = [
    "is_current_value",
    "mark_replaced_value_rows",
    "resolve_query_subjects",
    "states_changed_value",
    "topic_stems",
    "value_changed",
    "word_stems",
]

_FIRST_PERSON_QUERY_RE = re.compile(r"\b(i|me|my|mine|myself|we|us|our)\b")
#: Words that only phrase a statement. Not here: words that change what is said ("not", "wants", "from",
#: "going", "uses") or stand for someone ("she", "their").
_WORDING = SELF_TOKENS | frozenset({"am", "m", "re", "ve"}) | frozenset(
    "a about an and are as at based being by current currently each every for had has have in into is "
    "it its just keep keeps kept mention mentioned mostly my named now of on or our per s says so "
    "stated still take takes that the this to total was we were which who with".split()
)
#: Words that state the size or period of a value, by kind of slot.
_VALUE_WORDING: Mapping[str, frozenset[str]] = {
    "count": frozenset({"own", "owns"}),
    "money": frozenset("cost costs day dollar dollars month pay pays usd week year".split()),
    "duration": frozenset("day hour hours minute minutes night seconds week".split()),
    "frequency": frozenset("day days month once thrice time times twice week year".split()),
    "clock_time": frozenset({"am", "pm"}),
}
#: A name or relative in the quoted message belongs to the slot only if the slot itself names them:
#: "Dana and I work at Acme" says nothing about whether a memory of Dana is about the user's employer.
_PEOPLE_STEMS = frozenset(_token_stem(word) for word in _KIN_ROLES | frozenset(
    "baby boss children colleague coworker dad ex family friend grandma grandpa kid manager mom mum "
    "neighbor neighbour roommate team twin".split()
))
#: A quote with more than one clause can state more than the slot ("I have 3 cats and a dog").
_MORE_CLAUSES_RE = re.compile(
    r"[,;.:&!?](?=\s)|\b(?:and|but|with|without|since|because|both|while|or|so|plus|like)\b", re.IGNORECASE)
_TIMES_WORDS = {"once": "1", "twice": "2", "thrice": "3"}
_TIMES_WORD_RE = re.compile(r"\b(?:once|twice|thrice)\b", re.IGNORECASE)
_NUMBER_WORD_RE = re.compile(rf"\b(?:{_SOURCE_NUMBER_WORDS})\b", re.IGNORECASE)
#: Longer texts are kept unread: they say more than one thing, and some number patterns are quadratic.
_MAX_TEXT = 2_000


def resolve_query_subjects(
    query: str, namespace: str | None, subject_displays: Mapping[str, str], *, inferred_self: bool,
) -> set[str]:
    """The subject uuids a question is about; empty when it does not say (G17).

    A first-person question is about the namespace's own user. A named subject counts when its
    display name is a whole word in the question. ``subject_displays`` maps the subjects at hand.
    """
    lowered = query.lower()
    first_person = bool(_FIRST_PERSON_QUERY_RE.search(lowered))
    subjects: set[str] = set()
    if first_person:
        # Deterministic uuids, matching what perception binds self assertions to: no graph read.
        subjects.add(self_uuid_for_namespace(namespace))
        if inferred_self:
            subjects.add(inferred_self_uuid_for_namespace(namespace))
    for uuid, raw_display in subject_displays.items():
        display = (raw_display or "").strip().lower()
        if display and ((first_person and display in SELF_TOKENS) or _names(display, lowered)):
            subjects.add(uuid)
    return subjects


def _names(phrase: str, text: str) -> bool:
    return re.search(rf"\b{re.escape(phrase)}\b", text, re.IGNORECASE) is not None


def _value(raw: object) -> object:
    """Assertion values are stored as JSON text."""
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def is_current_value(stated: str, current: object) -> bool:
    """Whether a stated value (JSON text) is the View's ``current_value`` (already normalized text).

    1500 and 1500.00 are the same, and so are "Nurse" and "nurse". The version "3.10" is not 3.1: the
    View's text is never read as JSON, which would turn it into a number.
    """
    try:
        value = json.loads(stated, parse_float=Decimal)
    except ValueError:
        value = stated
    return normalize_scalar(value).lower() == str(current).lower()


def _clock_times(text: str) -> set[str | None]:
    """Every time of day in ``text``; None stands for one that cannot be read."""
    # Each time with the text up to the next one, so a trailing "pm" is read with it.
    starts = [match.start() for match in _CLOCK_SOURCE_RE.finditer(text)]
    return {_clock_time_from_source(text[a:b]) for a, b in zip(starts, [*starts[1:], len(text)])}


def _states_value(row: Mapping[str, Any], value: object, text: str) -> bool:
    """Whether ``text`` states ``value`` for this row's kind of slot."""
    kind = str(row.get("value_kind") or "")
    if value is None or value == [] or not text:
        return False
    if kind == "duration":
        return bool(_duration_positions(value, text))
    if kind == "frequency":
        return bool(_frequency_positions(value, str(row.get("unit") or ""), text))
    if kind == "weekday":
        return bool(_weekday_positions(value, text))
    if kind == "status":
        # The whole phrase first: the word check below cannot read "3-2" or "GT350R".
        phrase = re.escape(str(value).strip())
        return bool(
            phrase and re.search(rf"(?<![\w-]){phrase}(?![\w-]|\.\d)", text, re.IGNORECASE)
            or not re.search(r"\d", phrase) and _status_positions(value, text)
        )
    if kind == "clock_time":
        return _clock_time_from_source(str(value)) in _clock_times(text)
    if kind == "boolean":
        positions = _attribute_positions(str(row.get("attribute") or ""), text)
        if not positions or not isinstance(value, bool):
            return False
        clause = _clause_before(text[: positions[0]])
        return value is not bool(_SOURCE_NEGATION_RE.search(clause) or _PAST_STATE_RE.search(clause))
    return _span_states_value(value, text)


def _stems(text: str) -> set[str]:
    return {_token_stem(word) for word in _WORD_TOKEN_RE.findall(text)}


def _same_word(a: str, b: str, *, prefix: bool) -> bool:
    """Whether two stems are one word: "wak" and "wake", "runn" and "run", as prefixes "weigh" and "weight"."""
    short, long = sorted((a, b), key=len)
    return long in (short, short + "e", short + "y", short + short[-1:]) or (
        prefix and len(short) >= 5 and long.startswith(short))


def _value_numbers(kind: str, value: object) -> set[Decimal]:
    """The numbers a text can use to state ``value``."""
    numbers = _stated_numbers(_as_text(value))
    if kind == "duration":
        for seconds in tuple(numbers):
            hours, rest = divmod(seconds, 3600)
            numbers |= {seconds / 60, seconds / 3600, hours, rest / 60, rest // 60, rest % 60, rest / 3600}
    return numbers


def _says_something_else(text: str, row: Mapping[str, Any], old: object) -> bool:
    """Whether ``text`` has a word or number that the slot, its old value and a one-clause quote do not
    account for, or no word about the slot."""
    kind = str(row.get("value_kind") or "")
    # A duration is stored in seconds whatever the text says, and "second shift" is not about one.
    keys = ("attribute", "scope") if kind == "duration" else ("attribute", "scope", "unit")
    slot = " ".join(str(row.get(key) or "") for key in keys).replace("_", " ")
    subject = str(row.get("subject_display") or "").strip()
    if subject and subject.lower() not in SELF_TOKENS and not _names(subject, text):
        return True
    placed = _WORDING | _VALUE_WORDING.get(kind, frozenset())
    slot_stems, value_stems = _stems(slot), _stems(_as_text(old))
    quote = str(row.get("stale_span") or "").strip()
    one_clause = not _MORE_CLAUSES_RE.search(quote)
    quote_topic = {
        word for word in _WORD_TOKEN_RE.findall(quote)
        if word.lower() not in placed and _token_stem(word) not in value_stems
    }
    quote_stems = {_token_stem(word) for word in quote_topic if one_clause and not word[0].isupper()}
    quote_stems -= _PEOPLE_STEMS
    unit = _MEASUREMENT_UNIT_ALIASES.get(str(row.get("unit") or "").lower())
    on_topic = bool(quote) and not quote_topic  # "I'm a nurse" has no word for its topic either.
    for word in _WORD_TOKEN_RE.findall(_NUMBER_WORD_RE.sub(" ", text)):
        stem = _token_stem(word)
        if word.lower() in placed:
            continue
        if (
            any(_same_word(stem, known, prefix=True) for known in slot_stems)
            or any(_same_word(stem, known, prefix=False) for known in quote_stems)
            or (unit is not None and _MEASUREMENT_UNIT_ALIASES.get(word.lower()) == unit)
        ):
            on_topic = True
        elif not any(_same_word(stem, known, prefix=False) for known in value_stems | _stems(subject)):
            return True
    if not on_topic:
        return True  # "user has ADHD" is not about a thesis on ADHD.
    if kind == "clock_time":
        return len(_clock_times(text)) > 1 or bool(_stated_numbers(_CLOCK_SOURCE_RE.sub(" ", text)))
    numbers = _stated_numbers(_TIMES_WORD_RE.sub(lambda m: _TIMES_WORDS[m.group().lower()], text))
    return bool(numbers - _value_numbers(kind, old) - _stated_numbers(slot))


def _is_replaced_value_memory(query: str, text: str, row: Mapping[str, Any]) -> bool:
    if len(text) > _MAX_TEXT or len(query) > _MAX_TEXT:
        return False
    old = _value(row.get("stale_value"))
    if _says_something_else(text, row, old) or not _states_value(row, old, text):
        return False
    # A question that names the old value asks about it ("do I still work at Acme?"). Any question
    # about a boolean names it.
    return row.get("value_kind") == "boolean" or not _states_value(row, old, query)


def _as_text(value: object) -> str:
    return " ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else str(value)


def mark_replaced_value_rows(
    query: str, rows: Iterable[Mapping[str, Any]], candidate_texts: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Copy the provenance rows with ``is_replaced_value_memory`` set from each memory's own text."""
    return [
        {**row, "is_replaced_value_memory": _is_replaced_value_memory(
            query, candidate_texts.get(str(row.get("candidate_uuid")), ""), row)}
        for row in rows
    ]


# --- Labels (#1672): does a text state the old value of something that has changed since? ---------------
#
# Looser than the check above, because a label that says what changed stays true beside other words, and
# a missed one leaves an old value reading as current. It still has to be about the same thing, and not
# plainly about someone else.

_SELF_WORD = r"(?:the\s+user|user|i|we)"
#: The user as the one the sentence is about: "user owns", "the user and Dana own", not "user's sister".
_SELF_SUBJECT_RE = re.compile(rf"^\W*{_SELF_WORD}\b(?!['\u2019]s\b)", re.IGNORECASE)
_SELF_MENTION_RE = re.compile(r"\b(?:user|i|me|my|mine|we|our|us)\b", re.IGNORECASE)
#: A memory says "above the user's bed" where the user said "above my bed".
_SELF_POSSESSIVE_RE = re.compile(r"\b(?:(?:the\s+)?user['\u2019]s|our)\b", re.IGNORECASE)
_THIRD_PERSON_RE = re.compile(r"\b(?:he|she|his|her|hers|him)\b", re.IGNORECASE)
#: What follows is someone else's statement or thought: "user says Priya owns 20 rare coins".
_REPORTS_RE = re.compile(
    r"\b(?:says?|said|tells?|told|mentions?|mentioned|thinks?|thought|believes?|believed|hears?|heard|"
    r"knows?|knew|asks?|asked|reports?|reported|that)\b", re.IGNORECASE)
_NAME_RE = re.compile(r"\b[A-Z][\w'\u2019-]*")
_OPENING_WORDS = frozenset("the a an this that these those there it its at in on for by with as my our".split())


def word_stems(text: str) -> set[str]:
    """The stems of the words of ``text`` that do more than phrase it."""
    return {_token_stem(word) for word in _WORD_TOKEN_RE.findall(text) if word.lower() not in _WORDING}


def topic_stems(row: Mapping[str, Any]) -> set[str]:
    """The words that name what the slot is about: its attribute and scope, and the user's own words."""
    placed = _WORDING | _VALUE_WORDING.get(str(row.get("value_kind") or ""), frozenset())
    slot = f"{row.get('attribute') or ''} {row.get('scope') or ''}".replace("_", " ")
    words = _WORD_TOKEN_RE.findall(f"{slot} {_NUMBER_WORD_RE.sub(' ', str(row.get('stale_span') or ''))}")
    stems = {_token_stem(word) for word in words if word.lower() not in placed}
    return stems - _stems(_as_text(_value(row.get("stale_value")))) - _PEOPLE_STEMS


def _current_value(row: Mapping[str, Any]) -> object:
    """The View's own value. It is stored as plain text, so only the kinds that are not text are read."""
    raw = row.get("current_value")
    return raw if row.get("value_kind") in ("status", "clock_time", "weekday") else _value(raw)


def value_changed(row: Mapping[str, Any]) -> bool:
    """Whether the slot's current value differs from the stated one as a value: 1500.00 is 1500."""
    raw = row.get("current_value")
    return raw is not None and not is_current_value(str(row.get("stale_value")), raw)


def _known_words(row: Mapping[str, Any]) -> set[str]:
    """The slot's own words and its old value. Not the quote: "Dana and I work at Acme" names Dana."""
    slot = f"{row.get('attribute') or ''} {row.get('scope') or ''}".replace("_", " ")
    return _stems(f"{slot} {_as_text(_value(row.get('stale_value')))}")


def _other_name(text: str, known: set[str]) -> bool:
    """Whether ``text`` opens with a name that the slot does not account for."""
    opening = _NAME_RE.match(text.lstrip(" \"'(*-\u2022"))
    return opening is not None and opening.group().lower() not in _OPENING_WORDS and not any(
        _same_word(_token_stem(opening.group().split("'")[0].split("\u2019")[0]), stem, prefix=False)
        for stem in known)


def _about_someone_else(text: str, row: Mapping[str, Any], memory_name: str | None) -> bool:
    """Whether the sentence is plainly about someone other than the slot's subject, or names nobody."""
    subject = str(row.get("subject_display") or "").strip()
    if subject and subject.lower() not in SELF_TOKENS:
        return not (_names(subject, text) or memory_name is not None and _names(subject, memory_name))
    known = _known_words(row)
    singular = re.sub(r"s\b", "", text)  # "brothers" and "brother" have different stems.
    others = (_stems(text) | _stems(singular)) & (_PEOPLE_STEMS - known)  # "Sweet Baby Ray's" is a sauce.
    if _SELF_SUBJECT_RE.search(text):
        return bool(_REPORTS_RE.search(text) and (
            others or _THIRD_PERSON_RE.search(text)
            or any(not any(_same_word(_token_stem(name.group()), stem, prefix=False) for stem in known)
                   for name in _NAME_RE.finditer(text) if name.group().lower() not in SELF_TOKENS | {"the"})))
    if others or _THIRD_PERSON_RE.search(text) or _other_name(text, known):
        return True
    if _SELF_MENTION_RE.search(text):
        return False
    # "owns 20 rare coins" names nobody, so whose value it is shows only in the memory's own name.
    return memory_name is not None and _other_name(memory_name, known)


def states_changed_value(text: str, row: Mapping[str, Any], *, memory_name: str | None = None) -> bool:
    """Whether ``text`` states the row's old value, about the row's subject, and not the current one."""
    text = " ".join(text.split())
    quote = " ".join(str(row.get("stale_span") or "").split())
    if len(quote.split()) >= 3 and quote.lower() in text.lower():
        return True  # The user's own words, in the message that said them.
    if not text or len(text) > _MAX_TEXT:
        return False
    old, new = (
        _SELF_POSSESSIVE_RE.sub("my", value) if isinstance(value, str) else value
        for value in (_value(row.get("stale_value")), _current_value(row))
    )
    stated = _SELF_POSSESSIVE_RE.sub("my", text)
    if not _states_value(row, old, stated) or _states_value(row, new, stated):
        return False
    topic = topic_stems(row)
    words = word_stems(text) - _VALUE_WORDING.get(str(row.get("value_kind") or ""), frozenset())
    on_topic = any(_same_word(word, stem, prefix=True) for word in words for stem in topic)
    if not on_topic and row.get("value_kind") == "status" and _SELF_SUBJECT_RE.search(text):
        # "I'm a nurse" has no word for its topic, so neither has a memory of it.
        on_topic = bool(quote) and not topic_stems({**row, "attribute": "", "scope": ""})
    return on_topic and not _about_someone_else(text, row, memory_name)
