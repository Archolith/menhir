"""Domain tests for DocumentCitation and cross-form citation verification."""

from __future__ import annotations

import hashlib

import pytest

from menhir.domain.document_citation import DocumentCitation, verify_document_citation
from menhir.domain.document_conversion import (
    ConversionRendition,
    VerifiedConversionRendition,
    conversion_rendition_identity,
)
from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    VerifiedConvertedRepresentation,
    with_conversion_coverage,
)
from menhir.domain.document_native_source import VerifiedNativeRepresentation
from menhir.services.document_parsers import parse_document
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    representation_payload_digest,
)
from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    VerifiedRepresentation,
    representation_digest,
    source_identity,
)

NAMESPACE = "citation-contract-test"

_PARSER_ID = "citation-test-parser"
_PARSER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
_NORMALIZER = "none"
_CONVERTER_ID = "citation-converter"
_CONVERTER_VERSION = "2.0.0"
_CONVERTED_AT = "2026-09-29T00:00:00+00:00"

PDF_BYTES = b"%PDF-1.4 synthetic citation corpus"
PAGE_ONE_TEXT = "Premi\u00e8re page de test"
PAGE_TWO_TEXT = "Seconde page na\u00efve \u2014 em dash"
PDF_REPRESENTATION_ID = "legacy-representation-not-hex"


def _pdf_record_and_verified(
    *,
    modes: tuple[str, ...] = ("text", "text"),
    printed_labels: tuple[str | None, str | None] = (None, "ii"),
) -> tuple[SourceRecord, Representation, VerifiedRepresentation]:
    digest = hashlib.sha256(PDF_BYTES).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    page_texts = (PAGE_ONE_TEXT, PAGE_TWO_TEXT)
    pages = tuple(
        PageStatus(
            index,
            printed_label=printed_labels[index - 1],
            mode=modes[index - 1],
            error="synthetic failure" if modes[index - 1] == "failed" else None,
        )
        for index in range(1, 3)
    )
    representation = Representation(
        PDF_REPRESENTATION_ID,
        source_id,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        "sha256",
        representation_digest(page_texts),
        PageCoverage(2, pages),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "application/pdf",
        len(PDF_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (representation,),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    verified = VerifiedRepresentation(
        source=record,
        representation=representation,
        source_bytes=PDF_BYTES,
        page_texts=page_texts,
    )
    return record, representation, verified


def _pdf_citation(
    verified: VerifiedRepresentation,
    *,
    page: int = 1,
    with_label: bool = False,
    label: str | None = None,
    unit_id: str | None = None,
    quote: str | None = None,
    char_start: int = 0,
    char_end: int | None = None,
    span_id: str = "span-pdf-1",
) -> DocumentCitation:
    coordinates: list[tuple[str, str | int]] = [("page", page)]
    if with_label:
        coordinates.append(("printed_label", label if label is not None else "ii"))
    page_text = verified.page_texts[page - 1]
    return DocumentCitation(
        span_id=span_id,
        representation_id=verified.representation.representation_id,
        unit_id=unit_id if unit_id is not None else f"page:{page}",
        locator=SourceLocator(kind="pdf_page", coordinates=tuple(coordinates)),
        char_start=char_start,
        char_end=char_end if char_end is not None else len(page_text),
        quote=quote if quote is not None else page_text,
    )


NATIVE_BYTES = "Corps na\u00efve \u2014 ligne".encode("utf-8")


def _native_verified() -> VerifiedNativeRepresentation:
    payload = parse_document(NATIVE_BYTES, media_type="text/plain")
    digest = hashlib.sha256(NATIVE_BYTES).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    representation_id = native_representation_identity(
        NAMESPACE,
        digest,
        digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    representation = NativeRepresentation(
        NAMESPACE,
        source_id,
        digest,
        digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(payload),
        representation_id,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "text/plain",
        len(NATIVE_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
        native_representations=(representation,),
    )
    return VerifiedNativeRepresentation(
        source=record,
        representation=representation,
        source_bytes=NATIVE_BYTES,
        payload=payload,
    )


def _native_citation(
    verified: VerifiedNativeRepresentation,
    *,
    unit_index: int = 0,
    locator: SourceLocator | None = None,
    unit_id: str | None = None,
    quote: str | None = None,
    char_start: int = 0,
    char_end: int | None = None,
) -> DocumentCitation:
    unit = verified.payload.units[unit_index]
    return DocumentCitation(
        span_id="span-native-1",
        representation_id=verified.representation.representation_id,
        unit_id=unit_id if unit_id is not None else unit.unit_id,
        locator=locator if locator is not None else unit.locator,
        char_start=char_start,
        char_end=char_end if char_end is not None else len(unit.text),
        quote=quote if quote is not None else unit.text,
    )


DERIVED_TEXT = "Texte d\u00e9riv\u00e9 \u2014 fin"
DERIVED_BYTES = DERIVED_TEXT.encode("utf-8")


def _converted_payload() -> RepresentationPayload:
    unit = TextUnit(
        unit_id="d1",
        text=DERIVED_TEXT,
        locator=SourceLocator(
            kind="text_range",
            coordinates=(("line_end", 1), ("line_start", 1)),
        ),
        status="text",
    )
    return RepresentationPayload(
        representation_schema_version=2,
        media_type="text/plain",
        units=(unit,),
        coverage=UnitCoverage(expected_unit_ids=("d1",), omissions=()),
        status="ready",
        warnings=(),
    )


def _rendition(record: SourceRecord, derived_digest: str) -> ConversionRendition:
    rendition_id = conversion_rendition_identity(
        namespace=record.namespace,
        source_id=record.source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=_CONVERTED_AT,
        output_media_type="text/plain",
        fidelity="complete",
        omissions=(),
        warnings=(),
    )
    return ConversionRendition(
        namespace=record.namespace,
        source_id=record.source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=_CONVERTED_AT,
        output_media_type="text/plain",
        fidelity="complete",
        omissions=(),
        warnings=(),
        rendition_id=rendition_id,
    )


def _converted_verified(payload: RepresentationPayload | None = None) -> VerifiedConvertedRepresentation:
    chosen_payload = payload if payload is not None else _converted_payload()
    digest = hashlib.sha256(PDF_BYTES).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    base = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "application/pdf",
        len(PDF_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
    )
    derived_digest = hashlib.sha256(DERIVED_BYTES).hexdigest()
    rendition = _rendition(base, derived_digest)
    covered = with_conversion_coverage(chosen_payload, rendition)
    inner_representation_id = native_representation_identity(
        NAMESPACE,
        digest,
        derived_digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    inner = NativeRepresentation(
        NAMESPACE,
        source_id,
        digest,
        derived_digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(covered),
        inner_representation_id,
    )
    outer = ConvertedRepresentation(
        representation=inner,
        rendition_id=rendition.rendition_id,
    )
    record = SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        "application/pdf",
        len(PDF_BYTES),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
        conversion_renditions=(rendition,),
        converted_representations=(outer,),
    )
    return VerifiedConvertedRepresentation(
        source=record,
        representation=outer,
        conversion=VerifiedConversionRendition(
            rendition=rendition,
            source_bytes=PDF_BYTES,
            derived_bytes=DERIVED_BYTES,
        ),
        payload=covered,
    )


def _converted_citation(
    verified: VerifiedConvertedRepresentation,
    *,
    quote: str | None = None,
    char_end: int | None = None,
    locator: SourceLocator | None = None,
) -> DocumentCitation:
    return DocumentCitation(
        span_id="span-converted-1",
        representation_id=verified.representation.representation_id,
        unit_id="d1",
        locator=locator if locator is not None else verified.payload.units[0].locator,
        char_start=0,
        char_end=char_end if char_end is not None else len(DERIVED_TEXT),
        quote=quote if quote is not None else DERIVED_TEXT,
    )


class TestDocumentCitationValue:
    def test_legacy_representation_id_may_be_non_hex(self) -> None:
        citation = _pdf_citation(_pdf_record_and_verified()[2])
        assert citation.representation_id == PDF_REPRESENTATION_ID

    def test_blank_ids_are_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        citation = _pdf_citation(verified)
        for field in ("span_id", "representation_id", "unit_id"):
            kwargs = {
                "span_id": citation.span_id,
                "representation_id": citation.representation_id,
                "unit_id": citation.unit_id,
            }
            kwargs[field] = "   "
            with pytest.raises(ValueError):
                DocumentCitation(
                    span_id=kwargs["span_id"],
                    representation_id=kwargs["representation_id"],
                    unit_id=kwargs["unit_id"],
                    locator=citation.locator,
                    char_start=citation.char_start,
                    char_end=citation.char_end,
                    quote=citation.quote,
                )

    def test_locator_must_be_a_strict_source_locator(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        citation = _pdf_citation(verified)
        with pytest.raises(ValueError):
            DocumentCitation(
                span_id=citation.span_id,
                representation_id=citation.representation_id,
                unit_id=citation.unit_id,
                locator=("pdf_page", (("page", 1),)),  # type: ignore[arg-type]
                char_start=citation.char_start,
                char_end=citation.char_end,
                quote=citation.quote,
            )

    def test_boolean_offsets_are_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            _pdf_citation(verified, char_start=True)
        with pytest.raises(ValueError):
            _pdf_citation(verified, char_end=False)

    def test_reversed_or_empty_offsets_are_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            _pdf_citation(verified, char_start=3, char_end=3)
        with pytest.raises(ValueError):
            _pdf_citation(verified, char_start=4, char_end=2)

    def test_negative_start_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            DocumentCitation(
                span_id="s",
                representation_id=PDF_REPRESENTATION_ID,
                unit_id="page:1",
                locator=SourceLocator(kind="pdf_page", coordinates=(("page", 1),)),
                char_start=-1,
                char_end=2,
                quote=PAGE_ONE_TEXT[0:2],
            )

    def test_empty_quote_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            _pdf_citation(verified, quote="")

    def test_quote_is_kept_exactly_without_normalization(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        quote = PAGE_TWO_TEXT[8:14]
        citation = _pdf_citation(verified, page=2, with_label=True, quote=quote)
        assert citation.quote == quote


class TestLegacyPdfCitationVerification:
    def test_valid_page_one_citation_without_label_passes(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        verify_document_citation(verified, _pdf_citation(verified), namespace=NAMESPACE)

    def test_valid_page_two_citation_with_printed_label_passes(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        verify_document_citation(
            verified,
            _pdf_citation(verified, page=2, with_label=True),
            namespace=NAMESPACE,
        )

    def test_missing_printed_label_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=2, with_label=False),
                namespace=NAMESPACE,
            )

    def test_unexpected_printed_label_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=1, with_label=True, label="i"),
                namespace=NAMESPACE,
            )

    def test_wrong_printed_label_value_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=2, with_label=True, label="vii"),
                namespace=NAMESPACE,
            )

    def test_swapped_page_and_unit_id_are_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=1, unit_id="page:2"),
                namespace=NAMESPACE,
            )

    def test_wrong_page_quote_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, quote="not the page text"),
                namespace=NAMESPACE,
            )

    def test_ocr_required_page_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified(
            modes=("text", "ocr_required"),
        )
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=2, with_label=True),
                namespace=NAMESPACE,
            )

    def test_failed_page_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified(
            modes=("failed", "text"),
        )
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified, page=1),
                namespace=NAMESPACE,
            )

    def test_representation_mismatch_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        citation = _pdf_citation(verified)
        wrong = DocumentCitation(
            span_id=citation.span_id,
            representation_id="other-representation",
            unit_id=citation.unit_id,
            locator=citation.locator,
            char_start=citation.char_start,
            char_end=citation.char_end,
            quote=citation.quote,
        )
        with pytest.raises(ValueError):
            verify_document_citation(verified, wrong, namespace=NAMESPACE)

    def test_namespace_mismatch_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _pdf_citation(verified),
                namespace="other-namespace",
            )


class TestNativeCitationVerification:
    def test_valid_exact_unicode_quote_passes(self) -> None:
        verified = _native_verified()
        verify_document_citation(verified, _native_citation(verified), namespace=NAMESPACE)

    def test_subrange_quote_passes(self) -> None:
        verified = _native_verified()
        unit = verified.payload.units[0]
        citation = _native_citation(
            verified,
            quote=unit.text[0:5],
            char_end=5,
        )
        verify_document_citation(verified, citation, namespace=NAMESPACE)

    def test_wrong_locator_is_refused(self) -> None:
        verified = _native_verified()
        unit = verified.payload.units[0]
        wrong_locator = SourceLocator(
            kind="text_range",
            coordinates=(("line_end", unit.locator.coordinates[0][1] + 1), ("line_start", 1)),
        )
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _native_citation(verified, locator=wrong_locator),
                namespace=NAMESPACE,
            )

    def test_wrong_quote_is_refused(self) -> None:
        verified = _native_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _native_citation(verified, quote="fabricated text"),
                namespace=NAMESPACE,
            )

    def test_representation_mismatch_is_refused(self) -> None:
        verified = _native_verified()
        citation = _native_citation(verified)
        wrong = DocumentCitation(
            span_id=citation.span_id,
            representation_id="a" * 64,
            unit_id=citation.unit_id,
            locator=citation.locator,
            char_start=citation.char_start,
            char_end=citation.char_end,
            quote=citation.quote,
        )
        with pytest.raises(ValueError):
            verify_document_citation(verified, wrong, namespace=NAMESPACE)

    def test_namespace_mismatch_is_refused(self) -> None:
        verified = _native_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _native_citation(verified),
                namespace="other-namespace",
            )


class TestConvertedCitationVerification:
    def test_valid_exact_unicode_quote_passes(self) -> None:
        verified = _converted_verified()
        verify_document_citation(
            verified,
            _converted_citation(verified),
            namespace=NAMESPACE,
        )

    def test_wrong_quote_is_refused(self) -> None:
        verified = _converted_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _converted_citation(verified, quote="other derived text"),
                namespace=NAMESPACE,
            )

    def test_inner_representation_id_is_not_accepted(self) -> None:
        verified = _converted_verified()
        citation = _converted_citation(verified)
        wrong = DocumentCitation(
            span_id=citation.span_id,
            representation_id=verified.representation.representation.representation_id,
            unit_id=citation.unit_id,
            locator=citation.locator,
            char_start=citation.char_start,
            char_end=citation.char_end,
            quote=citation.quote,
        )
        with pytest.raises(ValueError):
            verify_document_citation(verified, wrong, namespace=NAMESPACE)

    def test_ocr_required_derived_unit_is_refused(self) -> None:
        ocr_unit = TextUnit(
            unit_id="d1",
            text=DERIVED_TEXT,
            locator=SourceLocator(
                kind="text_range",
                coordinates=(("line_end", 1), ("line_start", 1)),
            ),
            status="ocr_required",
        )
        payload = RepresentationPayload(
            representation_schema_version=2,
            media_type="text/plain",
            units=(ocr_unit,),
            coverage=UnitCoverage(expected_unit_ids=("d1",), omissions=()),
            status="ocr_required",
            warnings=(),
        )
        verified = _converted_verified(payload=payload)
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                DocumentCitation(
                    span_id="span-converted-ocr",
                    representation_id=verified.representation.representation_id,
                    unit_id="d1",
                    locator=ocr_unit.locator,
                    char_start=0,
                    char_end=len(DERIVED_TEXT),
                    quote=DERIVED_TEXT,
                ),
                namespace=NAMESPACE,
            )

    def test_namespace_mismatch_is_refused(self) -> None:
        verified = _converted_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified,
                _converted_citation(verified),
                namespace="other-namespace",
            )


class TestEvidenceDispatch:
    def test_wrong_evidence_type_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(
                verified.page_texts,
                _pdf_citation(verified),
                namespace=NAMESPACE,
            )

    def test_non_document_citation_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(verified, "not a citation", namespace=NAMESPACE)  # type: ignore[arg-type]

    def test_blank_namespace_is_refused(self) -> None:
        _, _, verified = _pdf_record_and_verified()
        with pytest.raises(ValueError):
            verify_document_citation(verified, _pdf_citation(verified), namespace="  ")
