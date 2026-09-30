"""Pure converted-evidence contracts bound to verified conversion lineage.

Frozen value objects and pure validators only, standard library dependencies.
No I/O, no converter execution, no persistence, no randomness, no current
time. A :class:`ConvertedRepresentation` binds a native representation of
*derived* bytes to one exact conversion receipt; its outer identity depends on
the receipt, so the same derived bytes under two receipts stay distinct.
:class:`VerifiedConvertedRepresentation` checks the whole chain: source bytes,
derived bytes, receipt identity and the coverage-adjusted payload. This is
receipt integrity, not proof of converter truth or installation.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from menhir.domain.document_conversion import (
    ConversionRendition,
    VerifiedConversionRendition,
)
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    UnitCoverage,
    _verify_payload_quote,
    representation_payload_digest,
)
from menhir.domain.document_source import SourceRecord

__all__ = [
    "CONVERTED_REPRESENTATION_IDENTITY_VERSION",
    "ConvertedRepresentation",
    "VerifiedConvertedRepresentation",
    "converted_representation_identity",
    "with_conversion_coverage",
    "verify_converted_quote",
]

CONVERTED_REPRESENTATION_IDENTITY_VERSION = "converted-representation-v1"

UNKNOWN_FIDELITY_WARNING = "Conversion fidelity is unknown."

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_sha256(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not _SHA256_HEX.fullmatch(text):
        raise ValueError(f"{name} must be a lowercase 64-hex sha256 digest")
    return text


def converted_representation_identity(
    rendition_id: str,
    native_representation_id: str,
) -> str:
    """Deterministic tagged identity over the receipt id and native identity."""
    checked_rendition = _require_sha256("rendition_id", rendition_id)
    checked_native = _require_sha256("native_representation_id", native_representation_id)
    canonical = json.dumps(
        [CONVERTED_REPRESENTATION_IDENTITY_VERSION, checked_rendition, checked_native],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ConvertedRepresentation:
    """A native representation of derived bytes bound to one conversion receipt.

    The outer identity deliberately includes the receipt id: the same derived
    bytes produced by the same parser are distinct converted representations
    under two different receipts. Receipts are distinct lineage records, never
    independent corroboration.
    """

    representation: NativeRepresentation
    rendition_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.representation, NativeRepresentation):
            raise ValueError("representation must be a NativeRepresentation")
        _require_sha256("rendition_id", self.rendition_id)

    @property
    def representation_id(self) -> str:
        return converted_representation_identity(
            self.rendition_id,
            self.representation.representation_id,
        )

    @property
    def source_id(self) -> str:
        return self.representation.source_id

    @property
    def namespace(self) -> str:
        return self.representation.namespace


def _append_unique(current: tuple[str, ...], additions: tuple[str, ...]) -> tuple[str, ...]:
    merged = list(current)
    for item in additions:
        if item not in merged:
            merged.append(item)
    return tuple(merged)


def with_conversion_coverage(
    payload: RepresentationPayload,
    rendition: ConversionRendition,
) -> RepresentationPayload:
    """Pure coverage merge of one conversion receipt into a payload.

    The receipt's omissions and warnings are appended in order without
    duplicates; unknown fidelity adds an explicit warning. A ready payload is
    downgraded to partial whenever the receipt is not fully clean and known
    complete. The input payload is never mutated.
    """
    if not isinstance(payload, RepresentationPayload):
        raise ValueError("payload must be a RepresentationPayload")
    if not isinstance(rendition, ConversionRendition):
        raise ValueError("rendition must be a ConversionRendition")
    if rendition.output_media_type != payload.media_type:
        raise ValueError("rendition output media_type must equal the payload media_type")
    warnings = _append_unique(payload.warnings, rendition.warnings)
    omissions = _append_unique(payload.coverage.omissions, rendition.omissions)
    if rendition.fidelity == "unknown" and UNKNOWN_FIDELITY_WARNING not in warnings:
        warnings = (*warnings, UNKNOWN_FIDELITY_WARNING)
    status = payload.status
    if payload.status == "ready" and (
        rendition.fidelity != "complete" or rendition.omissions or rendition.warnings
    ):
        status = "partial"
    if warnings == payload.warnings and omissions == payload.coverage.omissions and status == payload.status:
        return payload
    return RepresentationPayload(
        representation_schema_version=payload.representation_schema_version,
        media_type=payload.media_type,
        units=payload.units,
        coverage=UnitCoverage(
            expected_unit_ids=payload.coverage.expected_unit_ids,
            omissions=omissions,
        ),
        status=status,
        warnings=warnings,
    )


@dataclass(frozen=True)
class VerifiedConvertedRepresentation:
    """A converted representation whose full lineage chain has been checked.

    Checks source bytes against the :class:`SourceRecord`, the derived bytes
    against the inner native representation, the receipt identity against the
    converted wrapper, and the payload against its own receipt-adjusted
    coverage. Unknown fidelity is refused; eligibility for complete-record
    claims requires a clean complete receipt and an unblemished ready payload.
    """

    source: SourceRecord
    representation: ConvertedRepresentation
    conversion: VerifiedConversionRendition
    payload: RepresentationPayload

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourceRecord):
            raise ValueError("source must be a SourceRecord")
        if not isinstance(self.representation, ConvertedRepresentation):
            raise ValueError("representation must be a ConvertedRepresentation")
        if not isinstance(self.conversion, VerifiedConversionRendition):
            raise ValueError("conversion must be a VerifiedConversionRendition")
        if not isinstance(self.payload, RepresentationPayload):
            raise ValueError("payload must be a RepresentationPayload")
        rendition = self.conversion.rendition
        if rendition.fidelity == "unknown":
            raise ValueError(
                "a conversion with unknown fidelity cannot be verified; "
                "it remains an unassessed conversion record"
            )
        if self.representation not in self.source.converted_representations:
            raise ValueError(
                "representation must be a member of the source converted_representations tuple"
            )
        if rendition not in self.source.conversion_renditions:
            raise ValueError(
                "receipt must be a member of the source conversion_renditions tuple"
            )
        if rendition.rendition_id != self.representation.rendition_id:
            raise ValueError(
                "receipt rendition_id must equal the converted representation rendition_id"
            )
        if rendition.namespace != self.source.namespace:
            raise ValueError("receipt namespace must match the source")
        if rendition.namespace != self.representation.namespace:
            raise ValueError("receipt namespace must match the inner representation")
        if rendition.source_id != self.source.source_id:
            raise ValueError("receipt source_id must match the source")
        if rendition.source_id != self.representation.source_id:
            raise ValueError("receipt source_id must match the inner representation")
        if rendition.source_digest != self.source.content_hash:
            raise ValueError("receipt source_digest must match the source content_hash")
        if rendition.source_digest != self.representation.representation.source_digest:
            raise ValueError("receipt source_digest must match the inner representation")
        if len(self.conversion.source_bytes) != self.source.byte_size:
            raise ValueError("source_bytes length does not match the source byte_size")
        if hashlib.sha256(self.conversion.source_bytes).hexdigest() != self.source.content_hash:
            raise ValueError("source_bytes do not match the source content_hash")
        if self.representation.representation.parsed_digest != rendition.derived_digest:
            raise ValueError(
                "inner representation parsed_digest must equal the receipt derived_digest"
            )
        if self.payload.media_type != rendition.output_media_type:
            raise ValueError("payload media_type must equal the receipt output_media_type")
        if representation_payload_digest(self.payload) != (
            self.representation.representation.payload_digest
        ):
            raise ValueError("payload digest does not match the representation payload_digest")
        if with_conversion_coverage(self.payload, rendition) != self.payload:
            raise ValueError(
                "payload must equal with_conversion_coverage(payload, rendition); "
                "receipt omissions, warnings or status coverage are missing"
            )

    @property
    def complete_record_eligible(self) -> bool:
        """Conservative eligibility for a complete record derived via conversion."""
        rendition = self.conversion.rendition
        return (
            rendition.complete_record_eligible
            and self.payload.status == "ready"
            and not self.payload.coverage.omissions
            and not self.payload.warnings
        )


def verify_converted_quote(
    verified: VerifiedConvertedRepresentation,
    *,
    namespace: str,
    unit_id: str,
    locator: SourceLocator,
    char_start: int,
    char_end: int,
    quote: str,
) -> None:
    """Bind one exact quote to a verified converted representation.

    Locators address the *derived* payload units directly; no automatic
    original-to-derived page or offset mapping is performed. Raises
    ``ValueError`` on any mismatch.
    """
    if not isinstance(verified, VerifiedConvertedRepresentation):
        raise ValueError("verified must be a VerifiedConvertedRepresentation")
    text = _require_str("namespace", namespace)
    if not text or text != text.strip():
        raise ValueError("namespace must be an explicit non-blank already-stripped token")
    if namespace != verified.source.namespace:
        raise ValueError("namespace does not match the source namespace")
    _verify_payload_quote(
        representation=verified.representation.representation,
        payload=verified.payload,
        unit_id=unit_id,
        locator=locator,
        char_start=char_start,
        char_end=char_end,
        quote=quote,
    )
