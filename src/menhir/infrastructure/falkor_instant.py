"""FalkorDB instant spelling, shared without importing the repository.

Instants use Graphiti's UTC ISO string representation, with Python microsecond precision. This is a
leaf module: it imports only the domain parser, so the erasure fence and the dialect can decode a
stored instant without pulling in ``falkor`` (which sits in an import cycle with the shared
repositories). ``falkor`` re-exports both names.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from menhir.domain.temporal import parse_iso8601

__all__ = ["decode_instant", "encode_instant"]


def decode_instant(value: datetime | str) -> datetime:
    """Decode an instant without discarding offset or sub-microsecond precision."""
    if not isinstance(value, (datetime, str)):
        raise TypeError("Falkor instant must be a datetime or ISO timestamp")
    if isinstance(value, str) and re.search(r"\.\d{7,}", value):
        raise ValueError("Falkor instant exceeds the shared microsecond precision")
    parsed = value if isinstance(value, datetime) else parse_iso8601(value)
    if parsed is None:
        raise ValueError("invalid Falkor instant")
    # Matches Graphiti ensure_utc and Menhir's existing naive-time convention.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def encode_instant(value: datetime | str) -> str:
    """Canonical UTC spelling shared with the pinned Graphiti Falkor driver."""
    return decode_instant(value).isoformat()
