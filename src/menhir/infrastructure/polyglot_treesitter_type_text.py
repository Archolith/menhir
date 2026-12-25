"""Splitting written types, shared by the polyglot Tree-sitter languages.

Part of menhir.infrastructure.polyglot_treesitter.
"""

from __future__ import annotations


def split_top_level(text: str, separator: str) -> list[str]:
    """*text* split at *separator* outside every bracket; an arrow's `>` closes nothing."""
    parts: list[str] = []
    start = depth = 0
    for index, char in enumerate(text):
        if char in "<([{":
            depth += 1
        elif char in ")]}" or (char == ">" and text[index - 1 : index] not in ("-", "=")):
            depth -= 1
        elif char == separator and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    return [*parts, text[start:].strip()]
