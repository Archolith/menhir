"""Shared time helpers and cursor cypher for the turn-evidence builders.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from menhir.infrastructure.falkor import encode_instant

def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _norm_instant(value: str | None) -> str | None:
    dt = _parse_iso(value)
    return encode_instant(dt) if dt is not None else value


def _epoch_millis(value: Any) -> int | None:
    if value is None:
        return None
    dt = _parse_iso(str(value))
    if dt is None:
        return None
    return int(round(dt.timestamp() * 1000))


def advance_keys_cypher_falkor(carry: str = "") -> str:
    """FalkorDBLite equivalent of ``turn_evidence_repository.advance_keys_cypher``."""
    keep = f"{carry}, " if carry else ""
    return f"""
    WITH {keep}w, $cursor_at AS pos
    WITH {keep}w, pos, (w.cursor_at IS NULL OR w.perceiver_version IS NULL
                  OR w.perceiver_version <> $pv OR pos > toString(w.cursor_at)
                  OR (pos = w.cursor_at AND $cu > coalesce(w.cursor_uuid, ''))) AS forward
    SET w.cursor_at = CASE WHEN forward THEN pos ELSE w.cursor_at END,
        w.cursor_uuid = CASE WHEN forward THEN $cu ELSE w.cursor_uuid END,
        w.perceiver_version = $pv, w.last_run_at = $at
"""
