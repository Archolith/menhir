"""Typed results for memory ingestion."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum


class IngestStatus(str, Enum):
    """Stable status values for the ingestion pipeline."""

    QUEUED = "queued"
    INGESTED = "ingested"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class IngestResult:
    """Lean v1 ingestion result returned by the ingest service."""

    episode_id: str
    status: IngestStatus
    nodes_touched: int
    edges_touched: int
    idempotent_replay: bool = False
    processing_state: str | None = None
    #: Why a FAILED result failed, for the caller (#669). A short class of cause plus the
    #: exception type, never the exception text: that can echo the memory's content.
    error: str | None = None
    #: Caller guidance when the write was accepted but immediate scheduling was unavailable.
    warning: str | None = None


@dataclass(frozen=True)
class CopySource:
    """Where an episode's text was copied from, when it is not fresh caller text.

    The episode is written only while no erase has touched ``source_uuids`` or the namespace since
    ``erasure_epoch`` was read.
    """

    erasure_epoch: int
    source_uuids: tuple[str, ...]


#: Message of `IdempotencyKeyConflict`; over HTTP the backend returns it as a plain 400 ValueError,
#: so MCP tools recognize the conflict by this text in both modes.
IDEMPOTENCY_CONFLICT_MESSAGE = "idempotency_key was already used with a different request"


class IdempotencyKeyConflict(ValueError):
    """An idempotency key was reused with different request content."""


#: Maximum length for a normalized idempotency key, shared by the domain, intake, and MCP layers.
IDEMPOTENCY_KEY_MAX_CHARS = 256


def normalize_idempotency_key(key: str | None) -> str | None:
    """Return the stripped key, ``None`` when blank, or raise ``ValueError`` over the limit.

    Pure: no MCP or transport concerns here, so REST, MCP, and direct intake all normalize
    identically.
    """

    normalized = (key or "").strip() or None
    if normalized is not None and len(normalized) > IDEMPOTENCY_KEY_MAX_CHARS:
        raise ValueError(
            f"idempotency_key must be at most {IDEMPOTENCY_KEY_MAX_CHARS} characters."
        )
    return normalized


#: `:Episodic.extraction_mode` for an episode stored and embedded but never extracted (no
#: Graphiti extraction, no evidence projection). Set at creation; absent means normal extraction.
EXTRACTION_MODE_STORE_ONLY = "store_only"


_INGEST_KEY_PREFIX = b"menhir-episode-ingest-key-v1\x00"


def episode_ingest_key(idempotency_key: str, namespace: str) -> str:
    """Namespace-scoped digest of a client idempotency key (pass normalize_namespace(ns))."""

    material = (
        _INGEST_KEY_PREFIX
        + namespace.encode("utf-8")
        + b"\x00"
        + idempotency_key.encode("utf-8")
    )
    return hashlib.sha256(material).hexdigest()


def episode_request_digest(
    *,
    content: str,
    diff: str | None,
    source: str,
    flagged: bool,
    bootstrap_scope: str | None,
    occurred_at: object,
    role: str | None,
    turn_evidence_uuid: str | None,
    user_statement: str | None,
    store_only: bool = False,
    preference_json: str | None = None,
) -> str:
    """sha256 hex of the caller-supplied submit fields (canonical JSON).

    Session and user are left out: the route mints a fresh session when the caller names none,
    so including them would turn every honest retry into a conflict.
    """

    payload = {
        "content": content,
        "diff": diff,
        "source": source,
        "flagged": flagged,
        "bootstrap_scope": bootstrap_scope,
        "occurred_at": str(occurred_at) if occurred_at is not None else None,
        "role": role,
        "turn_evidence_uuid": turn_evidence_uuid,
        "user_statement": user_statement,
    }
    if store_only:
        # Only when set, so digests already stored for normal submits keep matching their replays.
        payload["store_only"] = True
    if preference_json is not None:
        payload["preference"] = preference_json
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_constraint_violation(exc: BaseException) -> bool:
    """Neo4j uniqueness-constraint failure (same test as project_identity_binding)."""

    return "ConstraintValidationFailed" in str(getattr(exc, "code", "") or "") or (
        "already exists with label" in str(exc)
    )
