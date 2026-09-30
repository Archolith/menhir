"""Immutable named document collections over existing sources.

Pure value objects for named collections inside each namespace: a
:class:`DocumentCollection` is an ordered set of source ids addressed by a
deterministic identity over ``(namespace, name)``, so one collection name can
never collide across namespaces and one source can belong to several
collections. No persistence, no mutation, no automatic timestamps: ``created_at``
is an explicit UTC instant supplied by the caller and preserved verbatim.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from menhir.domain.document_time import TimeValue
from menhir.domain.namespace import namespace_group_id_error, normalize_namespace

__all__ = [
    "COLLECTION_IDENTITY_VERSION",
    "DocumentCollection",
    "collection_identity",
]

COLLECTION_IDENTITY_VERSION = "document-collection-v1"

_MAX_NAME_CHARS = 256
_CREATED_AT_BASIS = "collection_created_at"


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
    return text


def _require_collection_name(name: str, value: object) -> str:
    """Collection names are non-blank, at most 256 characters, preserved verbatim."""
    text = _require_nonblank(name, value)
    if len(text) > _MAX_NAME_CHARS:
        raise ValueError(f"{name} must be at most {_MAX_NAME_CHARS} characters")
    return text


def _require_int(name: str, value: object, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_tuple(name: str, value: object) -> tuple:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple")
    return value


def _require_utc_instant(name: str, value: object) -> str:
    """Explicit UTC instant validated through the shared TimeValue grammar."""
    text = _require_str(name, value)
    try:
        TimeValue(kind="instant", instant=text, basis=_CREATED_AT_BASIS)
    except ValueError as error:
        raise ValueError(f"{name} is not an explicit UTC instant: {error}") from error
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text or text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_source_ids(name: str, value: object) -> tuple[str, ...]:
    """Members are non-blank unique strings in exact sorted order; no hex shape rules."""
    members = _require_tuple(name, value)
    seen: set[str] = set()
    previous: str | None = None
    for index, member in enumerate(members):
        checked = _require_nonblank(f"{name}[{index}]", member)
        if checked in seen:
            raise ValueError(f"{name} contains duplicate source_id {checked!r}")
        if previous is not None and checked < previous:
            raise ValueError(f"{name} must be in exact sorted order")
        seen.add(checked)
        previous = checked
    return members


def _canonical_json(parts: list[str]) -> str:
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def collection_identity(namespace: str, name: str) -> str:
    """Deterministic identity for ``(namespace, collection name)``. No random or time-based IDs."""
    checked_namespace = _require_namespace("namespace", namespace)
    checked_name = _require_collection_name("name", name)
    payload = _canonical_json([
        COLLECTION_IDENTITY_VERSION,
        normalize_namespace(checked_namespace),
        checked_name,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DocumentCollection:
    """A named, immutable-by-construction set of source ids inside one namespace."""

    collection_id: str
    namespace: str
    name: str
    source_ids: tuple[str, ...]
    created_at: str
    revision: int

    def __post_init__(self) -> None:
        _require_namespace("namespace", self.namespace)
        _require_collection_name("name", self.name)
        expected_id = collection_identity(self.namespace, self.name)
        _require_nonblank("collection_id", self.collection_id)
        if self.collection_id != expected_id:
            raise ValueError("collection_id must equal collection_identity(namespace, name)")
        _require_source_ids("source_ids", self.source_ids)
        _require_utc_instant("created_at", self.created_at)
        _require_int("revision", self.revision, minimum=1)
