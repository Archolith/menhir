"""Does a recalled memory hold only the outdated value of a slot? (#568, #1253)

The suppression read links a memory to an outdated typed assertion through a shared source message.
A message names many things, so that link alone does not show that the memory is about the value.
These checks compare the memory's own text with the slot. They can only keep a memory: anything they
cannot read is kept, and :func:`menhir.domain.scalar_view_authority.decide_view_authority` still has
to pass for one to be dropped.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services.typed_scalar_rules_binding import SELF_TOKENS
from menhir.services.typed_scalar_rules_grounding import (
    _PAST_STATE_RE,
    _SOURCE_NEGATION_RE,
    _SOURCE_NEUTRAL_TOKENS,
    _SOURCE_NUMBER_WORDS,
    _WORD_TOKEN_RE,
    _attribute_positions,
    _clause_before,
    _duration_positions,
    _frequency_positions,
    _span_states_value,
    _status_positions,
    _token_stem,
    _weekday_positions,
)
from menhir.services.typed_scalar_rules_proposal import _CLOCK_SOURCE_RE, _clock_time_from_source
from menhir.services.typed_scalar_rules_source import _ended_state

__all__ = ["mark_replaced_value_rows", "resolve_query_subjects"]

_FIRST_PERSON_QUERY_RE = re.compile(r"\b(i|me|my|mine|myself|we|us|our)\b")
#: Words that say nothing about what a sentence or question is about.
_FILLER_WORDS = _SOURCE_NEUTRAL_TOKENS | SELF_TOKENS | frozenset(
    "about after all also and any around as at been before being but by could did doing done from get "
    "gets getting got he her here him his how if into it its just kind kinds latest long many mine "
    "more most much my new no not now old one only or our out over present presently right s she so "
    "some still such t than that their them then there these they thing things this those times today "
    "too type up us was we were what when where which while who whom whose why will would yes yet you "
    "your".split()
)
#: Ends a clause. A comma inside a number and the "and" of "1 hour and 30 minutes" do not.
_CLAUSE_SPLIT_RE = re.compile(
    r"[.?!;:\n](?=\s|$)|,(?!\d{3}\b)|\b(?:but|though|although|however|while)\b"
    rf"|\band\b(?!\s+(?:\d|a\s+half\b|(?:{_SOURCE_NUMBER_WORDS})\b))",
    re.IGNORECASE,
)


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
    if value is None or not text:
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


def _stems(text: str, *, filler: Collection[str] = _FILLER_WORDS) -> set[str]:
    words = (word.lower() for word in _WORD_TOKEN_RE.findall(text))
    return {_token_stem(word) for word in words if word not in filler}


def _share_word(left: Iterable[str], right: Collection[str]) -> set[str]:
    """Stems of ``left`` also in ``right``; "weigh" and "weight", "wak" and "wake" count as one word."""
    def same(a: str, b: str) -> bool:
        short, long = sorted((a, b), key=len)
        return long.startswith(short) and (
            len(short) >= 4 or len(short) == len(long) or (len(short) == 3 and len(long) == 4))

    return {a for a in left if any(same(a, b) for b in right)}


def _holds_only_replaced_value(
    query: str, text: str, row: Mapping[str, Any], other_subjects: Collection[str],
) -> bool:
    old, current = _value(row.get("stale_value")), _value(row.get("view_value"))
    if not _states_value(row, old, text):
        return False
    # A memory that also gives the current value ("78 kg, down from 82") is not outdated. The current
    # value does not count when the old one contains it ("engineer" inside "senior engineer").
    if _states_value(row, current, text) and not _states_value(row, current, _as_text(old)):
        return False
    is_boolean = row.get("value_kind") == "boolean"
    # A question that names the old value asks about it ("do I still work at Acme?"). Any question about
    # a boolean names it.
    if not is_boolean and _states_value(row, old, query):
        return False

    subject = str(row.get("subject_display") or "")
    value_stems = _stems(_as_text(old))
    slot = _stems(
        " ".join(str(row.get(key) or "") for key in ("attribute", "scope", "unit", "stale_span"))
        .replace("_", " ")
    ) - value_stems
    # The same value can state something else said in that message ("3 cats", "3 miles"), so the memory
    # must also use a word of the slot, or say nothing besides the value. A boolean matched its attribute.
    if not (
        is_boolean or not _stems(text) - value_stems
        or _share_word(_stems(text, filler=()) - value_stems, slot)
    ):
        return False
    if any(_names(other, text) for other in other_subjects) and not (
        subject.lower() in SELF_TOKENS and any(_names(token, text) for token in SELF_TOKENS)
        or subject and _names(subject, text)
    ):
        return False

    # Keep a memory that meets the question on something besides this slot: another statement in it,
    # or a name ("What is Priya doing now?" and "Priya works at Acme with the user").
    known = slot | _stems(subject)
    asked = {stem for stem in _stems(query) if not _share_word({stem}, known)}
    for clause in _CLAUSE_SPLIT_RE.split(text):
        if not _states_value(row, old, clause) and _share_word(asked, _stems(clause)):
            return False
    names = " ".join(word for word in _WORD_TOKEN_RE.findall(text) if word[0].isupper())
    query_names = " ".join(_WORD_TOKEN_RE.findall(query)[1:])
    asked_names = " ".join(word for word in query_names.split() if word[0].isupper())
    return not (_share_word(_stems(asked_names), _stems(names)) & asked)


def _as_text(value: object) -> str:
    return " ".join(str(item) for item in value) if isinstance(value, (list, tuple)) else str(value)


def mark_replaced_value_rows(
    query: str, rows: Iterable[Mapping[str, Any]], candidate_texts: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Copy the provenance rows with ``holds_only_replaced_value`` set from each memory's own text."""
    copies = [dict(row) for row in rows]
    subjects: dict[str, dict[str, str]] = {}
    for row in copies:
        display = str(row.get("subject_display") or "").strip()
        if display and display.lower() not in SELF_TOKENS:
            subjects.setdefault(str(row.get("candidate_uuid")), {})[str(row.get("subject_uuid"))] = display
    for row in copies:
        uuid = str(row.get("candidate_uuid"))
        others = [d for s, d in subjects.get(uuid, {}).items() if s != str(row.get("subject_uuid"))]
        row["holds_only_replaced_value"] = _holds_only_replaced_value(
            query, candidate_texts.get(uuid, ""), row, others)
    return copies
