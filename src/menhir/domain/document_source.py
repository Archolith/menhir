"""Immutable documentary source records and deterministic verification.

Pure value objects for the PI source contract (Phase0 frozen fields): a
:class:`SourceRecord` with its :class:`AcquisitionReceipt` and
:class:`Representation` children, plus :class:`VerifiedRepresentation` and
:func:`verify_span` for binding raw bytes to citable quotes. No
network, no parser invocation, no persistence, no inferred authority.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from menhir.domain.namespace import namespace_group_id_error, normalize_namespace

if TYPE_CHECKING:
    from menhir.domain.document_converted_source import ConvertedRepresentation
    from menhir.domain.document_conversion import ConversionRendition
    from menhir.domain.document_representation import NativeRepresentation

__all__ = [
    "PageCoverage",
    "PageStatus",
    "AcquisitionReceipt",
    "Representation",
    "SourceRecord",
    "Span",
    "VerifiedRepresentation",
    "source_identity",
    "representation_identity",
    "representation_bytes",
    "representation_digest",
    "verify_span",
]

SOURCE_IDENTITY_VERSION = "document-source-v1"
REPRESENTATION_IDENTITY_VERSION = "document-representation-v1"
HASH_ALGORITHM = "sha256"

_PAGE_MODES: frozenset[str] = frozenset({"text", "ocr_required", "ocr", "failed"})
# Only these page modes can support a citation; failed pages keep their extracted
# text but are never citable, and ocr_required has no trustworthy text yet.
_CITABLE_MODES: frozenset[str] = frozenset({"text", "ocr"})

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


@dataclass(frozen=True)
class AcquisitionReceipt:
    """One acquisition event for a source. Unknown acquisition times stay unknown."""

    receipt_id: str
    source_id: str
    origin_url: str | None = None
    retrieved_at: str | None = None
    retrieved_at_basis: str | None = None

    def __post_init__(self) -> None:
        _require_nonblank("receipt_id", self.receipt_id)
        _require_nonblank("source_id", self.source_id)
        if self.origin_url is not None:
            _require_nonblank("origin_url", self.origin_url)
        if (self.retrieved_at is None) != (self.retrieved_at_basis is None):
            raise ValueError("retrieved_at and retrieved_at_basis must be both present or both absent")
        if self.retrieved_at is not None:
            _require_utc_instant("retrieved_at", self.retrieved_at)
            _require_nonblank("retrieved_at_basis", self.retrieved_at_basis)


@dataclass(frozen=True)
class PageStatus:
    """Extraction status of one physical page; failed pages keep their text but never cite."""

    page: int
    printed_label: str | None = None
    mode: str = field(kw_only=True)
    error: str | None = None

    def __post_init__(self) -> None:
        _require_int("page", self.page, minimum=1)
        if self.printed_label is not None:
            _require_nonblank("printed_label", self.printed_label)
        _require_nonblank("mode", self.mode)
        if self.mode not in _PAGE_MODES:
            raise ValueError(f"mode {self.mode!r} not in {sorted(_PAGE_MODES)}")
        if self.mode == "failed":
            _require_nonblank("error", self.error)
        elif self.error is not None:
            raise ValueError("error must be None unless mode is 'failed'")


@dataclass(frozen=True)
class PageCoverage:
    """Every physical page enumerated exactly once, in physical order 1..N."""

    total_pages: int
    pages: tuple[PageStatus, ...]

    def __post_init__(self) -> None:
        _require_int("total_pages", self.total_pages, minimum=1)
        _require_tuple("pages", self.pages)
        if len(self.pages) != self.total_pages:
            raise ValueError("pages must enumerate exactly total_pages pages")
        for index, status in enumerate(self.pages, start=1):
            if not isinstance(status, PageStatus):
                raise ValueError("pages members must be PageStatus")
            if status.page != index:
                raise ValueError("pages must list physical pages 1..N in order")

    def status_for(self, page: int) -> PageStatus:
        _require_int("page", page, minimum=1)
        if page > self.total_pages:
            raise ValueError("page exceeds total_pages")
        return self.pages[page - 1]


@dataclass(frozen=True)
class Representation:
    """One parser-produced representation of a source with its canonical text digest."""

    representation_id: str
    source_id: str
    parser_id: str
    parser_version: str
    parser_settings_digest: str
    normalizer_version: str
    hash_algorithm: str
    byte_digest: str
    page_coverage: PageCoverage
    created_at: str
    revision: int

    def __post_init__(self) -> None:
        _require_nonblank("representation_id", self.representation_id)
        _require_nonblank("source_id", self.source_id)
        _require_nonblank("parser_id", self.parser_id)
        _require_nonblank("parser_version", self.parser_version)
        _require_sha256("parser_settings_digest", self.parser_settings_digest)
        _require_nonblank("normalizer_version", self.normalizer_version)
        if self.hash_algorithm != HASH_ALGORITHM:
            raise ValueError(f"hash_algorithm must be {HASH_ALGORITHM!r}")
        _require_sha256("byte_digest", self.byte_digest)
        if not isinstance(self.page_coverage, PageCoverage):
            raise ValueError("page_coverage must be a PageCoverage")
        _require_utc_instant("created_at", self.created_at)
        _require_int("revision", self.revision, minimum=1)


@dataclass(frozen=True)
class SourceRecord:
    """Documentary source with its acquisition receipts and representations."""

    source_id: str
    namespace: str
    content_hash: str
    media_type: str
    byte_size: int
    acquisition_receipts: tuple[AcquisitionReceipt, ...]
    representations: tuple[Representation, ...]
    created_at: str
    revision: int
    native_representations: tuple["NativeRepresentation", ...] = ()
    conversion_renditions: tuple["ConversionRendition", ...] = ()
    converted_representations: tuple["ConvertedRepresentation", ...] = ()

    def __post_init__(self) -> None:
        _require_nonblank("source_id", self.source_id)
        _require_namespace("namespace", self.namespace)
        _require_sha256("content_hash", self.content_hash)
        _require_nonblank("media_type", self.media_type)
        _require_int("byte_size", self.byte_size, minimum=0)
        _require_tuple("acquisition_receipts", self.acquisition_receipts)
        if not self.acquisition_receipts:
            raise ValueError("at least one acquisition receipt is required")
        receipt_ids: set[str] = set()
        for receipt in self.acquisition_receipts:
            if not isinstance(receipt, AcquisitionReceipt):
                raise ValueError("acquisition_receipts members must be AcquisitionReceipt")
            if receipt.source_id != self.source_id:
                raise ValueError("acquisition receipt source_id must match the source")
            if receipt.receipt_id in receipt_ids:
                raise ValueError(f"duplicate receipt_id {receipt.receipt_id!r}")
            receipt_ids.add(receipt.receipt_id)
        _require_tuple("representations", self.representations)
        if self.representations and self.media_type != "application/pdf":
            raise ValueError(
                "schema-v1 physical-page representations require application/pdf; "
                "other formats require the native schema-v2 contract"
            )
        representation_ids: set[str] = set()
        for representation in self.representations:
            if not isinstance(representation, Representation):
                raise ValueError("representations members must be Representation")
            if representation.source_id != self.source_id:
                raise ValueError("representation source_id must match the source")
            if representation.representation_id in representation_ids:
                raise ValueError(f"duplicate representation_id {representation.representation_id!r}")
            representation_ids.add(representation.representation_id)
        _require_tuple("native_representations", self.native_representations)
        from menhir.domain.document_representation import NativeRepresentation

        known_ids = set(representation_ids)
        for native in self.native_representations:
            if not isinstance(native, NativeRepresentation):
                raise ValueError("native_representations members must be NativeRepresentation")
            if native.source_id != self.source_id:
                raise ValueError("native representation source_id must match the source")
            if native.namespace != self.namespace:
                raise ValueError("native representation namespace must match the source")
            if native.source_digest != self.content_hash:
                raise ValueError(
                    "native representation source_digest must match the source content_hash"
                )
            if native.representation_id in known_ids:
                raise ValueError(f"duplicate representation_id {native.representation_id!r}")
            known_ids.add(native.representation_id)
        _require_tuple("conversion_renditions", self.conversion_renditions)
        from menhir.domain.document_conversion import ConversionRendition

        rendition_ids: set[str] = set()
        for rendition in self.conversion_renditions:
            if not isinstance(rendition, ConversionRendition):
                raise ValueError("conversion_renditions members must be ConversionRendition")
            if rendition.namespace != self.namespace:
                raise ValueError("conversion rendition namespace must match the source")
            if rendition.source_id != self.source_id:
                raise ValueError("conversion rendition source_id must match the source")
            if rendition.source_digest != self.content_hash:
                raise ValueError(
                    "conversion rendition source_digest must match the source content_hash"
                )
            if rendition.rendition_id in rendition_ids:
                raise ValueError(f"duplicate rendition_id {rendition.rendition_id!r}")
            rendition_ids.add(rendition.rendition_id)
        _require_tuple("converted_representations", self.converted_representations)
        from menhir.domain.document_converted_source import ConvertedRepresentation

        for converted in self.converted_representations:
            if not isinstance(converted, ConvertedRepresentation):
                raise ValueError("converted_representations members must be ConvertedRepresentation")
            if converted.source_id != self.source_id:
                raise ValueError("converted representation source_id must match the source")
            if converted.namespace != self.namespace:
                raise ValueError("converted representation namespace must match the source")
            if converted.representation_id in known_ids:
                raise ValueError(f"duplicate representation_id {converted.representation_id!r}")
            known_ids.add(converted.representation_id)
            if converted.rendition_id not in rendition_ids:
                raise ValueError(
                    "converted representation rendition must be a member of the "
                    "conversion_renditions tuple"
                )
            inner = converted.representation
            if inner.source_id != self.source_id:
                raise ValueError("converted representation inner source_id must match the source")
            if inner.namespace != self.namespace:
                raise ValueError("converted representation inner namespace must match the source")
            if inner.source_digest != self.content_hash:
                raise ValueError(
                    "converted representation inner source_digest must match the source content_hash"
                )
            rendition = next(
                item
                for item in self.conversion_renditions
                if item.rendition_id == converted.rendition_id
            )
            if inner.parsed_digest != rendition.derived_digest:
                raise ValueError(
                    "converted representation inner parsed_digest must match the "
                    "rendition derived_digest"
                )
        _require_utc_instant("created_at", self.created_at)
        _require_int("revision", self.revision, minimum=1)


@dataclass(frozen=True)
class Span:
    """Half-open Unicode-code-point span of one exact quote on one physical page."""

    span_id: str
    representation_id: str
    page: int
    char_start: int
    char_end: int
    quote: str

    def __post_init__(self) -> None:
        _require_nonblank("span_id", self.span_id)
        _require_nonblank("representation_id", self.representation_id)
        _require_int("page", self.page, minimum=1)
        _require_int("char_start", self.char_start, minimum=0)
        _require_int("char_end", self.char_end, minimum=0)
        if self.char_end <= self.char_start:
            raise ValueError("char_end must be greater than char_start (half-open span)")
        quote = _require_str("quote", self.quote)
        if not quote:
            raise ValueError("quote must be non-empty (whitespace allowed)")


def _canonical_json(parts: list[str]) -> str:
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def source_identity(namespace: str, content_hash: str) -> str:
    """Deterministic identity for (namespace, source bytes). No random or time-based IDs."""
    checked_namespace = _require_namespace("namespace", namespace)
    checked_hash = _require_sha256("content_hash", content_hash)
    payload = _canonical_json([SOURCE_IDENTITY_VERSION, normalize_namespace(checked_namespace), checked_hash])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def representation_identity(
    namespace: str,
    content_hash: str,
    *,
    parser_id: str,
    parser_version: str,
    parser_settings_digest: str,
    normalizer_version: str,
) -> str:
    """Deterministic identity for source plus the named parser identity inputs."""
    checked_namespace = _require_namespace("namespace", namespace)
    checked_hash = _require_sha256("content_hash", content_hash)
    checked_parser_id = _require_nonblank("parser_id", parser_id)
    checked_parser_version = _require_nonblank("parser_version", parser_version)
    checked_settings = _require_sha256("parser_settings_digest", parser_settings_digest)
    checked_normalizer = _require_nonblank("normalizer_version", normalizer_version)
    payload = _canonical_json([
        REPRESENTATION_IDENTITY_VERSION,
        HASH_ALGORITHM,
        normalize_namespace(checked_namespace),
        checked_hash,
        checked_parser_id,
        checked_parser_version,
        checked_settings,
        checked_normalizer,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def representation_bytes(page_texts: tuple[str, ...]) -> bytes:
    """Canonical compact UTF-8 JSON array of the ordered page texts, ensure_ascii=False."""
    pages = _require_tuple("page_texts", page_texts)
    for index, text in enumerate(pages):
        if not isinstance(text, str):
            raise ValueError(f"page_texts[{index}] must be a str")
    return _canonical_json(list(pages)).encode("utf-8")


def representation_digest(page_texts: tuple[str, ...]) -> str:
    """SHA-256 of :func:`representation_bytes`."""
    return hashlib.sha256(representation_bytes(page_texts)).hexdigest()


@dataclass(frozen=True)
class VerifiedRepresentation:
    """A source record whose bytes, page count and canonical digest have been checked.

    Validation happens in ``__post_init__``, so this value cannot be bypassed by
    constructing it directly. Failed-page text is preserved verbatim; citations on
    failed or ocr_required pages are refused by :func:`verify_span`.
    """

    source: SourceRecord
    representation: Representation
    source_bytes: bytes
    page_texts: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.source, SourceRecord):
            raise ValueError("source must be a SourceRecord")
        if not isinstance(self.representation, Representation):
            raise ValueError("representation must be a Representation")
        if not isinstance(self.source_bytes, (bytes, bytearray)):
            raise ValueError("source_bytes must be bytes")
        source_bytes = bytes(self.source_bytes)
        if hashlib.sha256(source_bytes).hexdigest() != self.source.content_hash:
            raise ValueError("source_bytes do not match the source content_hash")
        if len(source_bytes) != self.source.byte_size:
            raise ValueError("source_bytes length does not match the source byte_size")
        if self.representation.source_id != self.source.source_id:
            raise ValueError("representation source_id must match the source")
        if self.representation not in self.source.representations:
            raise ValueError("representation must be a member of the source representations tuple")
        _require_tuple("page_texts", self.page_texts)
        if len(self.page_texts) != self.representation.page_coverage.total_pages:
            raise ValueError("page_texts count must match the representation page count")
        if representation_digest(self.page_texts) != self.representation.byte_digest:
            raise ValueError("page_texts digest does not match the representation byte_digest")
        object.__setattr__(self, "source_bytes", source_bytes)


def verify_span(verified: VerifiedRepresentation, span: Span) -> None:
    """Bind *span* to *verified*: page, citable mode, code-point bounds and exact quote.

    No text normalization, no byte offsets, no source-claims or authority or link
    inference. Raises ``ValueError`` on any mismatch.
    """
    if not isinstance(verified, VerifiedRepresentation):
        raise ValueError("verified must be a VerifiedRepresentation")
    if not isinstance(span, Span):
        raise ValueError("span must be a Span")
    if span.representation_id != verified.representation.representation_id:
        raise ValueError("span representation_id does not match the verified representation")
    coverage = verified.representation.page_coverage
    if span.page > coverage.total_pages:
        raise ValueError("span page is outside the representation page coverage")
    status = coverage.status_for(span.page)
    if status.mode not in _CITABLE_MODES:
        raise ValueError(f"page mode {status.mode!r} cannot support a citation")
    page_text = verified.page_texts[span.page - 1]
    if span.char_end > len(page_text):
        raise ValueError("span char_end is beyond the end of the page text")
    if page_text[span.char_start:span.char_end] != span.quote:
        raise ValueError("span quote does not match the page text at the given offsets")
