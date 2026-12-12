"""Since-operator reasoning and the state-start guard.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import re
from menhir.infrastructure.anchored_time_core import (
    _log,
    CUES,
    _REL,
    _LEAD,
    _SINCE,
    _EVER_SINCE,
    _PERFECT,
    _STARTED,
    _RUNS_TO_NOW,
    _FROM_NOW,
    _COORD,
    _SUBORDINATE,
    _SIDE_CLAUSE,
    _AND,
    _TRAIL_CUT,
    _SUBJECT,
    _MAX_OCCURRENCES,
    _SINCE_CLAUSE,
    DATED_BASES,
    GUARD_ERROR,
)
from menhir.infrastructure.anchored_time_clause import (
    _words,
    _content,
    _sentence,
    _clause_start_and_text,
)
from menhir.infrastructure.anchored_time_prompt import _frames

def _fold(text: str) -> str:
    """Lower case and straight apostrophes, one character per character (positions stay valid)."""
    return "".join("'" if c == "\u2019" else (c.lower() if len(c.lower()) == 1 else c) for c in text)


def _since_operator(turn_low: str, pos: int, expr: str, basis) -> tuple[str, int]:
    """The "since" that relates the item to its time and where it starts, else ("", -1): "since"
    plus a time ("since February 20th", "since then"), or an event-anchored "since X". An explicit
    or speech-relative time inside a "since" clause ("Since I moved to Denver in May") dates the
    clause's own event."""
    lo = max(0, pos - 12)
    m = re.search(r"\b(?:ever\s+)?since\s*$", turn_low[lo:pos])
    if m:
        op, at = m.group(0), lo + m.start()
    else:
        m = _SINCE.match(expr)
        if not m:
            return "", -1
        op, at = m.group(0), pos
        ever = re.search(r"\bever\s+$", turn_low[max(0, pos - 30):pos])
        k = pos - len(ever.group(0)) if ever else 0
        if ever and not (k and turn_low[k - 1].isalnum()) and not _EVER_SINCE.search(op):
            op, at = "ever " + op, k
    if _SINCE_CLAUSE.match(expr) and basis != "event_anchored":
        return "", -1
    return op, at


def _since_main_clause(turn: str, low: str, at: int, pos: int, n: int) -> tuple[str, bool]:
    """The one clause the "since" clause attaches to (the expression blanked), and whether its verb
    is a perfect right after its subject. A leading since-clause ("since" opens its comma clause,
    after at most "so"/"and"/"but") runs to the next comma, and the main clause is the first clause
    after it that is not a side clause (", as I've said"), up to a coordinator. A trailing "since"
    ("I've been using it every morning since then") attaches to the last non-subordinate comma
    clause before it, from its last coordinator or subordinator. Anything else, including a perfect
    after other words ("I think I've told you"), is not seen: a missed write at worst."""
    s0, e0 = _sentence(turn, pos)
    sent = low[s0:pos] + " " * n + low[pos + n:e0]
    a = min(max(0, at - s0), len(sent))
    opened = max(sent.rfind(",", 0, a), sent.rfind(";", 0, a)) + 1
    span = (0, 0)
    if all(w in _LEAD for w in _words(sent[opened:a])):  # leading since-clause
        comma = sent.find(",", a)
        after = [m for m in re.finditer(r"[^,]+", sent[comma + 1:] if comma >= 0 else "") if m.group().strip()]
        main = [m for m in after if not _SIDE_CLAUSE.match(m.group())][:1]
        if main:
            cut = _AND.search(main[0].group())
            span = (comma + 1 + main[0].start(), comma + 1 + (main[0].start() + cut.start() if cut else main[0].end()))
    else:
        before = [m for m in re.finditer(r"[^,;]+", sent[:a])
                  if m.group().strip() and not _SUBORDINATE.match(m.group())][-1:]
        if before:
            s, e = before[0].span()
            span = (max([m.end() for m in _TRAIL_CUT.finditer(sent, s, e)], default=s), e)
    # A perfect counts only inside that clause, read with the text that really follows it (the
    # since clause blanked as before), so "I have tired, sore legs" is not cut to "have tired".
    comma = sent.find(",", a)
    while comma >= 0 and re.match(rf"\s*{_REL}\b", sent[comma + 1:]):  # ", which had run long,"
        comma = sent.find(",", comma + 1)
    end = comma + 1 if comma >= 0 else len(sent)
    rest = sent[:a] + " " * (end - a) + sent[end:]
    perfect = any(span[0] <= m.start() and m.end() <= span[1] and _SUBJECT.fullmatch(rest, span[0], m.start())
                  for m in _PERFECT.finditer(rest))
    return rest[span[0]:span[1]], perfect


def _segment(turn: str, low: str, pos: int, n: int) -> tuple[int, int]:
    """The expression's coordinate clause; a fronted time ("Three weeks ago, I started ...")
    takes the clause after it."""
    s0, e0 = _sentence(turn, pos)
    cuts = sorted({s0, e0} | {m.end() for m in _COORD.finditer(low, s0, e0)})
    a = max(c for c in cuts if c <= pos)
    b = min([c for c in cuts if c >= pos + n] or [e0])
    opened = s0 + max([m.end() for m in re.finditer(r",|\s[-\u2013\u2014]+\s", low[s0:pos])], default=0)
    if b < e0 and not _content(low[opened:pos]) and not _content(low[a:b], exclude=_content(low[pos:pos + n])):
        b = min([c for c in cuts if c > b] or [e0])
    return a, b


def _occurrences(low: str, expr: str) -> list[int]:
    """Start of every whole-word occurrence ("2/15" not inside "12/15"), else of every substring."""
    pattern = ((r"(?<!\w)" if expr[:1].isalnum() else "") + re.escape(expr)
               + (r"(?!\w)" if expr[-1:].isalnum() else ""))
    found = [m.start() for m in re.finditer(pattern, low)]
    if not found:
        pos = low.find(expr)
        while pos >= 0:
            found.append(pos)
            pos = low.find(expr, pos + 1)
    return found


def _start_reason(turn: str, low: str, pos: int, expr: str, it: dict, fact: str) -> str | None:
    n = len(expr)
    since, at = _since_operator(low, pos, expr, it.get("basis"))
    if since:  # "ever since" is always temporal
        main, perfect = _since_main_clause(turn, low, at, pos, n)
        if not (_EVER_SINCE.search(since) or perfect):
            return "causal_since"
        if not _content(fact, exclude=_content(expr)) & _content(main):
            return "state_start"  # it dates the clause it attaches to, which is not this fact
    elif it.get("kind") != "state":
        return None
    elif not (CUES["duration"].search(expr) or (_RUNS_TO_NOW.search(expr) and not _FROM_NOW.search(expr))):
        _, c_text = _clause_start_and_text(turn, pos)
        a, b = _segment(turn, low, pos, n)
        if not _content(c_text, exclude=_content(expr)):  # the clause is only the time
            c_text = turn[a:b]
        # The start word must be in the same coordinate clause that ties the time to the fact.
        if not (_STARTED.search(expr) or (_STARTED.search(c_text) and _STARTED.search(low[a:b]))):
            return "state_start"
        about_fact = _content(fact, exclude=_content(expr)) & _content(low[a:b])
        if not about_fact:  # "I started fixing the fence ... and the goats are safe"; "it all started"
            return "state_start"
    return None


def _item_start_reason(turn: str, low: str, rank: dict, i: int, it: dict, facts: list[str]) -> str | None:
    raw = it.get("expression")
    expr = _fold(raw.strip().strip('"')) if isinstance(raw, str) else ""
    basis = it.get("basis")
    if not expr or not isinstance(basis, str) or basis not in DATED_BASES or not (0 <= i < len(facts)):
        return None
    reason, where = None, _occurrences(low, expr)
    if len(where) > _MAX_OCCURRENCES:  # bounded work; any "since" use drops, else a state is unplaced
        sinced = any(_since_operator(low, p, expr, it.get("basis"))[0] for p in where)
        reason = "causal_since" if sinced else ("state_start" if it.get("kind") == "state" else None)
        where = []
    for pos in where:
        found = _start_reason(turn, low, pos, expr, it, facts[i])
        reason = max(reason, found, key=rank.get)
    return reason


def state_start_guard(turn: str, facts: list[str], items: dict[int, dict]) -> list[int]:
    """Mutates items: marks times that do not date the fact's own start. Returns marked indices.

    "since" is temporal with "ever since" or a perfect right after the subject of the clause it
    attaches to ("I've been focusing ... since"); with any other ("Since I started on 2/15, I'm
    hoping ...") it means "because", so the item is dropped like a clause-guard drop (guard
    "causal_since"), for every kind. A temporal "since" dates only that clause: when the clause
    shares no word with the fact, the item gets guard "state_start".

    A state's ``valid_at`` is when it began, so a time on a state dates it only when the text says
    it marks the start: temporal "since", a duration running up to now, or start/begin in the
    expression's own coordinate clause that shares a word with the fact ("it all started" alone
    is not enough). Otherwise the time belongs to a co-mentioned event ("fixed the
    fence three weeks ago" for "the goats are safe"); the item keeps its basis, so facts anchored
    on it still place, and gets guard "state_start", which plan_overlay never writes. A repeated
    expression is judged at every occurrence, the strictest wins; past ``_MAX_OCCURRENCES`` it is
    dropped if any occurrence follows "since", else a state is not written. Items whose expression
    is not in the turn are left alone.
    """
    low = _fold(turn)
    rank = {None: 0, "state_start": 1, "causal_since": 2}
    dropped = []
    for i, it in items.items():
        try:
            reason = _item_start_reason(turn, low, rank, i, it, facts)
        except Exception as exc:  # a coding bug: this item becomes planning_error, nothing is recorded for it
            _log.warning("anchored_time: state_start_guard item %d failed (%s) at %s", i, type(exc).__name__,
                         _frames(exc))
            items[i] = {**it, "basis": "none", "offset": None, "calendar": None, "date": None,
                        "anchor": None, "guard": GUARD_ERROR}
            continue
        if reason == "causal_since":
            items[i] = {**it, "basis": "none", "offset": None, "calendar": None, "date": None,
                        "anchor": None, "guard": reason}
        elif reason:
            items[i] = {**it, "guard": reason}
        if reason:
            dropped.append(i)
    return sorted(dropped)
