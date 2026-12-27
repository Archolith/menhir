"""Row helpers shared by backend reads for live-node and reserved-episode lookups."""

from __future__ import annotations

from collections.abc import Mapping

#: Maximum uuids bound per live-node lookup. Keeps the ``$uuids`` list bounded.
LIVE_NODE_UUID_CHUNK_SIZE = 1000


def collected_uuids(rows: list[dict[str, object]] | None) -> set[str]:
    """Values returned by the live-node lookup, dropping blanks and duplicates."""
    found: set[str] = set()
    for row in rows or []:
        raw = row.get("uuids")
        values = raw if isinstance(raw, (list, tuple, set, frozenset)) else [raw]
        for value in values:
            if value is None:
                continue
            text = str(value).strip()
            if text:
                found.add(text)
    return found


def strict_collected_uuids(rows: list[dict[str, object]] | None) -> set[str]:
    """Like ``collected_uuids``, but a missing, zero-row or non-list result raises.

    Callers use the answer to decide whether history may be irreversibly blanked, so an empty
    set has to mean the aggregate answered with one empty collection, never a failed read.
    """
    if rows is None:
        raise RuntimeError("aggregate uuid query returned no result")
    if not isinstance(rows, (list, tuple)):
        raise TypeError(f"aggregate uuid query returned {type(rows).__name__}, not rows")
    if len(rows) != 1:
        raise RuntimeError(
            f"aggregate uuid query returned {len(rows)} rows; expected exactly one"
        )
    row = rows[0]
    if not isinstance(row, Mapping) or "uuids" not in row:
        raise RuntimeError("aggregate uuid row is missing the 'uuids' column")
    raw = row["uuids"]
    if not isinstance(raw, (list, tuple, set, frozenset)):
        raise TypeError(
            f"aggregate uuid column is not a list collection: {type(raw).__name__}"
        )
    found: set[str] = set()
    for value in raw:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            found.add(text)
    return found


def strict_oldest_value(rows: list[dict[str, object]] | None) -> str | None:
    """The single aggregate ``oldest`` value; None only for one row holding a null."""
    if rows is None:
        raise RuntimeError("oldest created_at query returned no result")
    if not isinstance(rows, (list, tuple)):
        raise TypeError(f"oldest created_at query returned {type(rows).__name__}, not rows")
    if len(rows) != 1:
        raise RuntimeError(
            f"oldest created_at query returned {len(rows)} rows; expected exactly one"
        )
    row = rows[0]
    if not isinstance(row, Mapping) or "oldest" not in row:
        raise RuntimeError("oldest created_at row is missing the 'oldest' column")
    value = row["oldest"]
    return None if value is None else str(value)


def reserved_episode_uuids(rows: list[dict[str, object]] | None) -> list[str]:
    """Reserved episode values returned by the namespace lookup, dropping blanks and duplicates."""
    found: dict[str, None] = {}
    for row in rows or []:
        value = row.get("uuid")
        if value is None:
            continue
        text = str(value).strip()
        if text:
            found[text] = None
    return list(found)
