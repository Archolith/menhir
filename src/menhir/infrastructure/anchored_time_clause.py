"""Clause tokenisation and the clause guard.

Part of menhir.infrastructure.anchored_time; re-exported by that facade.
"""

from __future__ import annotations

import bisect
import functools
import re
from menhir.infrastructure.anchored_time_core import _STOP, _TIME, _REL, _LEAD, _ABBR

def _stem(w: str) -> str:
    w = w.lower().strip("'")
    if w.endswith("'s"):
        w = w[:-2]
    for suf in ("ing", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9][a-z0-9']*", (text or "").lower())


def _content(text: str, exclude: set[str] = frozenset()) -> set[str]:
    return {_stem(w) for w in _words(text) if w not in _STOP and len(w) > 2 and _stem(w) not in exclude}


@functools.lru_cache(maxsize=16)
def _sentence_ends(turn: str) -> tuple[int, ...]:
    return tuple(m.end() for m in re.finditer(rf"{_ABBR}[.!?]+(?=\s|$)|[;\n]", turn))


def _sentence(turn: str, pos: int) -> tuple[int, int]:
    ends = _sentence_ends(turn)  # ascending; computed once per turn, not per lookup
    k = bisect.bisect_right(ends, pos)
    return (ends[k - 1] if k else 0), (ends[k] if k < len(ends) else len(turn))


def _clause_start_and_text(turn: str, pos: int) -> tuple[int, str]:
    """Absolute start of the expression's clause, and the clause text (with a relative clause's antecedent)."""
    s0, e0 = _sentence(turn, pos)
    sent = turn[s0:e0]
    cuts = sorted({0, len(sent)} | {m.end() for m in re.finditer(rf",|\s[-\u2013\u2014]+\s|\s(?={_REL}\b)", sent,
                                                                    flags=re.I)})
    segs = [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1) if sent[cuts[i]:cuts[i + 1]].strip()]
    rel = pos - s0
    k = max([i for i, (a, _) in enumerate(segs) if a <= rel], default=0)
    a, b = segs[k]
    text = sent[a:b]
    if k > 0 and re.match(rf"\s*{_REL}\b", text, flags=re.I):
        text = " ".join(_words(sent[segs[k - 1][0]:segs[k - 1][1]])[-4:]) + " " + text
    return s0 + a, text


def _sentence_initial(turn: str, pos: int) -> bool:
    s0, _ = _sentence(turn, pos)
    return all(w in _LEAD for w in _words(turn[s0:pos]))


def _norm(expr) -> str:
    return expr.strip().strip('"').lower() if isinstance(expr, str) else ""


def clause_guard(turn: str, facts: list[str], items: dict[int, dict]) -> list[int]:
    """Mutates items: drops a list-distributed time on earlier list members. Returns dropped indices."""
    low = turn.lower()
    groups: dict[int, list[int]] = {}
    span_end: dict[int, int] = {}
    for i, it in items.items():
        expr = _norm(it.get("expression"))
        if not expr or it.get("basis") in (None, "none") or not (0 <= i < len(facts)):
            continue
        pos = low.find(expr)
        if pos < 0:
            continue
        groups.setdefault(pos, []).append(i)
        span_end[pos] = max(span_end.get(pos, 0), pos + len(expr))
    dropped = []
    for pos, members in groups.items():
        if len(members) < 2 or _sentence_initial(turn, pos):
            continue
        expr_all = _content(turn[pos:span_end[pos]])
        anchor_words = expr_all - _TIME
        s0, e0 = _sentence(turn, pos)
        c_start, c_text = _clause_start_and_text(turn, pos)
        clause = _content(c_text, exclude=expr_all)
        forward = clause | _content(turn[c_start:e0], exclude=expr_all)
        before = _content(turn[s0:c_start])
        own = {i: _content(facts[i], exclude=expr_all) for i in members}
        dist = {i: own[i] - set().union(*(own[j] for j in members if j != i)) for i in members}
        if not any(dist[i] & clause for i in members):
            continue
        for i in members:
            if _norm(items[i].get("expression")) in facts[i].lower():
                continue
            if _content(facts[i]) & anchor_words:
                continue
            if dist[i] & forward or not (dist[i] & before):
                continue
            items[i] = {**items[i], "basis": "none", "offset": None, "calendar": None, "date": None,
                        "anchor": None, "guard": "clause"}
            dropped.append(i)
    return sorted(dropped)
