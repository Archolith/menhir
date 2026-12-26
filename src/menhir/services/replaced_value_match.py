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
from functools import lru_cache
from typing import Any

from menhir.domain.identity_match import _KIN_ROLES
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.domain.typed_assertion import normalize_scalar
from menhir.services.typed_scalar_rules_binding import SELF_TOKENS
from menhir.services.typed_scalar_rules_grounding import (
    _PAST_STATE_RE,
    _SOURCE_NUMBER_WORDS,
    _WORD_TOKEN_RE,
    _attribute_positions,
    _clause_before,
    _duration_positions,
    _frequency_positions,
    _negated_at,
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
        # As at extraction: True needs every word clean, False needs the first one negated.
        checked = positions if value else positions[:1]
        negated = any(_negated_at(text, p, positions) for p in checked)
        past = bool(_PAST_STATE_RE.search(_clause_before(text[: positions[0]])))
        return value is not (negated or past)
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
# Looser than the check above: other words may stand beside the value, because a label removes nothing.
# A wrong label is still a bigger fault than a missing one, so a sentence is read only when it is about
# the slot and nothing in it, up to the value, names or points to someone else.

#: The user as the one the sentence is about, also with someone: "user owns", "the user and Dana own".
_SELF_SUBJECT_RE = re.compile(
    r"^\W*(?:(?:the\s+)?user|i|we)\b(?!['\u2019]s\b)"
    r"(?:\s+and\s+(?:(?:my|their)\s+)?[\w'\u2019-]+(?=\s+[a-z]))?", re.IGNORECASE)
_SELF_MENTION_RE = re.compile(r"\b(?:user|i|me|my|mine|we|our|us)\b", re.IGNORECASE)
#: A memory says "above the user's bed" where the user said "above my bed".
_SELF_POSSESSIVE_RE = re.compile(r"\b(?:(?:the\s+)?user['\u2019]s|our)\b", re.IGNORECASE)
_IS_RE = re.compile(r"\b(?:is|are|was|were|costs?|takes?|starts?|ends?)\b", re.IGNORECASE)
_MY_THING_RE = re.compile(r"\bmy((?:\s+[\w'\u2019-]+){1,4})", re.IGNORECASE)
_THIRD_PERSON_RE = re.compile(r"\b(?:he|she|his|her|hers|him|they|their|who|whose|whom)\b", re.IGNORECASE)
#: "The user mentioned that they own", "user reported owning": the user's own statement about themselves.
_SELF_REPORT_RE = re.compile(
    r"\b(?:the\s+)?user\s+(?:has\s+|also\s+)*(?:says|said|states|stated|mentions|mentioned|reports|reported|notes|"
    r"noted|shares|shared|told\s+(?:me|us|claude|the\s+assistant)|confirms|confirmed)\s+(?:that\s+)?(?:(?:they|i)\s+)?", re.IGNORECASE)
_THEIR_RE = re.compile(r"\btheir\b", re.IGNORECASE)
#: What follows is someone else's statement or thought: "user says Priya owns 20 rare coins".
_REPORTS_RE = re.compile(
    r"\b(?:says?|said|tells?|told|mentions?|mentioned|thinks?|thought|believes?|believed|hears?|heard|"
    r"knows?|knew|asks?|asked|reports?|reported|that)\b", re.IGNORECASE)
#: Before the value, not a statement that it holds: something done with it, wished or denied.
_NOT_HELD_RE = re.compile(
    r"\b(?:sells?|sold|selling|buys?|bought|buying|gave|gives?|giving|donated|lost|found|wants?|wanted|plans?|"
    r"planned|planning|hopes?|hoped|hoping|wishes|wished|aims?|aiming|dreams?|dreaming|tries|trying|should|will|"
    r"going\s+to|would|could|(?-i:may)|might|needs?|consider\w*|goal|target|not|never|no|if|applied|interviewed|hired|saw|"
    r"seen|watched|borrowed|rented|fostered|repaired|spoke|dating|helped|visited|outside|stopped|quit|left|turned\s+down|"
    r"(?:married|engaged|related|godmother|godfather)\s+to|(?:living|lives|in\s+love)\s+with|looking\s+for|one\s+of|"
    r"babysits|pet-sits|collects\s+\$|"
    r"recruiting|traded|paid\s+off)\b|n['\u2019]t\b",
    re.IGNORECASE)
_AGE_RE = re.compile(r"^\W*\w+(?:\W+\w+)?\W+years?\W+old\b", re.IGNORECASE)
#: Where what comes before no longer governs the value: "bought a coin and now owns 20".
_CLAUSE_START_RE = re.compile(r"[,;:]\s|\b(?:and|but|so|because|while|since|although|though)\b", re.IGNORECASE)
#: Beside a count: the number is a price or a share, not an amount of the thing.
_PRICE_RE = re.compile(r"[$€£]\s*$")
_SHARE_RE = re.compile(r"^[\d.,]+\s*(?:%|percent\b)")
_NAME_RE = re.compile(r"\b[A-Z][\w'\u2019-]*")
_NUMBER_RE = re.compile(rf"\d[\d,]*(?:\.\d+)?\s*[a-z]*|\b(?:{_SOURCE_NUMBER_WORDS}|once|twice|thrice)\b", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"[.!?;]\s+|\s*\n\s*")
#: A full stop after one of these, or after a single letter, does not end the sentence: "St. Louis".
_ABBREVIATED_RE = re.compile(
    r"(?:^|[\s(])(?:st|dr|mr|mrs|ms|mt|ft|jr|sr|prof|inc|ltd|co|corp|ave|blvd|approx|vs|etc|e\.g|i\.e|[a-z])\.$",
    re.IGNORECASE)
#: Capitalised without being a person's name.
_PLAIN_CAPITALS = frozenset(
    "the a an this that these those there it its at in on for by with as my our user i we now currently since today "
    "after before when while once although recently lately both also then last "
    "january february march april may june july august september october november december jan feb mar apr jun "
    "jul aug sep sept oct nov dec monday tuesday wednesday thursday friday saturday sunday".split())
#: More people a sentence can be about, beside `_PEOPLE_STEMS`.
_ROLE_STEMS = _PEOPLE_STEMS | frozenset(_token_stem(word) for word in (
    "assistant buddy client coach customer director doctor employee guest intern investor "
    "landlord lawyer mate mentor nanny nurse patient professor student supervisor teacher tenant "
    "therapist trainer").split())


def word_stems(text: str) -> set[str]:
    """The stems of the words of ``text`` that do more than phrase it."""
    return set(_topic_words(text))


@lru_cache(maxsize=2_048)
def _topic_words(text: str) -> frozenset[str]:
    return frozenset(_token_stem(word) for word in _WORD_TOKEN_RE.findall(text) if word.lower() not in _WORDING)


def topic_stems(row: Mapping[str, Any], *, quoted: bool = True) -> set[str]:
    """The words that name what the slot is about: its attribute and scope, and with ``quoted`` the user's own."""
    text = f"{row.get('attribute') or ''} {row.get('scope') or ''}".replace("_", " ")
    if quoted:
        text += " " + _NUMBER_WORD_RE.sub(" ", str(row.get("stale_span") or ""))
    return set(_slot_stems(text, str(row.get("value_kind") or ""), str(row.get("stale_value"))))


@lru_cache(maxsize=2_048)
def _slot_stems(text: str, kind: str, stale_value: str) -> frozenset[str]:
    placed = _WORDING | _VALUE_WORDING.get(kind, frozenset())
    stems = {_token_stem(word) for word in _WORD_TOKEN_RE.findall(text) if word.lower() not in placed}
    stems -= _stems(_as_text(_value(stale_value)))
    return frozenset(stems - _PEOPLE_STEMS or stems)  # A slot can be a person: "manager".


def _current_value(row: Mapping[str, Any]) -> object:
    """The View's own value. It is stored as plain text, so only the kinds that are not text are read."""
    raw = row.get("current_value")
    return raw if row.get("value_kind") in ("status", "clock_time", "weekday") else _value(raw)


def value_changed(row: Mapping[str, Any]) -> bool:
    """Whether the slot's current value differs from the stated one as a value: 1500.00 is 1500."""
    stated, raw = row.get("stale_value"), row.get("current_value")
    return stated is not None and raw is not None and not is_current_value(str(stated), raw)


def _any_same(word: str, stems: Iterable[str], *, prefix: bool = False) -> bool:
    return any(_same_word(word, stem, prefix=prefix) for stem in stems)


def _up_to_value(sentence: str, row: Mapping[str, Any], old: object) -> str:
    """The part of ``sentence`` before the value, or all of it when the value cannot be placed."""
    kind = str(row.get("value_kind") or "")
    if kind == "status":
        at = sentence.lower().find(str(old).strip().lower())
        return sentence[:at] if at >= 0 else sentence
    if kind == "clock_time":
        wanted = _clock_time_from_source(str(old))
        starts = (m.start() for m in _CLOCK_SOURCE_RE.finditer(sentence) if _clock_time_from_source(m.group()) == wanted)
    else:
        numbers = _value_numbers(kind, old)
        starts = (
            m.start() for m in _NUMBER_RE.finditer(sentence)
            if numbers & _stated_numbers(_TIMES_WORDS.get(m.group().lower(), m.group())))
    return sentence[: next(starts, len(sentence))]


def _about_someone_else(sentence: str, row: Mapping[str, Any], old: object, memory_name: str | None) -> bool:
    """Whether the sentence may be about someone other than the slot's subject, or does not say whom."""
    subject = str(row.get("subject_display") or "").strip()
    if subject and subject.lower() not in SELF_TOKENS:
        return not (_names(subject, sentence) or memory_name is not None and _names(subject, memory_name))
    # The slot's own words and its old value. Not the quote: "Dana and I work at Acme" names Dana.
    slot = f"{row.get('attribute') or ''} {row.get('scope') or ''}".replace("_", " ")
    known = _stems(slot) | _stems(_as_text(old))
    by_user = _SELF_SUBJECT_RE.search(sentence) is not None
    before = _up_to_value(sentence, row, old)
    if by_user:
        before = _THEIR_RE.sub("my", before)
    named = by_user or _SELF_MENTION_RE.search(before) is not None
    # A sentence that has not named the user before the value may name its subject after it: "Acme employs Priya".
    rest = _SELF_SUBJECT_RE.sub("", before) if named else sentence
    singular = re.sub(r"s\b", "", rest)  # "brothers" and "brother" have different stems.
    quote = str(row.get("stale_span") or "")
    one_clause = _one_clause(quote)
    # "I lead a team of 4 engineers" makes the team the user's own, when the sentence says it of the user too.
    own = known | (_stems(quote) if one_clause and by_user and _SELF_SUBJECT_RE.search(quote) else set())
    if (
        _THIRD_PERSON_RE.search(rest) or _REPORTS_RE.search(rest)
        or any(not _any_same(stem, own) for stem in (_stems(rest) | _stems(singular)) & _ROLE_STEMS)
        or any(_unknown_name(name, known) for name in _NAME_RE.findall(rest))
    ):
        return True
    said = known | (topic_stems(row) - _ROLE_STEMS if one_clause else set())
    placed = _WORDING | _VALUE_WORDING.get(str(row.get("value_kind") or ""), frozenset())
    # "my mentor works at Acme": what is "mine" has to be the thing the slot is about.
    for thing in _MY_THING_RE.finditer(rest if by_user else before):
        words = [word for word in _WORD_TOKEN_RE.findall(thing.group(1)) if word.lower() not in placed][:2]
        if words and not _any_same(_token_stem(words[0]), known, prefix=True) and not (
            # "my go-to sauce is ...", where "my fiancé works at ..." and "my flatmate's rent is ..." are not mine.
            _IS_RE.search(thing.string, thing.start()) and not re.search(r"\w['\u2019]s\b", thing.group(1))
            and any(_any_same(_token_stem(word), said, prefix=True) for word in words)
        ):
            return True
    if named:
        return False
    # "owns 20 rare coins" names nobody: every word has to be the slot's, and the memory's name nobody else's.
    return any(
        word.lower() not in placed and not _any_same(_token_stem(word), said, prefix=True)
        for word in _WORD_TOKEN_RE.findall(before)
    ) or (memory_name is not None and any(_unknown_name(name, known) for name in _NAME_RE.findall(memory_name)[:1]))


def _one_clause(quote: str) -> bool:
    words = [word.rstrip(".") if _ABBREVIATED_RE.search(f" {word}") else word for word in quote.split()]
    return not _MORE_CLAUSES_RE.search(" ".join(words))


def _unknown_name(name: str, known: Iterable[str]) -> bool:
    word = re.split("['\u2019]", name)[0]
    return word.lower() not in _PLAIN_CAPITALS and not _any_same(_token_stem(word), known)


@lru_cache(maxsize=2_048)
def _sentences(text: str) -> tuple[str, ...]:
    """The sentences of a statement, with the user written as "my" where something is theirs."""
    parts, start = [], 0
    for end in _SENTENCE_END_RE.finditer(text):
        if "\n" not in end.group() and _ABBREVIATED_RE.search(text[start:end.start() + 1]):
            continue
        parts.append(text[start:end.end()])
        start = end.end()
    said = (_SELF_REPORT_RE.sub("user ", " ".join(part.split())) for part in (*parts, text[start:]))
    return tuple(_SELF_POSSESSIVE_RE.sub("my", part) for part in said if part)


def forget_texts() -> None:
    """Empty the caches of one recall: they hold private text, which must not outlive it."""
    for cached in (_topic_words, _slot_stems, _sentences, _numbers_in):
        cached.cache_clear()


def _on_topic(sentence: str, row: Mapping[str, Any]) -> bool:
    """Whether the sentence has a word for what the slot is about."""
    quote = str(row.get("stale_span") or "")
    # "I have 2 cats and 2 dogs" is no proof that a sentence on dogs is about the cats.
    topic = topic_stems(row, quoted=_one_clause(quote))
    words = _topic_words(sentence) - _VALUE_WORDING.get(str(row.get("value_kind") or ""), frozenset())
    if any(_any_same(word, topic, prefix=True) for word in words):
        return True
    # "I'm a nurse" has no word for its topic, so neither has a memory of it.
    return (
        row.get("value_kind") == "status" and bool(quote) and _SELF_SUBJECT_RE.search(sentence) is not None
        and not topic_stems({**row, "attribute": "", "scope": ""}))


@lru_cache(maxsize=2_048)
def _numbers_in(text: str) -> frozenset[Decimal]:
    return frozenset(_stated_numbers(text))


def _sentence_states(sentence: str, row: Mapping[str, Any], old: object, memory_name: str | None) -> bool:
    if row.get("value_kind") in ("count", "money", "measurement") and not (
        _numbers_in(_as_text(old)) <= _numbers_in(sentence)
    ):
        return False  # The full check below reads every number again, for every value of a long memory.
    if not _on_topic(sentence, row) or not _states_value(row, old, sentence):
        return False
    if row.get("value_kind") == "boolean":
        # "runs a vegetarian blog" states no diet, and "is vegetarian and runs a blog" does.
        return not _says_something_else(_CLAUSE_START_RE.split(sentence)[0], row, old)
    before = _up_to_value(sentence, row, old)
    if row.get("value_kind") == "count":
        # "is allergic to cats and has two dogs" counts no cats.
        counted = _CLAUSE_START_RE.split(before)[-1] + _CLAUSE_START_RE.split(sentence[len(before):])[0]
        if _PRICE_RE.search(before) or _SHARE_RE.search(sentence[len(before):]) or not _on_topic(counted, row):
            return False
    if _AGE_RE.search(sentence[len(before):]) or any(
        not _any_same(_token_stem(match.group().split()[0]), topic_stems(row, quoted=False))
        for match in _NOT_HELD_RE.finditer(_CLAUSE_START_RE.split(before)[-1])
    ):
        return False
    return not _about_someone_else(sentence, row, old, memory_name)


def states_changed_value(
    text: str, row: Mapping[str, Any], *, memory_name: str | None = None, message: bool = False,
) -> bool:
    """Whether ``text`` states the row's old value as the row's subject's, and not the current one.

    ``message``: the text is a whole source message, which states what its quote says.
    """
    quote = " ".join(str(row.get("stale_span") or "").split())
    if message and len(quote.split()) >= 3 and re.search(
            rf"(?<!\w){re.escape(quote)}(?!\w)", " ".join(text.split()), re.IGNORECASE):
        return True
    if not text.strip() or len(text) > _MAX_TEXT:
        return False
    old, new = (
        _SELF_POSSESSIVE_RE.sub("my", value) if isinstance(value, str) else value
        for value in (_value(row.get("stale_value")), _current_value(row))
    )
    sentences = _sentences(text)
    return any(_sentence_states(sentence, row, old, memory_name) for sentence in sentences) and not any(
        _states_value(row, new, sentence) for sentence in sentences)
