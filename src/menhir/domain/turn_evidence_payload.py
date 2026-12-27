"""Shared input limits and storage preparation for turn evidence (#1780, #1782)."""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from menhir.domain.secret_scrub import ensure_scrubbed

# Match the user-statement write budget. Storage keeps a prefix, identity uses the full turn.
MAX_CAPTURE_CHARS = 48_000
MAX_STORED_CHARS = 8_000
MAX_METADATA_BYTES = 16 * 1024
MAX_LABEL_CHARS = 512
MAX_PATH_CHARS = 4096
MAX_REASONS = 64

_Label = Annotated[str, Field(max_length=MAX_LABEL_CHARS)]
_Path = Annotated[str, Field(max_length=MAX_PATH_CHARS)]


def _encode(value: object) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        size = len(encoded.encode("utf-8"))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError("Turn metadata must be valid UTF-8 JSON") from None
    if size > MAX_METADATA_BYTES:
        raise ValueError(f"Turn metadata exceeds {MAX_METADATA_BYTES} UTF-8 bytes")
    return encoded


def _clean(value: str, limit: int) -> str:
    cleaned = str(ensure_scrubbed(value))
    if len(cleaned) > limit:
        raise ValueError(f"Scrubbed turn field exceeds {limit} characters")
    return cleaned


def _check_identity(value: str | None) -> None:
    if value is not None and ensure_scrubbed(value) != value:
        raise ValueError("Turn identifiers and metadata keys cannot contain credentials")


def _scrub(value: object, key: str | None = None) -> object:
    # Never run a replacement across JSON syntax. A partial credential could consume
    # closing quotes or siblings, and redacting two keys to one marker loses a value.
    if isinstance(value, dict):
        result = {}
        for name, item in value.items():
            if not isinstance(name, str):
                raise ValueError("Turn metadata requires string keys")
            _check_identity(name)
            result[name] = _scrub(item, name)
        return result
    if isinstance(value, list):
        return [_scrub(item, key) for item in value]
    if isinstance(value, str):
        clean = str(ensure_scrubbed(value))
        # Keyword detection also needs the containing key (e.g. a password field).
        if key and clean:
            pair = json.dumps({key: clean}, ensure_ascii=False)
            if ensure_scrubbed(pair) != pair:
                return "[REDACTED:Secret Keyword]"
        return clean
    if value is None or type(value) in (int, float, bool):
        return value
    raise ValueError("Turn metadata requires JSON values")


class TurnEvidencePayload(BaseModel):
    """Validate before dispatch and again at the graph boundary for direct callers."""

    model_config = ConfigDict(hide_input_in_errors=True, strict=True)

    text: str = Field(json_schema_extra={"maxLength": MAX_CAPTURE_CHARS})
    role: _Label = "user"
    declarant: _Label | None = None
    session_id: _Label | None = None
    occurred_at: _Label | None = None
    namespace: _Label | None = None
    source_kind: _Label = "unknown"
    source_id: _Path | None = None
    source_client: _Label | None = None
    hook_version: _Label | None = None
    cwd: _Path | None = None
    transcript_path: _Path | None = None
    triage_reason: list[_Label] | None = Field(default=None, max_length=MAX_REASONS)
    triage_version: _Label | None = None
    metadata: dict[str, Any] | None = None
    turn_key: _Label | None = None
    prompt_id: _Label | None = None

    @field_validator("text")
    @classmethod
    def check_text(cls, value: str) -> str:
        # Pydantic's native max_length needs UTF-8. Historical Python callers can
        # supply lone surrogates that derive_turn_key encodes with errors="replace".
        if len(value) > MAX_CAPTURE_CHARS:
            raise ValueError(f"Turn text exceeds {MAX_CAPTURE_CHARS} characters")
        return value

    @field_validator("metadata")
    @classmethod
    def check_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        _encode(value or {})
        return value

    @model_validator(mode="after")
    def check_source_id(self) -> TurnEvidencePayload:
        # All four producers fall back to the transcript path without a session ID.
        if self.source_id and len(self.source_id) > MAX_LABEL_CHARS and self.source_id != self.transcript_path:
            raise ValueError("Long source_id must match transcript_path")
        return self

    def storage_provenance(self) -> dict[str, Any]:
        for identity in (self.session_id, self.namespace, self.prompt_id, self.source_kind,
                         self.declarant, self.role, self.turn_key, self.occurred_at):
            _check_identity(identity)
        try:
            metadata = _scrub(self.metadata or {})
        except RecursionError:
            raise ValueError("Turn metadata is nested too deeply") from None
        result = {"metadata_json": _encode(metadata),
                  "triage_reason": [_clean(reason, MAX_LABEL_CHARS) for reason in self.triage_reason or []]}
        for name in ("source_id", "source_client", "hook_version", "cwd", "transcript_path", "triage_version"):
            value = getattr(self, name)
            path = name in ("cwd", "transcript_path") or (name == "source_id" and value == self.transcript_path)
            result[name] = None if value is None else _clean(value, MAX_PATH_CHARS if path else MAX_LABEL_CHARS)
        return result
