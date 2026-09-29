from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from menhir.domain.document_source import AcquisitionReceipt, SourceRecord, source_identity
from menhir.infrastructure.document_source_repository import (
    DocumentSourceConflictError,
    DocumentSourceRepository,
)


def _source(namespace="atomic-source", data=b"document bytes"):
    digest = hashlib.sha256(data).hexdigest()
    identity = source_identity(namespace, digest)
    return SourceRecord(
        identity, namespace, digest, "application/pdf", len(data),
        (AcquisitionReceipt("initial", identity),), (), "2026-09-28T12:00:00Z", 1,
    )


@pytest.mark.online
def test_concurrent_receipt_appends_preserve_one_winner_and_history(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    assert repo.create(source, b"document bytes") == source

    def append(receipt_id):
        try:
            return repo.append_receipt(
                namespace=source.namespace, source_id=source.source_id, expected_revision=1,
                receipt=AcquisitionReceipt(receipt_id, source.source_id),
            )
        except DocumentSourceConflictError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(append, ["mirror-a", "mirror-b"]))
    successes = [result for result in outcomes if isinstance(result, SourceRecord)]
    conflicts = [result for result in outcomes if isinstance(result, DocumentSourceConflictError)]
    assert len(successes) == len(conflicts) == 1
    current = repo.get(namespace=source.namespace, source_id=source.source_id)
    assert current == successes[0]
    assert current.revision == 2
    assert len(current.acquisition_receipts) == 2
    assert repo.get(namespace=source.namespace, source_id=source.source_id, revision=1) == source
    assert test_neo4j_repo.execute("MATCH (n:Entity) RETURN count(n) AS count") == [{"count": 0}]
    assert test_neo4j_repo.execute("MATCH (n:Episodic) RETURN count(n) AS count") == [{"count": 0}]


@pytest.mark.online
def test_receipt_collision_rolls_back_new_source_and_snapshot(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    first = _source(data=b"first")
    second = _source(data=b"second")
    repo.create(first, b"first")
    with pytest.raises(DocumentSourceConflictError):
        repo.create(second, b"second")
    assert repo.get(namespace=second.namespace, source_id=second.source_id) is None
    assert repo.get(namespace=first.namespace, source_id=first.source_id) == first
    assert test_neo4j_repo.execute(
        "MATCH (n:DocumentSourceRevision) RETURN count(n) AS count"
    ) == [{"count": 1}]

@pytest.mark.online
def test_create_replay_returns_current_without_rewinding(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    current = repo.append_receipt(
        namespace=source.namespace, source_id=source.source_id, expected_revision=1,
        receipt=AcquisitionReceipt("mirror", source.source_id),
    )
    assert repo.create(source, b"document bytes") == current
    assert repo.get(namespace=source.namespace, source_id=source.source_id, revision=99) is None


@pytest.mark.online
def test_raw_byte_reads_refuse_corruption_and_unknown_schema(test_neo4j_repo):
    from menhir.infrastructure.document_source_repository import DocumentSourceCorruptionError

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    test_neo4j_repo.execute(
        "MATCH (s:DocumentSourceState {source_id:$id}) SET s.content_bytes=$bytes",
        {"id": source.source_id, "bytes": b"tampered bytes"},
    )
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_bytes(namespace=source.namespace, source_id=source.source_id)
    test_neo4j_repo.execute(
        "MATCH (s:DocumentSourceState {source_id:$id}) SET s.content_bytes=$bytes, s.schema_version=2",
        {"id": source.source_id, "bytes": b"document bytes"},
    )
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_bytes(namespace=source.namespace, source_id=source.source_id)
    assert repo.get_bytes(namespace="foreign", source_id=source.source_id) is None


@pytest.mark.online
def test_snapshot_identity_tamper_refuses_read_and_write(test_neo4j_repo):
    import json
    from menhir.infrastructure.document_source_repository import DocumentSourceCorruptionError

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    rows = test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN r.record_json AS data")
    snapshot = json.loads(rows[0]["data"])
    snapshot["namespace"] = "foreign"
    test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) SET r.record_json=$data", {"data": json.dumps(snapshot)})
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get(namespace=source.namespace, source_id=source.source_id)
    with pytest.raises(DocumentSourceCorruptionError):
        repo.append_receipt(namespace=source.namespace, source_id=source.source_id,
                            expected_revision=1, receipt=AcquisitionReceipt("mirror", source.source_id))
    assert test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN count(r) AS count") == [{"count": 1}]
    # Raw access is independent of representation/snapshot decoding.
    assert repo.get_bytes(namespace=source.namespace, source_id=source.source_id) == b"document bytes"


@pytest.mark.online
def test_wrong_namespace_write_does_not_touch_state(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    query = "MATCH (s:DocumentSourceState) RETURN properties(s) AS data"
    before = test_neo4j_repo.execute(query)
    with pytest.raises(KeyError):
        repo.append_receipt(namespace="foreign", source_id=source.source_id,
                            expected_revision=1, receipt=AcquisitionReceipt("mirror", source.source_id))
    assert test_neo4j_repo.execute(query) == before


@pytest.mark.online
def test_representation_history_missing_payload_and_replay_corruption(test_neo4j_repo):
    from menhir.domain.document_source import PageCoverage, PageStatus, Representation, representation_digest, representation_identity
    from menhir.infrastructure.document_source_repository import DocumentSourceCorruptionError

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    settings = hashlib.sha256(b"{}").hexdigest()
    texts = ("exact frozen quote",)
    rep = Representation(
        representation_identity(source.namespace, source.content_hash, parser_id="synthetic",
            parser_version="1", parser_settings_digest=settings, normalizer_version="1"),
        source.source_id, "synthetic", "1", settings, "1", "sha256", representation_digest(texts),
        PageCoverage(1, (PageStatus(1, mode="text"),)), "2026-09-29T00:00:00Z", 1,
    )
    repo.add_representation(namespace=source.namespace, source_id=source.source_id,
                            expected_revision=1, representation=rep, page_texts=texts)
    assert repo.get_verified(namespace=source.namespace, source_id=source.source_id,
                             representation_id=rep.representation_id, source_revision=1) is None
    assert repo.get_verified(namespace=source.namespace, source_id=source.source_id,
                             representation_id=rep.representation_id, source_revision=99) is None
    test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) SET p.schema_version=99")
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_verified(namespace=source.namespace, source_id=source.source_id,
                          representation_id=rep.representation_id)
    assert repo.get_bytes(namespace=source.namespace, source_id=source.source_id) == b"document bytes"
    test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) SET p.schema_version=1")
    test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) SET p.payload_bytes=$data", {"data": b"[]"})
    with pytest.raises(DocumentSourceCorruptionError):
        repo.add_representation(namespace=source.namespace, source_id=source.source_id,
                                expected_revision=1, representation=rep, page_texts=texts)
    test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) DELETE p")
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_verified(namespace=source.namespace, source_id=source.source_id,
                          representation_id=rep.representation_id)


@pytest.mark.online
def test_create_replay_cannot_repair_missing_snapshot(test_neo4j_repo):
    from menhir.infrastructure.document_source_repository import DocumentSourceCorruptionError

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) DELETE r")
    with pytest.raises(DocumentSourceCorruptionError):
        repo.create(source, b"document bytes")
    assert test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN count(r) AS count") == [{"count": 0}]


@pytest.mark.online
def test_duplicate_json_and_unknown_representation_leave_raw_bytes_accessible(test_neo4j_repo):
    from menhir.infrastructure.document_source_repository import DocumentSourceCorruptionError

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = _source()
    repo.create(source, b"document bytes")
    raw = test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN r.record_json AS data")[0]["data"]
    duplicate = '{"revision":1,' + raw[1:]
    test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) SET r.record_json=$data", {"data":duplicate})
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get(namespace=source.namespace,source_id=source.source_id)
    assert repo.get_bytes(namespace=source.namespace,source_id=source.source_id) == b"document bytes"
    test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) SET r.record_json=$data, r.schema_version=99", {"data":raw})
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get(namespace=source.namespace,source_id=source.source_id)
    assert repo.get_bytes(namespace=source.namespace,source_id=source.source_id) == b"document bytes"


@pytest.mark.online
def test_non_pdf_legacy_representation_write_rolls_back(test_neo4j_repo):
    from dataclasses import replace
    from menhir.domain.document_source import PageCoverage, PageStatus, Representation, representation_digest, representation_identity

    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    source = replace(_source(),media_type="text/plain")
    repo.create(source,b"document bytes")
    settings = hashlib.sha256(b"{}").hexdigest()
    rep = Representation(
        representation_identity(source.namespace,source.content_hash,parser_id="synthetic",parser_version="1",
                                parser_settings_digest=settings,normalizer_version="1"),
        source.source_id,"synthetic","1",settings,"1","sha256",representation_digest(("text",)),
        PageCoverage(1,(PageStatus(1,mode="text"),)),"2026-09-29T00:00:00Z",1)
    with pytest.raises(ValueError,match="physical-page representations require application/pdf"):
        repo.add_representation(namespace=source.namespace,source_id=source.source_id,expected_revision=1,
                                representation=rep,page_texts=("text",))
    assert repo.get(namespace=source.namespace,source_id=source.source_id) == source
    assert repo.get_bytes(namespace=source.namespace,source_id=source.source_id) == b"document bytes"
    assert test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) RETURN count(p) AS count") == [{"count":0}]
