"""Independent transaction and compatibility checks for native persistence."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import hashlib
import json

import pytest

from menhir.domain.document_source import (
    AcquisitionReceipt, SourceRecord, source_identity, Representation,
    PageCoverage, PageStatus, representation_identity, representation_digest,
)
from menhir.domain.document_representation import (
    NativeRepresentation, native_representation_identity, representation_payload_digest,
    pdf_payload,
)
from menhir.infrastructure.document_source_repository import (
    DocumentSourceRepository, DocumentSourceConflictError, DocumentSourceCorruptionError,
)
from menhir.services.document_parsers import parse_document


def source(raw=b"native original", media="text/plain"):
    digest = hashlib.sha256(raw).hexdigest()
    sid = source_identity("native-atomic", digest)
    return SourceRecord(sid, "native-atomic", digest, media, len(raw),
        (AcquisitionReceipt("initial", sid),), (), "2026-09-29T00:00:00Z", 1)


def native(record, payload, version="1"):
    settings = hashlib.sha256(b"[]").hexdigest()
    rid = native_representation_identity(record.namespace, record.content_hash, record.content_hash,
        parser_id="synthetic", parser_version=version, parser_settings_digest=settings, normalizer_version="none")
    return NativeRepresentation(record.namespace, record.source_id, record.content_hash, record.content_hash,
        "synthetic", version, settings, "none", representation_payload_digest(payload), rid)


def add(repo, record, rep, payload, revision=1):
    return repo.add_native_representation(namespace=record.namespace, source_id=record.source_id,
        expected_revision=revision, representation=rep, payload=payload)


@pytest.mark.online
def test_native_revision_race_has_one_winner_without_orphan_payload(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    record = source()
    repo.create(record, b"native original")
    payload = parse_document(b"native original", media_type="text/plain")
    reps = [native(record, payload, "a"), native(record, payload, "b")]
    def attempt(rep):
        try:
            return add(repo, record, rep, payload)
        except DocumentSourceConflictError as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, reps))
    assert sum(isinstance(outcome, SourceRecord) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, DocumentSourceConflictError) for outcome in outcomes) == 1
    assert test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) RETURN count(p) AS n") == [{"n": 1}]
    assert test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN count(r) AS n") == [{"n": 2}]


@pytest.mark.online
def test_conflicting_payload_rolls_back_all_new_write_effects(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    record = source()
    repo.create(record, b"native original")
    payload = parse_document(b"native original", media_type="text/plain")
    rep = native(record, payload)
    # A conflicting reserved payload identity forces failure after the source lock.
    test_neo4j_repo.execute("CREATE (p:DocumentRepresentationPayload {representation_id:$id, namespace:'foreign', source_id:'foreign'})",
        {"id": rep.representation_id})
    before = test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state")
    with pytest.raises((DocumentSourceConflictError, DocumentSourceCorruptionError)):
        add(repo, record, rep, payload)
    assert test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state") == before
    assert repo.get(namespace=record.namespace, source_id=record.source_id) == record
    assert test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN count(r) AS n") == [{"n": 1}]


@pytest.mark.online
def test_v1_json_unchanged_and_mixed_pdf_inventory_survives_v2(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    raw = b"%PDF synthetic original"
    record = source(raw, "application/pdf")
    repo.create(record, raw)
    old_shape = asdict(record)
    old_shape.pop("native_representations")
    old_shape.pop("conversion_renditions")
    old_shape.pop("converted_representations")
    rows = test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision {revision:1}) RETURN r.schema_version AS version, r.record_json AS data")
    assert rows == [{"version": 1, "data": json.dumps(old_shape, ensure_ascii=False, sort_keys=True, separators=(",", ":"))}]
    settings = hashlib.sha256(b"[]").hexdigest()
    pages = ("Original PDF text",)
    legacy = Representation(representation_identity(record.namespace, record.content_hash,
        parser_id="legacy", parser_version="1", parser_settings_digest=settings, normalizer_version="none"),
        record.source_id, "legacy", "1", settings, "none", "sha256", representation_digest(pages),
        PageCoverage(1, (PageStatus(1, mode="text"),)), "2026-09-29T00:00:00Z", 1)
    v2 = repo.add_representation(namespace=record.namespace, source_id=record.source_id,
        expected_revision=1, representation=legacy, page_texts=pages)
    verified_pdf = repo.get_verified(namespace=record.namespace, source_id=record.source_id,
        representation_id=legacy.representation_id)
    payload = pdf_payload(verified_pdf)
    rep = native(record, payload)
    v3 = add(repo, record, rep, payload, revision=v2.revision)
    assert v3.representations == (legacy,)
    assert v3.native_representations == (rep,)
    assert repo.get_verified(namespace=record.namespace, source_id=record.source_id,
        representation_id=legacy.representation_id).page_texts == pages
    assert repo.get_verified_native(namespace=record.namespace, source_id=record.source_id,
        representation_id=rep.representation_id, source_revision=2) is None
    current = repo.append_receipt(namespace=record.namespace, source_id=record.source_id,
        expected_revision=3, receipt=AcquisitionReceipt("mirror", record.source_id))
    assert current.revision == 4
    assert add(repo, record, rep, payload) == current
    assert repo.create(record, raw) == current
    assert repo.get(namespace=record.namespace, source_id=record.source_id, revision=2) == v2
    assert repo.get_verified_native(namespace=record.namespace, source_id=record.source_id,
        representation_id=rep.representation_id).source == current


@pytest.mark.online
def test_foreign_native_write_and_bad_media_leave_state_unchanged(test_neo4j_repo):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    record = source()
    repo.create(record, b"native original")
    payload = parse_document(b"native original", media_type="text/plain")
    rep = native(record, payload)
    query = "MATCH (s:DocumentSourceState) RETURN properties(s) AS data"
    before = test_neo4j_repo.execute(query)
    with pytest.raises((ValueError, KeyError)):
        repo.add_native_representation(namespace="foreign", source_id=record.source_id,
            expected_revision=1, representation=rep, payload=payload)
    bad_payload = replace(payload, media_type="text/html")
    bad_rep = replace(rep, payload_digest=representation_payload_digest(bad_payload))
    with pytest.raises(ValueError):
        add(repo, record, bad_rep, bad_payload)
    assert test_neo4j_repo.execute(query) == before
    assert test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) RETURN count(p) AS n") == [{"n": 0}]


@pytest.mark.online
@pytest.mark.parametrize("forged_revision", [1, 3])
def test_native_payload_must_name_its_actual_introduction_revision(test_neo4j_repo, forged_revision):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    record = source()
    repo.create(record, b"native original")
    payload = parse_document(b"native original", media_type="text/plain")
    rep = native(record, payload)
    add(repo, record, rep, payload)
    repo.append_receipt(namespace=record.namespace, source_id=record.source_id,
        expected_revision=2, receipt=AcquisitionReceipt("mirror", record.source_id))
    test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) SET p.source_revision=$revision",
        {"revision": forged_revision})
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_verified_native(namespace=record.namespace, source_id=record.source_id,
            representation_id=rep.representation_id)
    with pytest.raises(DocumentSourceCorruptionError):
        add(repo, record, rep, payload)
    assert repo.get_bytes(namespace=record.namespace, source_id=record.source_id) == b"native original"


@pytest.mark.online
@pytest.mark.parametrize("mutation", [
    "MATCH (p:DocumentRepresentationPayload) SET p.payload_bytes=$bad",
    "MATCH (p:DocumentRepresentationPayload) SET p.schema_version=99",
    "MATCH (p:DocumentRepresentationPayload) SET p.representation_json='{}'",
    "MATCH (p:DocumentRepresentationPayload) DELETE p",
    "MATCH (r:DocumentSourceRevision {revision:2}) SET r.schema_version=99",
])
def test_native_corruption_blocks_reads_and_replay_without_touching_original(test_neo4j_repo, mutation):
    repo = DocumentSourceRepository(test_neo4j_repo)
    repo.activate()
    record = source()
    repo.create(record, b"native original")
    payload = parse_document(b"native original", media_type="text/plain")
    rep = native(record, payload)
    add(repo, record, rep, payload)
    test_neo4j_repo.execute(mutation, {"bad": b"{}"})
    before = test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state")
    with pytest.raises(DocumentSourceCorruptionError):
        repo.get_verified_native(namespace=record.namespace, source_id=record.source_id,
            representation_id=rep.representation_id)
    with pytest.raises(DocumentSourceCorruptionError):
        add(repo, record, rep, payload)
    assert test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state") == before
    assert repo.get_bytes(namespace=record.namespace, source_id=record.source_id) == b"native original"


def test_converted_input_and_oversized_payload_refused_before_graph_access():
    class NoGraph:
        def execute_write(self, callback):
            raise AssertionError("unexpected graph access")
    record = source()
    payload = parse_document(b"native original", media_type="text/plain")
    rep = native(record, payload)
    with pytest.raises(ValueError, match="limit"):
        add(DocumentSourceRepository(NoGraph(), max_source_bytes=1), record, rep, payload)
    derived = hashlib.sha256(b"converted").hexdigest()
    changed = replace(rep, parsed_digest=derived, representation_id=native_representation_identity(
        record.namespace, record.content_hash, derived, parser_id=rep.parser_id,
        parser_version=rep.parser_version, parser_settings_digest=rep.parser_settings_digest,
        normalizer_version=rep.normalizer_version))
    with pytest.raises(ValueError, match="converted"):
        add(DocumentSourceRepository(NoGraph()), record, changed, payload)
