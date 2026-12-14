"""Turn evidence request limits and shared storage preparation for both graph backends."""

from __future__ import annotations

import json
from typing import Any

from menhir.domain.secret_scrub import ensure_scrubbed

MAX_TURN_CHARS = 8_000
MAX_LABEL_CHARS = 512
MAX_PATH_CHARS = 4096
MAX_REASONS = 64
MAX_METADATA_BYTES = 16 * 1024


def metadata_json(metadata: dict[str, Any] | None) -> str:
    """Measure the actual UTF-8 representation used by the graph writers."""
    try:
        encoded = json.dumps(metadata or {}, ensure_ascii=False, allow_nan=False)
        size = len(encoded.encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("Turn metadata must be valid JSON") from exc
    if size > MAX_METADATA_BYTES:
        raise ValueError(f"Turn metadata exceeds {MAX_METADATA_BYTES} UTF-8 bytes")
    return encoded


def _clean(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"Turn evidence field must be a string of at most {limit} characters")
    clean = str(ensure_scrubbed(value))
    if len(clean) > limit:
        raise ValueError(f"Scrubbed turn evidence field exceeds {limit} characters")
    return clean


def prepare_provenance(
    *, session_id: str | None, namespace: str | None, prompt_id: str | None,
    declarant: str, source_kind: str, source_id: str | None, source_client: str | None,
    hook_version: str | None, cwd: str | None, transcript_path: str | None,
    triage_reason: list[str] | None, triage_version: str | None, metadata: dict[str, Any] | None,
) -> dict[str, object]:
    """Preserve exact identity comparisons. Never collapse unrelated IDs onto a redaction marker."""
    for identity in (session_id, namespace, prompt_id, source_kind, declarant):
        if _clean(identity, MAX_LABEL_CHARS) != identity:
            raise ValueError("Turn evidence identifiers must not contain credentials")
    reasons = triage_reason or []
    if len(reasons) > MAX_REASONS:
        raise ValueError(f"Turn evidence accepts at most {MAX_REASONS} triage reasons")
    encoded = str(ensure_scrubbed(metadata_json(metadata)))
    if len(encoded.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValueError(f"Scrubbed turn metadata exceeds {MAX_METADATA_BYTES} UTF-8 bytes")
    return {
        "source_id": _clean(source_id, MAX_LABEL_CHARS),
        "source_client": _clean(source_client, MAX_LABEL_CHARS),
        "hook_version": _clean(hook_version, MAX_LABEL_CHARS),
        "cwd": _clean(cwd, MAX_PATH_CHARS),
        "transcript_path": _clean(transcript_path, MAX_PATH_CHARS),
        "triage_reason": [_clean(reason, MAX_LABEL_CHARS) for reason in reasons],
        "triage_version": _clean(triage_version, MAX_LABEL_CHARS),
        "metadata_json": encoded,
    }
