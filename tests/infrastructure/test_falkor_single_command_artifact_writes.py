"""A FalkorDB WorkArtifact create is ONE command; the Neo4j statements stay byte identical."""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.artifact_reconciliation import SourceObservation
from menhir.domain.work_artifact import ArtifactSourceSpec, ArtifactType
from menhir.infrastructure.base import work_artifact_base_write as writer
from menhir.infrastructure.falkor_backend.todos_and_artifacts_work import (
    FalkorWorkArtifactRepository,
)
from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository
from tests._erasure_fence_fakes import admit_copies

pytestmark = [pytest.mark.unit]

NAMESPACE = "team"
CODE_REF = "src/menhir/infrastructure/base/work_artifact_base_write.py"
DOCUMENT = "# Plan\n\n## Summary\nbody\n"
TITLE = "one atomic artifact create"
ARTIFACT_UUID = "11111111-1111-4111-8111-111111111111"

#: The one value a timestamp parameter may carry: the tests ignore only timestamps.
TIMESTAMP = "<timestamp>"

#: The one value a generated uuid may carry: the tests ignore only generated uuids.
GENERATED_UUID = "<uuid>"

#: The four statements a create writes on Neo4j, byte for byte as the repository sends them.
CREATE_CYPHER = """
            CREATE (a:WorkArtifact {
                artifact_uuid:     $uuid,
                artifact_type:     $artifact_type,
                title:             $title,
                status:            $status,
                status_raw:        $status_raw,
                status_unresolved_reason: $status_unresolved_reason,
                namespace:         $namespace,
                created_at:        $now,
                updated_at:        $now,
                status_changed_at: $now,
                schema_version:    $schema_version
            })
            """

SOURCE_CYPHER = """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)
            SET s += $props, s.first_seen_at = $now, s.last_seen_at = $now
            """

LOCATIONS_CYPHER = """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            UNWIND $rows AS row
            CREATE (a)-[:HAS_LOCATION]->(l:ArtifactLocation)
            SET l += row
            """

SHAPE_CYPHER = """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})
            SET a += $props, a.shape_checked_at = $now, a.updated_at = $now
            """

LOCATION_ROW = {
    "ordinal": 0,
    "raw_segment": CODE_REF,
    "project": None,
    "path": CODE_REF,
    "kind": "file",
    "line_start": None,
    "line_end": None,
    "symbol": None,
    "resolution_status": "resolved",
    "unresolved_reason": None,
    "schema_version": 2,
}

#: Every Neo4j create statement in order, with its parameters (timestamps placeheld).
NEO4J_STATEMENTS = [
    (
        CREATE_CYPHER,
        {
            "uuid": ARTIFACT_UUID,
            "artifact_type": "plan",
            "title": TITLE,
            "status": "PROPOSED",
            "status_raw": None,
            "status_unresolved_reason": None,
            "namespace": NAMESPACE,
            "now": TIMESTAMP,
            "schema_version": 1,
        },
    ),
    (
        SOURCE_CYPHER,
        {
            "uuid": ARTIFACT_UUID,
            "props": {
                "medium": "markdown",
                "version": "abc123",
                "integrity": None,
                "schema_version": 1,
                "locator_repository": "menhir",
                "locator_path": CODE_REF,
            },
            "now": TIMESTAMP,
        },
    ),
    (LOCATIONS_CYPHER, {"uuid": ARTIFACT_UUID, "rows": [LOCATION_ROW]}),
    (
        SHAPE_CYPHER,
        {
            "uuid": ARTIFACT_UUID,
            "props": {
                "shape_status": "nonconforming",
                "shape_schema_version": 1,
                "shape_violations": ["missing_field:status"],
                "shape_warnings": ["missing_recommended_section:open_questions"],
            },
            "now": TIMESTAMP,
        },
    ),
]


class _Store:
    """Records every statement and answers the reads create_artifact runs before its writes."""

    cypher_engine = "neo4j"

    def __init__(
        self,
        *,
        failing: BaseException | None = None,
        registered_uuids: tuple[str, ...] = (),
        locator_claimed: bool = False,
    ) -> None:
        #: Raised when the composed command is sent, so a caller can assert it propagates.
        self.failing = failing
        #: Declared uuids the idempotency lookup reports as already registered.
        self.registered_uuids = frozenset(registered_uuids)
        #: Whether the claimed-locator lookup reports a destination collision.
        self.locator_claimed = locator_claimed
        #: Every statement the store ran.
        self.queries: list[tuple[str, dict[str, Any]]] = []
        #: The two idempotency lookups register_work_artifact runs, in order.
        self.lookups: list[tuple[str, dict[str, Any]]] = []
        #: Only the writer's own statements, in order.
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kw: Any
    ) -> list[dict[str, Any]]:
        recorded = dict(params or {})
        self.queries.append((query, recorded))
        if _is_lookup_read(query):
            self.lookups.append((query, recorded))
            return self._lookup_rows(query, recorded)
        if _is_known_projects_read(query):
            return []
        if self.failing is not None and _is_composed_command(query):
            raise self.failing
        self.writes.append((query, recorded))
        return []

    def _lookup_rows(
        self, query: str, recorded: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """What the idempotency lookups answer: a registered uuid, a claimed locator, or none."""
        if "RETURN a.artifact_uuid AS uuid" in query:
            if recorded["uuid"] not in self.registered_uuids:
                return []
            return [{"uuid": recorded["uuid"]}]
        if self.locator_claimed:
            return [{"n": 1, "unscoped": 0}]
        return []


class _FalkorStore(_Store):
    cypher_engine = "falkor"


def _is_lookup_read(query: str) -> bool:
    """True for register_work_artifact's declared-uuid and claimed-locator lookups."""
    return "RETURN a.artifact_uuid AS uuid" in query or "AS unscoped" in query


def _is_known_projects_read(query: str) -> bool:
    """True for ``_known_projects``, which create_artifact runs before the admission."""
    return "RETURN DISTINCT e.structure_project" in query


def _is_composed_command(query: str) -> bool:
    """True for the single command ``compose_atomic_write`` builds from staged steps."""
    return "AS stage_initial" in query


def _store(engine: str, **kwargs: Any) -> _Store:
    store = _FalkorStore(**kwargs) if engine == "falkor" else _Store(**kwargs)
    return admit_copies(store)


def _repo(engine: str, store: _Store) -> Any:
    return (
        FalkorWorkArtifactRepository(store)
        if engine == "falkor"
        else WorkArtifactRepository(store)
    )


def _create_artifact(repo: Any, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "artifact_type": ArtifactType.PLAN,
        "title": TITLE,
        "source": ArtifactSourceSpec(
            medium="markdown",
            locator={"repository": "menhir", "path": CODE_REF},
            version="abc123",
        ),
        "code_refs": CODE_REF,
        "document": DOCUMENT,
        "namespace": NAMESPACE,
    }
    arguments.update(overrides)
    return repo.create_artifact(**arguments)


#: The one statement ``register_work_artifact`` adds after the create, byte for byte.
SET_SOURCE_CYPHER = """
            MATCH (a:WorkArtifact {artifact_uuid: $uuid})-[:EMBODIED_IN]->(s:ArtifactSource)
            WHERE s.locator_path = $path
            SET s += $props
            """

#: The observation properties register writes onto its source (the generated uuid placeheld).
REGISTER_PROPS = {
    "integrity_algorithm": "sha256",
    "integrity": "sha256:abc",
    "version": "abc123",
    "observed_commit": "deadbeef",
    "last_reconcile_basis": "NONE",
    "resolution_status": "resolved",
    "schema_version": 2,
    "resolution_reason": None,
    "current_locator_key": f"menhir|markdown|{CODE_REF}",
    "source_uuid": GENERATED_UUID,
}

#: Every Neo4j register statement in order, with its parameters (timestamps and uuids placeheld).
REGISTER_STATEMENTS = [
    (
        CREATE_CYPHER,
        {
            "uuid": ARTIFACT_UUID,
            "artifact_type": "plan",
            "title": TITLE,
            "status": "PROPOSED",
            "status_raw": None,
            "status_unresolved_reason": None,
            "namespace": NAMESPACE,
            "now": TIMESTAMP,
            "schema_version": 1,
        },
    ),
    (
        SOURCE_CYPHER,
        {
            "uuid": ARTIFACT_UUID,
            "props": {
                "medium": "markdown",
                "version": "abc123",
                "integrity": "sha256:abc",
                "schema_version": 1,
                "locator_repository": "menhir",
                "locator_path": CODE_REF,
            },
            "now": TIMESTAMP,
        },
    ),
    (
        SET_SOURCE_CYPHER,
        {"uuid": ARTIFACT_UUID, "path": CODE_REF, "props": REGISTER_PROPS},
    ),
]


def _register_work_artifact(repo: Any, **overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "artifact_type": ArtifactType.PLAN,
        "title": TITLE,
        "repository": "menhir",
        "path": CODE_REF,
        "medium": "markdown",
        "observation": SourceObservation(
            version="abc123",
            integrity="sha256:abc",
            observed_commit="deadbeef",
        ),
        "namespace": NAMESPACE,
    }
    arguments.update(overrides)
    return repo.register_work_artifact(**arguments)


def _with_source_uuid_placeholder(params: dict[str, Any]) -> dict[str, Any]:
    """``params`` with the generated source uuid placeheld; nothing else is ignored."""
    props = params.get("props")
    if not isinstance(props, dict) or "source_uuid" not in props:
        return params
    assert isinstance(props["source_uuid"], str)
    normalized = dict(params)
    normalized["props"] = {**props, "source_uuid": GENERATED_UUID}
    return normalized


def _normalized_result(result: dict[str, Any]) -> dict[str, Any]:
    """The create result without its timestamp, which the clock decides."""
    normalized = dict(result)
    assert isinstance(normalized.pop("created_at"), str)
    return normalized


def _with_timestamp_placeholders(params: dict[str, Any]) -> dict[str, Any]:
    """``params`` with the timestamp value placeheld; nothing else is ignored."""
    normalized = dict(params)
    if "now" in normalized:
        assert isinstance(normalized["now"], str)
        normalized["now"] = TIMESTAMP
    return normalized


@pytest.fixture(autouse=True)
def _fixed_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writer, "uuid4", lambda: ARTIFACT_UUID)


def test_falkor_create_sends_one_writing_command_and_returns_the_neo4j_result() -> None:
    falkor = _store("falkor")
    neo4j = _store("neo4j")

    falkor_result = _create_artifact(_repo("falkor", falkor))
    neo4j_result = _create_artifact(_repo("neo4j", neo4j))

    assert len(falkor.writes) == 1
    query, _params = falkor.writes[0]
    assert "WorkArtifact" in query
    assert "EMBODIED_IN" in query
    assert "HAS_LOCATION" in query
    assert "shape_checked_at" in query
    assert _normalized_result(falkor_result) == _normalized_result(neo4j_result)


def test_neo4j_create_sends_the_same_four_statements_byte_for_byte() -> None:
    store = _store("neo4j")

    _create_artifact(_repo("neo4j", store))

    assert [query for query, _ in store.writes] == [
        query for query, _ in NEO4J_STATEMENTS
    ]
    assert [
        _with_timestamp_placeholders(params) for _, params in store.writes
    ] == [params for _, params in NEO4J_STATEMENTS]


def test_falkor_create_without_source_refs_or_document_still_sends_one_command() -> None:
    store = _store("falkor")

    _create_artifact(
        _repo("falkor", store), source=None, code_refs=None, document=None
    )

    assert len(store.writes) == 1
    assert "WorkArtifact" in store.writes[0][0]


def test_a_failure_on_the_composed_command_propagates_as_the_same_object() -> None:
    class ResponseError(Exception):
        """Stands in for the driver's error, whose type the write path inspects."""

    failure = ResponseError("unique constraint violation on node of type WorkArtifact")
    store = _store("falkor", failing=failure)

    with pytest.raises(ResponseError) as raised:
        _create_artifact(_repo("falkor", store))

    assert raised.value is failure


def test_falkor_register_sends_one_writing_command_after_both_lookups() -> None:
    store = _store("falkor")
    result = _register_work_artifact(
        _repo("falkor", store), artifact_uuid=ARTIFACT_UUID
    )

    assert result["applied"] is True
    assert isinstance(result["source_uuid"], str)
    assert len(store.writes) == 1
    query, params = store.writes[0]
    assert "WorkArtifact" in query
    assert "EMBODIED_IN" in query
    assert "locator_path" in query
    assert params["step2"]["props"]["source_uuid"] == result["source_uuid"]
    assert len(store.lookups) == 2
    composed_at = store.queries.index(store.writes[0])
    assert max(store.queries.index(lookup) for lookup in store.lookups) < composed_at


def test_neo4j_register_sends_the_same_three_statements_byte_for_byte() -> None:
    store = _store("neo4j")

    result = _register_work_artifact(_repo("neo4j", store))

    assert [query for query, _ in store.writes] == [
        query for query, _ in REGISTER_STATEMENTS
    ]
    assert [
        _with_source_uuid_placeholder(_with_timestamp_placeholders(params))
        for _, params in store.writes
    ] == [params for _, params in REGISTER_STATEMENTS]
    assert store.writes[2][1]["props"]["source_uuid"] == result["source_uuid"]


def test_falkor_register_refusals_send_no_write_at_all() -> None:
    already = _store("falkor", registered_uuids=(ARTIFACT_UUID,))
    claimed = _store("falkor", locator_claimed=True)

    declared = _register_work_artifact(
        _repo("falkor", already), artifact_uuid=ARTIFACT_UUID
    )
    destination = _register_work_artifact(_repo("falkor", claimed))

    assert declared == {
        "applied": False,
        "reason": "declared_uuid_already_registered",
        "artifact_uuid": ARTIFACT_UUID,
    }
    assert destination == {"applied": False, "reason": "destination_already_claimed"}
    assert already.writes == []
    assert claimed.writes == []
