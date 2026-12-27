"""Reading written types, shared by the polyglot Tree-sitter languages.

Part of menhir.infrastructure.polyglot_treesitter.
"""

from __future__ import annotations

from collections.abc import Iterator

# Types that have no method of a class in the repository, so `A | string` still names `A`.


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


