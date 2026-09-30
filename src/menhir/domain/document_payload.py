"""Pure deep-frozen JSON payload helpers and the bounded payload schema registry.

Payloads flowing through the document pipeline are JSON-shaped mappings that must be
safe to share across boundaries without defensive copying at every consumer. This module
freezes such mappings deeply (``MappingProxyType`` for nested mappings, tuples for
sequences), provides a deterministic canonical byte encoding, and decodes canonical
bytes back into a frozen mapping.

Refusal contract (ValueError unless noted): anything outside JSON ``str``/``bool``/
``int``/``float`` (finite only)/``None`` is refused, including ``Decimal``, ``bytes``,
sets, custom objects, and non-string mapping keys. Cycles and nesting deeper than
``MAX_PAYLOAD_DEPTH`` are refused. Strings are never silently Unicode-normalized.

This module is a pure domain internal; the public reexport surface lives in
``menhir.extensions`` (``PayloadSchema`` and ``PayloadSchemaRegistry`` only).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping

__all__ = [
    "MAX_CANONICAL_PAYLOAD_BYTES",
    "MAX_PAYLOAD_DEPTH",
    "PayloadSchema",
    "PayloadSchemaRegistry",
    "canonical_payload_bytes",
    "freeze_payload",
    "payload_from_bytes",
]

#: Maximum nesting depth (root mapping is depth 0) accepted by the payload helpers.
MAX_PAYLOAD_DEPTH = 32

#: Maximum size in bytes of the canonical encoding of a payload.
MAX_CANONICAL_PAYLOAD_BYTES = 1024 * 1024

_SEMVER_PATTERN = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)

def _freeze(value: Any, depth: int, active: set[int]) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError("payload floats must be finite (NaN/infinity refused)")
        return value
    if depth > MAX_PAYLOAD_DEPTH:
        raise ValueError(
            f"payload nesting exceeds MAX_PAYLOAD_DEPTH ({MAX_PAYLOAD_DEPTH})"
        )
    if isinstance(value, Mapping):
        if id(value) in active:
            raise ValueError("payload contains a reference cycle")
        active.add(id(value))
        try:
            frozen_items = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise TypeError("payload mapping keys must be strings")
                frozen_items[key] = _freeze(item, depth + 1, active)
        finally:
            active.discard(id(value))
        return MappingProxyType(frozen_items)
    if isinstance(value, (list, tuple)):
        if id(value) in active:
            raise ValueError("payload contains a reference cycle")
        active.add(id(value))
        try:
            return tuple(_freeze(item, depth + 1, active) for item in value)
        finally:
            active.discard(id(value))
    raise TypeError(
        f"payload value of type {type(value).__name__!r} is not JSON-shaped; only "
        "str, bool, int, finite float, None, mappings, and list/tuple sequences are "
        "accepted"
    )


def freeze_payload(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a deep, defensively-copied frozen view of a JSON-shaped mapping.

    Nested mappings become ``MappingProxyType`` instances and sequences become tuples.
    The input is never mutated or retained. Cycles, excessive depth, non-finite floats,
    and non-JSON values are refused (see module docstring).
    """
    if not isinstance(mapping, Mapping):
        raise TypeError("freeze_payload requires a Mapping")
    frozen = _freeze(mapping, 0, set())
    assert isinstance(frozen, Mapping)
    _encode_frozen(frozen)
    return frozen


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _encode_frozen(frozen: Mapping[str, Any]) -> bytes:
    try:
        encoded = json.dumps(_thaw(frozen), sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError as error:
        raise ValueError(f"payload is not canonically encodable: {error}") from error
    if len(encoded) > MAX_CANONICAL_PAYLOAD_BYTES:
        raise ValueError("canonical payload exceeds MAX_CANONICAL_PAYLOAD_BYTES")
    return encoded


def canonical_payload_bytes(mapping: Mapping[str, Any]) -> bytes:
    """Encode validated JSON to sorted compact UTF-8 without Unicode normalization."""
    if not isinstance(mapping, Mapping):
        raise TypeError("canonical_payload_bytes requires a Mapping")
    return _encode_frozen(_freeze(mapping, 0, set()))


def _reject_constant(name: str) -> Any:
    raise ValueError(f"payload literal {name!r} is not valid (NaN/infinity refused)")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"payload contains duplicate key {key!r}")
        result[key] = value
    return result


def payload_from_bytes(data: bytes) -> Mapping[str, Any]:
    """Decode strict UTF-8 canonical JSON bytes into a deep-frozen mapping.

    Surrounding whitespace on the root document is permitted. Duplicate keys,
    NaN/Infinity literals, non-JSON values, and non-mapping root documents are refused.
    The returned mapping is deep-frozen exactly as ``freeze_payload`` would return it.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("payload_from_bytes requires bytes")
    if len(data) > MAX_CANONICAL_PAYLOAD_BYTES:
        raise ValueError("payload bytes exceed MAX_CANONICAL_PAYLOAD_BYTES")
    try:
        text = bytes(data).decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError(f"payload bytes are not valid UTF-8: {error}") from error
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (ValueError, RecursionError) as error:
        raise ValueError(f"payload bytes are not valid canonical JSON: {error}") from error
    if not isinstance(parsed, Mapping):
        raise ValueError("payload document must have a JSON object at the root")
    return freeze_payload(parsed)


@dataclass(frozen=True)
class PayloadSchema:
    """A named, versioned payload validator contributed by an extension.

    ``kind`` identifies the payload vocabulary, ``version`` is a strict numeric semver
    ``major.minor.patch`` (no leading zeros, no prerelease/build suffixes in this v1
    bounded registry), and ``validate`` is a trusted callable invoked with a frozen
    mapping. It must return ``None`` (rejecting via exception); it may not transform or
    replace the payload.
    """

    kind: str
    version: str
    validate: Callable[[Mapping[str, Any]], None]

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("PayloadSchema.kind must be a non-blank string")
        if not isinstance(self.version, str) or not _SEMVER_PATTERN.fullmatch(self.version):
            raise ValueError(
                "PayloadSchema.version must be strict numeric semver "
                "major.minor.patch with no leading zeros and no prerelease"
            )
        if not callable(self.validate):
            raise TypeError("PayloadSchema.validate must be callable")


@dataclass(frozen=True)
class PayloadSchemaRegistry:
    """Immutable instance-local snapshot of trusted payload schema definitions."""

    schemas: tuple[PayloadSchema, ...]
    _index: Mapping[tuple[str, str], PayloadSchema] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        snapshot = tuple(self.schemas)
        index: dict[tuple[str, str], PayloadSchema] = {}
        for schema in snapshot:
            if not isinstance(schema, PayloadSchema):
                raise TypeError("PayloadSchemaRegistry entries must be PayloadSchema values")
            key = (schema.kind, schema.version)
            if key in index:
                raise ValueError(f"duplicate payload schema for kind {schema.kind!r} version {schema.version!r}")
            index[key] = schema
        object.__setattr__(self, "schemas", snapshot)
        object.__setattr__(self, "_index", MappingProxyType(index))

    def get(self, kind: str, version: str) -> PayloadSchema | None:
        """Return the registered schema for ``(kind, version)``, or None."""
        return self._index.get((kind, version))

    def validate(self, kind: str, version: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """Freeze ``payload`` and run the schema's trusted validator on the frozen copy.

        Returns the frozen mapping. Unknown ``(kind, version)`` pairs are refused, and a
        validator returning anything other than ``None`` is refused: validators reject
        via exceptions and may not transform or replace the payload.
        """
        schema = self._index.get((kind, version))
        if schema is None:
            raise ValueError(
                f"no payload schema registered for kind {kind!r} version {version!r}"
            )
        frozen = freeze_payload(payload)
        result = schema.validate(frozen)
        if result is not None:
            raise ValueError(
                f"payload schema {kind!r}/{version!r} validator must return None; "
                "transformed or replaced payloads are refused"
            )
        return frozen
