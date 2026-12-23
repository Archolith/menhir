"""Does a recalled memory say nothing but the outdated value of a slot? (#568, #1253)

The suppression read links a memory to an outdated typed assertion through a shared source message.
A message names many things, so that link alone does not show that the memory is about the value.
These checks read the memory's own text. They can only keep a memory: any word they cannot place is
taken as something else the memory says, so leaving out a memory loses only the outdated value. The
gates in :func:`menhir.domain.scalar_view_authority.decide_view_authority` still have to pass.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from menhir.domain.identity_match import _KIN_ROLES
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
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
from menhir.services.typed_scalar_rules_source import _MEASUREMENT_UNIT_ALIASES, _ended_state

__all__ = ["mark_replaced_value_rows", "resolve_query_subjects"]

_FIRST_PERSON_QUERY_RE = re.compile(r"\b(i|me|my|mine|myself|we|us|our)\b")
#: Words that only phrase a statement. Each needs an object to say anything, and that object counts.
#: No topic verbs ("run", "live"), negations or wishes ("not", "wants"): those change what is said.
_WORDING = SELF_TOKENS | frozenset(
    "a about an and are as at based being by current currently each every for from get gets getting go "
    "goes going had has have he her his in into is it its just keep keeps kept mention mentioned mostly "
    "my named now of on or our out per s says she so start started stated still take takes that the "
    "their them they this to total up use used uses using was we were which who with".split()
)
#: Words that state the size or period of a value, by kind of slot.
_VALUE_WORDING: Mapping[str, frozenset[str]] = {
    "money": frozenset("cost costs day dollar dollars month pay pays usd week year".split()),
    "duration": frozenset("day hour hours minute minutes night second seconds week".split()),
    "frequency": frozenset("day days month once thrice time times twice week year".split()),
    "clock_time": frozenset({"am", "pm"}),
}
#: A name or relative in the quoted message belongs to the slot only if the slot itself names them:
#: "Dana and I work at Acme" says nothing about whether a memory of Dana is about the user's employer.
_PEOPLE_WORDS = _KIN_ROLES | frozenset(
    "boss child children colleague coworker dad family friend friends kid kids manager mom mum neighbor "
    "neighbour parents roommate team".split()
)
_NEGATIVE_RE = re.compile(r"(?<!\d)-(?=\d)")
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
            phrase and re.search(rf"(?<![\w-]){phrase}(?![\w-])", text, re.IGNORECASE)
            or _status_positions(value, text)
        )
    if kind == "clock_time":
        wanted = _clock_time_from_source(str(value))
        # Each time with the text up to the next one, so a trailing "pm" is read with it.
        starts = [m.start() for m in _CLOCK_SOURCE_RE.finditer(text)]
        parts = (text[a:b] for a, b in zip(starts, [*starts[1:], len(text)]))
        return wanted is not None and any(_clock_time_from_source(part) == wanted for part in parts)
    if kind == "boolean":
        positions = _attribute_positions(str(row.get("attribute") or ""), text)
        if not positions or not isinstance(value, bool):
            return False
        clause = _clause_before(text[: positions[0]])
        ended = bool(
            _SOURCE_NEGATION_RE.search(clause) or _PAST_STATE_RE.search(clause) or _ended_state(text)
        )
        return value is not ended
    return _span_states_value(value, text)


def _stems(text: str) -> set[str]:
    return {_token_stem(word) for word in _WORD_TOKEN_RE.findall(text)}


def _share_word(left: Iterable[str], right: Collection[str]) -> set[str]:
    """Stems of ``left`` also in ``right``. "weigh" is "weight", "wak" is "wake", "runn" is "run"."""
    def same(a: str, b: str) -> bool:
        short, long = sorted((a, b), key=len)
        return long.startswith(short) and (
            len(short) >= 4 or long in (short, short + "e", short + short[-1]))

    return {a for a in left if any(same(a, b) for b in right)}


def _says_something_else(text: str, row: Mapping[str, Any], old: object) -> bool:
    """Whether ``text`` has a word or number that the slot and its old value do not account for."""
    kind = str(row.get("value_kind") or "")
    named = " ".join(
        [*(str(row.get(key) or "") for key in ("attribute", "scope", "unit", "subject_display")), _as_text(old)]
    ).replace("_", " ")
    quoted = " ".join(
        word for word in _WORD_TOKEN_RE.findall(str(row.get("stale_span") or ""))
        if not word[0].isupper() and word.lower() not in _PEOPLE_WORDS
    )
    unit = _MEASUREMENT_UNIT_ALIASES.get(str(row.get("unit") or "").lower())
    placed = _WORDING | _VALUE_WORDING.get(kind, frozenset())
    said = {
        _token_stem(word) for word in _WORD_TOKEN_RE.findall(_NUMBER_WORD_RE.sub(" ", text))
        if word.lower() not in placed
        and (unit is None or _MEASUREMENT_UNIT_ALIASES.get(word.lower()) != unit)
    }
    if said - _share_word(said, _stems(f"{named} {quoted}")):
        return True
    if kind in ("clock_time", "duration", "frequency"):
        return False  # Their numbers come in parts, such as "1 hour and 30 minutes".
    return bool(_stated_numbers(text) - _stated_numbers(f"{named} {_NEGATIVE_RE.sub(' ', _as_text(old))}"))


def _is_replaced_value_memory(query: str, text: str, row: Mapping[str, Any]) -> bool:
    if len(text) > _MAX_TEXT or len(query) > _MAX_TEXT:
        return False
    old, current = _value(row.get("stale_value")), _value(row.get("view_value"))
    if _says_something_else(text, row, old) or not _states_value(row, old, text):
        return False
    # "78 kg, down from 82" also gives the current value. That does not count when the old value
    # contains it ("engineer" inside "senior engineer").
    if _states_value(row, current, text) and not _states_value(row, current, _as_text(old)):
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
