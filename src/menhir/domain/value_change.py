"""A value some returned text states, and the value the same thing has had since (#1672).

The label says what changed and when. It never says that the text is wrong or out of date: the link
between a text and a stored value can hit a sentence about something else, and "user's employer: Acme
on 1 Jan 2026, later Globex on 1 Feb" stays true beside any sentence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

__all__ = [
    "MAX_LABELLED_CHANGES", "PUNCTUATION_RE", "ValueChange", "as_value_change", "compared_words",
    "states_different_value",
]

#: Changes labelled in one recall, the ones closest to the question.
MAX_LABELLED_CHANGES = 3
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _spoken(date: str, *, year: bool = True) -> str:
    """ "2026-01-05 09:30" as "5 Jan 2026 09:30": about half the tokens of the stored form."""
    day, _, time = date.partition(" ")
    try:
        y, m, d = day.split("-")
        words = [str(int(d)), _MONTHS[int(m) - 1], *([y] if year else []), *([time] if time else [])]
    except (ValueError, IndexError):
        return date
    return " ".join(words)


@dataclass(frozen=True)
class ValueChange:
    """One stored value that changed: whose and what, the old value and the current one."""

    subject: str  # "user"
    name: str  # "rare coins owned"
    old_value: str
    old_date: str  # "2026-01-01", with "HH:MM" (UTC) when both fall on one day
    new_value: str
    new_date: str
    # 1 = the change closest to the question among those labelled in this recall.
    rank: int = 1
    # Which non-blank lines of the memory's content state the old value, counted from 0.
    lines: tuple[int, ...] = ()

    @property
    def label(self) -> str:
        new_date = _spoken(self.new_date, year=self.new_date[:4] != self.old_date[:4])
        return (
            f"{self.subject}'s {self.name}: {self.old_value} on {_spoken(self.old_date)}, "
            f"later {self.new_value} on {new_date}")

    @property
    def short_label(self) -> str:
        """Beside a single fact, or a change the reader has already seen in full. It names the thing,
        because the fact can say more than the one that changed."""
        whose = "" if self.subject.lower() in ("user", "the user", "i", "me", "myself") else f"{self.subject}'s "
        return f"{whose}{self.name}: later {self.new_value}"

    def mark(self, *, named: bool) -> str:
        """Set after a text that repeats a change the reader has already seen in full. ``named``: the text
        can have more than one, so say which."""
        return self.short_label if named else f"later {self.new_value}"


def as_value_change(change: ValueChange | Mapping[str, object]) -> ValueChange:
    """The change itself, also after it crossed the wire as a plain mapping."""
    if isinstance(change, ValueChange):
        return change
    return ValueChange(**{  # type: ignore[arg-type]
        key: str(change.get(key) or "") for key in ("subject", "name", "old_value", "old_date", "new_value", "new_date")
    })


# A mark that belongs to a number stays: "1.5" is not "15", "-5" is not "5", "5%" is not "5".
PUNCTUATION_RE = re.compile(
    r"(?!(?<!\w)[-+$\u20ac\u00a3]{1,2}\d|(?<=\d)%)(?:(?<!\d)[^\w\s]|[^\w\s](?!\d))")
_FILLER_WORDS = frozenset({"a", "an", "the", "that", "also"})
_NEGATIONS = frozenset({
    "no", "not", "never", "none", "without", "cannot", "cant", "wont", "dont", "doesnt", "didnt",
    "isnt", "arent", "wasnt", "werent", "hasnt", "havent", "shouldnt", "mustnt",
})
# Only endings with one possible singular: "caches" loses its "s", not its "es".
_PLURALS = (
    (re.compile(r"^([a-z]+[b-df-hj-np-tv-z])ies$"), r"\1y"),
    (re.compile(r"^([a-z]+(?:x|sh|ss|tch|nch))es$"), r"\1"),
    (re.compile(r"^([a-z]{2,}[a-rt-z])s$"), r"\1"),
)


def _singular(word: str) -> str:
    for pattern, singular in _PLURALS:
        if pattern.match(word):
            return pattern.sub(singular, word)
    return word


def compared_words(text: str) -> list[tuple[str, str]]:
    """Each word that carries meaning, as (form to compare, form as written)."""
    # The first word is capitalised whether or not it is a name. "host" and "hosts" are the
    # same word here; a capitalised name keeps its ending.
    words = [
        word if index else word.lower() for index, word in enumerate(PUNCTUATION_RE.sub("", text).split())]
    return [(_singular(word).lower(), word) for word in words if word.lower() not in _FILLER_WORDS]


def states_different_value(a: list[tuple[str, str]], b: list[tuple[str, str]]) -> bool:
    """True when two similar texts differ by more than wording (#1905, #1908).

    Words replaced or moved ("Tuesday" for "Thursday") count, and so does a number, negation or
    capitalised name that only one text has. Other words only one text has are extra detail.
    """
    shared = {key for key, _ in a} & {key for key, _ in b}
    only_a, only_b = ([word for key, word in side if key not in shared] for side in (a, b))
    if only_a and only_b:
        return True
    if any(
        word[0].isupper() or word.lower() in _NEGATIONS or any(char.isdigit() for char in word)
        for word in only_a + only_b
    ):
        return True
    # The same words in another order can swap two values: "from Austin to Denver".
    return [key for key, _ in a if key in shared] != [key for key, _ in b if key in shared]
