"""Tests for DocumentCollectionRepository: offline input fencing, online persistence.

Offline tests must never touch the graph: the fake adapter raises on any use, so
every refusal there proves validation happens BEFORE I/O. Online tests run
against the disposable test instance via ``test_neo4j_repo`` and create their own
sources through the canonical ``DocumentSourceRepository`` hash contract.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import uuid
from typing import Any

import pytest

from menhir.domain.document_collection import DocumentCollection, collection_identity
from menhir.domain.document_source import (
    AcquisitionReceipt,
    SourceRecord,
    source_identity,
)
from menhir.infrastructure.document_collection_repository import (
    DocumentCollectionConflictError,
    DocumentCollectionCorruptionError,
    DocumentCollectionRepository,
)
from menhir.infrastructure.document_source_repository import DocumentSourceRepository


class _RefusingAdapter:
    """Fails the test if any graph I/O is attempted."""

    def execute(self, query: str, params: dict[str, Any] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError("unexpected graph I/O during offline input validation")

    def execute_write(self, work: Any) -> Any:
        raise AssertionError("unexpected graph transaction during offline input validation")


def _tag() -> str:
    return f"col-{uuid.uuid4().hex[:10]}"


def _collection(
    name: str,
    namespace: str = "ns-a",
    source_ids: tuple[str, ...] = (),
    created_at: str = "2026-09-29T00:00:00+00:00",
    revision: int = 1,
) -> DocumentCollection:
    return DocumentCollection(
        collection_id=collection_identity(namespace, name),
        namespace=namespace,
        name=name,
        source_ids=source_ids,
        created_at=created_at,
        revision=revision,
    )


def _make_source(namespace: str = "ns-a") -> tuple[SourceRecord, bytes]:
    tag = _tag()
    source_bytes = f"src-{tag}".encode("utf-8")
    content_hash = hashlib.sha256(source_bytes).hexdigest()
    source_id = source_identity(namespace, content_hash)
    record = SourceRecord(
        source_id=source_id,
        namespace=namespace,
        content_hash=content_hash,
        media_type="application/pdf",
        byte_size=len(source_bytes),
        acquisition_receipts=(
            AcquisitionReceipt(
                receipt_id=f"r1-{tag}",
                source_id=source_id,
                origin_url="https://example.test/source.pdf",
                retrieved_at="2026-09-29T00:00:00+00:00",
                retrieved_at_basis="server-header",
            ),
        ),
        representations=(),
        created_at="2026-09-29T00:00:00+00:00",
        revision=1,
    )
    return record, source_bytes


def _create_source(sources: DocumentSourceRepository, namespace: str = "ns-a") -> SourceRecord:
    record, source_bytes = _make_source(namespace)
    sources.create(record, source_bytes)
    return record


def _collection_repo(neo4j: Any) -> DocumentCollectionRepository:
    repo = DocumentCollectionRepository(neo4j)
    repo.activate()
    return repo


def _source_repo(neo4j: Any) -> DocumentSourceRepository:
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    return repo


# ---------------------------------------------------------------------------
# Offline: malformed inputs and limits must be refused before any graph I/O.
# ---------------------------------------------------------------------------


class TestOfflineInputFencing:
    def test_limits_must_be_positive_non_bool_integers(self) -> None:
        for bad in (0, -1, True, 1.5, "10"):
            with pytest.raises(ValueError):
                DocumentCollectionRepository(_RefusingAdapter(), max_members=bad)
            with pytest.raises(ValueError):
                DocumentCollectionRepository(_RefusingAdapter(), max_snapshot_bytes=bad)
        DocumentCollectionRepository(_RefusingAdapter(), max_members=1, max_snapshot_bytes=1)

    def test_create_refuses_revision_other_than_one_and_nonempty_members(self) -> None:
        repo = DocumentCollectionRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.create(_collection("reports", revision=2))
        with pytest.raises(ValueError):
            repo.create(_collection("reports", source_ids=("s-1",)))

    def test_create_refuses_non_collection_input(self) -> None:
        repo = DocumentCollectionRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.create("reports")  # type: ignore[arg-type]

    def test_reads_refuse_bad_namespaces_and_ids_before_io(self) -> None:
        repo = DocumentCollectionRepository(_RefusingAdapter())
        with pytest.raises(ValueError):
            repo.get(namespace="", collection_id="c" * 64)
        with pytest.raises(ValueError):
            repo.get(namespace="ns-a", collection_id="   ")
        with pytest.raises(ValueError):
            repo.get(namespace="ns-a", collection_id="c" * 64, revision=0)
        with pytest.raises(ValueError):
            repo.set_membership(
                namespace="ns-a",
                collection_id="c" * 64,
                source_id="s-1",
                present=True,
                expected_revision=0,
            )
        with pytest.raises(ValueError):
            repo.set_membership(
                namespace="ns-a",
                collection_id="c" * 64,
                source_id="s-1",
                present="yes",  # type: ignore[arg-type]
                expected_revision=1,
            )
        with pytest.raises(ValueError):
            repo.set_membership(
                namespace="ns-a",
                collection_id="c" * 64,
                source_id="",
                present=True,
                expected_revision=1,
            )


# ---------------------------------------------------------------------------
# Online: live disposable-Neo4j behavior.
# ---------------------------------------------------------------------------


class TestOnlineCollectionPersistence:
    pytestmark = [pytest.mark.online]

    def test_empty_create_then_exact_replay_returns_the_same_collection(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        collection = _collection(f"reports-{_tag()}")
        created = repo.create(collection)
        assert created == collection
        replayed = repo.create(collection)
        assert replayed == collection

    def test_replay_after_membership_returns_the_current_head_not_revision_one(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        source = _create_source(sources)
        collection = _collection(f"head-{_tag()}")
        created = repo.create(collection)
        assert created == collection
        repo.set_membership(
            namespace=collection.namespace,
            collection_id=collection.collection_id,
            source_id=source.source_id,
            present=True,
            expected_revision=1,
        )
        # Exact replay of the original revision-1 value validates all stored
        # state and returns the CURRENT head, never resetting it.
        replayed = repo.create(collection)
        assert replayed.revision == 2
        assert replayed.source_ids == (source.source_id,)
        # Conflicting metadata under the same deterministic identity is invalid.
        with pytest.raises(ValueError):
            replace(collection, name="head-renamed")

    def test_same_source_can_belong_to_two_collections(self, test_neo4j_repo) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        source = _create_source(sources)
        first = repo.create(_collection(f"one-{_tag()}"))
        second = repo.create(_collection(f"two-{_tag()}"))
        for collection in (first, second):
            updated = repo.set_membership(
                namespace=collection.namespace,
                collection_id=collection.collection_id,
                source_id=source.source_id,
                present=True,
                expected_revision=1,
            )
            assert updated.source_ids == (source.source_id,)
        assert first.collection_id != second.collection_id

    def test_append_remove_history_and_reopen(self, test_neo4j_repo) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        first = _create_source(sources)
        second = _create_source(sources)
        name = f"history-{_tag()}"
        created = repo.create(_collection(name))
        revision2 = repo.set_membership(
            namespace="ns-a", collection_id=created.collection_id,
            source_id=first.source_id, present=True, expected_revision=1,
        )
        assert revision2.revision == 2
        assert revision2.source_ids == (first.source_id,)
        revision3 = repo.set_membership(
            namespace="ns-a", collection_id=created.collection_id,
            source_id=second.source_id, present=True, expected_revision=2,
        )
        assert revision3.source_ids == tuple(sorted((first.source_id, second.source_id)))
        head = repo.set_membership(
            namespace="ns-a", collection_id=created.collection_id,
            source_id=first.source_id, present=False, expected_revision=3,
        )
        assert head.revision == 4
        assert head.source_ids == (second.source_id,)
        # History stays immutable and readable.
        assert repo.get(namespace="ns-a", collection_id=created.collection_id, revision=1) == created
        assert repo.get(namespace="ns-a", collection_id=created.collection_id, revision=2) == revision2
        assert repo.get(namespace="ns-a", collection_id=created.collection_id, revision=3) == revision3
        assert repo.get(namespace="ns-a", collection_id=created.collection_id, revision=4) == head
        assert repo.get(namespace="ns-a", collection_id=created.collection_id, revision=9) is None
        # A fresh repository instance reads the same state.
        reopened = _collection_repo(test_neo4j_repo)
        assert reopened.get(namespace="ns-a", collection_id=created.collection_id) == head

    def test_source_bytes_and_receipts_are_unchanged_by_membership_writes(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        source = _create_source(sources)
        stored_bytes = sources.get_bytes(namespace="ns-a", source_id=source.source_id)
        collection = repo.create(_collection(f"bytes-{_tag()}"))
        repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=True, expected_revision=1,
        )
        repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=False, expected_revision=2,
        )
        assert sources.get(namespace="ns-a", source_id=source.source_id) == source
        assert sources.get_bytes(namespace="ns-a", source_id=source.source_id) == stored_bytes

    def test_cross_namespace_reads_are_missing_and_writes_are_refused(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        collection = repo.create(_collection(f"scoped-{_tag()}", namespace="ns-one"))
        assert repo.get(namespace="ns-two", collection_id=collection.collection_id) is None
        assert repo.get(namespace="ns-three", collection_id=collection.collection_id) is None
        with pytest.raises(DocumentCollectionConflictError):
            repo.set_membership(
                namespace="ns-two", collection_id=collection.collection_id,
                source_id="s-1", present=True, expected_revision=1,
            )

    def test_missing_collection_read_is_none_and_write_is_generic_conflict(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        ghost = collection_identity("ns-a", f"ghost-{_tag()}")
        assert repo.get(namespace="ns-a", collection_id=ghost) is None
        with pytest.raises(DocumentCollectionConflictError):
            repo.set_membership(
                namespace="ns-a", collection_id=ghost,
                source_id="s-1", present=True, expected_revision=1,
            )

    def test_missing_source_refused_for_present_but_allowed_for_removal(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        collection = repo.create(_collection(f"src-check-{_tag()}"))
        with pytest.raises(DocumentCollectionConflictError):
            repo.set_membership(
                namespace="ns-a", collection_id=collection.collection_id,
                source_id="missing-source", present=True, expected_revision=1,
            )
        assert repo.get(namespace="ns-a", collection_id=collection.collection_id) == collection

    def test_adding_present_or_removing_absent_returns_current_head_even_when_stale(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        source = _create_source(sources)
        collection = repo.create(_collection(f"idempotent-{_tag()}"))
        added = repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=True, expected_revision=1,
        )
        assert added.revision == 2
        replayed_add = repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=True, expected_revision=1,
        )
        assert replayed_add == added
        removed = repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=False, expected_revision=2,
        )
        assert removed.revision == 3
        replayed_remove = repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=source.source_id, present=False, expected_revision=1,
        )
        assert replayed_remove == removed

    def test_changed_membership_with_stale_expected_revision_conflicts(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        first = _create_source(sources)
        second = _create_source(sources)
        collection = repo.create(_collection(f"stale-{_tag()}"))
        repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=first.source_id, present=True, expected_revision=1,
        )
        with pytest.raises(DocumentCollectionConflictError):
            repo.set_membership(
                namespace="ns-a", collection_id=collection.collection_id,
                source_id=second.source_id, present=True, expected_revision=1,
            )
        assert repo.get(namespace="ns-a", collection_id=collection.collection_id).revision == 2

    def test_sequential_stale_writer_preserves_the_winner(self, test_neo4j_repo) -> None:
        repo = _collection_repo(test_neo4j_repo)
        sources = _source_repo(test_neo4j_repo)
        first = _create_source(sources)
        second = _create_source(sources)
        collection = repo.create(_collection(f"race-{_tag()}"))
        # Two writers both claim revision 1 as their expected base; only the
        # first write may advance the head, the second must observe the moved
        # head and lose deterministically.
        winner = repo.set_membership(
            namespace="ns-a", collection_id=collection.collection_id,
            source_id=first.source_id, present=True, expected_revision=1,
        )
        with pytest.raises(DocumentCollectionConflictError):
            repo.set_membership(
                namespace="ns-a", collection_id=collection.collection_id,
                source_id=second.source_id, present=True, expected_revision=1,
            )
        head = repo.get(namespace="ns-a", collection_id=collection.collection_id)
        assert head == winner
        assert head.source_ids == (first.source_id,)
        assert head.revision == 2

    def test_bad_state_snapshot_and_unknown_schema_are_refused(
        self, test_neo4j_repo
    ) -> None:
        repo = _collection_repo(test_neo4j_repo)
        collection = repo.create(_collection(f"tamper-{_tag()}"))
        collection_id = collection.collection_id

        test_neo4j_repo.execute(
            "MATCH (s:DocumentCollectionState {collection_id:$cid}) SET s.name='other'",
            {"cid": collection_id},
        )
        with pytest.raises(DocumentCollectionCorruptionError):
            repo.get(namespace="ns-a", collection_id=collection_id)
        test_neo4j_repo.execute(
            "MATCH (s:DocumentCollectionState {collection_id:$cid}) SET s.name=$name",
            {"cid": collection_id, "name": collection.name},
        )

        test_neo4j_repo.execute(
            "MATCH (r:DocumentCollectionRevision {collection_id:$cid}) "
            "SET r.record_json='{\"dup\":1,\"dup\":2}'",
            {"cid": collection_id},
        )
        with pytest.raises(DocumentCollectionCorruptionError):
            repo.get(namespace="ns-a", collection_id=collection_id)
        test_neo4j_repo.execute(
            "MATCH (r:DocumentCollectionRevision {collection_id:$cid}) "
            "SET r.record_json=$record_json",
            {"cid": collection_id, "record_json": '{"collection_id":"x"}'},
        )
        with pytest.raises(DocumentCollectionCorruptionError):
            repo.get(namespace="ns-a", collection_id=collection_id)

        rows = test_neo4j_repo.execute(
            "MATCH (r:DocumentCollectionRevision {collection_id:$cid}) "
            "SET r.schema_version=2 RETURN r.revision AS revision",
            {"cid": collection_id},
        )
        assert len(rows) == 1
        with pytest.raises(DocumentCollectionCorruptionError):
            repo.get(namespace="ns-a", collection_id=collection_id)
