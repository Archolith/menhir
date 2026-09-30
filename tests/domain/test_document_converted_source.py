"""Domain tests for converted-evidence contracts bound to conversion lineage."""

from __future__ import annotations

import hashlib

import pytest

from menhir.domain.document_conversion import (
    ConversionRendition,
    VerifiedConversionRendition,
    conversion_rendition_identity,
)
from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    VerifiedConvertedRepresentation,
    converted_representation_identity,
    verify_converted_quote,
    with_conversion_coverage,
)
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    representation_payload_digest,
    verify_native_quote,
)
from menhir.domain.document_source import (
    AcquisitionReceipt,
    SourceRecord,
    source_identity,
)

NAMESPACE = "converted-source-test"

_PARSER_ID = "derived-parser"
_PARSER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
_NORMALIZER = "none"
_CONVERTER_ID = "universal-converter"
_CONVERTER_VERSION = "2.0.0"
_CONVERTED_AT = "2026-09-29T00:00:00+00:00"

ORIGINAL = b"original pdf-ish bytes"
DERIVED_TEXT = "R\u00e9sum\u00e9 na\u00efve \u2014 em dash end"
DERIVED = DERIVED_TEXT.encode("utf-8")


def _payload(
    media_type: str = "text/plain",
    text: str = DERIVED_TEXT,
    warnings: tuple[str, ...] = (),
) -> RepresentationPayload:
    unit = TextUnit(
        unit_id="u1",
        text=text,
        locator=SourceLocator(
            kind="text_range",
            coordinates=(("line_end", 1), ("line_start", 1)),
        ),
        status="text",
    )
    return RepresentationPayload(
        representation_schema_version=2,
        media_type=media_type,
        units=(unit,),
        coverage=UnitCoverage(expected_unit_ids=("u1",), omissions=()),
        status="ready",
        warnings=warnings,
    )


def _rendition(
    record: SourceRecord,
    derived_digest: str,
    *,
    fidelity: str = "complete",
    omissions: tuple[str, ...] = (),
    warnings: tuple[str, ...] = (),
    converted_at: str = _CONVERTED_AT,
    output_media_type: str = "text/plain",
) -> ConversionRendition:
    source_id = source_identity(record.namespace, record.content_hash)
    rendition_id = conversion_rendition_identity(
        namespace=record.namespace,
        source_id=source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=converted_at,
        output_media_type=output_media_type,
        fidelity=fidelity,
        omissions=omissions,
        warnings=warnings,
    )
    return ConversionRendition(
        namespace=record.namespace,
        source_id=source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=converted_at,
        output_media_type=output_media_type,
        fidelity=fidelity,
        omissions=omissions,
        warnings=warnings,
        rendition_id=rendition_id,
    )


def _inner(
    record: SourceRecord,
    payload: RepresentationPayload,
    derived_digest: str,
) -> NativeRepresentation:
    representation_id = native_representation_identity(
        record.namespace,
        record.content_hash,
        derived_digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    return NativeRepresentation(
        record.namespace,
        record.source_id,
        record.content_hash,
        derived_digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(payload),
        representation_id,
    )


def _record(
    raw: bytes = ORIGINAL,
    media_type: str = "application/pdf",
    natives: tuple[NativeRepresentation, ...] = (),
    renditions: tuple[ConversionRendition, ...] = (),
    converted: tuple[ConvertedRepresentation, ...] = (),
) -> SourceRecord:
    digest = hashlib.sha256(raw).hexdigest()
    source_id = source_identity(NAMESPACE, digest)
    return SourceRecord(
        source_id,
        NAMESPACE,
        digest,
        media_type,
        len(raw),
        (AcquisitionReceipt("r1", source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
        native_representations=natives,
        conversion_renditions=renditions,
        converted_representations=converted,
    )


def _verified(
    *,
    payload: RepresentationPayload | None = None,
    rendition: ConversionRendition | None = None,
    source_bytes: bytes = ORIGINAL,
    derived_bytes: bytes = DERIVED,
    inventory: bool = True,
) -> VerifiedConvertedRepresentation:
    chosen_payload = payload if payload is not None else _payload()
    covered = with_conversion_coverage(
        chosen_payload,
        rendition
        if rendition is not None
        else _rendition(
            _record(),
            hashlib.sha256(derived_bytes).hexdigest(),
        ),
    )
    record = _record()
    derived_digest = hashlib.sha256(derived_bytes).hexdigest()
    chosen_rendition = rendition if rendition is not None else _rendition(
        record, derived_digest
    )
    inner = _inner(record, covered, derived_digest)
    outer = ConvertedRepresentation(
        representation=inner,
        rendition_id=chosen_rendition.rendition_id,
    )
    members = (outer,) if inventory else ()
    record = _record(
        renditions=(chosen_rendition,),
        converted=members,
    )
    return VerifiedConvertedRepresentation(
        source=record,
        representation=outer,
        conversion=VerifiedConversionRendition(
            rendition=chosen_rendition,
            source_bytes=source_bytes,
            derived_bytes=derived_bytes,
        ),
        payload=covered,
    )


class TestConvertedRepresentationIdentity:
    def test_identity_is_deterministic_tagged_sha256(self) -> None:
        first = converted_representation_identity("a" * 64, "b" * 64)
        second = converted_representation_identity("a" * 64, "b" * 64)
        assert first == second
        assert len(first) == 64
        assert first != converted_representation_identity("b" * 64, "a" * 64)

    def test_non_hex_ids_are_refused(self) -> None:
        with pytest.raises(ValueError):
            converted_representation_identity("not-hex", "b" * 64)
        with pytest.raises(ValueError):
            converted_representation_identity("a" * 64, "A" * 64)

    def test_same_derived_bytes_different_receipts_stay_distinct(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        payload = _payload()
        inner = _inner(record, payload, derived_digest)
        first = _rendition(record, derived_digest, converted_at="2026-09-29T00:00:00+00:00")
        second = _rendition(record, derived_digest, converted_at="2026-09-29T01:00:00+00:00")
        assert first.rendition_id != second.rendition_id
        outer_first = ConvertedRepresentation(representation=inner, rendition_id=first.rendition_id)
        outer_second = ConvertedRepresentation(representation=inner, rendition_id=second.rendition_id)
        assert outer_first.representation_id != outer_second.representation_id
        assert outer_first.representation.representation_id == (
            outer_second.representation.representation_id
        )

    def test_delegated_source_id_and_namespace(self) -> None:
        verified = _verified()
        assert verified.representation.source_id == verified.source.source_id
        assert verified.representation.namespace == NAMESPACE


class TestWithConversionCoverage:
    def test_clean_complete_receipt_leaves_ready_payload_equal(self) -> None:
        record = _record()
        rendition = _rendition(record, hashlib.sha256(DERIVED).hexdigest())
        payload = _payload()
        assert with_conversion_coverage(payload, rendition) is payload

    def test_output_media_mismatch_is_refused(self) -> None:
        record = _record()
        rendition = _rendition(
            record,
            hashlib.sha256(DERIVED).hexdigest(),
            output_media_type="text/html",
        )
        with pytest.raises(ValueError):
            with_conversion_coverage(_payload(), rendition)

    def test_receipt_warnings_and_omissions_propagate_in_order_deduped(self) -> None:
        record = _record()
        rendition = _rendition(
            record,
            hashlib.sha256(DERIVED).hexdigest(),
            fidelity="partial",
            omissions=("formula cells lost", "hidden sheets lost"),
            warnings=("tables flattened",),
        )
        payload = _payload(warnings=("pre-existing warning", "tables flattened"))
        covered = with_conversion_coverage(payload, rendition)
        assert covered.status == "partial"
        assert covered.warnings == ("pre-existing warning", "tables flattened")
        assert covered.coverage.omissions == ("formula cells lost", "hidden sheets lost")
        assert payload.warnings == ("pre-existing warning", "tables flattened")
        assert payload.coverage.omissions == ()

    def test_unknown_fidelity_appends_explicit_warning_and_downgrades(self) -> None:
        record = _record()
        rendition = _rendition(
            record,
            hashlib.sha256(DERIVED).hexdigest(),
            fidelity="unknown",
        )
        covered = with_conversion_coverage(_payload(), rendition)
        assert covered.status == "partial"
        assert covered.warnings == ("Conversion fidelity is unknown.",)

    def test_complete_fidelity_with_warning_downgrades_ready(self) -> None:
        record = _record()
        rendition = _rendition(
            record,
            hashlib.sha256(DERIVED).hexdigest(),
            warnings=("layout approximate",),
        )
        covered = with_conversion_coverage(_payload(), rendition)
        assert covered.status == "partial"

    def test_non_ready_status_is_never_promoted(self) -> None:
        record = _record()
        rendition = _rendition(record, hashlib.sha256(DERIVED).hexdigest())
        ready = _payload()
        partial = RepresentationPayload(
            representation_schema_version=2,
            media_type="text/plain",
            units=ready.units,
            coverage=UnitCoverage(expected_unit_ids=("u1",), omissions=()),
            status="partial",
            warnings=("existing issue",),
        )
        assert with_conversion_coverage(partial, rendition).status == "partial"


class TestVerifiedConvertedRepresentation:
    def test_valid_construction_and_eligibility(self) -> None:
        verified = _verified()
        assert verified.complete_record_eligible is True

    def test_unknown_fidelity_refuses_verification(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        rendition = _rendition(record, derived_digest, fidelity="unknown")
        with pytest.raises(ValueError):
            _verified(rendition=rendition)

    def test_tampered_derived_bytes_refuse(self) -> None:
        with pytest.raises(ValueError):
            _verified(rendition=_rendition(_record(), hashlib.sha256(DERIVED).hexdigest()),
                      derived_bytes=b"tampered derived bytes that differ entirely")

    def test_tampered_source_bytes_refuse(self) -> None:
        with pytest.raises(ValueError):
            _verified(source_bytes=b"tampered original bytes!!")

    def test_wrong_source_size_refuses(self) -> None:
        with pytest.raises(ValueError):
            _verified(source_bytes=ORIGINAL + b"extra")

    def test_missing_inventory_membership_refuses(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        rendition = _rendition(record, derived_digest)
        payload = _payload()
        covered = with_conversion_coverage(payload, rendition)
        inner = _inner(record, covered, derived_digest)
        outer = ConvertedRepresentation(representation=inner, rendition_id=rendition.rendition_id)
        record_without_inventory = _record(natives=(inner,), renditions=(rendition,))
        with pytest.raises(ValueError):
            VerifiedConvertedRepresentation(
                source=record_without_inventory,
                representation=outer,
                conversion=VerifiedConversionRendition(
                    rendition=rendition,
                    source_bytes=ORIGINAL,
                    derived_bytes=DERIVED,
                ),
                payload=covered,
            )

    def test_missing_receipt_inventory_membership_refuses(self) -> None:
        verified = _verified()
        other_receipt = _rendition(verified.source, hashlib.sha256(DERIVED).hexdigest(),
            converted_at="2026-09-29T03:00:00Z")
        foreign_conversion = VerifiedConversionRendition(other_receipt, ORIGINAL, DERIVED)
        with pytest.raises(ValueError, match="receipt must be a member"):
            VerifiedConvertedRepresentation(verified.source, verified.representation,
                foreign_conversion, verified.payload)

    def test_receipt_association_mismatch_refuses(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        first = _rendition(record, derived_digest)
        second = _rendition(record, derived_digest, converted_at="2026-09-29T02:00:00+00:00")
        payload = _payload()
        covered = with_conversion_coverage(payload, first)
        inner = _inner(record, covered, derived_digest)
        record_with_first = _record(
            natives=(inner,),
            renditions=(first,),
            converted=(
                ConvertedRepresentation(
                    representation=inner,
                    rendition_id=first.rendition_id,
                ),
            ),
        )
        with pytest.raises(ValueError):
            VerifiedConvertedRepresentation(
                source=record_with_first,
                representation=ConvertedRepresentation(
                    representation=inner,
                    rendition_id=second.rendition_id,
                ),
                conversion=VerifiedConversionRendition(
                    rendition=second,
                    source_bytes=ORIGINAL,
                    derived_bytes=DERIVED,
                ),
                payload=covered,
            )

    def test_foreign_source_receipt_refuses(self) -> None:
        verified = _verified()
        other = _record(raw=b"another original entirely")
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        foreign = _rendition(other, derived_digest)
        covered = with_conversion_coverage(_payload(), foreign)
        inner = _inner(other, covered, derived_digest)
        outer = ConvertedRepresentation(representation=inner, rendition_id=foreign.rendition_id)
        with pytest.raises(ValueError):
            VerifiedConvertedRepresentation(
                source=verified.source,
                representation=outer,
                conversion=VerifiedConversionRendition(
                    rendition=foreign,
                    source_bytes=b"another original entirely",
                    derived_bytes=DERIVED,
                ),
                payload=covered,
            )

    def test_payload_missing_receipt_coverage_refuses(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        rendition = _rendition(record, derived_digest, warnings=("lossy layout",))
        payload = _payload()
        covered = with_conversion_coverage(payload, rendition)
        inner = _inner(record, covered, derived_digest)
        outer = ConvertedRepresentation(representation=inner, rendition_id=rendition.rendition_id)
        record_with_all = _record(
            natives=(inner,),
            renditions=(rendition,),
            converted=(outer,),
        )
        with pytest.raises(ValueError):
            VerifiedConvertedRepresentation(
                source=record_with_all,
                representation=outer,
                conversion=VerifiedConversionRendition(
                    rendition=rendition,
                    source_bytes=ORIGINAL,
                    derived_bytes=DERIVED,
                ),
                payload=payload,
            )

    def test_partial_conversion_is_not_complete_record_eligible(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        rendition = _rendition(
            record,
            derived_digest,
            fidelity="partial",
            omissions=("formulas lost",),
        )
        verified = _verified(rendition=rendition)
        assert verified.payload.status == "partial"
        assert verified.complete_record_eligible is False

    def test_complete_fidelity_with_warning_is_not_eligible(self) -> None:
        record = _record()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        rendition = _rendition(
            record,
            derived_digest,
            warnings=("layout approximate",),
        )
        verified = _verified(rendition=rendition)
        assert verified.payload.status == "partial"
        assert verified.complete_record_eligible is False


class TestVerifyConvertedQuote:
    def test_exact_unicode_quote_on_derived_locator(self) -> None:
        verified = _verified()
        unit = verified.payload.units[0]
        start = unit.text.index("na\u00efve")
        end = start + len("na\u00efve")
        verify_converted_quote(
            verified,
            namespace=NAMESPACE,
            unit_id=unit.unit_id,
            locator=unit.locator,
            char_start=start,
            char_end=end,
            quote="na\u00efve",
        )

    def test_wrong_namespace_refuses(self) -> None:
        verified = _verified()
        unit = verified.payload.units[0]
        with pytest.raises(ValueError):
            verify_converted_quote(
                verified,
                namespace="other-namespace",
                unit_id=unit.unit_id,
                locator=unit.locator,
                char_start=0,
                char_end=1,
                quote=unit.text[0],
            )

    def test_original_locator_is_not_automatically_mapped(self) -> None:
        verified = _verified()
        unit = verified.payload.units[0]
        original_locator = SourceLocator(kind="pdf_page", coordinates=(("page", 1),))
        with pytest.raises(ValueError):
            verify_converted_quote(
                verified,
                namespace=NAMESPACE,
                unit_id=unit.unit_id,
                locator=original_locator,
                char_start=0,
                char_end=1,
                quote=unit.text[0],
            )

    def test_wrong_quote_offsets_refuse(self) -> None:
        verified = _verified()
        unit = verified.payload.units[0]
        with pytest.raises(ValueError):
            verify_converted_quote(
                verified,
                namespace=NAMESPACE,
                unit_id=unit.unit_id,
                locator=unit.locator,
                char_start=0,
                char_end=4,
                quote="zzzz",
            )


class TestNativeRejectionUnchanged:
    def test_native_verifier_still_refuses_derived_parsed_digest(self) -> None:
        record = _record()
        payload = _payload()
        derived_digest = hashlib.sha256(DERIVED).hexdigest()
        inner = _inner(record, payload, derived_digest)
        with pytest.raises(ValueError):
            verify_native_quote(
                namespace=NAMESPACE,
                source_bytes=ORIGINAL,
                parsed_bytes=DERIVED,
                representation=inner,
                payload=payload,
                unit_id="u1",
                locator=payload.units[0].locator,
                char_start=0,
                char_end=4,
                quote=DERIVED_TEXT[:4],
            )

    def test_native_verifier_still_accepts_true_native(self) -> None:
        record = _record(raw=DERIVED, media_type="text/plain")
        payload = _payload()
        native_digest = hashlib.sha256(DERIVED).hexdigest()
        representation_id = native_representation_identity(
            record.namespace,
            record.content_hash,
            native_digest,
            parser_id=_PARSER_ID,
            parser_version=_PARSER_VERSION,
            parser_settings_digest=_SETTINGS_DIGEST,
            normalizer_version=_NORMALIZER,
        )
        native = NativeRepresentation(
            record.namespace,
            record.source_id,
            record.content_hash,
            native_digest,
            _PARSER_ID,
            _PARSER_VERSION,
            _SETTINGS_DIGEST,
            _NORMALIZER,
            representation_payload_digest(payload),
            representation_id,
        )
        verify_native_quote(
            namespace=NAMESPACE,
            source_bytes=DERIVED,
            parsed_bytes=DERIVED,
            representation=native,
            payload=payload,
            unit_id="u1",
            locator=payload.units[0].locator,
            char_start=0,
            char_end=4,
            quote=DERIVED_TEXT[:4],
        )
