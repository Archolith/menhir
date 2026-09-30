from dataclasses import replace

import pytest

from menhir.infrastructure.document_claim_repository import (
    ClaimInventory, DocumentClaimCapacityError, DocumentClaimCorruptionError,
    DocumentClaimRepository,
)
from test_document_claim_atomicity import setup, NAMESPACE, _registry


@pytest.mark.online
def test_inventory_is_complete_sorted_historical_and_read_only(test_neo4j_repo):
    repo, _, claim = setup(test_neo4j_repo)
    ids = ["z", "\U0001f600", "\ue000", "a"]
    for identity in ids:
        repo.create(replace(claim, claim_id=identity), extension_id="test")
    before = test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) RETURN properties(n) AS state")
    assert repo.snapshot_claim_ids(namespace=NAMESPACE) == ClaimInventory(NAMESPACE, 4, tuple(sorted(ids)))
    assert repo.snapshot_claim_ids(namespace=NAMESPACE, at_namespace_revision=2).claim_ids == tuple(sorted(ids[:2]))
    assert repo.snapshot_claim_ids(namespace="foreign").claim_ids == ()
    assert test_neo4j_repo.execute("MATCH (n:DocumentClaimNamespace) RETURN properties(n) AS state") == before


@pytest.mark.online
def test_inventory_refuses_capacity_overflow_and_missing_records(test_neo4j_repo):
    repo, _, claim = setup(test_neo4j_repo)
    repo.create(claim, extension_id="test")
    repo.create(replace(claim, claim_id="second"), extension_id="test")
    with pytest.raises(DocumentClaimCapacityError):
        repo.snapshot_claim_ids(namespace=NAMESPACE, max_claims=1)
    test_neo4j_repo.execute("MATCH (r:DocumentClaimRecord {namespace_revision:1}) DELETE r")
    with pytest.raises(DocumentClaimCorruptionError, match="missing revisions"):
        repo.snapshot_claim_ids(namespace=NAMESPACE)


@pytest.mark.online
@pytest.mark.parametrize("mutation", [
    "MATCH (n:DocumentClaimNamespace) SET n.watermark=0",
    "MATCH (r:DocumentClaimRecord) SET r.namespace_revision=true",
    "MATCH (r:DocumentClaimRecord {namespace_revision:1}) SET r.claim_key='wrong'",
    "MATCH (r:DocumentClaimRecord) SET r.namespace_revision=1",
])
def test_inventory_refuses_corrupt_metadata(test_neo4j_repo, mutation):
    repo, _, claim = setup(test_neo4j_repo)
    repo.create(claim, extension_id="test")
    repo.create(replace(claim, claim_id="second"), extension_id="test")
    test_neo4j_repo.execute(mutation)
    with pytest.raises(DocumentClaimCorruptionError):
        repo.snapshot_claim_ids(namespace=NAMESPACE)


@pytest.mark.online
def test_first_create_during_capture_does_not_enter_the_pinned_prefix(test_neo4j_repo):
    writer, _, claim = setup(test_neo4j_repo)
    created = []
    class Tx:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def execute(self, query, params=None):
            result = self.wrapped.execute(query, params)
            if not created:
                created.append(writer.create(claim, extension_id="test"))
            return result
    class Adapter:
        def execute_write(self, work):
            return test_neo4j_repo.execute_write(lambda tx: work(Tx(tx)))
    reader = DocumentClaimRepository(Adapter(), schemas={"test": _registry()})
    assert reader.snapshot_claim_ids(namespace=NAMESPACE) == ClaimInventory(NAMESPACE, 0, ())
    assert writer.snapshot_claim_ids(namespace=NAMESPACE).claim_ids == (claim.claim_id,)


def test_inventory_arguments_refuse_before_io():
    class Never:
        def execute_write(self, work):
            pytest.fail("invalid inventory arguments reached storage")
    repo = DocumentClaimRepository(Never(), schemas={})
    for bad in (False, 0, -1, 1.0):
        with pytest.raises(ValueError):
            repo.snapshot_claim_ids(namespace=NAMESPACE, max_claims=bad)
    for bad in (False, -1, 1.0):
        with pytest.raises(ValueError):
            repo.snapshot_claim_ids(namespace=NAMESPACE, at_namespace_revision=bad)
    with pytest.raises(ValueError):
        ClaimInventory(NAMESPACE, 2, ("only-one",))
