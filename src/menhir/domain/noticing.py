"""Pure domain types and identifier normalization for Menhir's noticing layer.

No I/O, no SQLite, no Neo4j, no runtime imports. Every text token that enters
an ``Observation`` or ``Notice`` passes through :func:`normalize_token` or
:func:`normalize_endpoint` so derived records remain non-content for erasure
and safe to paste into public issues.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from urllib.parse import urlparse


class ValueKind(str, Enum):
    NUMBER = "number"
    OUTCOME = "outcome"
    CATEGORY = "category"
    OCCURRENCE = "occurrence"


class Outcome(str, Enum):
    OK = "ok"
    FAIL = "fail"
    RETRY = "retry"


#: Maximum length of a normalized identifier token.
MAX_TOKEN_LEN = 64

#: Reject obvious URLs, paths, or whitespace-laden prose before normalization.
_FORBIDDEN_RAW_RE = re.compile(r"(?:://|[/\\]|[\x00-\x1f\x7f])")

#: UUIDs (canonical 8-4-4-4-12 hex form).
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)

#: Collapse whitespace and hyphens to underscores.
_SEP_RE = re.compile(r"[\s-]+")

#: Purely numeric segments of 4+ digits bounded by non-alphanumerics (preserving dotted versions
#: like 3.13 / 24.04 and short numeric segments like http_429 or gpt_5_mini).
_DIGITS_SEG_RE = re.compile(r"(?<![a-z0-9.])[0-9]{4,}(?![a-z0-9.])")

#: Dotted IPv4 literals and hostname-shaped tokens are rejected (they identify machines).
_IPV4_RE = re.compile(r"^[0-9]{1,3}(?:\.[0-9]{1,3}){3}$")
_HOSTNAME_RE = re.compile(r"^(?:[a-z0-9_-]+\.)+[a-z]{2,}$")

#: Hex-like segments of >=8 hex chars that contain at least one digit (or >=16 hex chars).
_HEX_SEG_RE = re.compile(r"(?<![a-z0-9])(?:(?=[0-9a-f]*[0-9])[0-9a-f]{8,}|[0-9a-f]{16,})(?![a-z0-9])")

#: Strict final identifier shape (mirrors telemetry non-content token conventions).
_IDENTIFIER_SHAPE = re.compile(r"^[a-z0-9_.#]{1,64}$")

#: Known provider host hints -> short public-safe labels.
_KNOWN_ENDPOINT_LABELS: tuple[tuple[str, str], ...] = (
    ("api.openai.com", "openai"),
    ("openai.azure.com", "azure_openai"),
    ("api.anthropic.com", "anthropic"),
    ("generativelanguage.googleapis.com", "google"),
    ("api.deepseek.com", "deepseek"),
    ("openrouter.ai", "openrouter"),
    ("localhost", "local"),
    ("127.0.0.1", "local"),
    ("::1", "local"),
)


def normalize_token(raw: str | None) -> str | None:
    """Normalize a raw label into a strict, non-content identifier token.

    Returns ``None`` if ``raw`` is empty, looks like a URL or filesystem path,
    contains control characters, is a dotted IPv4 literal or hostname, or does
    not match the strict identifier shape after normalization.

    Digit-only segments of 1-3 digits are preserved (``http_429`` differs from
    ``http_500``); longer digit runs, hex runs, and UUIDs collapse to ``#``.
    Tokens longer than ``MAX_TOKEN_LEN`` are shortened with a hash suffix so
    distinct long values stay distinct.
    """
    if raw is None or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if _FORBIDDEN_RAW_RE.search(stripped):
        return None

    lowered = stripped.lower()
    lowered = _UUID_RE.sub("#", lowered)
    lowered = _SEP_RE.sub("_", lowered)
    lowered = _HEX_SEG_RE.sub("#", lowered)
    lowered = _DIGITS_SEG_RE.sub("#", lowered)
    lowered = re.sub(r"_+", "_", lowered).strip("_")
    if not lowered:
        return None
    if _IPV4_RE.fullmatch(lowered) or _HOSTNAME_RE.fullmatch(lowered):
        return None
    if len(lowered) > MAX_TOKEN_LEN:
        digest = hashlib.sha256(lowered.encode("utf-8")).hexdigest()[:8]
        lowered = f"{lowered[: MAX_TOKEN_LEN - 9].rstrip('_')}_{digest}"
    if not lowered or not _IDENTIFIER_SHAPE.fullmatch(lowered):
        return None
    return lowered


def normalize_endpoint(raw: str | None) -> str:
    """Map an endpoint URL or hostname to a short, public-safe provider label.

    Never returns a raw hostname or URL. Unknown hosts are hashed to ``ep_<8hex>``.
    """
    if raw is None or not isinstance(raw, str) or not raw.strip():
        return "default"
    text = raw.strip().lower()
    try:
        parsed = urlparse(text if "://" in text else f"https://{text}")
        host = (parsed.hostname or "").strip().lower()
    except ValueError:
        host = ""
    if not host:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
        return f"ep_{digest}"
    for suffix, label in _KNOWN_ENDPOINT_LABELS:
        if host == suffix or host.endswith("." + suffix):
            return label
    digest = hashlib.sha256(host.encode("utf-8")).hexdigest()[:8]
    return f"ep_{digest}"


def ensure_utc(dt: datetime) -> datetime:
    """Return an aware UTC ``datetime``."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_timestamp(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 or SQLite ``YYYY-MM-DD HH:MM:SS`` timestamp to aware UTC."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        return ensure_utc(parsed)
    except (ValueError, OverflowError):
        return None


def make_notice_id(
    *,
    namespace: str,
    subject: str,
    signal: str,
    detector: str,
    alert_key: str,
    onset_at: datetime,
) -> str:
    """Deterministic 16-hex-char notice id bucketed to the UTC onset hour."""
    onset_bucket = ensure_utc(onset_at).strftime("%Y-%m-%dT%H")
    payload = f"{namespace}|{subject}|{signal}|{detector}|{alert_key}|{onset_bucket}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Observation:
    """One normalized observation from any telemetry or event source."""

    subject: str
    signal: str
    kind: ValueKind
    value: float | Outcome | str | None
    at: datetime
    namespace: str = "_deployment"
    context: Mapping[str, str] = field(default_factory=dict)
    evidence_ref: tuple[str, str] = ("unknown", "0")


@dataclass(frozen=True)
class Notice:
    """One surprise or state-transition notice emitted by the noticing engine."""

    notice_id: str
    kind: str  # novel | shift_up | shift_down | rate_up | stopped | repeat | adapted | cleared
    subject: str
    signal: str
    namespace: str
    detector: str
    onset_at: datetime
    noticed_at: datetime
    observed: dict[str, Any]
    expected: dict[str, Any]
    evidence: list[tuple[str, str]]
    after_event: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "kind": self.kind,
            "subject": self.subject,
            "signal": self.signal,
            "namespace": self.namespace,
            "detector": self.detector,
            "onset_at": ensure_utc(self.onset_at).isoformat(),
            "noticed_at": ensure_utc(self.noticed_at).isoformat(),
            "observed": dict(self.observed),
            "expected": dict(self.expected),
            "evidence": [list(ref) for ref in self.evidence],
            "after_event": self.after_event,
        }
