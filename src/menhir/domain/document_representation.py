"""Pure versioned representation values for parsed documents.

Foundation slice for the multiformat document contract: frozen dataclasses
and pure validators only, standard library dependencies. No I/O, no parsers,
no persistence, no randomness, no current time. The PDF bridge in
:func:`pdf_payload` reuses the existing :mod:`menhir.domain.document_source`
DTOs unchanged.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

from menhir.domain.document_source import (
    HASH_ALGORITHM,
    VerifiedRepresentation,
    source_identity,
)
from menhir.domain.namespace import namespace_group_id_error, normalize_namespace

__all__ = [
    "REPRESENTATION_SCHEMA_VERSION",
    "SourceLocator",
    "TextUnit",
    "UnitCoverage",
    "RepresentationPayload",
    "NativeRepresentation",
    "ParserAdapter",
    "representation_payload_bytes",
    "representation_payload_from_bytes",
    "representation_payload_digest",
    "native_representation_identity",
    "verify_native_quote",
    "pdf_payload",
]

REPRESENTATION_SCHEMA_VERSION = 2
NATIVE_REPRESENTATION_IDENTITY_VERSION = "native-representation-v2"

_UNIT_STATUSES: frozenset[str] = frozenset({"text", "ocr", "ocr_required", "failed"})
_CITABLE_UNIT_STATUSES: frozenset[str] = frozenset({"text", "ocr"})
_SUCCESSFUL_UNIT_STATUSES: frozenset[str] = frozenset({"text", "ocr"})

_PAYLOAD_STATUSES: frozenset[str] = frozenset({
    "ready",
    "partial",
    "ocr_required",
    "conversion_required",
    "unsupported_format",
    "failed",
})

_A1_CELL = re.compile(r"^[A-Z]+[1-9][0-9]*$")

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")

_PDF_PAGE_KEYS: dict[str, str] = {"page": "int_pos", "printed_label": "str_nonblank"}
_TEXT_RANGE_KEYS: dict[str, str] = {"line_start": "int_pos", "line_end": "int_pos"}
_HTML_BLOCK_KEYS: dict[str, str] = {"block_id": "str_nonblank", "dom_path": "str_nonblank"}
_TABLE_CELL_KEYS: dict[str, str] = {
    "table_id": "str_nonblank",
    "record": "int_pos",
    "column": "int_pos",
    "column_name": "str_any",
}
_SHEET_CELL_KEYS: dict[str, str] = {"sheet": "str_nonblank", "cell": "a1_cell"}
_IMAGE_REGION_KEYS: dict[str, str] = {
    "frame": "int_pos",
    "x": "int_nonneg",
    "y": "int_nonneg",
    "width": "int_pos",
    "height": "int_pos",
}

_LOCATOR_REQUIRED_KEYS: dict[str, frozenset[str]] = {
    "pdf_page": frozenset({"page"}),
    "text_range": frozenset({"line_start", "line_end"}),
    "html_block": frozenset({"block_id"}),
    "table_cell": frozenset({"table_id", "record", "column"}),
    "sheet_cell": frozenset({"sheet", "cell"}),
    "image_region": frozenset({"frame", "x", "y", "width", "height"}),
}

_LOCATOR_KEY_TYPES: dict[str, dict[str, str]] = {
    "pdf_page": _PDF_PAGE_KEYS,
    "text_range": _TEXT_RANGE_KEYS,
    "html_block": _HTML_BLOCK_KEYS,
    "table_cell": _TABLE_CELL_KEYS,
    "sheet_cell": _SHEET_CELL_KEYS,
    "image_region": _IMAGE_REGION_KEYS,
}


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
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


def _require_sha256(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not _SHA256_HEX.fullmatch(text):
        raise ValueError(f"{name} must be a lowercase 64-hex sha256 digest")
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text or text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_locator_value(name: str, value: object, value_kind: str) -> str | int:
    if value_kind == "int_pos":
        return _require_int(name, value, minimum=1)
    if value_kind == "int_nonneg":
        return _require_int(name, value, minimum=0)
    if value_kind == "str_nonblank":
        return _require_nonblank(name, value)
    if value_kind == "str_any":
        return _require_str(name, value)
    if value_kind == "a1_cell":
        text = _require_str(name, value)
        if not _A1_CELL.fullmatch(text):
            raise ValueError(f"{name} must be a single A1-style cell reference")
        return text
    raise ValueError(f"unknown locator value kind {value_kind!r}")


def _validate_coordinates(
    name: str,
    coordinates: tuple[tuple[str, Any], ...],
) -> tuple[tuple[str, str | int], ...]:
    _require_tuple(name, coordinates)
    checked: list[tuple[str, str | int]] = []
    previous_key: str | None = None
    for index, pair in enumerate(coordinates):
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError(f"{name}[{index}] must be a (key, value) tuple pair")
        key = _require_str(f"{name}[{index}] key", pair[0])
        if previous_key is not None:
            if key == previous_key:
                raise ValueError(f"{name} contains duplicate key {key!r}")
            if key < previous_key:
                raise ValueError(f"{name} keys must be sorted ascending by key")
        previous_key = key
        checked.append((key, pair[1]))
    return tuple(checked)


@dataclass(frozen=True)
class SourceLocator:
    """Where one text unit came from, with an exact per-kind coordinate contract."""

    kind: str
    coordinates: tuple[tuple[str, str | int], ...]

    def __post_init__(self) -> None:
        kind = _require_nonblank("kind", self.kind)
        if kind not in _LOCATOR_REQUIRED_KEYS:
            raise ValueError(f"unknown locator kind {kind!r}")
        checked = _validate_coordinates("coordinates", self.coordinates)
        allowed = _LOCATOR_KEY_TYPES[kind]
        required = _LOCATOR_REQUIRED_KEYS[kind]
        keys = frozenset(key for key, _ in checked)
        irrelevant = keys - frozenset(allowed)
        if irrelevant:
            raise ValueError(f"coordinates contain keys irrelevant for kind {kind!r}: {sorted(irrelevant)}")
        missing = required - keys
        if missing:
            raise ValueError(f"coordinates are missing required keys for kind {kind!r}: {sorted(missing)}")
        checked_values = tuple(
            (key, _require_locator_value(f"coordinates[{key!r}]", value, allowed[key]))
            for key, value in checked
        )
        if kind == "text_range":
            values = dict(checked_values)
            if values["line_end"] < values["line_start"]:
                raise ValueError("line_end must be >= line_start")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "coordinates", checked_values)


@dataclass(frozen=True)
class TextUnit:
    """One extracted text fragment with its locator and extraction status."""

    unit_id: str
    text: str
    locator: SourceLocator
    status: str
    error: str | None = None

    def __post_init__(self) -> None:
        _require_nonblank("unit_id", self.unit_id)
        _require_str("text", self.text)
        if not isinstance(self.locator, SourceLocator):
            raise ValueError("locator must be a SourceLocator")
        status = _require_nonblank("status", self.status)
        if status not in _UNIT_STATUSES:
            raise ValueError(f"status {status!r} not in {sorted(_UNIT_STATUSES)}")
        if status == "failed":
            _require_nonblank("error", self.error)
        elif self.error is not None:
            raise ValueError("error must be None unless status is 'failed'")
        object.__setattr__(self, "status", status)


@dataclass(frozen=True)
class UnitCoverage:
    """Parser-declared ordered unit inventory and explicit coverage omission reasons.

    This is what the parser *declared*, not proof of world or corpus completeness.
    """

    expected_unit_ids: tuple[str, ...]
    omissions: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_tuple("expected_unit_ids", self.expected_unit_ids)
        seen: set[str] = set()
        for index, unit_id in enumerate(self.expected_unit_ids):
            _require_nonblank(f"expected_unit_ids[{index}]", unit_id)
            if unit_id in seen:
                raise ValueError(f"expected_unit_ids contains duplicate {unit_id!r}")
            seen.add(unit_id)
        _require_tuple("omissions", self.omissions)
        for index, omission in enumerate(self.omissions):
            _require_nonblank(f"omissions[{index}]", omission)


@dataclass(frozen=True)
class RepresentationPayload:
    """A schema-versioned bundle of text units, coverage and overall status."""

    representation_schema_version: int
    media_type: str
    units: tuple[TextUnit, ...]
    coverage: UnitCoverage
    status: str
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        version = self.representation_schema_version
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError("representation_schema_version must be an int")
        if version != REPRESENTATION_SCHEMA_VERSION:
            raise ValueError(
                f"unknown representation_schema_version {version!r}; "
                f"expected {REPRESENTATION_SCHEMA_VERSION}"
            )
        _require_nonblank("media_type", self.media_type)
        _require_tuple("units", self.units)
        for index, unit in enumerate(self.units):
            if not isinstance(unit, TextUnit):
                raise ValueError(f"units[{index}] must be a TextUnit")
        if not isinstance(self.coverage, UnitCoverage):
            raise ValueError("coverage must be a UnitCoverage")
        _require_tuple("warnings", self.warnings)
        for index, warning in enumerate(self.warnings):
            _require_nonblank(f"warnings[{index}]", warning)
        status = _require_nonblank("status", self.status)
        if status not in _PAYLOAD_STATUSES:
            raise ValueError(f"status {status!r} not in {sorted(_PAYLOAD_STATUSES)}")
        unit_ids = tuple(unit.unit_id for unit in self.units)
        if len(set(unit_ids)) != len(unit_ids):
            raise ValueError("unit ids must be unique")
        if unit_ids != self.coverage.expected_unit_ids:
            raise ValueError("unit ids must equal coverage.expected_unit_ids exactly, in order")
        successful = [unit for unit in self.units if unit.status in _SUCCESSFUL_UNIT_STATUSES]
        incomplete = bool(self.coverage.omissions) or bool(self.warnings) or len(successful) < len(self.units)
        if status == "ready":
            if self.coverage.omissions:
                raise ValueError("ready status disagrees with explicit omissions")
            if not self.units:
                raise ValueError("ready status with zero units is refused; use one explicit empty unit")
            if len(successful) != len(self.units):
                raise ValueError("ready status requires every unit to be text or ocr")
        elif status == "partial":
            if not successful:
                raise ValueError("partial status requires at least one successful unit")
            if not incomplete:
                raise ValueError("partial status requires incomplete coverage or a warning")
        elif status == "ocr_required":
            if not any(unit.status == "ocr_required" for unit in self.units):
                raise ValueError("ocr_required status requires at least one ocr_required unit")
            if successful:
                raise ValueError("ocr_required status cannot include successful units")
        elif status in ("conversion_required", "unsupported_format"):
            if successful:
                raise ValueError(f"{status} status cannot include successful units")
        elif status == "failed":
            if successful:
                raise ValueError("failed status cannot include successful units")
            if not self.warnings and not any(unit.status == "failed" for unit in self.units):
                raise ValueError("failed status requires a warning or a failed unit")
        object.__setattr__(self, "status", status)


def _payload_to_value(payload: RepresentationPayload) -> dict[str, Any]:
    return {
        "representation_schema_version": payload.representation_schema_version,
        "media_type": payload.media_type,
        "units": [
            {
                "unit_id": unit.unit_id,
                "text": unit.text,
                "locator": {
                    "kind": unit.locator.kind,
                    "coordinates": [[key, value] for key, value in unit.locator.coordinates],
                },
                "status": unit.status,
                "error": unit.error,
            }
            for unit in payload.units
        ],
        "coverage": {
            "expected_unit_ids": list(payload.coverage.expected_unit_ids),
            "omissions": list(payload.coverage.omissions),
        },
        "status": payload.status,
        "warnings": list(payload.warnings),
    }


def representation_payload_bytes(payload: RepresentationPayload) -> bytes:
    """Canonical compact UTF-8 JSON of the payload, sort_keys and ensure_ascii=False."""
    if not isinstance(payload, RepresentationPayload):
        raise ValueError("payload must be a RepresentationPayload")
    text = json.dumps(
        _payload_to_value(payload),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return text.encode("utf-8")


def representation_payload_digest(payload: RepresentationPayload) -> str:
    """SHA-256 of :func:`representation_payload_bytes`."""
    return hashlib.sha256(representation_payload_bytes(payload)).hexdigest()


_PAYLOAD_TOP_KEYS = frozenset({
    "representation_schema_version",
    "media_type",
    "units",
    "coverage",
    "status",
    "warnings",
})
_UNIT_KEYS = frozenset({"unit_id", "text", "locator", "status", "error"})
_LOCATOR_KEYS = frozenset({"kind", "coordinates"})
_COVERAGE_KEYS = frozenset({"expected_unit_ids", "omissions"})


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


def _locator_from_value(value: object) -> SourceLocator:
    mapping = _exact_keys("unit locator", value, _LOCATOR_KEYS)
    kind = _require_nonblank("locator kind", mapping["kind"])
    raw_coordinates = mapping["coordinates"]
    if not isinstance(raw_coordinates, list):
        raise ValueError("locator coordinates must be a JSON array of [key, value] pairs")
    coordinates: list[tuple[str, Any]] = []
    for index, pair in enumerate(raw_coordinates):
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"locator coordinates[{index}] must be a two-element array")
        key = _require_str(f"locator coordinates[{index}] key", pair[0])
        coordinates.append((key, pair[1]))
    return SourceLocator(kind=kind, coordinates=tuple(coordinates))


def _unit_from_value(value: object) -> TextUnit:
    mapping = _exact_keys("unit", value, _UNIT_KEYS)
    error = mapping["error"]
    if error is not None and not isinstance(error, str):
        raise ValueError("unit error must be a string or null")
    return TextUnit(
        unit_id=_require_str("unit_id", mapping["unit_id"]),
        text=_require_str("text", mapping["text"]),
        locator=_locator_from_value(mapping["locator"]),
        status=_require_str("status", mapping["status"]),
        error=error,
    )


def representation_payload_from_bytes(data: bytes) -> RepresentationPayload:
    """Strictly decode canonical payload bytes; refuse duplicates, unknown versions and shapes."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("data must be bytes")
    try:
        value = json.loads(bytes(data).decode("utf-8"), object_pairs_hook=_no_duplicate_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"data is not valid UTF-8 JSON: {error}") from error
    mapping = _exact_keys("payload", value, _PAYLOAD_TOP_KEYS)
    version = mapping["representation_schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("representation_schema_version must be an int")
    if version != REPRESENTATION_SCHEMA_VERSION:
        raise ValueError(f"unknown representation_schema_version {version!r}")
    media_type = _require_str("media_type", mapping["media_type"])
    status = _require_str("status", mapping["status"])
    warnings_value = mapping["warnings"]
    if not isinstance(warnings_value, list):
        raise ValueError("warnings must be a JSON array")
    warnings = tuple(_require_str(f"warnings[{index}]", item) for index, item in enumerate(warnings_value))
    raw_units = mapping["units"]
    if not isinstance(raw_units, list):
        raise ValueError("units must be a JSON array")
    units = tuple(_unit_from_value(item) for item in raw_units)
    coverage_value = _exact_keys("coverage", mapping["coverage"], _COVERAGE_KEYS)
    expected_value = coverage_value["expected_unit_ids"]
    omissions_value = coverage_value["omissions"]
    if not isinstance(expected_value, list) or not isinstance(omissions_value, list):
        raise ValueError("coverage fields must be JSON arrays")
    coverage = UnitCoverage(
        expected_unit_ids=tuple(expected_value),
        omissions=tuple(omissions_value),
    )
    return RepresentationPayload(
        representation_schema_version=version,
        media_type=media_type,
        units=units,
        coverage=coverage,
        status=status,
        warnings=warnings,
    )


def native_representation_identity(
    namespace: str,
    source_digest: str,
    parsed_digest: str,
    *,
    parser_id: str,
    parser_version: str,
    parser_settings_digest: str,
    normalizer_version: str,
) -> str:
    """Deterministic identity for a native representation of known source lineage."""
    checked_namespace = _require_namespace("namespace", namespace)
    checked_source = _require_sha256("source_digest", source_digest)
    checked_parsed = _require_sha256("parsed_digest", parsed_digest)
    checked_parser_id = _require_nonblank("parser_id", parser_id)
    checked_parser_version = _require_nonblank("parser_version", parser_version)
    checked_settings = _require_sha256("parser_settings_digest", parser_settings_digest)
    checked_normalizer = _require_nonblank("normalizer_version", normalizer_version)
    parts = [
        NATIVE_REPRESENTATION_IDENTITY_VERSION,
        HASH_ALGORITHM,
        normalize_namespace(checked_namespace),
        checked_source,
        checked_parsed,
        checked_parser_id,
        checked_parser_version,
        checked_settings,
        checked_normalizer,
    ]
    canonical = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class NativeRepresentation:
    """Immutable binding of a version-2 payload to source and parser identities."""

    namespace: str
    source_id: str
    source_digest: str
    parsed_digest: str
    parser_id: str
    parser_version: str
    parser_settings_digest: str
    normalizer_version: str
    payload_digest: str
    representation_id: str

    def __post_init__(self) -> None:
        _require_namespace("namespace", self.namespace)
        _require_nonblank("source_id", self.source_id)
        _require_sha256("source_digest", self.source_digest)
        _require_sha256("parsed_digest", self.parsed_digest)
        _require_nonblank("parser_id", self.parser_id)
        _require_nonblank("parser_version", self.parser_version)
        _require_sha256("parser_settings_digest", self.parser_settings_digest)
        _require_nonblank("normalizer_version", self.normalizer_version)
        _require_sha256("payload_digest", self.payload_digest)
        _require_nonblank("representation_id", self.representation_id)
        expected_source_id = source_identity(self.namespace, self.source_digest)
        if self.source_id != expected_source_id:
            raise ValueError("source_id must equal source_identity(namespace, source_digest)")
        expected_representation_id = native_representation_identity(
            self.namespace,
            self.source_digest,
            self.parsed_digest,
            parser_id=self.parser_id,
            parser_version=self.parser_version,
            parser_settings_digest=self.parser_settings_digest,
            normalizer_version=self.normalizer_version,
        )
        if self.representation_id != expected_representation_id:
            raise ValueError("representation_id must equal native_representation_identity(...)")


class ParserAdapter(Protocol):
    """Contract for future format parsers; no implementations exist in this slice."""

    parser_id: str
    parser_version: str

    def parse(
        self,
        source_bytes: bytes,
        *,
        media_type: str,
        settings: tuple[tuple[str, str], ...],
    ) -> RepresentationPayload:
        ...


def _verify_payload_quote(
    *,
    representation: NativeRepresentation,
    payload: RepresentationPayload,
    unit_id: str,
    locator: SourceLocator,
    char_start: int,
    char_end: int,
    quote: str,
) -> None:
    """Shared exact-quote checks over a payload and its representation identity."""
    if not isinstance(payload, RepresentationPayload):
        raise ValueError("payload must be a RepresentationPayload")
    if representation_payload_digest(payload) != representation.payload_digest:
        raise ValueError("payload digest does not match the representation payload_digest")
    unit: TextUnit | None = None
    for candidate in payload.units:
        if candidate.unit_id == unit_id:
            unit = candidate
            break
    if unit is None:
        raise ValueError(f"unit {unit_id!r} is not present in the payload")
    if unit.status not in _CITABLE_UNIT_STATUSES:
        raise ValueError(f"unit status {unit.status!r} cannot support a citation")
    if not isinstance(locator, SourceLocator):
        raise ValueError("locator must be a SourceLocator")
    if locator != unit.locator:
        raise ValueError("locator does not equal the chosen unit locator")
    checked_quote = _require_str("quote", quote)
    if not checked_quote:
        raise ValueError("quote must be non-empty")
    _require_int("char_start", char_start, minimum=0)
    _require_int("char_end", char_end, minimum=0)
    if char_end <= char_start:
        raise ValueError("char_end must be greater than char_start (half-open span)")
    if char_end > len(unit.text):
        raise ValueError("char_end is beyond the end of the unit text")
    if unit.text[char_start:char_end] != checked_quote:
        raise ValueError("quote does not match the unit text at the given offsets")


def verify_native_quote(
    *,
    namespace: str,
    source_bytes: bytes,
    parsed_bytes: bytes,
    representation: NativeRepresentation,
    payload: RepresentationPayload,
    unit_id: str,
    locator: SourceLocator,
    char_start: int,
    char_end: int,
    quote: str,
) -> None:
    """Bind one exact quote to a verified native representation. Raises ValueError."""
    _require_namespace("namespace", namespace)
    if not isinstance(representation, NativeRepresentation):
        raise ValueError("representation must be a NativeRepresentation")
    if namespace != representation.namespace:
        raise ValueError("namespace does not match the representation namespace")
    if not isinstance(source_bytes, (bytes, bytearray)):
        raise ValueError("source_bytes must be bytes")
    if not isinstance(parsed_bytes, (bytes, bytearray)):
        raise ValueError("parsed_bytes must be bytes")
    if representation.parsed_digest != representation.source_digest:
        raise ValueError(
            "conversion lineage required: parsed_digest differs from source_digest; "
            "only native inputs are verifiable in this slice"
        )
    if hashlib.sha256(bytes(source_bytes)).hexdigest() != representation.source_digest:
        raise ValueError("source_bytes do not match the representation source_digest")
    if hashlib.sha256(bytes(parsed_bytes)).hexdigest() != representation.parsed_digest:
        raise ValueError("parsed_bytes do not match the representation parsed_digest")
    _verify_payload_quote(
        representation=representation,
        payload=payload,
        unit_id=unit_id,
        locator=locator,
        char_start=char_start,
        char_end=char_end,
        quote=quote,
    )


def pdf_payload(verified: VerifiedRepresentation) -> RepresentationPayload:
    """Bridge a verified PDF representation to a version-2 payload, keeping page identity."""
    if not isinstance(verified, VerifiedRepresentation):
        raise ValueError("verified must be a VerifiedRepresentation")
    coverage = verified.representation.page_coverage
    units: list[TextUnit] = []
    warnings: list[str] = []
    page_modes: list[str] = []
    for index in range(1, coverage.total_pages + 1):
        page_status = coverage.status_for(index)
        page_modes.append(page_status.mode)
        coordinate_pairs: list[tuple[str, str | int]] = [("page", index)]
        if page_status.printed_label is not None:
            coordinate_pairs.append(("printed_label", page_status.printed_label))
        locator = SourceLocator(
            kind="pdf_page",
            coordinates=tuple(coordinate_pairs),
        )
        units.append(
            TextUnit(
                unit_id=f"page:{index}",
                text=verified.page_texts[index - 1],
                locator=locator,
                status=page_status.mode,
                error=page_status.error,
            )
        )
        if page_status.mode == "failed":
            warnings.append(
                f"page:{index} extraction failed: {page_status.error}"
                if page_status.error is not None
                else f"page:{index} extraction failed"
            )
        elif page_status.mode == "ocr_required":
            warnings.append(f"page:{index} requires OCR before citation")
    expected_unit_ids = tuple(unit.unit_id for unit in units)
    payload_units = tuple(units)
    payload_warnings = tuple(warnings)
    successful = any(mode in _SUCCESSFUL_UNIT_STATUSES for mode in page_modes)
    if not successful:
        status = "failed" if "failed" in page_modes else "ocr_required"
    elif all(mode in _SUCCESSFUL_UNIT_STATUSES for mode in page_modes):
        status = "ready"
    else:
        status = "partial"
    return RepresentationPayload(
        representation_schema_version=REPRESENTATION_SCHEMA_VERSION,
        media_type=verified.source.media_type,
        units=payload_units,
        coverage=UnitCoverage(expected_unit_ids=expected_unit_ids, omissions=()),
        status=status,
        warnings=payload_warnings,
    )
