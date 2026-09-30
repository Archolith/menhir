"""Conversion rendition and converted representation persistence flows."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict

import pytest

from menhir.domain.document_converted_source import (
    ConvertedRepresentation,
    verify_converted_quote,
)
from menhir.domain.document_conversion import (
    ConversionRendition,
    conversion_rendition_identity,
)
from menhir.domain.document_representation import (
    NativeRepresentation,
    RepresentationPayload,
    SourceLocator,
    TextUnit,
    UnitCoverage,
    native_representation_identity,
    representation_payload_bytes,
    representation_payload_digest,
)
from menhir.domain.document_source import (
    AcquisitionReceipt,
    SourceRecord,
    source_identity,
)
from menhir.infrastructure.document_source_repository import (
    DocumentSourceConflictError,
    DocumentSourceCorruptionError,
    DocumentSourceRepository,
)

_CONVERTER_ID = "synthetic-converter"
_CONVERTER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"conversion-settings").hexdigest()
_PARSER_ID = "synthetic-converted-parser"
_PARSER_VERSION = "1.0.0"
_CONVERTED_AT = "2026-09-29T00:00:00+00:00"
_OUTPUT_MEDIA = "text/markdown"


def _tag() -> str:
    return f"convdoc-{uuid.uuid4().hex[:10]}"


def _record(raw: bytes, namespace: str) -> SourceRecord:
    digest = hashlib.sha256(raw).hexdigest()
    source_id = source_identity(namespace, digest)
    return SourceRecord(
        source_id,
        namespace,
        digest,
        "text/plain",
        len(raw),
        (AcquisitionReceipt("r1-" + source_id, source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
    )


def _derived_bytes(tag: str) -> bytes:
    return f"# converted {tag}\n\nThe invoice total is 216354.00 USD.\n".encode("utf-8")


def _rendition(
    record: SourceRecord, derived: bytes, *, settings_digest: str = _SETTINGS_DIGEST
) -> ConversionRendition:
    derived_digest = hashlib.sha256(derived).hexdigest()
    rendition_id = conversion_rendition_identity(
        namespace=record.namespace,
        source_id=record.source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=settings_digest,
        converted_at=_CONVERTED_AT,
        output_media_type=_OUTPUT_MEDIA,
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
        converter_settings_digest=settings_digest,
        converted_at=_CONVERTED_AT,
        output_media_type=_OUTPUT_MEDIA,
        fidelity="complete",
        omissions=(),
        warnings=(),
        rendition_id=rendition_id,
    )


def _partial_rendition(record: SourceRecord, derived: bytes) -> ConversionRendition:
    derived_digest = hashlib.sha256(derived).hexdigest()
    rendition_id = conversion_rendition_identity(
        namespace=record.namespace,
        source_id=record.source_id,
        source_digest=record.content_hash,
        derived_digest=derived_digest,
        converter_id=_CONVERTER_ID,
        converter_version=_CONVERTER_VERSION,
        converter_settings_digest=_SETTINGS_DIGEST,
        converted_at=_CONVERTED_AT,
        output_media_type=_OUTPUT_MEDIA,
        fidelity="partial",
        omissions=("hidden sheet omitted",),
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
        output_media_type=_OUTPUT_MEDIA,
        fidelity="partial",
        omissions=("hidden sheet omitted",),
        warnings=(),
        rendition_id=rendition_id,
    )


def _converted_payload(derived: bytes) -> RepresentationPayload:
    text = derived.decode("utf-8")
    unit = TextUnit(
        unit_id="doc:1",
        text=text,
        locator=SourceLocator("text_range", (("line_end", 3), ("line_start", 1))),
        status="text",
    )
    return RepresentationPayload(
        representation_schema_version=2,
        media_type=_OUTPUT_MEDIA,
        units=(unit,),
        coverage=UnitCoverage(expected_unit_ids=("doc:1",), omissions=()),
        status="ready",
        warnings=(),
    )


def _converted(
    record: SourceRecord, rendition: ConversionRendition, payload: RepresentationPayload
) -> ConvertedRepresentation:
    parsed_digest = rendition.derived_digest
    representation_id = native_representation_identity(
        record.namespace,
        record.content_hash,
        parsed_digest,
        parser_id=_PARSER_ID,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version="none",
    )
    inner = NativeRepresentation(
        record.namespace,
        record.source_id,
        record.content_hash,
        parsed_digest,
        _PARSER_ID,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        "none",
        representation_payload_digest(payload),
        representation_id,
    )
    return ConvertedRepresentation(representation=inner, rendition_id=rendition.rendition_id)


def _repo(neo4j: object) -> DocumentSourceRepository:
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    return repo


def _add_rendition(
    repo: DocumentSourceRepository,
    record: SourceRecord,
    rendition: ConversionRendition,
    derived: bytes,
    *,
    expected_revision: int = 1,
) -> SourceRecord:
    return repo.add_conversion_rendition(
        namespace=record.namespace,
        source_id=record.source_id,
        expected_revision=expected_revision,
        rendition=rendition,
        derived_bytes=derived,
    )


def _add_converted(
    repo: DocumentSourceRepository,
    record: SourceRecord,
    representation: ConvertedRepresentation,
    payload: RepresentationPayload,
    *,
    expected_revision: int = 2,
) -> SourceRecord:
    return repo.add_converted_representation(
        namespace=record.namespace,
        source_id=record.source_id,
        expected_revision=expected_revision,
        representation=representation,
        payload=payload,
    )


def _quote_span(derived: bytes) -> tuple[int, int, str]:
    text = derived.decode("utf-8")
    quote = "216354.00 USD"
    start = text.index(quote)
    return start, start + len(quote), quote


@pytest.fixture()
def namespace() -> str:
    return "conversion-persistence"


class TestConversionPersistenceFlows:
    @pytest.mark.online
    def test_source_rendition_converted_payload_survive_fresh_reread_and_exact_quote(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"original source {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)

        after_rendition = _add_rendition(repo, record, rendition, derived)
        assert after_rendition.revision == 2
        assert after_rendition.conversion_renditions == (rendition,)
        assert after_rendition.converted_representations == ()
        after_converted = _add_converted(repo, record, representation, payload)
        assert after_converted.revision == 3
        assert after_converted.conversion_renditions == (rendition,)
        assert after_converted.converted_representations == (representation,)

        reopened = DocumentSourceRepository(test_neo4j_repo)
        verified_conversion = reopened.get_verified_conversion(
            namespace=namespace,
            source_id=record.source_id,
            rendition_id=rendition.rendition_id,
        )
        assert verified_conversion is not None
        assert verified_conversion.rendition == rendition
        assert verified_conversion.source_bytes == raw
        assert verified_conversion.derived_bytes == derived

        verified = reopened.get_verified_converted(
            namespace=namespace,
            source_id=record.source_id,
            representation_id=representation.representation_id,
        )
        assert verified is not None
        assert verified.source == after_converted
        assert verified.representation == representation
        assert verified.conversion.rendition == rendition
        assert verified.payload == payload
        char_start, char_end, quote = _quote_span(derived)
        verify_converted_quote(
            verified,
            namespace=namespace,
            unit_id="doc:1",
            locator=payload.units[0].locator,
            char_start=char_start,
            char_end=char_end,
            quote=quote,
        )

    @pytest.mark.online
    def test_two_sources_same_namespace_with_unique_receipts(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        for index in range(2):
            raw = f"source-{index} {_tag()}".encode("utf-8")
            record = _record(raw, namespace)
            repo.create(record, raw)
            derived = _derived_bytes(_tag())
            rendition = _rendition(record, derived)
            payload = _converted_payload(derived)
            representation = _converted(record, rendition, payload)
            _add_rendition(repo, record, rendition, derived)
            _add_converted(repo, record, representation, payload)
            reopened = DocumentSourceRepository(test_neo4j_repo)
            verified = reopened.get_verified_converted(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
            assert verified is not None
            assert verified.conversion.source_bytes == raw

    @pytest.mark.online
    def test_partial_omission_rendition_persists_and_wrong_quote_and_namespace_refused(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"partial {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _partial_rendition(record, derived)
        from menhir.domain.document_converted_source import with_conversion_coverage
        payload = with_conversion_coverage(_converted_payload(derived), rendition)
        representation = _converted(record, rendition, payload)
        _add_rendition(repo, record, rendition, derived)
        _add_converted(repo, record, representation, payload)

        reopened = DocumentSourceRepository(test_neo4j_repo)
        verified = reopened.get_verified_converted(
            namespace=namespace,
            source_id=record.source_id,
            representation_id=representation.representation_id,
        )
        assert verified is not None
        char_start, char_end, quote = _quote_span(derived)
        with pytest.raises(ValueError):
            verify_converted_quote(
                verified,
                namespace=namespace,
                unit_id="doc:1",
                locator=payload.units[0].locator,
                char_start=char_start,
                char_end=char_end,
                quote="wrong quote",
            )
        assert (
            reopened.get_verified_converted(
                namespace="foreign",
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
            is None
        )
        assert (
            reopened.get_verified_conversion(
                namespace="foreign",
                source_id=record.source_id,
                rendition_id=rendition.rendition_id,
            )
            is None
        )

    @pytest.mark.online
    def test_changed_settings_produce_new_immutable_rendition_version(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"settings {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        first = _rendition(record, derived)
        payload = _converted_payload(derived)
        first_representation = _converted(record, first, payload)
        _add_rendition(repo, record, first, derived)
        _add_converted(repo, record, first_representation, payload)

        second = _rendition(record, derived, settings_digest=hashlib.sha256(b"v2").hexdigest())
        assert second.rendition_id != first.rendition_id
        second_representation = _converted(record, second, payload)
        after_second = _add_rendition(repo, record, second, derived, expected_revision=3)
        assert after_second.revision == 4
        assert after_second.conversion_renditions == (first, second)
        _add_converted(repo, record, second_representation, payload, expected_revision=4)
        reopened = DocumentSourceRepository(test_neo4j_repo)
        head = reopened.get(namespace=namespace, source_id=record.source_id)
        assert head is not None
        assert len(head.conversion_renditions) == 2
        assert len(head.converted_representations) == 2


class TestConversionReplayAndHistory:
    @pytest.mark.online
    def test_stale_exact_replays_return_current_head(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"replay {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        head_rendition = _add_rendition(repo, record, rendition, derived)
        replayed = _add_rendition(repo, record, rendition, derived, expected_revision=1)
        assert replayed == head_rendition
        head_converted = _add_converted(repo, record, representation, payload)
        replayed_converted = _add_converted(
            repo, record, representation, payload, expected_revision=2
        )
        assert replayed_converted == head_converted

    @pytest.mark.online
    def test_stale_changed_writes_conflict_and_rollback(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"stale {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        head = _add_rendition(repo, record, rendition, derived)
        other = _rendition(record, derived + b"x")
        with pytest.raises(DocumentSourceConflictError):
            _add_rendition(repo, record, other, derived + b"x", expected_revision=1)
        with pytest.raises(DocumentSourceConflictError):
            _add_converted(repo, record, representation, payload, expected_revision=1)
        current = repo.get(namespace=namespace, source_id=record.source_id)
        assert current == head
        assert current is not None and current.conversion_renditions == (rendition,)
        assert current.converted_representations == ()

    @pytest.mark.online
    def test_historical_read_before_introduction_is_none(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"historical {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        _add_rendition(repo, record, rendition, derived)
        _add_converted(repo, record, representation, payload)
        reopened = DocumentSourceRepository(test_neo4j_repo)
        assert (
            reopened.get_verified_conversion(
                namespace=namespace,
                source_id=record.source_id,
                rendition_id=rendition.rendition_id,
                source_revision=1,
            )
            is None
        )
        assert (
            reopened.get_verified_converted(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
                source_revision=1,
            )
            is None
        )
        assert (
            reopened.get_verified_converted(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
                source_revision=2,
            )
            is None
        )


class TestConversionCorruptionAndCompatibility:
    @pytest.mark.online
    def test_derived_bytes_tampering_fails_but_raw_original_still_works(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"tamper {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        _add_rendition(repo, record, rendition, derived)
        _add_converted(repo, record, representation, payload)

        test_neo4j_repo.execute(
            "MATCH (n:DocumentConversionRendition) SET n.derived_bytes=$db",
            {"db": bytearray(b"# tampered")},
        )
        reopened = DocumentSourceRepository(test_neo4j_repo)
        with pytest.raises(DocumentSourceCorruptionError):
            reopened.get_verified_conversion(
                namespace=namespace,
                source_id=record.source_id,
                rendition_id=rendition.rendition_id,
            )
        with pytest.raises(DocumentSourceCorruptionError):
            reopened.get_verified_converted(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
        assert reopened.get_bytes(namespace=namespace, source_id=record.source_id) == raw

    @pytest.mark.online
    def test_unknown_rendition_node_schema_fails_visibly(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"node-schema {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        _add_rendition(repo, record, rendition, derived)
        test_neo4j_repo.execute(
            "MATCH (n:DocumentConversionRendition) SET n.schema_version=99"
        )
        reopened = DocumentSourceRepository(test_neo4j_repo)
        with pytest.raises(DocumentSourceCorruptionError):
            reopened.get_verified_conversion(
                namespace=namespace,
                source_id=record.source_id,
                rendition_id=rendition.rendition_id,
            )
        assert reopened.get_bytes(namespace=namespace, source_id=record.source_id) == raw

    @pytest.mark.online
    def test_unknown_snapshot_schema_fails_but_raw_original_still_works(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"snap-schema {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        _add_rendition(repo, record, rendition, derived)
        _add_converted(repo, record, representation, payload)
        test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid}) SET r.schema_version=7",
            {"sid": record.source_id},
        )
        reopened = DocumentSourceRepository(test_neo4j_repo)
        with pytest.raises(DocumentSourceCorruptionError):
            reopened.get(namespace=namespace, source_id=record.source_id)
        assert reopened.get_bytes(namespace=namespace, source_id=record.source_id) == raw

    @pytest.mark.online
    def test_schema3_snapshot_shape_and_v1_compatibility(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"shape {_tag()}".encode("utf-8")
        record = _record(raw, namespace)
        repo.create(record, raw)
        first_rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid, revision:1}) "
            "RETURN r.schema_version AS version, r.record_json AS data",
            {"sid": record.source_id},
        )
        assert first_rows[0]["version"] == 1
        old_shape = asdict(record)
        del old_shape["native_representations"]
        del old_shape["conversion_renditions"]
        del old_shape["converted_representations"]
        assert first_rows[0]["data"] == json.dumps(
            old_shape, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        derived = _derived_bytes(_tag())
        rendition = _rendition(record, derived)
        payload = _converted_payload(derived)
        representation = _converted(record, rendition, payload)
        _add_rendition(repo, record, rendition, derived)
        _add_converted(repo, record, representation, payload)
        rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid, revision:3}) "
            "RETURN r.schema_version AS version, r.record_json AS data",
            {"sid": record.source_id},
        )
        assert rows[0]["version"] == 3
        shape = json.loads(rows[0]["data"])
        assert set(shape) == {
            "source_id",
            "namespace",
            "content_hash",
            "media_type",
            "byte_size",
            "acquisition_receipts",
            "representations",
            "created_at",
            "revision",
            "native_representations",
            "conversion_renditions",
            "converted_representations",
        }
        assert shape["conversion_renditions"][0]["rendition_id"] == rendition.rendition_id
        assert len(shape["converted_representations"]) == 1
        reopened = DocumentSourceRepository(test_neo4j_repo)
        head = reopened.get(namespace=namespace, source_id=record.source_id)
        assert head is not None
        assert head.conversion_renditions == (rendition,)
        assert head.converted_representations == (representation,)
        assert representation_payload_bytes(payload) == representation_payload_bytes(payload)
