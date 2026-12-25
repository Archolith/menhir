"""Reading written types, shared by the polyglot Tree-sitter languages.

Part of menhir.infrastructure.polyglot_treesitter.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

_TS_NAME = re.compile(r"[A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*")
_TS_LITERAL = re.compile(r"'[^']*'|\"[^\"]*\"|-?\d[\w.]*")
# Types that have no method of a class in the repository, so `A | string` still names `A`.
_TS_VALUE_TYPES = frozenset(
    "null undefined string number boolean bigint symbol void never true false".split()
)


def _depths(text: str) -> Iterator[tuple[int, str, int]]:
    """`(index, char, bracket depth after it)`; an arrow's `>` closes nothing."""
    depth = 0
    for index, char in enumerate(text):
        if char in "<([{":
            depth += 1
        elif char in ")]}" or (char == ">" and text[index - 1 : index] not in ("-", "=")):
            depth -= 1
        yield index, char, depth


def split_top_level(text: str, separator: str) -> list[str]:
    """*text* split at *separator* outside every bracket."""
    parts: list[str] = []
    start = 0
    for index, char, depth in _depths(text):
        if char == separator and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    return [*parts, text[start:].strip()]


def is_one_group(text: str, opening: str) -> bool:
    """Whether *text* is one bracket pair that starts with *opening* and closes at its end."""
    if not text.startswith(opening):
        return False
    return next((index for index, _, depth in _depths(text) if depth == 0), -1) == len(text) - 1


def ts_class_name(written: str) -> str:
    """The one class a written TypeScript type names, else `""`.

    Only a plain or dotted name, with or without type arguments, names a class. Beside it a union may
    hold `null`, a primitive or a literal, and an intersection an object type.
    """
    names = {_ts_member_name(member) for member in _ts_union_members(written.strip())}
    return names.pop() if len(names) == 1 else ""


def _ts_union_members(text: str) -> Iterator[str]:
    """The members of a union that could be a class, parentheses removed."""
    for part in split_top_level(text, "|"):
        if is_one_group(part, "("):
            yield from _ts_union_members(part[1:-1].strip())
        elif part and part not in _TS_VALUE_TYPES and not _TS_LITERAL.fullmatch(part):
            yield part


def _ts_member_name(member: str) -> str:
    """The class a union member names; an intersection names the first of its classes."""
    parts = split_top_level(member, "&")
    names = [_ts_plain_name(part) for part in parts]
    if all(name or is_one_group(part, "{") for name, part in zip(names, parts)):
        return next((name for name in names if name), "")
    return ""


def _ts_plain_name(text: str) -> str:
    match = _TS_NAME.match(text)
    if match is None:
        return ""
    rest = text[match.end() :].strip()
    return "".join(match.group(0).split()) if not rest or is_one_group(rest, "<") else ""
