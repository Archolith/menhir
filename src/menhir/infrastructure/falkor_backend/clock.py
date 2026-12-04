"""Self-contained UTC clock/cutoff helpers for FalkorDBLite ISO-8601 instant storage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from menhir.infrastructure.falkor import encode_instant


def falkor_now() -> str:
    """Return the current UTC instant encoded as a canonical FalkorDBLite string."""
    return encode_instant(datetime.now(UTC))


def falkor_cutoff(*, seconds: float = 0.0, hours: float = 0.0, days: float = 0.0) -> str:
    """Return ``now - delta`` encoded as a canonical FalkorDBLite instant string."""
    total_seconds = float(seconds) + float(hours) * 3600.0 + float(days) * 86400.0
    return encode_instant(datetime.now(UTC) - timedelta(seconds=total_seconds))


def falkor_future(*, seconds: float = 0.0, hours: float = 0.0, days: float = 0.0) -> str:
    """Return ``now + delta`` encoded as a canonical FalkorDBLite instant string."""
    total_seconds = float(seconds) + float(hours) * 3600.0 + float(days) * 86400.0
    return encode_instant(datetime.now(UTC) + timedelta(seconds=total_seconds))
