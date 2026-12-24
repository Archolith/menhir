"""Artifact writes through the erase write admission (ADR 0028), offline."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.infrastructure.artifact_repository import ArtifactRepository
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.falkor_backend.todos_and_artifacts import FalkorArtifactRepository
from menhir.infrastructure.publish_fence import (
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
    COPY_RECHECK_CYPHER,
)
from tests._erasure_fence_fakes import admit_copies

pytestmark = [pytest.mark.unit]

#: The artifact node is written with ``group_id = ''`` and no namespace, so the fence key the
#: admission is asked about is the default namespace's.
NAMESPACE_KEY = "default"

#: The statement that creates the artifact, as the writer issues it.
_ARTIFACT_MARKER = "MERGE (a:Entity {artifact_id: $artifact_id})"


class _Tx:
    def __init__(self, store: _Store) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        return self._store.execute(query, params)


class _Store:
    """Records every statement and answers the admission's own reads for one engine."""

    cypher_engine = "neo4j"

    def __init__(self, *, erasing_ops: int = 0, marked: tuple[str, ...] = ()) -> None:
        self.erasing_ops = erasing_ops
        self.marked = frozenset(marked)
        #: Every statement the store ran, fence reads included.
        self.queries: list[tuple[str, dict[str, Any]]] = []
        #: Only the artifact write itself.
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        recorded = dict(params or {})
        self.queries.append((query, recorded))
        if _is_admission_read(query):
            return self._admission_row(query, recorded)
        self.writes.append((query, recorded))
        return [self._artifact_row(recorded)]

    def _artifact_row(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "uuid": params["uuid"],
            "scope": params["scope"],
            "status": params["status"],
            "created_at": params["now"],
            "evidence_count": 1,
        }

    def _admission_row(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if query == fence_lock_cypher("$namespace_key"):
            return []
        if query == COPY_ERASED_KEY_CYPHER:
            return [{"erased": 0}]
        if query == COPY_FLAGGED_CYPHER:
            return [{"flagged": 0}]
        cited = [str(uuid) for uuid in params.get("sources") or []]
        return [{
            "epoch": 0,
            "erasing_ops": self.erasing_ops,
            "marked": [uuid for uuid in cited if uuid in self.marked],
        }]

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        return work(_Tx(self))


class _FalkorStore(_Store):
    cypher_engine = "falkor"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())


def _is_admission_read(query: str) -> bool:
    """True for a statement the G-copy admission issues itself, on either dialect."""
    return (
        query == fence_lock_cypher("$namespace_key")
        or query in (COPY_RECHECK_CYPHER, COPY_ERASED_KEY_CYPHER, COPY_FLAGGED_CYPHER)
        or ("AS erasing_ops" in query and "AS marked" in query)
    )


@pytest.fixture(params=["neo4j", "falkor"])
def engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _store(engine: str, **kwargs: Any) -> _Store:
    return _FalkorStore(**kwargs) if engine == "falkor" else _Store(**kwargs)


def _repo(engine: str, store: _Store) -> Any:
    return FalkorArtifactRepository(store) if engine == "falkor" else ArtifactRepository(store)


def _create_artifact(repo: Any) -> dict[str, Any]:
    return repo.create_artifact(
        artifact_id="adr-0028",
        artifact_type="decision",
        summary="the write the erase admission must refuse",
        source="agent",
        status="candidate",
        body="artifact body",
    )


def _artifact_statements(store: _Store) -> list[str]:
    """Every recorded statement that would write the artifact node."""
    return [query for query, _ in store.queries if _ARTIFACT_MARKER in query]


def _recheck_params(store: _Store) -> list[dict[str, Any]]:
    """The params of every G-copy recheck the admission ran."""
    return [params for query, params in store.queries if "AS marked" in query]


def _expected_result(store: _Store) -> dict[str, Any]:
    """The result ``artifact_create_result`` builds from the one admitted write."""
    (_, params), = store.writes
    return {
        "uuid": params["uuid"],
        "scope": params["scope"],
        "status": params["status"],
        "created_at": params["now"],
        "evidence_count": 1,
        "created": True,
    }


def test_an_erase_listed_on_the_namespace_refuses(engine: str) -> None:
    store = _store(engine, erasing_ops=1)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create_artifact(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [{"namespace_key": NAMESPACE_KEY, "sources": []}]
    assert _artifact_statements(store) == []
    assert store.writes == []


def test_with_no_erase_the_result_is_unchanged(engine: str) -> None:
    store = admit_copies(_store(engine))

    result = _create_artifact(_repo(engine, store))

    assert len(store.writes) == 1
    assert result == _expected_result(store)
