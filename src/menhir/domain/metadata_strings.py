"""Normalize snapshot metadata without splitting scalar text into characters."""

from __future__ import annotations


def metadata_strings(value: object) -> tuple[str, ...]:
    """Return nonblank strings from common snapshot containers or a single string."""
    if isinstance(value, str):
        value = (value,)
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())
