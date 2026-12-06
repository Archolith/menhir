"""Deterministic hint for count questions that are anchored on a reference event.

"How many properties did I view before making an offer on the townhouse?" counts the
properties viewed *before* the offer. The offer's own property is the anchor, not an
answer. This module spots that shape in the query text and returns a one-line hint.
It is pure: no I/O, no settings, no memory access.
It also says when a count question came back without a counted total (#1110).
"""

from __future__ import annotations

import re

_HOW_MANY = re.compile(r"\bhow\s+many\b", re.IGNORECASE)

_ANCHOR_NOUNS = (
    "offer|bid|deposit|purchase|booking|reservation|application|order|"
    "down\\s+payment|signing|closing"
)

# before/after/prior to + up to three filler words + anchor noun + preposition + object.
_ANCHOR = re.compile(
    r"\b(?:before|after|prior\s+to)\s+"
    r"(?P<phrase>(?:[\w'-]+\s+){0,3}?(?:" + _ANCHOR_NOUNS + r")\s+"
    r"(?:on|for|of|at)\s+[^?.!,;]+)",
    re.IGNORECASE,
)

_MAX_PHRASE_CHARS = 120


def count_anchor_hint(query: str | None) -> str | None:
    """Return a hint when ``query`` is a count question anchored on a reference event."""
    if not query or not _HOW_MANY.search(query):
        return None
    match = _ANCHOR.search(query)
    if match is None:
        return None
    phrase = " ".join(match.group("phrase").split())[:_MAX_PHRASE_CHARS].rstrip()
    if not phrase:
        return None
    return (
        f"This count is anchored on '{phrase}'. That event is the reference point: "
        "the item it concerns is not one of the items to count."
    )


_COUNT_QUESTION = re.compile(
    r"\bhow\s+many\s+times\b|\bhow\s+often\b|\bnumber\s+of\s+times\b|\bhow\s+many\b",
    re.IGNORECASE,
)


COUNT_UNAVAILABLE_PREFIX = "No counted total came back for this question"


def count_unavailable_hint(query: str | None, *, has_counted_total: bool) -> str | None:
    """Return a note when ``query`` asks for a count and recall returned no current total.

    ``has_counted_total`` is True when the note does not apply: recall carried a current-value
    verdict (counted or stated), or it never consults counted Views for this call. The note keeps
    a client from presenting raw mentions as a total; it does not claim no total exists.
    """
    if has_counted_total or not query or not _COUNT_QUESTION.search(query):
        return None
    return (
        f"{COUNT_UNAVAILABLE_PREFIX}; the memories below are individual "
        "mentions, not a total. Counts are built in the background (every few minutes) from "
        "things the user said, so a recent mention may not be counted yet."
    )
