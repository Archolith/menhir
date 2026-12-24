"""Candidate writes through the erase write admission (ADR 0028), offline."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.erased_keys import CANDIDATE_KEY, candidate_stored_key, erased_record_key
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorCandidateRepository,
)
from menhir.infrastructure.publish_fence import (
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
)

pytestmark = [pytest.mark.unit]

NAMESPACE = "team"
OTHER_NAMESPACE = "other"
SOURCE = "painscan-friction"
CLUSTER = "cluster-1"


class _Tx:
    def __init__(self, store: _FakeStore) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        return self._store.execute(query, params)


class _FakeStore:
    """Answers the admission recheck as ``_CopyAdmission.refusal`` reads it."""

    cypher_engine = "neo4j"

    def __init__(self) -> None:
        self.erasing_ops: dict[str, int] = {}
        self.records: set[str] = set()
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        p = dict(params or {})
        self.queries.append((query, p))
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if "EvidenceNamespaceFence" in query and "AS erasing_ops" in query:
            return [{
                "epoch": 0,
                "erasing_ops": self.erasing_ops.get(p["namespace_key"], 0),
                "marked": [],
            }]
        if query == COPY_ERASED_KEY_CYPHER:
            return [{"erased": len(self.records.intersection(p["record_keys"]))}]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        self.writes.append((query, p))
        return [self._row(p)]

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        return work(_Tx(self))

    def _row(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "uuid": params["uuid"],
            "scope": "CANDIDATE",
            "cluster_id": params["cluster_id"],
            "evidence_strength": params["evidence_strength"],
            "distinct_sessions": params["distinct_sessions"],
            "created_at": params["now"],
            "last_seen": params["last_seen"],
            "stored_structured": params.get("structured_json"),
            "approval_state": None,
        }


class _FalkorStore(_FakeStore):
    cypher_engine = "falkor"

    def __init__(self) -> None:
        super().__init__()
        self.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())


@pytest.fixture(params=["neo4j", "falkor"])
def engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _store(engine: str) -> _FakeStore:
    return _FalkorStore() if engine == "falkor" else _FakeStore()


def _repo(engine: str, store: _FakeStore) -> Any:
    if engine == "falkor":
        return FalkorCandidateRepository(store)
    return CandidateRepository(store)


def _create(repo: Any, *, namespace: str | None = NAMESPACE, cluster_id: str = CLUSTER) -> Any:
    return repo.create_candidate(
        content="the same friction was rediscovered",
        source=SOURCE,
        cluster_id=cluster_id,
        label="friction",
        namespace=namespace,
    )


def _recorded_key(engine: str) -> str:
    """The record an erase writes for the candidate the real writer sends, from its own params."""
    store = _store(engine)
    _create(_repo(engine, store))
    _, params = store.writes[-1]
    stored = candidate_stored_key(
        params["stamped_namespace"], params["source"], params["cluster_id"]
    )
    return erased_record_key(CANDIDATE_KEY, stored)


def test_an_erase_listed_on_the_fence_refuses(engine: str) -> None:
    store = _store(engine)
    store.erasing_ops[normalize_namespace(NAMESPACE)] = 1

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert store.writes == []


def test_a_recorded_erased_key_refuses(engine: str) -> None:
    recorded = _recorded_key(engine)
    store = _store(engine)
    store.records.add(recorded)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create(_repo(engine, store))

    assert raised.value.code == "erased"
    assert raised.value.reason == "retry_key_erased"
    assert [p for q, p in store.queries if q == COPY_ERASED_KEY_CYPHER] == [
        {"record_keys": [recorded]}
    ]
    assert store.writes == []


def test_a_new_cluster_id_is_accepted_after_the_key_was_recorded(engine: str) -> None:
    store = _store(engine)
    store.records.add(_recorded_key(engine))

    result = _create(_repo(engine, store), cluster_id="cluster-2")

    assert result["created"] is True
    assert len(store.writes) == 1


def test_another_namespace_is_accepted_after_the_key_was_recorded(engine: str) -> None:
    store = _store(engine)
    store.records.add(_recorded_key(engine))

    result = _create(_repo(engine, store), namespace=OTHER_NAMESPACE)

    assert result["created"] is True
    assert len(store.writes) == 1
