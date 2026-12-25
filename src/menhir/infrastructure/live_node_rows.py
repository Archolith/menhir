"""Row helpers shared by backend reads for live-node and reserved-episode lookups."""

from __future__ import annotations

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
