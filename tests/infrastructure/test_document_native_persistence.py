"""Native v2 representation persistence flows over the real repository adapter."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict

import pytest

from menhir.domain.document_representation import (
    NativeRepresentation,
    native_representation_identity,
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
from menhir.services.document_parsers import parse_document

_PARSER_ID = "synthetic-parser"
_PARSER_VERSION = "1.0.0"
_SETTINGS_DIGEST = hashlib.sha256(b"settings").hexdigest()


def _tag() -> str:
    return f"nativedoc-{uuid.uuid4().hex[:10]}"


def _record(raw: bytes, namespace: str, media_type: str) -> SourceRecord:
    digest = hashlib.sha256(raw).hexdigest()
    source_id = source_identity(namespace, digest)
    return SourceRecord(
        source_id,
        namespace,
        digest,
        media_type,
        len(raw),
        (AcquisitionReceipt("r1-" + source_id, source_id),),
        (),
        "2026-09-29T00:00:00+00:00",
        1,
    )


def _native(record: SourceRecord, payload: object, *, parser_id: str = _PARSER_ID) -> NativeRepresentation:
    representation_id = native_representation_identity(
        record.namespace,
        record.content_hash,
        record.content_hash,
        parser_id=parser_id,
        parser_version=_PARSER_VERSION,
        parser_settings_digest=_SETTINGS_DIGEST,
        normalizer_version="none",
    )
    return NativeRepresentation(
        record.namespace,
        record.source_id,
        record.content_hash,
        record.content_hash,
        parser_id,
        _PARSER_VERSION,
        _SETTINGS_DIGEST,
        "none",
        representation_payload_digest(payload),  # type: ignore[arg-type]
        representation_id,
    )


def _repo(neo4j: object) -> DocumentSourceRepository:
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    return repo


def _add(
    repo: DocumentSourceRepository,
    record: SourceRecord,
    representation: NativeRepresentation,
    payload: object,
    *,
    expected_revision: int = 1,
) -> SourceRecord:
    return repo.add_native_representation(
        namespace=record.namespace,
        source_id=record.source_id,
        expected_revision=expected_revision,
        representation=representation,
        payload=payload,  # type: ignore[arg-type]
    )


@pytest.fixture()
def namespace() -> str:
    return "native-persistence"


class TestNativePersistenceFlows:
    @pytest.mark.online
    def test_html_and_csv_native_flows_survive_reopen(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        for media, raw in (
            ("text/html", f"<p>{_tag()} html body</p>".encode("utf-8")),
            ("text/csv", "id,amount\r\n1,216354.00\r\n".encode("utf-8")),
        ):
            record = _record(raw, namespace, media)
            repo.create(record, raw)
            payload = parse_document(raw, media_type=media)
            representation = _native(record, payload, parser_id=media)
            updated = _add(repo, record, representation, payload)
            assert updated.revision == 2
            assert updated.native_representations == (representation,)
            reopened = DocumentSourceRepository(test_neo4j_repo)
            verified = reopened.get_verified_native(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
            assert verified is not None
            assert verified.source == updated
            assert verified.representation == representation
            assert verified.payload == payload
            assert verified.source_bytes == raw

    @pytest.mark.online
    def test_receipt_after_native_append_preserves_inventory_and_schema(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"receipt-after-native {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        with_native = _add(repo, record, representation, payload)
        current = repo.append_receipt(
            namespace=namespace,
            source_id=record.source_id,
            expected_revision=with_native.revision,
            receipt=AcquisitionReceipt("r2", record.source_id),
        )
        assert current.revision == 3
        assert current.native_representations == (representation,)
        rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid, revision:3}) "
            "RETURN r.schema_version AS version",
            {"sid": record.source_id},
        )
        assert rows == [{"version": 2}]

    @pytest.mark.online
    def test_stale_exact_replay_returns_current_head(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"stale-replay {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        head = _add(repo, record, representation, payload)
        replayed = _add(repo, record, representation, payload, expected_revision=1)
        assert replayed == head

    @pytest.mark.online
    def test_stale_changed_write_is_conflicted(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"stale-write {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        head = _add(repo, record, representation, payload)
        other = _native(record, payload, parser_id="second-parser")
        with pytest.raises(DocumentSourceConflictError):
            _add(repo, record, other, payload, expected_revision=1)
        assert repo.get(namespace=namespace, source_id=record.source_id) == head

    @pytest.mark.online
    def test_changed_payload_same_parser_identity_is_conflicted(
        self, test_neo4j_repo, namespace
    ) -> None:
        from dataclasses import replace
        from menhir.domain.document_representation import representation_payload_digest

        repo = _repo(test_neo4j_repo)
        raw = f"changed-payload {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        _add(repo, record, representation, payload)
        tampered = replace(payload, warnings=("changed",))
        changed_representation = replace(
            representation, payload_digest=representation_payload_digest(tampered)
        )
        with pytest.raises(DocumentSourceConflictError):
            _add(repo, record, changed_representation, tampered, expected_revision=2)
        assert repo.get(namespace=namespace, source_id=record.source_id).revision == 2

    @pytest.mark.online
    def test_original_only_historical_read_and_wrong_namespace(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"historical {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        _add(repo, record, representation, payload)
        assert (
            repo.get_verified_native(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
                source_revision=1,
            )
            is None
        )
        assert (
            repo.get_verified_native(
                namespace="foreign",
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
            is None
        )
        verified = repo.get_verified_native(
            namespace=namespace,
            source_id=record.source_id,
            representation_id=representation.representation_id,
        )
        assert verified is not None
        assert verified.source_bytes == raw


class TestNativeTamperingAndCompatibility:
    @pytest.mark.online
    def test_payload_schema_and_metadata_tampering_is_refused_but_bytes_still_work(
        self, test_neo4j_repo, namespace
    ) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"tamper-native {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        _add(repo, record, representation, payload)

        test_neo4j_repo.execute(
            "MATCH (p:DocumentRepresentationPayload) WHERE p.source_id = $sid "
            "SET p.payload_bytes=$pb",
            {"sid": record.source_id, "pb": bytearray(b'{"evil":true}')},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get_verified_native(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )
        assert repo.get_bytes(namespace=namespace, source_id=record.source_id) == raw

        test_neo4j_repo.execute(
            "MATCH (p:DocumentRepresentationPayload) WHERE p.source_id = $sid "
            "SET p.payload_bytes=$pb, p.schema_version=99",
            {"sid": record.source_id, "pb": bytearray(json.dumps(
                json.loads(json.dumps(_payload_value(payload))), sort_keys=True,
                ensure_ascii=False, separators=(",", ":")).encode("utf-8"))},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get_verified_native(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )

        canonical = json.dumps(
            _payload_value(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        test_neo4j_repo.execute(
            "MATCH (p:DocumentRepresentationPayload) WHERE p.source_id = $sid "
            "SET p.payload_bytes=$pb, p.schema_version=2, p.representation_json=$rj",
            {
                "sid": record.source_id,
                "pb": bytearray(canonical),
                "rj": json.dumps(
                    {**asdict(representation), "payload_digest": "b" * 64},
                    sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                ),
            },
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get_verified_native(
                namespace=namespace,
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )

    @pytest.mark.online
    def test_unknown_snapshot_schema_fails_visibly(self, test_neo4j_repo, namespace) -> None:
        repo = _repo(test_neo4j_repo)
        raw = f"unknown-schema {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "text/plain")
        repo.create(record, raw)
        payload = parse_document(raw, media_type="text/plain")
        representation = _native(record, payload)
        _add(repo, record, representation, payload)
        test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid}) SET r.schema_version=7",
            {"sid": record.source_id},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get(namespace=namespace, source_id=record.source_id)
        assert repo.get_bytes(namespace=namespace, source_id=record.source_id) == raw

    @pytest.mark.online
    def test_v1_pdf_compatibility_is_preserved(self, test_neo4j_repo, namespace) -> None:
        from menhir.domain.document_source import (
            PageCoverage,
            PageStatus,
            Representation,
            representation_digest,
            representation_identity,
        )

        repo = _repo(test_neo4j_repo)
        raw = f"%PDF compat {_tag()}".encode("utf-8")
        record = _record(raw, namespace, "application/pdf")
        repo.create(record, raw)
        old_shape = asdict(record)
        del old_shape["native_representations"]
        old_shape.pop("conversion_renditions")
        old_shape.pop("converted_representations")
        rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentSourceRevision {source_id:$sid, revision:1}) "
            "RETURN r.schema_version AS version, r.record_json AS data",
            {"sid": record.source_id},
        )
        assert rows == [
            {
                "version": 1,
                "data": json.dumps(
                    old_shape, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
            }
        ]
        pages = ("compat page one",)
        legacy = Representation(
            representation_identity(
                namespace,
                record.content_hash,
                parser_id="legacy-parser",
                parser_version="1.0.0",
                parser_settings_digest=_SETTINGS_DIGEST,
                normalizer_version="none",
            ),
            record.source_id,
            "legacy-parser",
            "1.0.0",
            _SETTINGS_DIGEST,
            "none",
            "sha256",
            representation_digest(pages),
            PageCoverage(1, (PageStatus(1, mode="text"),)),
            "2026-09-29T00:00:00+00:00",
            1,
        )
        updated = repo.add_representation(
            namespace=namespace,
            source_id=record.source_id,
            expected_revision=1,
            representation=legacy,
            page_texts=pages,
        )
        assert updated.representations == (legacy,)
        verified = repo.get_verified(
            namespace=namespace,
            source_id=record.source_id,
            representation_id=legacy.representation_id,
        )
        assert verified is not None
        assert verified.page_texts == pages
        assert verified.source_bytes == raw
        assert repo.get_verified_native(
            namespace=namespace,
            source_id=record.source_id,
            representation_id=legacy.representation_id,
        ) is None


def _payload_value(payload: object) -> dict:
    from menhir.domain.document_representation import RepresentationPayload

    assert isinstance(payload, RepresentationPayload)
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
