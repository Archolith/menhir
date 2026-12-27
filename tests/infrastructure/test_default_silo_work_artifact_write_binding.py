"""WorkArtifact stamps must stay separate from registration and source identity."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from menhir.domain.artifact_reconciliation import SourceObservation
from menhir.domain.work_artifact import ArtifactSourceSpec, ArtifactType
from menhir.infrastructure.base import work_artifact_base_register as register
from menhir.infrastructure.base import work_artifact_base_write as writer
from menhir.infrastructure.falkor_atomic import AtomicWriteStep
from menhir.infrastructure.falkor_backend import todos_and_artifacts_work as falkor_work
from menhir.infrastructure.falkor_backend.todos_and_artifacts_work import FalkorWorkArtifactRepository
from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository
from tests._erasure_fence_fakes import admit_copies

NOW = "2026-01-02T03:04:05+00:00"
DECLARED_ARTIFACT_ID = "11111111-1111-4111-8111-111111111111"
GENERATED_ARTIFACT_ID = "33333333-3333-4333-8333-333333333333"
SOURCE_ID = "22222222-2222-4222-8222-222222222222"
REPOSITORY = "FixtureProject"
DOCUMENT = ".agent/plans/fixture.md"
MOVED_DOCUMENT = ".agent/archive/fixture.md"
TITLE = "Review the fixture parser"
CASES = [
    pytest.param({}, "default", id="omitted"),
    pytest.param({"namespace": None}, "default", id="null"),
    pytest.param({"namespace": ""}, "default", id="blank"),
    pytest.param({"namespace": " \t "}, "default", id="whitespace"),
    pytest.param({"namespace": "default"}, "default", id="logical-default"),
    pytest.param({"namespace": " default "}, "default", id="padded-default"),
    pytest.param({"namespace": "DEFAULT"}, "DEFAULT", id="case-sensitive"),
    pytest.param({"namespace": "Mixed-Case"}, "Mixed-Case", id="named"),
    pytest.param({"namespace": " Fixture Team "}, "Fixture Team", id="padded-named"),
]


class _Recorder:
    def __init__(self) -> None:
        admit_copies(self)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.created_ids: set[str] = set()
        self.claimed_keys: set[str] = set()
        #: Steps of every composed Falkor command, in composition order.
        self.composed_steps: list[list[AtomicWriteStep]] = []
        #: How many composed Falkor commands were dispatched.
        self.commands = 0

    def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "AS stage_initial" not in query:
            return self._statement(query, params)
        self.commands += 1
        rows: list[dict[str, Any]] = []
        for step in self.composed_steps.pop(0):
            rows = self._statement(step.query, step.params)
        return rows

    def _statement(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params)))
        if "CREATE (a:WorkArtifact {" in query:
            self.created_ids.add(params["uuid"])
            return []
        if "RETURN a.artifact_uuid AS uuid" in query:
            return [{"uuid": params["uuid"]}] if params["uuid"] in self.created_ids else []
        if "RETURN count(s) AS n" in query:
            return [{"n": int(params["key"] in self.claimed_keys), "unscoped": 0}]
        if "RETURN DISTINCT e.structure_project AS p" in query:
            return [{"p": REPOSITORY}]
        assert params["uuid"] in self.created_ids, (query, params)
        if "WHERE s.locator_path = $path" in query:
            self.claimed_keys.add(params["props"]["current_locator_key"])
            return []
        if "RETURN count(s) AS updated" in query:
            return [{"updated": 1}]
        assert any(x in query for x in (
            "CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)",
            "CREATE (a)-[:HAS_LOCATION]->(l:ArtifactLocation)",
        )), query
        return []


class _FixedClock:
    @staticmethod
    def now(tz: Any) -> datetime:
        return datetime.fromisoformat(NOW).astimezone(tz)


def _remember_composed_steps(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder,
) -> None:
    """Let ``recorder`` replay each step of a composed Falkor command as its own statement."""
    compose = falkor_work.compose_atomic_write

    def remembering(
        steps: list[AtomicWriteStep], *args: Any, **kwargs: Any,
    ) -> tuple[str, dict[str, Any]]:
        recorder.composed_steps.append(list(steps))
        return compose(steps, *args, **kwargs)

    monkeypatch.setattr(falkor_work, "compose_atomic_write", remembering)


def _repository(
    monkeypatch: pytest.MonkeyPatch, engine: str,
) -> tuple[WorkArtifactRepository | FalkorWorkArtifactRepository, _Recorder]:
    recorder = _Recorder()
    monkeypatch.setattr(writer, "datetime", _FixedClock)
    monkeypatch.setattr(writer, "uuid4", lambda: GENERATED_ARTIFACT_ID)
    monkeypatch.setattr(writer, "default_workspace_marker", lambda: "fixture-workspace")
    monkeypatch.setattr(register, "uuid4", lambda: SOURCE_ID)
    if engine == "falkor":
        _remember_composed_steps(monkeypatch, recorder)
    repo_type = WorkArtifactRepository if engine == "neo4j" else FalkorWorkArtifactRepository
    return repo_type(recorder), recorder


def _record_create(
    monkeypatch: pytest.MonkeyPatch, engine: str, scope_input: dict[str, str | None],
) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]], int]:
    repo, recorder = _repository(monkeypatch, engine)
    result = repo.create_artifact(
        artifact_type=ArtifactType.PLAN, title=TITLE,
        source=ArtifactSourceSpec("markdown", {"repository": REPOSITORY, "path": DOCUMENT}, version="fixture-v1"),
        code_refs="src/demo.py:12", structure_project=REPOSITORY, **scope_input,
    )
    assert repo.relocate_source(GENERATED_ARTIFACT_ID, "markdown", {"path": MOVED_DOCUMENT}, version="fixture-v2")
    return result, recorder.calls, recorder.commands


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
@pytest.mark.parametrize(("scope_input", "logical"), CASES)
def test_work_artifact_create_keeps_current_namespace_and_namespace_only_shape(
    monkeypatch: pytest.MonkeyPatch, engine: str, scope_input: dict[str, str | None], logical: str,
) -> None:
    result, calls, commands = _record_create(monkeypatch, engine, scope_input)
    # The known-projects read runs during preparation, before the admitted write, so it
    # is calls[0] and the create statement is calls[1].
    (
        (structure_query, structure), (query, create), (source_query, source),
        (location_query, location), (move_query, move),
    ) = calls
    assert "CREATE (a:WorkArtifact {" in query and "$namespace" in query
    assert "group_id" not in query and "group_id" not in create
    assert create["namespace"] == result["namespace"] == logical
    assert create["uuid"] == result["artifact_uuid"] == GENERATED_ARTIFACT_ID
    assert "CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)" in source_query
    assert source["uuid"] == GENERATED_ARTIFACT_ID
    assert source["props"]["locator_path"] == DOCUMENT
    assert source["props"]["locator_repository"] == REPOSITORY
    assert "MATCH (e:Entity)" in structure_query and "RETURN DISTINCT e.structure_project AS p" in structure_query
    assert structure == {}
    assert "CREATE (a)-[:HAS_LOCATION]->(l:ArtifactLocation)" in location_query
    assert location["uuid"] == GENERATED_ARTIFACT_ID and location["rows"][0]["path"] == "src/demo.py"
    assert "RETURN count(s) AS updated" in move_query
    assert move["uuid"] == GENERATED_ARTIFACT_ID and move["props"] == {"locator_path": MOVED_DOCUMENT}
    assert move["version"] == "fixture-v2"
    # Every statement but the create: the structure read plus the three writes.
    for query_text, params in calls[:1] + calls[2:]:
        assert "$namespace" not in query_text and "$group_id" not in query_text
        assert not {"namespace", "group_id"} & params.keys()
    for props in (source["props"], *location["rows"], move["props"]):
        assert not {"namespace", "group_id"} & props.keys()
    # FalkorDB commits the create's four writes as one composed command; Neo4j does not.
    assert commands == (1 if engine == "falkor" else 0)


def _record_registration(
    monkeypatch: pytest.MonkeyPatch, engine: str, *, declared: bool,
) -> tuple[dict[str, Any], dict[str, Any], list[tuple[str, dict[str, Any]]], int]:
    repo, recorder = _repository(monkeypatch, engine)
    args = {
        "artifact_type": ArtifactType.PLAN, "title": TITLE, "namespace": " default ",
        "repository": REPOSITORY, "path": DOCUMENT, "medium": "markdown",
        "observation": SourceObservation(observed_at=NOW, version="fixture-v1"),
    }
    if declared:
        args["artifact_uuid"] = DECLARED_ARTIFACT_ID
    return (
        repo.register_work_artifact(**args), repo.register_work_artifact(**args),
        recorder.calls, recorder.commands,
    )


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
@pytest.mark.parametrize("declared", [True, False], ids=["declared-id", "claimed-locator"])
def test_work_artifact_registration_retry_keeps_artifact_id_and_owned_source(
    monkeypatch: pytest.MonkeyPatch, engine: str, declared: bool,
) -> None:
    created, retry, calls, commands = _record_registration(monkeypatch, engine, declared=declared)
    expected_id = DECLARED_ARTIFACT_ID if declared else GENERATED_ARTIFACT_ID
    assert created["applied"] is True and created["artifact_uuid"] == expected_id
    assert created["source_uuid"] == SOURCE_ID and created["namespace"] == "default"
    if declared:
        assert retry == {
            "applied": False, "artifact_uuid": expected_id, "reason": "declared_uuid_already_registered",
        }
    else:
        assert retry == {"applied": False, "reason": "destination_already_claimed"}
    creates = [params for q, params in calls if "CREATE (a:WorkArtifact {" in q]
    assert len(creates) == 1 and creates[0]["namespace"] == "default"
    assert creates[0]["uuid"] == expected_id
    assert sum("CREATE (a)-[:EMBODIED_IN]->(s:ArtifactSource)" in q for q, _ in calls) == 1
    locator = next(params for q, params in calls if "RETURN count(s) AS n" in q)
    assert locator == {"key": f"{REPOSITORY}|markdown|{DOCUMENT}", "medium": "markdown", "path": DOCUMENT}
    (source_binding,) = [params for q, params in calls if "WHERE s.locator_path = $path" in q]
    assert source_binding["uuid"] == expected_id and source_binding["path"] == DOCUMENT
    assert source_binding["props"]["source_uuid"] == SOURCE_ID
    assert source_binding["props"]["current_locator_key"] == locator["key"]
    assert not {"namespace", "group_id"} & source_binding["props"].keys()
    assert calls[-1] == calls[0]
    # FalkorDB commits the registration's three writes as one composed command; Neo4j does not.
    assert commands == (1 if engine == "falkor" else 0)


@pytest.mark.parametrize("engine", ["neo4j", "falkor"])
@pytest.mark.parametrize("physical_stamp", ["", "fixture-physical-stamp"], ids=["blank", "sentinel"])
def test_only_work_artifact_storage_uses_the_stamp_encoder(
    monkeypatch: pytest.MonkeyPatch, engine: str, physical_stamp: str,
) -> None:
    inputs: list[str] = []

    def synthetic_stamp(namespace: str) -> str:
        inputs.append(namespace)
        return physical_stamp

    monkeypatch.setattr(writer, "stamped_namespace", synthetic_stamp)
    result, calls, _ = _record_create(monkeypatch, engine, {"namespace": " default "})
    # The known-projects read precedes the admitted write now: it is calls[0], the create calls[1].
    others = calls[:1] + calls[2:]
    assert inputs == ["default"]
    assert calls[1][1]["namespace"] == physical_stamp
    assert result["namespace"] == "default"
    assert all("namespace" not in params and "group_id" not in params for _, params in others)
    if physical_stamp:
        assert all(physical_stamp not in str(params) for _, params in others)
