"""Tests for DocumentSourceRepository: offline input fencing, online persistence.

Offline tests must never touch the graph: the fake adapter raises on any use, so
every refusal there proves validation happens BEFORE I/O. Online tests run
against the disposable test instance via ``test_neo4j_repo``.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest

from menhir.domain.document_source import (
    AcquisitionReceipt,
    PageCoverage,
    PageStatus,
    Representation,
    SourceRecord,
    representation_digest,
    representation_identity,
    source_identity,
)
from menhir.infrastructure.document_source_repository import (
    DocumentSourceConflictError,
    DocumentSourceCorruptionError,
    DocumentSourceRepository,
)


class _RefusingAdapter:
    """Fails the test if any graph I/O is attempted."""

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("unexpected graph I/O during offline input validation")

    def execute_write(self, work: Any) -> Any:
        raise AssertionError("unexpected graph transaction during offline input validation")


def _tag() -> str:
    return f"docsrc-{uuid.uuid4().hex[:10]}"


def _receipt(source_id: str, receipt_id: str = "r1") -> AcquisitionReceipt:
    return AcquisitionReceipt(
        receipt_id=receipt_id,
        source_id=source_id,
        origin_url="https://example.test/source.pdf",
        retrieved_at="2026-09-28T00:00:00+00:00",
        retrieved_at_basis="server-header",
    )


def _record(source_bytes: bytes, namespace: str, receipt_id: str = "r1") -> SourceRecord:
    content_hash = hashlib.sha256(source_bytes).hexdigest()
    source_id = source_identity(namespace, content_hash)
    return SourceRecord(
        source_id=source_id,
        namespace=namespace,
        content_hash=content_hash,
        media_type="application/pdf",
        byte_size=len(source_bytes),
        acquisition_receipts=(_receipt(source_id, receipt_id),),
        representations=(),
        created_at="2026-09-28T00:00:00+00:00",
        revision=1,
    )


def _representation(
    namespace: str,
    content_hash: str,
    source_id: str,
    page_texts: tuple[str, ...],
    revision: int,
    *,
    parser_version: str = "1.0.0",
) -> Representation:
    settings_digest = hashlib.sha256(b"settings").hexdigest()
    return Representation(
        representation_id=representation_identity(
            namespace,
            content_hash,
            parser_id="test-parser",
            parser_version=parser_version,
            parser_settings_digest=settings_digest,
            normalizer_version="norm-1",
        ),
        source_id=source_id,
        parser_id="test-parser",
        parser_version=parser_version,
        parser_settings_digest=settings_digest,
        normalizer_version="norm-1",
        hash_algorithm="sha256",
        byte_digest=representation_digest(page_texts),
        page_coverage=PageCoverage(
            total_pages=len(page_texts),
            pages=tuple(
                PageStatus(page=index, mode="text") for index in range(1, len(page_texts) + 1)
            ),
        ),
        created_at="2026-09-28T00:00:01+00:00",
        revision=revision,
    )


def _repo(neo4j: Any) -> DocumentSourceRepository:
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    return repo


# ---------------------------------------------------------------------------
# Offline: malformed inputs and limits must be refused before any graph I/O.
# ---------------------------------------------------------------------------


class TestOfflineInputFencing:
    def test_max_source_bytes_must_be_a_positive_integer(self) -> None:
        for bad in (0, -1, True, 1.5, "16"):
            with pytest.raises(ValueError):
                DocumentSourceRepository(_RefusingAdapter(), max_source_bytes=bad)

    def test_create_refuses_revision_other_than_one(self) -> None:
        source_bytes = b"payload"
        record = _record(source_bytes, "alpha")
        stale = SourceRecord(
            source_id=record.source_id,
            namespace=record.namespace,
            content_hash=record.content_hash,
            media_type=record.media_type,
            byte_size=record.byte_size,
            acquisition_receipts=record.acquisition_receipts,
            representations=(),
            created_at=record.created_at,
            revision=2,
        )
        repo = DocumentSourceRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.create(stale, source_bytes)

    def test_create_refuses_existing_representations(self) -> None:
        source_bytes = b"payload"
        namespace = "alpha"
        content_hash = hashlib.sha256(source_bytes).hexdigest()
        source_id = source_identity(namespace, content_hash)
        representation = _representation(namespace, content_hash, source_id, ("p1",), 1)
        record = SourceRecord(
            source_id=source_id,
            namespace=namespace,
            content_hash=content_hash,
            media_type="application/pdf",
            byte_size=len(source_bytes),
            acquisition_receipts=(_receipt(source_id),),
            representations=(representation,),
            created_at="2026-09-28T00:00:00+00:00",
            revision=1,
        )
        repo = DocumentSourceRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.create(record, source_bytes)

    def test_create_refuses_wrong_receipt_count(self) -> None:
        source_bytes = b"payload"
        namespace = "alpha"
        content_hash = hashlib.sha256(source_bytes).hexdigest()
        source_id = source_identity(namespace, content_hash)
        receipts = (
            _receipt(source_id, "r1"),
            _receipt(source_id, "r2"),
        )
        record = SourceRecord(
            source_id=source_id,
            namespace=namespace,
            content_hash=content_hash,
            media_type="application/pdf",
            byte_size=len(source_bytes),
            acquisition_receipts=receipts,
            representations=(),
            created_at="2026-09-28T00:00:00+00:00",
            revision=1,
        )
        repo = DocumentSourceRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.create(record, source_bytes)

    def test_create_refuses_hash_size_and_identity_mismatch(self) -> None:
        source_bytes = b"payload"
        record = _record(source_bytes, "alpha")
        repo = DocumentSourceRepository(_RefusingAdapter())
        wrong_hash = SourceRecord(
            source_id=record.source_id,
            namespace=record.namespace,
            content_hash="0" * 64,
            media_type=record.media_type,
            byte_size=record.byte_size,
            acquisition_receipts=record.acquisition_receipts,
            representations=(),
            created_at=record.created_at,
            revision=1,
        )
        with pytest.raises(ValueError):
            repo.create(wrong_hash, source_bytes)
        wrong_size = SourceRecord(
            source_id=record.source_id,
            namespace=record.namespace,
            content_hash=record.content_hash,
            media_type=record.media_type,
            byte_size=record.byte_size + 1,
            acquisition_receipts=record.acquisition_receipts,
            representations=(),
            created_at=record.created_at,
            revision=1,
        )
        with pytest.raises(ValueError):
            repo.create(wrong_size, source_bytes)
        wrong_id = SourceRecord(
            source_id="f" * 64,
            namespace=record.namespace,
            content_hash=record.content_hash,
            media_type=record.media_type,
            byte_size=record.byte_size,
            acquisition_receipts=(_receipt("f" * 64),),
            representations=(),
            created_at=record.created_at,
            revision=1,
        )
        with pytest.raises(ValueError):
            repo.create(wrong_id, source_bytes)

    def test_create_refuses_oversized_bytes_before_io(self) -> None:
        repo = DocumentSourceRepository(_RefusingAdapter(), max_source_bytes=8)
        with pytest.raises(ValueError):
            repo.create(_record(b"0123456789", "alpha"), b"0123456789")

    def test_append_and_add_refuse_bad_revision_namespace_and_ids(self) -> None:
        repo = DocumentSourceRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.append_receipt(
                namespace="alpha",
                source_id="a" * 64,
                expected_revision=0,
                receipt=_receipt("a" * 64),
            )
        with pytest.raises(ValueError):
            repo.append_receipt(
                namespace="",
                source_id="a" * 64,
                expected_revision=1,
                receipt=_receipt("a" * 64),
            )
        with pytest.raises(ValueError):
            repo.add_representation(
                namespace="alpha",
                source_id="a" * 64,
                expected_revision=0,
                representation=_representation(
                    "alpha", "0" * 64, "a" * 64, ("p1",), 1
                ),
                page_texts=("p1",),
            )
        with pytest.raises(ValueError):
            repo.add_representation(
                namespace="alpha",
                source_id="b" * 64,
                expected_revision=1,
                representation=_representation(
                    "alpha", "0" * 64, "a" * 64, ("p1",), 1
                ),
                page_texts=("p1",),
            )

    def test_reads_refuse_blank_namespaces_before_io(self) -> None:
        repo = DocumentSourceRepository(_RefusingAdapter())
        for namespace in ("", "  ", None):
            with pytest.raises(ValueError):
                repo.get(namespace=namespace, source_id="a" * 64)
            with pytest.raises(ValueError):
                repo.get_bytes(namespace=namespace, source_id="a" * 64)
            with pytest.raises(ValueError):
                repo.get_verified(
                    namespace=namespace,
                    source_id="a" * 64,
                    representation_id="b" * 64,
                )


# ---------------------------------------------------------------------------
# Online: live disposable-Neo4j behavior.
# ---------------------------------------------------------------------------


class TestOnlineSourcePersistence:
    pytestmark = [pytest.mark.online]

    def test_create_then_exact_replay_returns_same_record(self, test_neo4j_repo) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"bytes-{_tag()}".encode("utf-8")
        record = _record(source_bytes, "ns-a")
        created = repo.create(record, source_bytes)
        assert created == record
        replayed = repo.create(record, source_bytes)
        assert replayed == record

    def test_get_with_absent_explicit_revision_returns_none(self, test_neo4j_repo) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"absent-rev-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        assert repo.get(namespace="ns-a", source_id=record.source_id, revision=99) is None
        assert repo.get(namespace="ns-a", source_id=record.source_id, revision=1) == record
        assert repo.get(namespace="ns-a", source_id=record.source_id) == record

    def test_same_bytes_in_two_namespaces_get_distinct_ids_and_refuse_cross_reads(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"shared-{_tag()}".encode("utf-8")
        first = repo.create(_record(source_bytes, "ns-one"), source_bytes)
        second = repo.create(_record(source_bytes, "ns-two"), source_bytes)
        assert first.source_id != second.source_id
        assert repo.get(namespace="ns-one", source_id=second.source_id) is None
        assert repo.get(namespace="ns-three", source_id=first.source_id) is None
        assert repo.get_bytes(namespace="ns-two", source_id=first.source_id) is None

    def test_receipt_append_preserves_the_old_revision_snapshot(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"append-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        source_id = record.source_id
        second_receipt = _receipt(source_id, "r2")
        appended = repo.append_receipt(
            namespace="ns-a",
            source_id=source_id,
            expected_revision=1,
            receipt=second_receipt,
        )
        assert appended.revision == 2
        assert appended.acquisition_receipts == (
            record.acquisition_receipts[0],
            second_receipt,
        )
        original = repo.get(namespace="ns-a", source_id=source_id, revision=1)
        assert original == record
        head = repo.get(namespace="ns-a", source_id=source_id)
        assert head == appended

    def test_stale_expected_revision_is_refused_but_identical_replay_is_allowed(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"stale-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        source_id = record.source_id
        receipt = _receipt(source_id, "r2")
        appended = repo.append_receipt(
            namespace="ns-a",
            source_id=source_id,
            expected_revision=1,
            receipt=receipt,
        )
        assert appended.revision == 2
        with pytest.raises(DocumentSourceConflictError):
            repo.append_receipt(
                namespace="ns-a",
                source_id=source_id,
                expected_revision=1,
                receipt=_receipt(source_id, "r3"),
            )
        replayed = repo.append_receipt(
            namespace="ns-a",
            source_id=source_id,
            expected_revision=1,
            receipt=receipt,
        )
        assert replayed == appended

    def test_duplicate_receipt_id_on_another_source_rolls_back_the_whole_transaction(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        first_bytes = f"rollback-a-{_tag()}".encode("utf-8")
        first = repo.create(_record(first_bytes, "ns-a", "shared-receipt"), first_bytes)
        second_bytes = f"rollback-b-{_tag()}".encode("utf-8")
        second = _record(second_bytes, "ns-a")
        clashing = SourceRecord(
            source_id=second.source_id,
            namespace=second.namespace,
            content_hash=second.content_hash,
            media_type=second.media_type,
            byte_size=second.byte_size,
            acquisition_receipts=(_receipt(second.source_id, "shared-receipt"),),
            representations=(),
            created_at=second.created_at,
            revision=1,
        )
        with pytest.raises(DocumentSourceConflictError):
            repo.create(clashing, second_bytes)
        assert repo.get(namespace="ns-a", source_id=second.source_id) is None
        assert repo.get(namespace="ns-a", source_id=first.source_id) == first

    def test_representation_persists_verifies_and_survives_reopen(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"reps-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        page_texts = (f"page one {record.source_id}", "page two")
        representation = _representation(
            "ns-a", record.content_hash, record.source_id, page_texts, 1
        )
        updated = repo.add_representation(
            namespace="ns-a",
            source_id=record.source_id,
            expected_revision=1,
            representation=representation,
            page_texts=page_texts,
        )
        assert updated.revision == 2
        assert repo.get(namespace="ns-a", source_id=record.source_id, revision=1) == record

        reopened = DocumentSourceRepository(test_neo4j_repo)
        verified = reopened.get_verified(
            namespace="ns-a",
            source_id=record.source_id,
            representation_id=representation.representation_id,
        )
        assert verified is not None
        assert verified.source == updated
        assert verified.representation == representation
        assert verified.source_bytes == source_bytes
        assert verified.page_texts == page_texts
        assert repo.get_verified(
            namespace="ns-b",
            source_id=record.source_id,
            representation_id=representation.representation_id,
        ) is None
        assert repo.get_verified(
            namespace="ns-a",
            source_id=record.source_id,
            representation_id="f" * 64,
        ) is None

    def test_get_verified_absent_in_chosen_snapshot_returns_none(self, test_neo4j_repo) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"hist-rep-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        page_texts = ("historical page",)
        representation = _representation(
            "ns-a", record.content_hash, record.source_id, page_texts, 1
        )
        repo.add_representation(
            namespace="ns-a",
            source_id=record.source_id,
            expected_revision=1,
            representation=representation,
            page_texts=page_texts,
        )
        assert repo.get_verified(
            namespace="ns-a",
            source_id=record.source_id,
            representation_id=representation.representation_id,
            source_revision=1,
        ) is None
        verified = repo.get_verified(
            namespace="ns-a",
            source_id=record.source_id,
            representation_id=representation.representation_id,
        )
        assert verified is not None
        assert verified.page_texts == page_texts

    def test_duplicate_representation_id_with_changed_text_is_refused(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"duprep-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        page_texts = ("original text",)
        representation = _representation(
            "ns-a", record.content_hash, record.source_id, page_texts, 1
        )
        repo.add_representation(
            namespace="ns-a",
            source_id=record.source_id,
            expected_revision=1,
            representation=representation,
            page_texts=page_texts,
        )
        with pytest.raises(DocumentSourceConflictError):
            repo.add_representation(
                namespace="ns-a",
                source_id=record.source_id,
                expected_revision=2,
                representation=representation,
                page_texts=("changed text",),
            )
        assert repo.get(namespace="ns-a", source_id=record.source_id).revision == 2

    def test_byte_hash_payload_and_schema_tampering_is_refused(
        self, test_neo4j_repo
    ) -> None:
        repo = _repo(test_neo4j_repo)
        source_bytes = f"tamper-{_tag()}".encode("utf-8")
        record = repo.create(_record(source_bytes, "ns-a"), source_bytes)
        page_texts = ("tamper me",)
        representation = _representation(
            "ns-a", record.content_hash, record.source_id, page_texts, 1
        )
        repo.add_representation(
            namespace="ns-a",
            source_id=record.source_id,
            expected_revision=1,
            representation=representation,
            page_texts=page_texts,
        )

        tampered_bytes = source_bytes + b"-evil"
        test_neo4j_repo.execute(
            "MATCH (s:DocumentSourceState {source_id:$sid}) "
            "SET s.content_bytes=$cb",
            {"sid": record.source_id, "cb": bytearray(tampered_bytes)},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get_verified(
                namespace="ns-a",
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )

        test_neo4j_repo.execute(
            "MATCH (s:DocumentSourceState {source_id:$sid}) "
            "SET s.content_bytes=$cb",
            {"sid": record.source_id, "cb": bytearray(source_bytes)},
        )
        test_neo4j_repo.execute(
            "MATCH (p:DocumentRepresentationPayload) "
            "WHERE p.source_id = $sid SET p.payload_bytes=$pb",
            {"sid": record.source_id, "pb": bytearray(b'["tampered"]')},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get_verified(
                namespace="ns-a",
                source_id=record.source_id,
                representation_id=representation.representation_id,
            )

        test_neo4j_repo.execute(
            "MATCH (s:DocumentSourceState {source_id:$sid}) SET s.schema_version=2",
            {"sid": record.source_id},
        )
        with pytest.raises(DocumentSourceCorruptionError):
            repo.get(namespace="ns-a", source_id=record.source_id)
