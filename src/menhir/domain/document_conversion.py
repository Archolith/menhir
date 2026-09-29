"""Pure immutable conversion lineage values for derived document representations.

Foundation slice for the conversion contract: frozen dataclasses and pure
validators only, standard library dependencies. No I/O, no converter execution,
no persistence, no randomness, no current time. A :class:`ConversionRendition`
is an explicitly supplied conversion receipt whose integrity can be checked
against explicitly supplied bytes; it is not evidence of converter truth, of
installation, or of independently acquired derived bytes. Converted inputs
remain refused by :func:`menhir.domain.document_representation.verify_native_quote`
until lineage integration lands.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from menhir.domain.document_source import (
    HASH_ALGORITHM,
    source_identity,
)
from menhir.domain.namespace import namespace_group_id_error, normalize_namespace

__all__ = [
    "CONVERSION_SCHEMA_VERSION",
    "CONVERSION_RENDITION_IDENTITY_VERSION",
    "ConversionRendition",
    "VerifiedConversionRendition",
    "conversion_rendition_identity",
    "conversion_rendition_bytes",
    "conversion_rendition_from_bytes",
]

CONVERSION_SCHEMA_VERSION = 1
CONVERSION_RENDITION_IDENTITY_VERSION = "conversion-rendition-v1"

_FIDELITY_MODES: frozenset[str] = frozenset({"complete", "partial", "unknown"})

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
    return text


def _require_sha256(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not _SHA256_HEX.fullmatch(text):
        raise ValueError(f"{name} must be a lowercase 64-hex sha256 digest")
    return text


def _require_utc_instant(name: str, value: object) -> str:
    text = _require_str(name, value)
    if "T" not in text:
        raise ValueError(f"{name} must be a UTC instant containing 'T', not a date-only value")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{name} is not a parseable ISO-8601 instant: {error}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    if parsed.utcoffset().total_seconds() != 0:
        raise ValueError(f"{name} must be UTC (zero offset), no timezone guessing")
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text or text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_str_tuple(name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple")
    for index, item in enumerate(value):
        _require_nonblank(f"{name}[{index}]", item)
    return value


def _validate_converter_pair(
    converter_id: object,
    converter_version: object,
) -> tuple[str | None, str | None]:
    if (converter_id is None) != (converter_version is None):
        raise ValueError(
            "converter_id and converter_version must be both present or both absent; "
            "an unknown converter is represented by both being None, never by a fabricated default"
        )
    if converter_id is None:
        return None, None
    return _require_nonblank("converter_id", converter_id), _require_nonblank(
        "converter_version", converter_version
    )


def conversion_rendition_identity(
    *,
    namespace: str,
    source_id: str,
    source_digest: str,
    derived_digest: str,
    converter_id: str | None,
    converter_version: str | None,
    converter_settings_digest: str,
    converted_at: str,
    output_media_type: str,
    fidelity: str,
    omissions: tuple[str, ...],
    warnings: tuple[str, ...],
) -> str:
    """Deterministic tagged identity over every semantic rendition field.

    All identity inputs are explicit keyword arguments;
    ``converter_id`` and ``converter_version`` must be paired (both set or both
    ``None``). No hidden time or randomness enters the identity.
    """
    checked_namespace = _require_namespace("namespace", namespace)
    checked_source_id = _require_nonblank("source_id", source_id)
    checked_source = _require_sha256("source_digest", source_digest)
    checked_derived = _require_sha256("derived_digest", derived_digest)
    checked_converter_id, checked_converter_version = _validate_converter_pair(
        converter_id, converter_version
    )
    checked_settings = _require_sha256("converter_settings_digest", converter_settings_digest)
    checked_at = _require_utc_instant("converted_at", converted_at)
    checked_media = _require_nonblank("output_media_type", output_media_type)
    checked_fidelity = _require_nonblank("fidelity", fidelity)
    if checked_fidelity not in _FIDELITY_MODES:
        raise ValueError(f"fidelity {checked_fidelity!r} not in {sorted(_FIDELITY_MODES)}")
    checked_omissions = _require_str_tuple("omissions", omissions)
    checked_warnings = _require_str_tuple("warnings", warnings)
    if checked_source_id != source_identity(checked_namespace, checked_source):
        raise ValueError("source_id must equal source_identity(namespace, source_digest)")
    if checked_fidelity == "complete" and checked_omissions:
        raise ValueError("complete fidelity forbids omissions")
    if checked_fidelity == "partial" and not checked_omissions and not checked_warnings:
        raise ValueError("partial fidelity requires explicit omissions or warnings")
    payload: dict[str, Any] = {
        "identity_version": CONVERSION_RENDITION_IDENTITY_VERSION,
        "hash_algorithm": HASH_ALGORITHM,
        "namespace": normalize_namespace(checked_namespace),
        "source_id": checked_source_id,
        "source_digest": checked_source,
        "derived_digest": checked_derived,
        "converter_id": checked_converter_id,
        "converter_version": checked_converter_version,
        "converter_settings_digest": checked_settings,
        "converted_at": checked_at,
        "output_media_type": checked_media,
        "fidelity": checked_fidelity,
        "omissions": list(checked_omissions),
        "warnings": list(checked_warnings),
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConversionRendition:
    """One explicit original-to-derived conversion edge with its declared lineage.

    This is a *declared* receipt, not proof that the converter ran correctly or
    that the derived bytes were independently acquired. Unknown converters are
    represented by ``converter_id`` and ``converter_version`` both ``None``;
    such a pending rendition can exist but cannot be verified.
    """

    namespace: str
    source_id: str
    source_digest: str
    derived_digest: str
    converter_id: str | None
    converter_version: str | None
    converter_settings_digest: str
    converted_at: str
    output_media_type: str
    fidelity: str
    omissions: tuple[str, ...]
    warnings: tuple[str, ...]
    rendition_id: str

    def __post_init__(self) -> None:
        _require_namespace("namespace", self.namespace)
        _require_nonblank("source_id", self.source_id)
        _require_sha256("source_digest", self.source_digest)
        _require_sha256("derived_digest", self.derived_digest)
        _validate_converter_pair(self.converter_id, self.converter_version)
        _require_sha256("converter_settings_digest", self.converter_settings_digest)
        _require_utc_instant("converted_at", self.converted_at)
        _require_nonblank("output_media_type", self.output_media_type)
        fidelity = _require_nonblank("fidelity", self.fidelity)
        if fidelity not in _FIDELITY_MODES:
            raise ValueError(f"fidelity {fidelity!r} not in {sorted(_FIDELITY_MODES)}")
        _require_str_tuple("omissions", self.omissions)
        _require_str_tuple("warnings", self.warnings)
        if fidelity == "complete" and self.omissions:
            raise ValueError("complete fidelity forbids omissions")
        if fidelity == "partial" and not self.omissions and not self.warnings:
            raise ValueError("partial fidelity requires explicit omissions or warnings")
        _require_nonblank("rendition_id", self.rendition_id)
        expected_source_id = source_identity(self.namespace, self.source_digest)
        if self.source_id != expected_source_id:
            raise ValueError("source_id must equal source_identity(namespace, source_digest)")
        expected_rendition_id = conversion_rendition_identity(
            namespace=self.namespace,
            source_id=self.source_id,
            source_digest=self.source_digest,
            derived_digest=self.derived_digest,
            converter_id=self.converter_id,
            converter_version=self.converter_version,
            converter_settings_digest=self.converter_settings_digest,
            converted_at=self.converted_at,
            output_media_type=self.output_media_type,
            fidelity=self.fidelity,
            omissions=self.omissions,
            warnings=self.warnings,
        )
        if self.rendition_id != expected_rendition_id:
            raise ValueError("rendition_id must equal conversion_rendition_identity(...)")

    @property
    def pending_converter(self) -> bool:
        """True when no converter identity was declared (both fields ``None``)."""
        return self.converter_id is None and self.converter_version is None

    @property
    def complete_record_eligible(self) -> bool:
        """Conservative eligibility for a complete record; never implies source authority."""
        return (not self.pending_converter and self.fidelity == "complete"
                and not self.omissions and not self.warnings)


def _rendition_to_value(rendition: ConversionRendition) -> dict[str, Any]:
    return {
        "conversion_schema_version": CONVERSION_SCHEMA_VERSION,
        "namespace": rendition.namespace,
        "source_id": rendition.source_id,
        "source_digest": rendition.source_digest,
        "derived_digest": rendition.derived_digest,
        "converter_id": rendition.converter_id,
        "converter_version": rendition.converter_version,
        "converter_settings_digest": rendition.converter_settings_digest,
        "converted_at": rendition.converted_at,
        "output_media_type": rendition.output_media_type,
        "fidelity": rendition.fidelity,
        "omissions": list(rendition.omissions),
        "warnings": list(rendition.warnings),
        "rendition_id": rendition.rendition_id,
    }


def conversion_rendition_bytes(rendition: ConversionRendition) -> bytes:
    """Canonical compact UTF-8 JSON of the rendition, sort_keys and ensure_ascii=False."""
    if not isinstance(rendition, ConversionRendition):
        raise ValueError("rendition must be a ConversionRendition")
    text = json.dumps(
        _rendition_to_value(rendition),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return text.encode("utf-8")


_RENDITION_KEYS = frozenset({
    "conversion_schema_version",
    "namespace",
    "source_id",
    "source_digest",
    "derived_digest",
    "converter_id",
    "converter_version",
    "converter_settings_digest",
    "converted_at",
    "output_media_type",
    "fidelity",
    "omissions",
    "warnings",
    "rendition_id",
})


def _no_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _exact_keys(name: str, value: object, expected: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    keys = frozenset(value)
    if keys != expected:
        raise ValueError(f"{name} keys must be exactly {sorted(expected)}")
    return value


def _str_list(name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a JSON array")
    return tuple(_require_str(f"{name}[{index}]", item) for index, item in enumerate(value))


def conversion_rendition_from_bytes(data: bytes) -> ConversionRendition:
    """Strictly decode canonical rendition bytes; refuse duplicates and unknown shapes."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("data must be bytes")
    try:
        value = json.loads(bytes(data).decode("utf-8"), object_pairs_hook=_no_duplicate_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"data is not valid UTF-8 JSON: {error}") from error
    mapping = _exact_keys("rendition", value, _RENDITION_KEYS)
    version = mapping["conversion_schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("conversion_schema_version must be an int")
    if version != CONVERSION_SCHEMA_VERSION:
        raise ValueError(f"unknown conversion_schema_version {version!r}")
    converter_id = mapping["converter_id"]
    if converter_id is not None and not isinstance(converter_id, str):
        raise ValueError("converter_id must be a string or null")
    converter_version = mapping["converter_version"]
    if converter_version is not None and not isinstance(converter_version, str):
        raise ValueError("converter_version must be a string or null")
    return ConversionRendition(
        namespace=_require_str("namespace", mapping["namespace"]),
        source_id=_require_str("source_id", mapping["source_id"]),
        source_digest=_require_str("source_digest", mapping["source_digest"]),
        derived_digest=_require_str("derived_digest", mapping["derived_digest"]),
        converter_id=converter_id,
        converter_version=converter_version,
        converter_settings_digest=_require_str(
            "converter_settings_digest", mapping["converter_settings_digest"]
        ),
        converted_at=_require_str("converted_at", mapping["converted_at"]),
        output_media_type=_require_str("output_media_type", mapping["output_media_type"]),
        fidelity=_require_str("fidelity", mapping["fidelity"]),
        omissions=_str_list("omissions", mapping["omissions"]),
        warnings=_str_list("warnings", mapping["warnings"]),
        rendition_id=_require_str("rendition_id", mapping["rendition_id"]),
    )


@dataclass(frozen=True)
class VerifiedConversionRendition:
    """A rendition whose explicitly supplied source and derived bytes both hash-match.

    This verifies the integrity of the supplied receipt and bytes only: it does
    not attest converter truth, installation, or independent acquisition of the
    derived bytes. Renditions with an unknown (pending) converter are refused.
    """

    rendition: ConversionRendition
    source_bytes: bytes
    derived_bytes: bytes

    def __post_init__(self) -> None:
        if not isinstance(self.rendition, ConversionRendition):
            raise ValueError("rendition must be a ConversionRendition")
        if not isinstance(self.source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes")
        if not isinstance(self.derived_bytes, (bytes, bytearray)):
            raise ValueError("derived_bytes must be bytes")
        source_bytes = bytes(self.source_bytes)
        derived_bytes = bytes(self.derived_bytes)
        if self.rendition.pending_converter:
            raise ValueError(
                "a rendition with no converter identity cannot be verified; "
                "it remains a pending conversion record"
            )
        if hashlib.sha256(source_bytes).hexdigest() != self.rendition.source_digest:
            raise ValueError("source_bytes do not match the rendition source_digest")
        if hashlib.sha256(derived_bytes).hexdigest() != self.rendition.derived_digest:
            raise ValueError("derived_bytes do not match the rendition derived_digest")
        object.__setattr__(self, "source_bytes", source_bytes)
        object.__setattr__(self, "derived_bytes", derived_bytes)
