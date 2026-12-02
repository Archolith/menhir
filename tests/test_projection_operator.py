"""`menhir projections`: listing and resolving work held for review after an upgrade (#725)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest
from typer.testing import CliRunner

from examples.decision_timeline import EXTENSION, Decision, DecisionTimeline
from menhir import extensions as extension_module
from menhir.cli import app, projection_ops
from menhir.domain.projection import ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionWorkToken,
    StaleProjectionWorkError,
)
from menhir.extensions import RuntimeExtensions
from menhir.infrastructure.projection_lifecycle_repository import (
    ProjectionLifecycleRepository,
)
from menhir.services import projection_operator
from menhir.services.projection_reconciliation import ProjectionReconciler

DEFINITION_ID = EXTENSION.definition.definition_id
V2 = replace(EXTENSION.definition, version=2)


@pytest.fixture(autouse=True)
def isolated_process_registry(monkeypatch) -> None:
    monkeypatch.setattr(extension_module, "_process_registry", extension_module._UNBOUND)


def _token(generation: int = 3) -> ProjectionWorkToken:
    return ProjectionWorkToken(
        work_key="k1", definition_id=DEFINITION_ID, definition_version=1,
        target=ProjectionTarget(subject_id="menhir", namespace="ns"),
        generation=generation, target_present=True, reason="decision_changed",
    )


class FakeQueue:
    def __init__(self, token=None, error=None) -> None:
        self.token = token
        self.error = error
        self.resolved = []

    def definition_summaries(self):
        return ({"definition_id": DEFINITION_ID, "current_version": 2, "pending": 0, "held": 1, "quarantined": 0},)

    def retained_token(self, work_key):
        return self.token

    def resolve_retained_work_at_current(self, token, *, retire, reason):
        if self.error is not None:
            raise self.error
        self.resolved.append((token.work_key, retire, reason))
        return replace(token, definition_version=2, generation=token.generation + 1,
                       target_present=not retire, reason=reason)


@pytest.mark.parametrize(
    ("queue", "kwargs", "message"),
    [
        (FakeQueue(_token()), {"action": "delete"}, "action must be one of"),
        (FakeQueue(_token()), {"by": " "}, "--by is required"),
        (FakeQueue(None), {}, "no held work"),
        (FakeQueue(_token(generation=4)), {}, "inspect it again"),
        (FakeQueue(_token(), error=StaleProjectionWorkError("moved")), {}, "the queue changed"),
    ],
)
def test_resolve_held_refuses_without_changing_anything(queue, kwargs, message) -> None:
    args = {"work_key": "k1", "generation": 3, "action": "migrate", "by": "alice"} | kwargs
    result = projection_operator.resolve_held(queue, **args)
    assert result["ok"] is False and message in result["error"]
    assert queue.resolved == []


@pytest.mark.parametrize(("action", "retire"), [("migrate", False), ("retire", True)])
def test_resolve_held_records_the_operator(action, retire) -> None:
    queue = FakeQueue(_token())
    result = projection_operator.resolve_held(queue, work_key="k1", generation=3, action=action, by=" alice ")
    assert result["ok"] is True
    assert queue.resolved == [("k1", retire, f"operator_{action}:alice")]


def test_held_for_an_unpublished_definition_is_an_error() -> None:
    result = projection_operator.list_held(FakeQueue(), definition_id="missing")
    assert result["ok"] is False and "not published" in result["error"]


def test_projections_commands_are_registered() -> None:
    result = CliRunner().invoke(app, ["projections", "--help"])
    assert result.exit_code == 0
    for command in ("list", "held", "migrate", "retire"):
        assert command in result.output


@pytest.mark.online
def test_operator_lists_and_resolves_held_work_on_neo4j(test_neo4j_repo, monkeypatch) -> None:
    graph = test_neo4j_repo
    queue = ProjectionLifecycleRepository(graph)
    registry = RuntimeExtensions((replace(EXTENSION, definition=V2),))
    timeline = DecisionTimeline(graph, registry.view_repository(graph))
    timeline.initialize()  # publishes v1
    for namespace in ("op-migrate", "op-retire", "op-hold"):
        timeline.put(namespace=namespace, project="menhir",
                     decision=Decision("one", date(2026, 12, 2), "Pending at v1", "#725"))
    queue.publish_definition(V2, semantic_hash="example-project-decisions-v2")

    monkeypatch.setattr(projection_ops, "_queue", lambda: queue)
    runner = CliRunner()

    def run(*args: str) -> tuple[int, dict]:
        result = runner.invoke(app, ["projections", *args])
        return result.exit_code, json.loads(result.output)

    code, listed = run("list")
    assert code == 0
    (summary,) = [row for row in listed["definitions"] if row["definition_id"] == DEFINITION_ID]
    assert summary == {"definition_id": DEFINITION_ID, "current_version": 2, "pending": 0, "held": 3, "quarantined": 0}

    code, held = run("held", "--definition", DEFINITION_ID)
    assert code == 0 and held["current_version"] == 2
    by_namespace = {row["namespace"]: row for row in held["held"]}
    assert set(by_namespace) == {"op-migrate", "op-retire", "op-hold"}

    migrate = by_namespace["op-migrate"]
    code, refused = run("migrate", migrate["work_key"], "--generation", str(migrate["generation"] + 1), "--by", "alice")
    assert code == 1 and "inspect it again" in refused["error"]

    code, migrated = run("migrate", migrate["work_key"], "--generation", str(migrate["generation"]), "--by", "alice")
    assert code == 0 and migrated["queued"]["definition_version"] == 2
    assert migrated["queued"]["target_present"] is True and migrated["queued"]["reason"] == "operator_migrate:alice"

    retire = by_namespace["op-retire"]
    code, retired = run("retire", retire["work_key"], "--generation", str(retire["generation"]), "--by", "alice")
    assert code == 0 and retired["queued"]["target_present"] is False

    code, again = run("migrate", migrate["work_key"], "--generation", str(migrate["generation"]), "--by", "alice")
    assert code == 1 and "no held work" in again["error"]

    code, listed = run("list")
    (summary,) = [row for row in listed["definitions"] if row["definition_id"] == DEFINITION_ID]
    assert (summary["pending"], summary["held"]) == (2, 1)

    (registration,) = registry.projection_workers()
    worker = ProjectionReconciler(queue, V2, materializer=registration.materializer)
    assert len(worker.drain_pending(operation_id="after-operator")) == 2
    migrated_view = timeline.current(namespace="op-migrate", project="menhir")
    assert migrated_view and migrated_view["entries"][0]["decision"] == "Pending at v1"
    assert timeline.current(namespace="op-retire", project="menhir") is None
    code, held = run("held", "--definition", DEFINITION_ID)
    assert [row["namespace"] for row in held["held"]] == ["op-hold"]
