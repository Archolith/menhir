"""Shared datetime coercion helpers for the MCP formatters.

Part of menhir.mcp.formatters; re-exported by that facade.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from menhir.domain.temporal import parse_iso8601

logger = logging.getLogger("menhir.mcp.formatters")


def _coerce_iso(value: object | None) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    rendered = str(value).strip()
    return rendered or None


def _parse_graph_datetime(value: object | None) -> datetime | None:
    iso_value = _coerce_iso(value)
    if not iso_value:
        return None
    parsed = parse_iso8601(iso_value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
