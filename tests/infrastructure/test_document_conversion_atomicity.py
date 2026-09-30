"""Independent live acceptance of immutable supplied conversion lineage."""
import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest

from menhir.domain.document_source import AcquisitionReceipt, SourceRecord, source_identity
from menhir.domain.document_conversion import ConversionRendition, conversion_rendition_identity
from menhir.domain.document_converted_source import (
    ConvertedRepresentation, with_conversion_coverage, verify_converted_quote,
)
from menhir.domain.document_representation import (
    NativeRepresentation, native_representation_identity, representation_payload_digest,
)
from menhir.infrastructure.document_source_repository import (
    DocumentSourceRepository, DocumentSourceConflictError, DocumentSourceCorruptionError,
)
from menhir.services.document_parsers import parse_document

ORIGINAL = b"PK\x03\x04synthetic workbook fixture, not an acquired public record"
DERIVED = b"Amount 216354.00\n"
NAMESPACE = "conversion-proof"
OMISSIONS = ("Hidden sheet omitted", "Formula replaced by displayed value", "Print area clipped")


def fixture(neo4j):
    repo = DocumentSourceRepository(neo4j)
    repo.activate()
    digest = hashlib.sha256(ORIGINAL).hexdigest()
    sid = source_identity(NAMESPACE, digest)
    source = SourceRecord(sid, NAMESPACE, digest,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", len(ORIGINAL),
        (AcquisitionReceipt("synthetic-original", sid, "https://example.test/synthetic.xlsx"),),
        (), "2026-09-29T00:00:00Z", 1)
    repo.create(source, ORIGINAL)
    return repo, source


def rendition(source, settings=b"first"):
    args = dict(namespace=source.namespace, source_id=source.source_id, source_digest=source.content_hash,
        derived_digest=hashlib.sha256(DERIVED).hexdigest(), converter_id="synthetic-fixture-only",
        converter_version="1", converter_settings_digest=hashlib.sha256(settings).hexdigest(),
        converted_at="2026-09-29T00:01:00Z", output_media_type="text/plain", fidelity="partial",
        omissions=OMISSIONS, warnings=("Synthetic conversion; no converter was executed",))
    return ConversionRendition(**args, rendition_id=conversion_rendition_identity(**args))


def representation(source, receipt, version="1", propagate=True):
    payload = parse_document(DERIVED, media_type="text/plain")
    if propagate:
        payload = with_conversion_coverage(payload, receipt)
    settings = hashlib.sha256(b"[]").hexdigest()
    identity = native_representation_identity(source.namespace, source.content_hash,
        receipt.derived_digest, parser_id="synthetic-parser", parser_version=version,
        parser_settings_digest=settings, normalizer_version="none")
    inner = NativeRepresentation(source.namespace, source.source_id, source.content_hash,
        receipt.derived_digest, "synthetic-parser", version, settings, "none",
        representation_payload_digest(payload), identity)
    return ConvertedRepresentation(inner, receipt.rendition_id), payload


def add_rendition(repo, source, receipt, revision=1):
    return repo.add_conversion_rendition(namespace=source.namespace, source_id=source.source_id,
        expected_revision=revision, rendition=receipt, derived_bytes=DERIVED)


def add_representation(repo, source, rep, payload, revision=2):
    return repo.add_converted_representation(namespace=source.namespace, source_id=source.source_id,
        expected_revision=revision, representation=rep, payload=payload)


def verified(repo, source, rep, revision=None):
    return repo.get_verified_converted(namespace=source.namespace, source_id=source.source_id,
        representation_id=rep.representation_id, source_revision=revision)


@pytest.mark.online
def test_supplied_lineage_reopens_preserves_receipt_and_old_citations(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    first = rendition(source)
    add_rendition(repo, source, first)
    rep1, payload1 = representation(source, first)
    head3 = add_representation(repo, source, rep1, payload1)
    second = rendition(source, b"changed-settings")
    assert second.derived_digest == first.derived_digest
    assert second.rendition_id != first.rendition_id
    add_rendition(repo, source, second, revision=3)
    rep2, payload2 = representation(source, second)
    assert rep2.representation.representation_id == rep1.representation.representation_id
    assert rep2.representation_id != rep1.representation_id
    head5 = add_representation(repo, source, rep2, payload2, revision=4)
    reopened = DocumentSourceRepository(test_neo4j_repo)
    for rep in (rep1, rep2):
        result = verified(reopened, source, rep)
        assert result.source == head5
        assert result.source.acquisition_receipts == source.acquisition_receipts
        assert result.conversion.source_bytes == ORIGINAL
        assert result.conversion.derived_bytes == DERIVED
        assert result.payload.status == "partial"
        assert set(OMISSIONS) <= set(result.payload.coverage.omissions)
        assert not result.complete_record_eligible
        unit = result.payload.units[0]
        quote = "216354.00"
        offset = unit.text.index(quote)
        args = dict(namespace=NAMESPACE, unit_id=unit.unit_id, locator=unit.locator,
            char_start=offset, char_end=offset+len(quote), quote=quote)
        verify_converted_quote(result, **args)
        with pytest.raises(ValueError):
            verify_converted_quote(result, **dict(args, namespace="foreign"))
        with pytest.raises(ValueError):
            verify_converted_quote(result, **dict(args, quote="216355.00"))
    assert verified(reopened, source, rep1, revision=3).source == head3
    assert verified(reopened, source, rep2, revision=3) is None
    assert add_rendition(repo, source, first) == head5
    assert add_representation(repo, source, rep1, payload1) == head5
    assert reopened.get_verified_conversion(namespace="foreign", source_id=source.source_id,
        rendition_id=first.rendition_id) is None
    assert reopened.get_verified_converted(namespace="foreign", source_id=source.source_id,
        representation_id=rep1.representation_id) is None


@pytest.mark.online
def test_concurrent_rendition_writes_have_one_winner_and_no_orphans(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    receipts = (rendition(source, b"a"), rendition(source, b"b"))
    def attempt(receipt):
        try:
            return add_rendition(repo, source, receipt)
        except DocumentSourceConflictError as error:
            return error
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, receipts))
    assert sum(isinstance(x, SourceRecord) for x in outcomes) == 1
    assert sum(isinstance(x, DocumentSourceConflictError) for x in outcomes) == 1
    assert test_neo4j_repo.execute("MATCH (r:DocumentConversionRendition) RETURN count(r) AS n") == [{"n": 1}]
    assert test_neo4j_repo.execute("MATCH (r:DocumentSourceRevision) RETURN count(r) AS n") == [{"n": 2}]


@pytest.mark.online
def test_loss_cannot_disappear_and_foreign_writes_change_nothing(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    receipt = rendition(source)
    add_rendition(repo, source, receipt)
    rep, payload = representation(source, receipt, propagate=False)
    query = "MATCH (s:DocumentSourceState) RETURN properties(s) AS state"
    before = test_neo4j_repo.execute(query)
    with pytest.raises(ValueError):
        add_representation(repo, source, rep, payload)
    with pytest.raises((ValueError, KeyError)):
        repo.add_conversion_rendition(namespace="foreign", source_id=source.source_id,
            expected_revision=2, rendition=receipt, derived_bytes=DERIVED)
    assert test_neo4j_repo.execute(query) == before
    assert test_neo4j_repo.execute("MATCH (p:DocumentRepresentationPayload) RETURN count(p) AS n") == [{"n": 0}]


@pytest.mark.online
@pytest.mark.parametrize("mutation", [
    "MATCH (r:DocumentConversionRendition) SET r.derived_bytes=$bad",
    "MATCH (r:DocumentConversionRendition) SET r.schema_version=99",
    "MATCH (r:DocumentConversionRendition) SET r.source_revision=1",
    "MATCH (r:DocumentConversionRendition) SET r.source_revision=3",
    "MATCH (r:DocumentConversionRendition) DELETE r",
    "MATCH (p:DocumentRepresentationPayload) SET p.source_revision=2",
    "MATCH (p:DocumentRepresentationPayload) SET p.source_revision=4",
    "MATCH (p:DocumentRepresentationPayload) SET p.schema_version=99",
    "MATCH (p:DocumentRepresentationPayload) SET p.payload_bytes=$bad",
    "MATCH (s:DocumentSourceRevision {revision:4}) SET s.schema_version=99",
])
def test_conversion_corruption_refuses_evidence_and_replay_preserves_raw(test_neo4j_repo, mutation):
    repo, source = fixture(test_neo4j_repo)
    receipt = rendition(source)
    add_rendition(repo, source, receipt)
    rep, payload = representation(source, receipt)
    add_representation(repo, source, rep, payload)
    repo.append_receipt(namespace=NAMESPACE, source_id=source.source_id, expected_revision=3,
        receipt=AcquisitionReceipt("mirror", source.source_id))
    test_neo4j_repo.execute(mutation, {"bad": b"tampered"})
    query = "MATCH (s:DocumentSourceState) RETURN properties(s) AS state"
    before = test_neo4j_repo.execute(query)
    with pytest.raises(DocumentSourceCorruptionError):
        verified(repo, source, rep)
    with pytest.raises(DocumentSourceCorruptionError):
        add_representation(repo, source, rep, payload)
    assert test_neo4j_repo.execute(query) == before
    assert repo.get_bytes(namespace=NAMESPACE, source_id=source.source_id) == ORIGINAL


@pytest.mark.online
def test_conversion_payload_collision_rolls_back_source_head(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    receipt = rendition(source)
    test_neo4j_repo.execute("CREATE (r:DocumentConversionRendition {rendition_id:$id, namespace:'foreign', source_id:'foreign'})",
        {"id": receipt.rendition_id})
    before = test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state")
    with pytest.raises((DocumentSourceConflictError, DocumentSourceCorruptionError)):
        add_rendition(repo, source, receipt)
    assert test_neo4j_repo.execute("MATCH (s:DocumentSourceState) RETURN properties(s) AS state") == before
    assert repo.get(namespace=NAMESPACE, source_id=source.source_id) == source


@pytest.mark.online
def test_unknown_fidelity_receipt_retained_but_citation_refused(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    original = rendition(source)
    from dataclasses import asdict
    args = asdict(original)
    args.pop("rendition_id")
    args.update(fidelity="unknown", omissions=(), warnings=())
    receipt = ConversionRendition(**args, rendition_id=conversion_rendition_identity(**args))
    head = add_rendition(repo, source, receipt)
    assert repo.get_verified_conversion(namespace=NAMESPACE, source_id=source.source_id,
        rendition_id=receipt.rendition_id).rendition == receipt
    rep, payload = representation(source, receipt)
    with pytest.raises(ValueError):
        add_representation(repo, source, rep, payload)
    assert repo.get(namespace=NAMESPACE, source_id=source.source_id) == head


@pytest.mark.online
def test_replayed_rendition_refuses_different_supplied_bytes(test_neo4j_repo):
    repo, source = fixture(test_neo4j_repo)
    receipt = rendition(source)
    head = add_rendition(repo, source, receipt)
    with pytest.raises(DocumentSourceConflictError, match="different derived bytes"):
        repo.add_conversion_rendition(namespace=NAMESPACE, source_id=source.source_id,
            expected_revision=1, rendition=receipt, derived_bytes=b"different bytes")
    assert repo.get(namespace=NAMESPACE, source_id=source.source_id) == head
