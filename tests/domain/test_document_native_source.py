"""Domain tests for VerifiedNativeRepresentation and native SourceRecord membership."""

from __future__ import annotations

import hashlib

import pytest

from menhir.domain.document_native_source import VerifiedNativeRepresentation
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
    SourceRecord,
    source_identity,
)

NAMESPACE = "native-verified-test"

_PARSER_ID = "synthetic-parser"
_PARSER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()
_NORMALIZER = "none"


def _payload(media_type: str = "text/plain", text: str = "body text") -> RepresentationPayload:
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
        warnings=(),
    )


def _record(
    raw: bytes = b"raw original bytes",
    media_type: str = "text/plain",
    natives: tuple[NativeRepresentation, ...] = (),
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
        natives,
    )


def _native(
    record: SourceRecord,
    payload: RepresentationPayload,
    *,
    parsed_digest: str | None = None,
) -> NativeRepresentation:
    parsed = parsed_digest if parsed_digest is not None else record.content_hash
    representation_id = native_representation_identity(
        record.namespace,
        record.content_hash,
        parsed,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version=_NORMALIZER,
    )
    return NativeRepresentation(
        record.namespace,
        record.source_id,
        record.content_hash,
        parsed,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        _NORMALIZER,
        representation_payload_digest(payload),
        representation_id,
    )


def _verified(
    record: SourceRecord | None = None,
    payload: RepresentationPayload | None = None,
    source_bytes: bytes | None = None,
) -> VerifiedNativeRepresentation:
    chosen = record if record is not None else _record()
    chosen_payload = payload if payload is not None else _payload()
    representation = _native(chosen, chosen_payload)
    record_with_native = SourceRecord(
        chosen.source_id,
        chosen.namespace,
        chosen.content_hash,
        chosen.media_type,
        chosen.byte_size,
        chosen.acquisition_receipts,
        chosen.representations,
        chosen.created_at,
        chosen.revision,
        (representation,),
    )
    return VerifiedNativeRepresentation(
        source=record_with_native,
        representation=representation,
        source_bytes=source_bytes if source_bytes is not None else b"raw original bytes",
        payload=chosen_payload,
    )


class TestVerifiedNativeRepresentationConstruction:
    def test_valid_construction_and_immutable_byte_copy(self) -> None:
        mutable = bytearray(b"raw original bytes")
        verified = _verified(source_bytes=bytes(mutable))
        assert verified.source_bytes == b"raw original bytes"
        assert isinstance(verified.source_bytes, bytes)

    def test_bytearray_input_is_copied_not_aliased(self) -> None:
        mutable = bytearray(b"raw original bytes")
        verified = _verified(source_bytes=mutable)
        mutable[0:3] = b"evil"
        assert verified.source_bytes == b"raw original bytes"

    def test_non_bytes_source_bytes_is_refused(self) -> None:
        with pytest.raises(ValueError):
            _verified(source_bytes="raw original bytes")  # type: ignore[arg-type]


class TestVerifiedNativeRepresentationDigests:
    def test_wrong_source_bytes_hash_is_refused(self) -> None:
        with pytest.raises(ValueError):
            _verified(source_bytes=b"different bytes entirely")

    def test_wrong_source_bytes_size_is_refused(self) -> None:
        with pytest.raises(ValueError):
            _verified(source_bytes=b"raw original bytes plus extra")

    def test_converted_parsed_digest_is_refused(self) -> None:
        record = _record()
        payload = _payload()
        converted = _native(
            record,
            payload,
            parsed_digest=hashlib.sha256(b"converted output").hexdigest(),
        )
        record_with_native = SourceRecord(
            record.source_id,
            record.namespace,
            record.content_hash,
            record.media_type,
            record.byte_size,
            record.acquisition_receipts,
            record.representations,
            record.created_at,
            record.revision,
            (converted,),
        )
        with pytest.raises(ValueError):
            VerifiedNativeRepresentation(
                source=record_with_native,
                representation=converted,
                source_bytes=b"raw original bytes",
                payload=payload,
            )

    def test_payload_digest_mismatch_is_refused(self) -> None:
        payload = _payload()
        other_payload = _payload(text="changed body")
        record = _record()
        wrong = _native(record, other_payload)
        record_with_native = SourceRecord(
            record.source_id,
            record.namespace,
            record.content_hash,
            record.media_type,
            record.byte_size,
            record.acquisition_receipts,
            record.representations,
            record.created_at,
            record.revision,
            (wrong,),
        )
        with pytest.raises(ValueError):
            VerifiedNativeRepresentation(
                source=record_with_native,
                representation=wrong,
                source_bytes=b"raw original bytes",
                payload=payload,
            )


class TestVerifiedNativeRepresentationMembershipAndMedia:
    def test_foreign_member_is_refused(self) -> None:
        other_record = _record(raw=b"other source bytes")
        verified_other = _verified(record=other_record, source_bytes=b"other source bytes")
        with pytest.raises(ValueError):
            VerifiedNativeRepresentation(
                source=_record(),
                representation=verified_other.representation,
                source_bytes=b"raw original bytes",
                payload=_payload(),
            )

    def test_media_type_mismatch_is_refused(self) -> None:
        record = _record(media_type="text/plain")
        payload = _payload(media_type="text/html")
        representation = _native(record, payload)
        record_with_native = SourceRecord(
            record.source_id,
            record.namespace,
            record.content_hash,
            record.media_type,
            record.byte_size,
            record.acquisition_receipts,
            record.representations,
            record.created_at,
            record.revision,
            (representation,),
        )
        with pytest.raises(ValueError):
            VerifiedNativeRepresentation(
                source=record_with_native,
                representation=representation,
                source_bytes=b"raw original bytes",
                payload=payload,
            )


class TestSourceRecordNativeInventoryValidation:
    def test_native_member_foreign_source_id_is_refused(self) -> None:
        record = _record()
        other = _record(raw=b"another source")
        payload = _payload()
        representation = _native(record, payload)
        with pytest.raises(ValueError):
            SourceRecord(
                other.source_id,
                other.namespace,
                other.content_hash,
                other.media_type,
                other.byte_size,
                other.acquisition_receipts,
                other.representations,
                other.created_at,
                other.revision,
                (representation,),
            )

    def test_native_member_foreign_source_digest_is_refused(self) -> None:
        record = _record()
        payload = _payload()
        representation = _native(record, payload)
        with pytest.raises(ValueError):
            SourceRecord(
                record.source_id,
                record.namespace,
                "a" * 64,
                record.media_type,
                record.byte_size,
                record.acquisition_receipts,
                record.representations,
                record.created_at,
                record.revision,
                (representation,),
            )

    def test_duplicate_id_across_inventories_is_refused(self) -> None:
        from menhir.domain.document_source import (
            PageCoverage,
            PageStatus,
            Representation,
            representation_digest,
        )

        record = _record(raw=b"%PDF legacy", media_type="application/pdf")
        payload = _payload(media_type="application/pdf")
        native = _native(record, payload)
        legacy = Representation(
            native.representation_id,
            record.source_id,
            "legacy-parser",
            "1.0.0",
            _SETTINGS_DIGEST,
            _NORMALIZER,
            "sha256",
            representation_digest(("page one",)),
            PageCoverage(1, (PageStatus(1, mode="text"),)),
            "2026-09-29T00:00:00+00:00",
            1,
        )
        with pytest.raises(ValueError):
            SourceRecord(
                record.source_id,
                record.namespace,
                record.content_hash,
                record.media_type,
                record.byte_size,
                record.acquisition_receipts,
                (legacy,),
                record.created_at,
                record.revision,
                (native,),
            )

    def test_empty_inventory_is_the_default(self) -> None:
        record = _record()
        assert record.native_representations == ()
