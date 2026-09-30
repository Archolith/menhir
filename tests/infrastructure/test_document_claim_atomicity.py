"""Independent persisted-claim transaction and integrity regressions."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from menhir.domain.document_source import AcquisitionReceipt
from menhir.infrastructure.document_source_repository import DocumentSourceRepository
from menhir.infrastructure.document_claim_repository import (
    DocumentClaimRepository, DocumentClaimCorruptionError,
)
from tests.domain.test_document_claim import _claim, _native_verified, _registry, NATIVE_ONE, NAMESPACE

pytestmark = pytest.mark.online


def setup(graph):
    evidence = _native_verified(NATIVE_ONE)
    sources = DocumentSourceRepository(graph)
    sources.activate()
    original = replace(evidence.source, native_representations=())
    sources.create(original, evidence.source_bytes)
    sources.add_native_representation(namespace=NAMESPACE, source_id=original.source_id,
        expected_revision=1, representation=evidence.representation, payload=evidence.payload)
    repo = DocumentClaimRepository(graph, schemas={"test": _registry()})
    repo.activate()
    return repo, sources, _claim(verified=evidence)


def test_simultaneous_claims_serialize_watermark_and_reads_do_not_write(test_neo4j_repo):
    repo, _, claim = setup(test_neo4j_repo)
    gate = Barrier(2)
    def create(identity):
        gate.wait(timeout=10)
        return repo.create(replace(claim, claim_id=identity), extension_id="test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(create, ["a", "b"]))
    assert sorted(item.namespace_revision for item in outcomes) == [1, 2]
    before = test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) RETURN properties(n) AS state")
    assert repo.namespace_revision(namespace=NAMESPACE) == 2
    for item in outcomes:
        assert repo.get(namespace=NAMESPACE, claim_id=item.verified.claim.claim_id) == item
    assert test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) RETURN properties(n) AS state") == before


def test_identical_concurrent_replay_allocates_one_slot(test_neo4j_repo):
    repo, _, claim = setup(test_neo4j_repo)
    gate = Barrier(2)
    def create(_):
        gate.wait(timeout=10)
        return repo.create(claim, extension_id="test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(create, range(2)))
    assert outcomes[0] == outcomes[1]
    assert repo.namespace_revision(namespace=NAMESPACE) == 1
    assert test_neo4j_repo.execute("MATCH (r:DocumentClaimRecord) RETURN count(r) AS n") == [{"n": 1}]


def test_failure_after_record_creation_rolls_back_namespace_and_record(test_neo4j_repo):
    _, _, claim = setup(test_neo4j_repo)
    class Tx:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def execute(self, query, params=None):
            result = self.wrapped.execute(query, params)
            if "MERGE (r:DocumentClaimRecord" in query:
                raise RuntimeError("injected after claim record")
            return result
    class Adapter:
        def execute_write(self, work):
            return test_neo4j_repo.execute_write(lambda tx: work(Tx(tx)))
    repo = DocumentClaimRepository(Adapter(), schemas={"test": _registry()})
    with pytest.raises(RuntimeError, match="injected"):
        repo.create(claim, extension_id="test")
    assert test_neo4j_repo.execute("MATCH (r:DocumentClaimRecord) RETURN count(r) AS n") == [{"n": 0}]
    assert test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) RETURN count(n) AS n") == [{"n": 0}]


def test_head_corruption_refuses_read_replay_and_historical_hiding(test_neo4j_repo):
    repo, _, claim = setup(test_neo4j_repo)
    repo.create(claim, extension_id="test")
    test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) SET n.watermark=0")
    with pytest.raises(DocumentClaimCorruptionError):
        repo.get(namespace=NAMESPACE, claim_id=claim.claim_id)
    with pytest.raises(DocumentClaimCorruptionError):
        repo.get(namespace=NAMESPACE, claim_id=claim.claim_id, at_namespace_revision=0)
    with pytest.raises(DocumentClaimCorruptionError):
        repo.create(claim, extension_id="test")


def test_future_watermark_in_an_empty_namespace_refuses(test_neo4j_repo):
    repo = DocumentClaimRepository(test_neo4j_repo, schemas={"test": _registry()})
    with pytest.raises(ValueError, match="beyond"):
        repo.get(namespace="never-created", claim_id="missing", at_namespace_revision=1)
    assert repo.get(namespace="never-created", claim_id="missing", at_namespace_revision=0) is None


def test_appended_source_does_not_rebind_claim_evidence(test_neo4j_repo):
    repo, sources, claim = setup(test_neo4j_repo)
    original = repo.create(claim, extension_id="test")
    sources.append_receipt(namespace=NAMESPACE, source_id=claim.source_id, expected_revision=2,
        receipt=AcquisitionReceipt("later-acquisition", claim.source_id))
    read = repo.get(namespace=NAMESPACE, claim_id=claim.claim_id)
    assert read == original
    assert read.verified.evidence[0].source.revision == 2
    assert len(read.verified.evidence[0].source.acquisition_receipts) == 1


def test_pinned_claim_does_not_parse_an_unrelated_later_source_snapshot(test_neo4j_repo):
    repo, sources, claim = setup(test_neo4j_repo)
    original = repo.create(claim, extension_id="test")
    sources.append_receipt(namespace=NAMESPACE, source_id=claim.source_id, expected_revision=2,
        receipt=AcquisitionReceipt("later-acquisition", claim.source_id))
    test_neo4j_repo.execute(
        "MATCH (r:DocumentSourceRevision {revision:3}) SET r.record_json='{}'")
    assert repo.get(namespace=NAMESPACE, claim_id=claim.claim_id) == original


@pytest.mark.parametrize("property_name,value", [("source_revision", 3), ("extension_id", "other")])
def test_altered_pinned_metadata_refuses_even_when_replacement_is_valid(test_neo4j_repo, property_name, value):
    repo, sources, claim = setup(test_neo4j_repo)
    repo.create(claim, extension_id="test")
    sources.append_receipt(namespace=NAMESPACE, source_id=claim.source_id, expected_revision=2,
        receipt=AcquisitionReceipt("later-acquisition", claim.source_id))
    # Both metadata replacements could otherwise pass semantic verification.
    reader = DocumentClaimRepository(test_neo4j_repo, schemas={"test": _registry(), "other": _registry()})
    test_neo4j_repo.execute(f"MATCH (r:DocumentClaimRecord) SET r.{property_name}=$value", {"value": value})
    with pytest.raises(DocumentClaimCorruptionError):
        reader.get(namespace=NAMESPACE, claim_id=claim.claim_id)


def test_corrupt_conversion_bytes_refuse_claim_read_and_replay(test_neo4j_repo):
    from test_document_claim_repository import (
        _sources, _persist_converted, _claim_repo, _claim as candidate, EXTENSION_A,
    )
    sources = _sources(test_neo4j_repo)
    original, _, citation = _persist_converted(sources, NAMESPACE, "converted fixture")
    repo = _claim_repo(test_neo4j_repo)
    claim = candidate("converted-claim", NAMESPACE, original.source_id, (citation,))
    repo.create(claim, extension_id=EXTENSION_A)
    test_neo4j_repo.execute("MATCH (r:DocumentConversionRendition) SET r.derived_bytes=$bytes",
                           {"bytes": b"corrupt"})
    with pytest.raises(DocumentClaimCorruptionError):
        repo.get(namespace=NAMESPACE, claim_id=claim.claim_id)
    with pytest.raises(DocumentClaimCorruptionError):
        repo.create(claim, extension_id=EXTENSION_A)


def test_read_interleaved_with_first_create_is_not_false_corruption(test_neo4j_repo):
    writer, _, claim = setup(test_neo4j_repo)
    inserted = []
    class Tx:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def execute(self, query, params=None):
            result = self.wrapped.execute(query, params)
            if not inserted:
                inserted.append(writer.create(claim, extension_id="test"))
            return result
    class Adapter:
        def execute_write(self, work):
            return test_neo4j_repo.execute_write(lambda tx: work(Tx(tx)))
    reader = DocumentClaimRepository(Adapter(), schemas={"test": _registry()})
    result = reader.get(namespace=NAMESPACE, claim_id=claim.claim_id)
    assert result is None or result == inserted[0]
    assert writer.get(namespace=NAMESPACE, claim_id=claim.claim_id) == inserted[0]


def test_dependency_spaces_are_distinct_and_limits_apply_on_read(test_neo4j_repo):
    repo, _, base = setup(test_neo4j_repo)
    premise = replace(base, claim_id=base.spans[0].representation_id)
    repo.create(premise, extension_id="test")
    inference = replace(base, claim_id="inference", interpretation="inference",
                        premise_claim_ids=(premise.claim_id,))
    limited = DocumentClaimRepository(test_neo4j_repo, schemas={"test": _registry()}, max_dependencies=1)
    with pytest.raises(ValueError, match="dependency count"):
        limited.create(inference, extension_id="test")
    repo.create(inference, extension_id="test")
    with pytest.raises(DocumentClaimCorruptionError, match="dependency count"):
        limited.get(namespace=NAMESPACE, claim_id=inference.claim_id)


def test_inference_rechecks_all_premise_originals(test_neo4j_repo):
    from test_document_claim_repository import _persist_native
    repo, sources, base = setup(test_neo4j_repo)
    _, other_evidence, _ = _persist_native(sources, NAMESPACE, "different source")
    other = _claim(verified=other_evidence, claim_id="other-premise")
    repo.create(base, extension_id="test")
    repo.create(other, extension_id="test")
    inference = replace(base, claim_id="inference", interpretation="inference", spans=(),
                        premise_claim_ids=(base.claim_id, other.claim_id))
    stored = repo.create(inference, extension_id="test")
    assert len(stored.verified.sources) == 2
    test_neo4j_repo.execute("MATCH (s:DocumentSourceState {source_id:$id}) SET s.content_bytes=$bytes",
                           {"id": other.source_id, "bytes": b"tampered"})
    with pytest.raises(DocumentClaimCorruptionError):
        repo.get(namespace=NAMESPACE, claim_id=inference.claim_id)
    with pytest.raises(DocumentClaimCorruptionError):
        repo.create(inference, extension_id="test")
