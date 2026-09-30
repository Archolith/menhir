"""Independent collection history, isolation, and transactional checks."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from menhir.domain.document_collection import DocumentCollection
from menhir.infrastructure.document_collection_repository import (
    DocumentCollectionConflictError, DocumentCollectionCorruptionError,
    DocumentCollectionRepository,
)
from test_document_collection_repository import (
    _collection, _collection_repo, _create_source, _source_repo,
)

pytestmark = pytest.mark.online


def state(graph, identity):
    return graph.execute(
        "MATCH (s:DocumentCollectionState {collection_id:$id}) RETURN properties(s) AS state",
        {"id": identity},
    )


def test_two_simultaneous_adds_have_one_winner(test_neo4j_repo):
    repo = _collection_repo(test_neo4j_repo)
    sources = _source_repo(test_neo4j_repo)
    members = [_create_source(sources), _create_source(sources)]
    collection = repo.create(_collection("concurrent"))
    gate = Barrier(2)

    def add(source):
        gate.wait(timeout=10)
        try:
            return repo.set_membership(namespace=collection.namespace,
                collection_id=collection.collection_id, source_id=source.source_id,
                present=True, expected_revision=1)
        except DocumentCollectionConflictError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(add, members))
    winners = [r for r in results if isinstance(r, DocumentCollection)]
    assert len(winners) == 1
    assert sum(isinstance(r, DocumentCollectionConflictError) for r in results) == 1
    assert repo.get(namespace=collection.namespace, collection_id=collection.collection_id) == winners[0]
    assert repo.get(namespace=collection.namespace, collection_id=collection.collection_id, revision=1) == collection
    assert state(test_neo4j_repo, collection.collection_id)[0]["state"]["coordination_epoch"] == 2


def test_missing_historical_snapshot_is_corruption(test_neo4j_repo):
    repo = _collection_repo(test_neo4j_repo)
    source = _create_source(_source_repo(test_neo4j_repo))
    collection = repo.create(_collection("missing-history"))
    repo.set_membership(namespace=collection.namespace, collection_id=collection.collection_id,
        source_id=source.source_id, present=True, expected_revision=1)
    test_neo4j_repo.execute("MATCH (r:DocumentCollectionRevision {revision:1}) DELETE r")
    with pytest.raises(DocumentCollectionCorruptionError, match="missing"):
        repo.get(namespace=collection.namespace, collection_id=collection.collection_id, revision=1)


def test_failure_after_snapshot_creation_rolls_back_everything(test_neo4j_repo):
    repo = _collection_repo(test_neo4j_repo)
    source = _create_source(_source_repo(test_neo4j_repo))
    collection = repo.create(_collection("rollback"))
    before = state(test_neo4j_repo, collection.collection_id)

    class FailingTx:
        def __init__(self, tx):
            self.tx = tx
        def execute(self, query, params=None, **kwargs):
            result = self.tx.execute(query, params, **kwargs)
            if "MERGE (r:DocumentCollectionRevision" in query:
                raise RuntimeError("injected after snapshot")
            return result

    class FailingAdapter:
        def execute_write(self, work):
            return test_neo4j_repo.execute_write(lambda tx: work(FailingTx(tx)))

    with pytest.raises(RuntimeError, match="injected"):
        DocumentCollectionRepository(FailingAdapter()).set_membership(
            namespace=collection.namespace, collection_id=collection.collection_id,
            source_id=source.source_id, present=True, expected_revision=1)
    assert state(test_neo4j_repo, collection.collection_id) == before
    assert repo.get(namespace=collection.namespace, collection_id=collection.collection_id) == collection
    assert test_neo4j_repo.execute("MATCH (r:DocumentCollectionRevision) RETURN count(r) AS n") == [{"n": 1}]


def test_limits_apply_on_read_replay_and_rollback(test_neo4j_repo):
    repo = _collection_repo(test_neo4j_repo)
    sources = _source_repo(test_neo4j_repo)
    first, second = _create_source(sources), _create_source(sources)
    original = repo.create(_collection("limits"))
    repo.set_membership(namespace=original.namespace, collection_id=original.collection_id,
        source_id=first.source_id, present=True, expected_revision=1)
    limited = DocumentCollectionRepository(test_neo4j_repo, max_members=1)
    before = state(test_neo4j_repo, original.collection_id)
    with pytest.raises(ValueError, match="membership exceeds"):
        limited.set_membership(namespace=original.namespace, collection_id=original.collection_id,
            source_id=second.source_id, present=True, expected_revision=2)
    assert state(test_neo4j_repo, original.collection_id) == before
    repo.set_membership(namespace=original.namespace, collection_id=original.collection_id,
        source_id=second.source_id, present=True, expected_revision=2)
    with pytest.raises(DocumentCollectionCorruptionError, match="member limit"):
        limited.get(namespace=original.namespace, collection_id=original.collection_id)
    with pytest.raises(DocumentCollectionCorruptionError, match="member limit"):
        limited.create(original)


def test_raw_byte_limit_precedes_json_decoding(test_neo4j_repo, monkeypatch):
    import menhir.infrastructure.document_collection_repository as module
    repo = _collection_repo(test_neo4j_repo)
    collection = repo.create(_collection("raw-limit"))
    def forbidden(*args, **kwargs):
        pytest.fail("oversized stored bytes reached decoder")
    monkeypatch.setattr(module, "_collection_from_json", forbidden)
    with pytest.raises(DocumentCollectionCorruptionError, match="byte limit"):
        DocumentCollectionRepository(test_neo4j_repo, max_snapshot_bytes=1).get(
            namespace=collection.namespace, collection_id=collection.collection_id)


def test_foreign_source_addition_and_missing_source_replay_roll_back(test_neo4j_repo):
    repo = _collection_repo(test_neo4j_repo)
    sources = _source_repo(test_neo4j_repo)
    foreign = _create_source(sources, namespace="other-ns")
    collection = repo.create(_collection("same-ns-only"))
    before = state(test_neo4j_repo, collection.collection_id)
    with pytest.raises(DocumentCollectionConflictError, match="source is unavailable"):
        repo.set_membership(namespace=collection.namespace, collection_id=collection.collection_id,
            source_id=foreign.source_id, present=True, expected_revision=1)
    assert state(test_neo4j_repo, collection.collection_id) == before
    local = _create_source(sources)
    repo.set_membership(namespace=collection.namespace, collection_id=collection.collection_id,
        source_id=local.source_id, present=True, expected_revision=1)
    test_neo4j_repo.execute("MATCH (s:DocumentSourceState {source_id:$id}) DELETE s", {"id": local.source_id})
    before = state(test_neo4j_repo, collection.collection_id)
    with pytest.raises(DocumentCollectionConflictError):
        repo.set_membership(namespace=collection.namespace, collection_id=collection.collection_id,
            source_id=local.source_id, present=True, expected_revision=1)
    assert state(test_neo4j_repo, collection.collection_id) == before


@pytest.mark.parametrize("raw", ['["x"' * 1100, '{"x":NaN}', '{"x":Infinity}'])
def test_malformed_stored_json_refuses_cleanly(test_neo4j_repo, raw):
    repo = _collection_repo(test_neo4j_repo)
    collection = repo.create(_collection("malformed"))
    test_neo4j_repo.execute("MATCH (r:DocumentCollectionRevision) SET r.record_json=$raw", {"raw": raw})
    with pytest.raises(DocumentCollectionCorruptionError):
        repo.get(namespace=collection.namespace, collection_id=collection.collection_id)
