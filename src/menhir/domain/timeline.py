"""Domain models for `recall_timeline`: on-demand time navigation over memories.

Phase A of .agent/plans/menhir-recall-timeline-plan.md. Pure data + cursor codec;
all graph access lives in the service and query layers. Timeline order is RECORDED
time (episode `valid_at`) per the owner ruling in the plan.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.zoneinfo import get_zonefile_instance

#: Cursor direction keys. "after" pages forward (ascending), "before" pages backward.
CURSOR_DIRECTIONS = ("after", "before")

# A terminal Neo4j zone annotation may qualify either an offset or a local time.
_ZONE_SUFFIX = re.compile(r"([^\[\]]+)\[([A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*)\]")


def _timeline_zone(name: str) -> tzinfo:
    if name in {"UTC", "Etc/UTC", "GMT", "Z"}:
        return UTC
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        # Windows often has no system IANA database. Use dateutil's bundled list,
        # not gettz(), which also accepts arbitrary paths and POSIX specifications.
        zone = get_zonefile_instance().get(name)
        if zone is None:
            raise ValueError("unknown timeline time zone") from None
        return zone


def _zoned_timeline_instant(bare: str, zone_name: str) -> datetime:
    parsed = datetime.fromisoformat(bare.replace("Z", "+00:00"))
    zone = _timeline_zone(zone_name)
    if parsed.tzinfo is None:
        instant = parsed.replace(tzinfo=zone).astimezone(UTC)
        # A skipped local time has no UTC instant. Resolve it consistently rather
        # than depending on how the platform's timezone provider shifts the gap.
        if instant.astimezone(zone).replace(tzinfo=None) != parsed:
            raise ValueError("timeline local time does not exist in its zone")
        return instant
    instant = parsed.astimezone(UTC)
    if instant.astimezone(zone).utcoffset() != parsed.utcoffset():
        raise ValueError("timeline offset and zone disagree")
    return instant


def timeline_instant(name: str, text: str) -> datetime:
    """Validate a timeline boundary and return its UTC comparison instant.

    Preserve the original text for Neo4j's total-order keys, including submicrosecond
    precision and its legitimate zone suffix. Falkor keys use UTC microsecond strings.
    """
    try:
        suffix = _ZONE_SUFFIX.fullmatch(text)
        if suffix is not None:
            bare, zone_name = suffix.groups()
            return _zoned_timeline_instant(bare, zone_name)
        if "[" in text or "]" in text:
            raise ValueError("malformed timeline time zone")
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid ISO instant") from exc


@dataclass(frozen=True)
class TimelineFact:
    """One RELATES_TO fact attached to a timeline episode (world-time basis)."""

    fact: str
    valid_at: str | None
    invalid_at: str | None
    expired_at: str | None
    time_basis: str = "world"


@dataclass(frozen=True)
class TimelineEntry:
    """One episode in a timeline page, in ascending recorded-time order."""

    uuid: str
    recorded_at: str
    created_at: str | None
    session_id: str | None
    source: str | None
    headline: str
    content: str | None
    facts: tuple[TimelineFact, ...]
    is_anchor: bool
    retired: bool = False


@dataclass(frozen=True)
class TypedHistoryEntry:
    """One page entry of a typed (scalar or event) history View."""

    valid_at: str
    value: Any
    operation: str | None
    time_basis: str | None
    quote: str | None
    episode_uuid: str | None


@dataclass(frozen=True)
class TypedHistory:
    """One typed-history View paged beside a subject timeline."""

    kind: str
    view_uuid: str
    label: str
    total: int
    offset: int
    entries: tuple[TypedHistoryEntry, ...]
    prev_offset: int | None
    next_offset: int | None


@dataclass(frozen=True)
class TimelineResult:
    """The `recall_timeline` result: one page of a thread plus typed histories."""

    thread: str
    subject_uuid: str | None
    subject_name: str | None
    entries: tuple[TimelineEntry, ...]
    prev_cursor: str | None
    next_cursor: str | None
    histories: tuple[TypedHistory, ...]
    note: str | None
    time_basis: str = "recorded"


def encode_cursor(
    key: tuple[str, str | None, str],
    direction: str,
    namespace_key: str,
    subject_uuid: str | None,
    *,
    window_from: str | None = None,
    window_to: str | None = None,
) -> str:
    """Encode an order key + paging direction as a tenant/thread-bound opaque cursor.

    `key` is `(valid_at_iso, created_at_iso, uuid)`; `created_at_iso` may be None (the
    epoch coalesce of the total order). The cursor embeds the namespace key and subject
    uuid so `decode_cursor` can refuse cursors that cross tenants or threads. Optional
    window bounds preserve the requested range across pages.
    """
    if direction not in CURSOR_DIRECTIONS:
        raise ValueError(f"cursor direction must be one of {CURSOR_DIRECTIONS}, got {direction!r}")
    valid_at, created_at, uuid = key
    payload = {
        "v": str(valid_at),
        "c": None if created_at is None else str(created_at),
        "u": str(uuid),
        "d": direction,
        "ns": namespace_key,
        "s": subject_uuid or "",
    }
    if window_from is not None:
        payload["wf"] = str(window_from)
    if window_to is not None:
        payload["wt"] = str(window_to)
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor_key(payload: dict[str, Any]) -> tuple[str, str | None, str]:
    valid_at, created_at, uuid = payload["v"], payload["c"], payload["u"]
    if not isinstance(valid_at, str) or (created_at is not None and not isinstance(created_at, str)):
        raise ValueError("cursor order timestamps must be strings")
    if not isinstance(uuid, str) or not uuid.strip():
        raise ValueError("cursor must contain a non-empty row key")
    timeline_instant("cursor valid_at", valid_at)
    if created_at is not None:
        timeline_instant("cursor created_at", created_at)
    return valid_at, created_at, uuid


def decode_cursor_with_window(
    token: str,
    *,
    namespace_key: str,
    subject_uuid: str | None,
) -> tuple[tuple[str, str | None, str], str, str | None, str | None]:
    """Decode a cursor token and validate its format, tenant and thread.

    Returns `((valid_at, created_at, uuid), direction, window_from, window_to)`. Window
    bounds are `None` for old unbounded tokens. Raises `ValueError` on bad base64/JSON,
    missing keys, an unknown direction, non-string window bounds, or an `ns`/`s`
    mismatch -- a cursor must never cross tenants or threads.
    """
    if not token or not isinstance(token, str):
        raise ValueError("cursor must be a non-empty token")
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("cursor is not a valid timeline cursor") from exc
    if not isinstance(payload, dict):
        raise ValueError("cursor is not a valid timeline cursor")
    required = ("v", "c", "u", "d", "ns", "s")
    if any(field not in payload for field in required):
        raise ValueError("cursor is missing required keys")
    if payload["d"] not in CURSOR_DIRECTIONS:
        raise ValueError(f"cursor direction must be one of {CURSOR_DIRECTIONS}")
    if payload["ns"] != namespace_key:
        raise ValueError("cursor does not belong to this namespace")
    if payload["s"] != (subject_uuid or ""):
        raise ValueError("cursor does not belong to this thread")
    window_from = payload.get("wf")
    if window_from is not None and not isinstance(window_from, str):
        raise ValueError("cursor window_from must be a string")
    window_to = payload.get("wt")
    if window_to is not None and not isinstance(window_to, str):
        raise ValueError("cursor window_to must be a string")
    return (
        _decode_cursor_key(payload),
        str(payload["d"]),
        window_from,
        window_to,
    )


def decode_cursor(
    token: str,
    *,
    namespace_key: str,
    subject_uuid: str | None,
) -> tuple[tuple[str, str | None, str], str]:
    """Decode a cursor token and validate its format, tenant and thread.

    Returns `((valid_at, created_at, uuid), direction)`. Kept as the two-value contract;
    use `decode_cursor_with_window` when the optional window bounds are also needed.
    """
    key, direction, _window_from, _window_to = decode_cursor_with_window(
        token, namespace_key=namespace_key, subject_uuid=subject_uuid
    )
    return key, direction
