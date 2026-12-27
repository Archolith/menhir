"""WorkArtifact writes through the erase write admission (ADR 0028), offline."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.artifact_reconciliation import SourceObservation
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.namespace import normalize_namespace, stamped_namespace
from menhir.domain.work_artifact import (
    ArtifactSourceSpec,
    ArtifactStatus,
    ArtifactType,
    QuestionStatus,
)
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
    FalkorWorkArtifactRepository,
)
from menhir.infrastructure.publish_fence import (
    COPY_ERASED_KEY_CYPHER,
    COPY_FLAGGED_CYPHER,
    COPY_RECHECK_CYPHER,
)
from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository
from tests._erasure_fence_fakes import admit_copies

pytestmark = [pytest.mark.unit]

NAMESPACE = "team"
NORMALIZED_NAMESPACE = normalize_namespace(NAMESPACE)
STAMPED_NAMESPACE = stamped_namespace(NORMALIZED_NAMESPACE)
CODE_REF = "src/menhir/infrastructure/base/work_artifact_base_write.py"
DOCUMENT = "# Plan\n\n## Summary\nbody\n"
ARTIFACT_ID = "a-1"
#: The admission helper's read of the target artifact's namespace (work_artifact_base_register).
ARTIFACT_NAMESPACE_READ = (
    "MATCH (a:WorkArtifact {artifact_uuid: $uuid}) RETURN a.namespace AS namespace"
)


class _Tx:
    def __init__(self, store: _Store) -> None:
        self._store = store

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list:
        return self._store.execute(query, params)


class _Store:
    """Records every statement and answers the admission's own reads for one engine."""

    cypher_engine = "neo4j"

    def __init__(
        self,
        *,
        erasing_ops: int = 0,
        marked: tuple[str, ...] = (),
        artifact_namespaces: dict[str, Any] | None = None,
        registered_uuids: tuple[str, ...] = (),
        locator_claimed: bool = False,
    ) -> None:
        self.erasing_ops = erasing_ops
        self.marked = frozenset(marked)
        #: Stored namespace of each WorkArtifact that exists; absent uuid means missing.
        self.artifact_namespaces = dict(artifact_namespaces or {})
        #: Declared uuids the idempotency lookup reports as already registered.
        self.registered_uuids = frozenset(registered_uuids)
        #: Whether the claimed-locator lookup reports a destination collision.
        self.locator_claimed = locator_claimed
        #: Every statement the store ran, fence reads included.
        self.queries: list[tuple[str, dict[str, Any]]] = []
        #: Only the writer's own statements, in order.
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        recorded = dict(params or {})
        self.queries.append((query, recorded))
        if _is_admission_read(query):
            return self._admission_row(query, recorded)
        if query == ARTIFACT_NAMESPACE_READ:
            if recorded["uuid"] not in self.artifact_namespaces:
                return []
            return [{"namespace": self.artifact_namespaces[recorded["uuid"]]}]
        if "RETURN a.artifact_uuid AS uuid" in query:
            if recorded["uuid"] not in self.registered_uuids:
                return []
            return [{"uuid": recorded["uuid"]}]
        if "AS unscoped" in query and self.locator_claimed:
            return [{"n": 1, "unscoped": 0}]
        if _is_lookup_read(query) or _is_known_projects_read(query):
            return []
        self.writes.append((query, recorded))
        return []

    def _admission_row(
        self, query: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """The erase state the admission reads itself; none of these is an artifact write."""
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


class _NonReentrantFalkorStore(_FalkorStore):
    """A FalkorDB double whose write admission lock cannot be entered twice."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._admitted = False
        self.admissions = 0
        self.fence_locks = SimpleNamespace(hold=self._hold)

    @contextmanager
    def _hold(self, keys: Any) -> Iterator[None]:
        with self._admission():
            yield

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        with self._admission():
            return work(_Tx(self))

    @contextmanager
    def _admission(self) -> Iterator[None]:
        if self._admitted:
            raise RuntimeError("execute_write lock is not reentrant")
        self._admitted = True
        self.admissions += 1
        try:
            yield
        finally:
            self._admitted = False


def _is_admission_read(query: str) -> bool:
    """True for a statement the G-copy admission issues itself, on either dialect."""
    return (
        query == fence_lock_cypher("$namespace_key")
        or query in (COPY_RECHECK_CYPHER, COPY_ERASED_KEY_CYPHER, COPY_FLAGGED_CYPHER)
        or ("AS erasing_ops" in query and "AS marked" in query)
    )


def _is_lookup_read(query: str) -> bool:
    """True for register_work_artifact's declared-uuid and claimed-locator lookups."""
    return "RETURN a.artifact_uuid AS uuid" in query or "AS unscoped" in query


def _is_known_projects_read(query: str) -> bool:
    """True for ``_known_projects``, which create_artifact runs before the admission."""
    return "RETURN DISTINCT e.structure_project" in query


@pytest.fixture(params=["neo4j", "falkor"])
def engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _store(engine: str, **kwargs: Any) -> _Store:
    return _FalkorStore(**kwargs) if engine == "falkor" else _Store(**kwargs)


def _repo(engine: str, store: _Store) -> Any:
    return (
        FalkorWorkArtifactRepository(store)
        if engine == "falkor"
        else WorkArtifactRepository(store)
    )


def _create_artifact(repo: Any) -> dict[str, Any]:
    return repo.create_artifact(
        artifact_type=ArtifactType.PLAN,
        title="the artifact the erase admission must refuse",
        source=ArtifactSourceSpec(
            medium="markdown",
            locator={"repository": "menhir", "path": CODE_REF},
            version="abc123",
        ),
        code_refs=CODE_REF,
        document=DOCUMENT,
        namespace=NAMESPACE,
    )


def _register_work_artifact(
    repo: Any,
    *,
    status: str | None = None,
    artifact_uuid: str | None = None,
) -> dict[str, Any]:
    return repo.register_work_artifact(
        artifact_type=ArtifactType.PLAN,
        title="the artifact the erase admission must refuse",
        repository="menhir",
        path=CODE_REF,
        medium="markdown",
        observation=SourceObservation(
            version="abc123",
            integrity="sha256:abc",
            observed_commit="deadbeef",
        ),
        namespace=NAMESPACE,
        status=status,
        artifact_uuid=artifact_uuid,
    )


def _attach_artifact_source(repo: Any) -> dict[str, Any]:
    return repo.attach_artifact_source(
        artifact_uuid=ARTIFACT_ID,
        expected_artifact_type=ArtifactType.PLAN,
        repository="menhir",
        path=CODE_REF,
        medium="markdown",
        observation=SourceObservation(
            version="abc123",
            integrity="sha256:abc",
            observed_commit="deadbeef",
        ),
    )


def _declare_from_frontmatter(repo: Any) -> dict[str, Any]:
    return repo.declare_from_frontmatter(
        ARTIFACT_ID, {"implements": ["menhir-plan"], "author": "ctharvey"}
    )


def _add_open_questions(repo: Any) -> list[dict[str, Any]]:
    return repo.add_open_questions(ARTIFACT_ID, ["First?", "Second?"])


def _recheck_params(store: _Store) -> list[dict[str, Any]]:
    """The params of every G-copy recheck the admission ran."""
    return [params for query, params in store.queries if "AS marked" in query]


def _step_names(params: dict[str, Any]) -> list[str]:
    """The plan step names of one composed Falkor command's params, in statement order."""
    return [name for name in params if name.startswith("step")]


def test_create_artifact_with_an_erase_listed_refuses(engine: str) -> None:
    store = _store(engine, erasing_ops=1)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _create_artifact(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": []}
    ]
    assert store.writes == []


def test_register_work_artifact_with_an_erase_listed_refuses(engine: str) -> None:
    store = _store(engine, erasing_ops=1)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _register_work_artifact(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": []}
    ]
    assert not any(_is_lookup_read(query) for query, _ in store.queries)
    assert store.writes == []


def test_register_claimed_locator_with_illegal_status_returns_applied_false(
    engine: str,
) -> None:
    store = _store(engine, locator_claimed=True)

    result = _register_work_artifact(
        _repo(engine, store), status=ArtifactStatus.COMPLETE
    )

    assert result == {"applied": False, "reason": "destination_already_claimed"}
    assert store.writes == []


def test_register_declared_uuid_with_illegal_status_returns_applied_false(
    engine: str,
) -> None:
    store = _store(engine, registered_uuids=(ARTIFACT_ID,))

    result = _register_work_artifact(
        _repo(engine, store),
        status=ArtifactStatus.COMPLETE,
        artifact_uuid=ARTIFACT_ID,
    )

    assert result == {
        "applied": False,
        "reason": "declared_uuid_already_registered",
        "artifact_uuid": ARTIFACT_ID,
    }
    assert store.writes == []


def test_register_unregistered_with_illegal_status_still_raises(engine: str) -> None:
    store = _store(engine)

    with pytest.raises(ValueError, match="not valid for 'plan'"):
        _register_work_artifact(
            _repo(engine, store), status=ArtifactStatus.COMPLETE
        )

    assert store.writes == []


def test_create_artifact_with_no_erase_writes_its_parts(engine: str) -> None:
    store = admit_copies(_store(engine))

    result = _create_artifact(_repo(engine, store))

    assert result["namespace"] == NORMALIZED_NAMESPACE
    assert result["shape"] is not None
    if engine == "falkor":
        # The four writes are one composed command, one plan step each.
        assert len(store.writes) == 1
        query, params = store.writes[0]
        assert _step_names(params) == ["step0", "step1", "step2", "step3"]
        assert params["step0"]["namespace"] == STAMPED_NAMESPACE
        assert "CREATE (a:WorkArtifact" in query
        return
    assert len(store.writes) == 4
    assert store.writes[0][1]["namespace"] == STAMPED_NAMESPACE


def test_register_succeeds_on_a_non_reentrant_falkor_write_lock() -> None:
    store = _NonReentrantFalkorStore()

    result = _register_work_artifact(FalkorWorkArtifactRepository(store))

    assert result["applied"] is True
    assert result["namespace"] == NORMALIZED_NAMESPACE
    assert store.admissions == 1
    # The three writes are one composed command, one plan step each.
    assert len(store.writes) == 1
    query, params = store.writes[0]
    assert _step_names(params) == ["step0", "step1", "step2"]
    assert "CREATE (a:WorkArtifact" in query


def test_attach_source_refuses_an_erasing_artifact_instead_of_claiming_it(
    engine: str,
) -> None:
    store = _store(engine, erasing_ops=1, artifact_namespaces={ARTIFACT_ID: NAMESPACE})

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _attach_artifact_source(_repo(engine, store))

    # The constraint-error catch in attach_artifact_source must not swallow the refusal
    # and answer "destination_already_claimed".
    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": []}
    ]
    assert store.writes == []


def test_attach_source_to_a_missing_artifact_reports_not_found_and_writes_nothing(
    engine: str,
) -> None:
    store = _store(engine)

    result = _attach_artifact_source(_repo(engine, store))

    assert result == {"applied": False, "reason": "artifact_not_found"}
    assert any(query == ARTIFACT_NAMESPACE_READ for query, _ in store.queries)
    assert store.writes == []


def test_declare_from_frontmatter_refuses_an_erasing_artifact(engine: str) -> None:
    store = _store(engine, erasing_ops=1, artifact_namespaces={ARTIFACT_ID: NAMESPACE})

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _declare_from_frontmatter(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": []}
    ]
    assert store.writes == []


def test_declare_from_frontmatter_on_a_missing_artifact_declares_nothing(
    engine: str,
) -> None:
    store = _store(engine)

    result = _declare_from_frontmatter(_repo(engine, store))

    assert result == {
        "declared": 1,
        "ignored": [{"key": "author", "reason": "unsupported_declaration_key"}],
        "results": [],
    }
    assert any(query == ARTIFACT_NAMESPACE_READ for query, _ in store.queries)
    assert store.writes == []


def test_add_open_questions_refuses_an_erasing_artifact(engine: str) -> None:
    store = _store(engine, erasing_ops=1, artifact_namespaces={ARTIFACT_ID: NAMESPACE})

    with pytest.raises(ErasedWriteRefusedError) as raised:
        _add_open_questions(_repo(engine, store))

    assert raised.value.code == "erase_in_progress"
    assert raised.value.reason == "erasing_ops"
    assert _recheck_params(store) == [
        {"namespace_key": NORMALIZED_NAMESPACE, "sources": []}
    ]
    assert store.writes == []


def test_add_open_questions_on_a_missing_artifact_returns_the_minted_rows(
    engine: str,
) -> None:
    store = _store(engine)

    rows = _add_open_questions(_repo(engine, store))

    assert [r["text"] for r in rows] == ["First?", "Second?"]
    assert [r["ordinal"] for r in rows] == [0, 1]
    assert all(r["question_uuid"] for r in rows)
    assert all(r["status"] == QuestionStatus.OPEN for r in rows)
    assert any(query == ARTIFACT_NAMESPACE_READ for query, _ in store.queries)
    assert store.writes == []
