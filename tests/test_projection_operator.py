"""`menhir projections`: listing and resolving work held for review after an upgrade (#725)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import date

import pytest
from typer.testing import CliRunner

from examples.decision_timeline import EXTENSION, Decision, DecisionTimeline
from menhir import extensions as extension_module
from menhir.cli import app, projection_ops
from menhir.domain.projection import ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionNotPublishedError,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.extensions import RuntimeExtensions
from menhir.infrastructure.projection_lifecycle_repository import (
    ProjectionLifecycleRepository,
)
from menhir.services import projection_operator
from menhir.services.projection_reconciliation import ProjectionReconciler
from menhir.services.projection_upgrade import prepare_projection_definitions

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
    """Held work keyed by work key, a shared-current version, and injectable errors."""

    def __init__(self, token=None, error=None, *, current=2, tokens=None, read_error=None,
                 reports=(), quarantined=()) -> None:
        self.tokens = {t.work_key: t for t in (tokens or ([token] if token else []))}
        self.reports = tuple(reports)
        self.quarantined = tuple(quarantined)
        self.error = error
        self.current = current
        self.read_error = read_error
        self.resolved = []

    def definition_summaries(self):
        return ({"definition_id": DEFINITION_ID, "current_version": self.current, "pending": 0,
                 "held": len(self.tokens), "quarantined": 0},)

    def definition_current_version(self, definition_id):
        return self.current if definition_id == DEFINITION_ID else None

    def preparation_reports(self, *, definition_id=None):
        return self.reports

    def quarantined_work(self, *, definition_id, after_work_key="", limit=100):
        return tuple(row for row in self.quarantined if row["work_key"] > after_work_key)[:limit]

    def retained_work(self, *, definition_id, below_version, after_work_key="", limit=100):
        if self.read_error is not None:
            raise self.read_error
        keys = sorted(k for k in self.tokens if k > after_work_key)[:limit]
        return tuple(self.tokens[k] for k in keys)

    def retained_token(self, work_key):
        return self.tokens.get(work_key)

    def resolve_retained_work_at_version(self, token, *, current_version, retire, reason):
        if self.error is not None:
            raise self.error
        self.resolved.append((token.work_key, current_version, retire, reason))
        return replace(token, definition_version=current_version, generation=token.generation + 1,
                       target_present=not retire, reason=reason)


class _Republishing(FakeQueue):
    """A newer version is published between the operator's version check and the lock."""

    def resolve_retained_work_at_version(self, token, *, current_version, retire, reason):
        raise StaleProjectionDefinitionError(f"shared definition is now {current_version + 1}")


_ARGS = {"work_key": "k1", "generation": 3, "current_version": 2, "action": "migrate", "by": "alice"}


@pytest.mark.parametrize(
    ("queue", "kwargs", "message"),
    [
        (FakeQueue(_token()), {"action": "delete"}, "action must be one of"),
        (FakeQueue(_token()), {"by": " "}, "--by is required"),
        (FakeQueue(_token()), {"by": "a" * 101}, "at most 100"),
        (FakeQueue(_token()), {"by": "alice\nretired"}, "printable"),
        (FakeQueue(_token()), {"work_key": " "}, "work key is required"),
        (FakeQueue(None), {}, "no held work"),
        # The target was dirtied again after `held`: a new generation.
        (FakeQueue(_token(generation=4)), {}, "generation 4, not 3"),
        # A newer version was published after `held` showed version 2.
        (FakeQueue(_token(), current=3), {}, "at version 3, not 2"),
        (FakeQueue(_token()), {"current_version": 3}, "at version 2, not 3"),
        (_Republishing(_token()), {}, "shared definition is now 3"),
        (FakeQueue(_token(), error=StaleProjectionWorkError("moved")), {}, "moved"),
        (FakeQueue(_token(), error=ProjectionDefinitionNotPublishedError("gone")), {}, "gone"),
        (FakeQueue(_token(), error=ProjectionLifecycleCorruptionError("two rows")), {}, "two rows"),
        (FakeQueue(_token(), error=ValueError("older generation")), {}, "older generation"),
    ],
)
def test_resolve_held_refuses_without_changing_anything(queue, kwargs, message) -> None:
    result = projection_operator.resolve_held(queue, **(_ARGS | kwargs))
    assert result["ok"] is False and message in result["error"]
    assert queue.resolved == []


@pytest.mark.parametrize(("action", "retire"), [("migrate", False), ("retire", True)])
def test_resolve_held_records_the_operator_and_the_inspected_version(action, retire) -> None:
    queue = FakeQueue(_token())
    result = projection_operator.resolve_held(queue, **(_ARGS | {"action": action, "by": " alice "}))
    assert result["ok"] is True and result["applied"] is True
    assert queue.resolved == [("k1", 2, retire, f"operator_{action}:alice")]


def test_a_dry_run_checks_everything_and_writes_nothing() -> None:
    queue = FakeQueue(_token())
    result = projection_operator.resolve_held(queue, **(_ARGS | {"action": "retire", "apply": False}))
    assert (result["ok"], result["applied"], result["work"]["work_key"]) == (True, False, "k1")
    assert queue.resolved == []
    refused = projection_operator.resolve_held(FakeQueue(_token(), current=3), **(_ARGS | {"apply": False}))
    assert refused["ok"] is False


def test_held_for_an_unpublished_definition_is_an_error() -> None:
    result = projection_operator.list_held(FakeQueue(), definition_id="missing")
    assert result["ok"] is False and "not published" in result["error"]


def test_held_at_version_one_reads_nothing() -> None:
    queue = FakeQueue(_token(), current=1, read_error=AssertionError("must not read"))
    result = projection_operator.list_held(queue, definition_id=DEFINITION_ID)
    assert (result["ok"], result["held"], result["next_after"]) == (True, [], None)


def test_held_pages_in_work_key_order() -> None:
    queue = FakeQueue(tokens=[replace(_token(), work_key=key) for key in ("k3", "k1", "k2")])
    first = projection_operator.list_held(queue, definition_id=DEFINITION_ID, limit=2)
    assert [row["work_key"] for row in first["held"]] == ["k1", "k2"] and first["next_after"] == "k2"
    rest = projection_operator.list_held(queue, definition_id=DEFINITION_ID, after="k2", limit=2)
    assert [row["work_key"] for row in rest["held"]] == ["k3"] and rest["next_after"] is None


def test_an_unreadable_held_page_is_a_refusal_not_a_traceback() -> None:
    queue = FakeQueue(_token(), read_error=ProjectionLifecycleCorruptionError("malformed row"))
    result = projection_operator.list_held(queue, definition_id=DEFINITION_ID)
    assert result["ok"] is False and "malformed row" in result["error"]


def _report(host, **changes):
    return {"definition_id": DEFINITION_ID, "host": host, "installed_version": 2, "published": True,
            "state": "done", "migrated": 4, "retired": 0, "held": 1, "concurrent": 0, "failed": 0, "note": "",
            "updated_at": "2026-12-02T00:00:00Z", **changes}


def test_list_shows_each_hosts_last_pass_and_flags_failures_and_notes() -> None:
    reports = (_report("a"), _report("b", failed=8), _report("c", state="running", note="retained_read_failed"))
    result = projection_operator.list_definitions(FakeQueue(reports=reports))
    (summary,) = result["definitions"]
    assert [row["host"] for row in summary["preparation"]] == ["a", "b", "c"]
    assert result["attention"] == [
        f"{DEFINITION_ID} on b (v2, done): failed=8",
        f"{DEFINITION_ID} on c (v2, running): failed=0 note=retained_read_failed",
    ]
    assert projection_operator.list_definitions(FakeQueue(reports=(_report("a"),)))["attention"] == []
    # Hosts at an older version are history: a superseded or outdated host is not a problem now.
    old = (_report("old", installed_version=1, failed=3, note="superseded_during_startup"),)
    assert projection_operator.list_definitions(FakeQueue(reports=old))["attention"] == []


def test_quarantined_pages_in_work_key_order() -> None:
    rows = tuple({"work_key": key, "generation": 1, "reason": "bad json"} for key in ("k1", "k2", "k3"))
    queue = FakeQueue(quarantined=rows)
    first = projection_operator.list_quarantined(queue, definition_id=DEFINITION_ID, limit=2)
    assert [row["work_key"] for row in first["quarantined"]] == ["k1", "k2"] and first["next_after"] == "k2"
    rest = projection_operator.list_quarantined(queue, definition_id=DEFINITION_ID, after="k2", limit=2)
    assert [row["work_key"] for row in rest["quarantined"]] == ["k3"] and rest["next_after"] is None


def test_projections_commands_are_registered() -> None:
    result = CliRunner().invoke(app, ["projections", "--help"])
    assert result.exit_code == 0
    for command in ("list", "held", "quarantined", "migrate", "retire"):
        assert command in result.output


def _use(monkeypatch, queue) -> None:
    @contextmanager
    def fake():
        yield queue

    monkeypatch.setattr(projection_ops, "_queue", fake)


_MIGRATE = ["projections", "migrate", "k1", "--generation", "3", "--current-version", "2", "--by", "a"]


def test_cli_exit_codes_tell_refused_from_failed(monkeypatch) -> None:
    runner = CliRunner()
    _use(monkeypatch, FakeQueue(_token(generation=4)))
    refused = runner.invoke(app, _MIGRATE)
    assert refused.exit_code == 1 and json.loads(refused.output)["ok"] is False

    @contextmanager
    def unreachable():
        raise ConnectionError("Neo4j unreachable")
        yield  # pragma: no cover

    monkeypatch.setattr(projection_ops, "_queue", unreachable)
    failed = runner.invoke(app, ["projections", "list"])
    assert failed.exit_code == 3
    assert json.loads(failed.output) == {"ok": False, "failed": True, "error": "ConnectionError: Neo4j unreachable"}

    missing = runner.invoke(app, ["projections", "migrate", "k1", "--generation", "3", "--by", "a"])
    assert missing.exit_code == 2  # --current-version is required


def test_retire_is_a_dry_run_without_apply(monkeypatch) -> None:
    queue = FakeQueue(_token())
    _use(monkeypatch, queue)
    base = ["projections", "retire", "k1", "--generation", "3", "--current-version", "2", "--by", "a"]
    dry = CliRunner().invoke(app, base)
    assert dry.exit_code == 0 and json.loads(dry.output)["applied"] is False and queue.resolved == []
    applied = CliRunner().invoke(app, [*base, "--apply"])
    assert applied.exit_code == 0 and queue.resolved == [("k1", 2, True, "operator_retire:a")]


def test_the_queue_loads_env_and_closes_its_connection(monkeypatch) -> None:
    from menhir import env_file
    from menhir.infrastructure import logging_config
    from menhir.infrastructure import neo4j as neo4j_module

    events = []

    class Repo:
        def __init__(self, **kwargs) -> None:
            events.append("open")

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            events.append("closed")

    def listed(queue):
        events.append("listed")
        raise RuntimeError("query failed")

    monkeypatch.setattr(env_file, "load_menhir_env", lambda *a, **kw: events.append("env"))
    monkeypatch.setattr(neo4j_module, "Neo4jRepository", Repo)
    monkeypatch.setattr(logging_config, "configure_logging", lambda *a, **kw: None)
    monkeypatch.setattr(projection_operator, "list_definitions", listed)
    result = CliRunner().invoke(app, ["projections", "list"])
    assert result.exit_code == 3
    assert events == ["env", "open", "listed", "closed"]  # closed on the error path too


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
    assert queue.definition_current_version(DEFINITION_ID) == 2
    assert queue.definition_current_version("missing.definition") is None

    _use(monkeypatch, queue)
    runner = CliRunner()

    def run(*args: str) -> tuple[int, dict]:
        result = runner.invoke(app, ["projections", *args])
        return result.exit_code, json.loads(result.output)

    code, listed = run("list")
    assert code == 0
    (summary,) = [row for row in listed["definitions"] if row["definition_id"] == DEFINITION_ID]
    assert summary == {"definition_id": DEFINITION_ID, "current_version": 2, "pending": 0, "held": 3,
                       "quarantined": 0, "preparation": []}

    code, held = run("held", "--definition", DEFINITION_ID)
    assert code == 0 and held["current_version"] == 2
    by_namespace = {row["namespace"]: row for row in held["held"]}
    assert set(by_namespace) == {"op-migrate", "op-retire", "op-hold"}

    migrate = by_namespace["op-migrate"]
    key, generation = migrate["work_key"], str(migrate["generation"])
    code, refused = run("migrate", key, "--generation", str(migrate["generation"] + 1),
                        "--current-version", "2", "--by", "alice")
    assert code == 1 and "inspect it again" in refused["error"]

    code, stale = run("migrate", key, "--generation", generation, "--current-version", "3", "--by", "alice")
    assert code == 1 and "not 3" in stale["error"]

    code, migrated = run("migrate", key, "--generation", generation, "--current-version", "2", "--by", "alice")
    assert code == 0 and migrated["queued"]["definition_version"] == 2
    assert migrated["queued"]["target_present"] is True and migrated["queued"]["reason"] == "operator_migrate:alice"

    retire = by_namespace["op-retire"]
    retire_args = ("retire", retire["work_key"], "--generation", str(retire["generation"]),
                   "--current-version", "2", "--by", "alice")
    code, dry = run(*retire_args)
    assert code == 0 and dry["applied"] is False
    code, retired = run(*retire_args, "--apply")
    assert code == 0 and retired["queued"]["target_present"] is False

    code, again = run("migrate", key, "--generation", generation, "--current-version", "2", "--by", "alice")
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

    # Version 3 is published after the operator inspected the held item at version 2.
    hold = held["held"][0]
    queue.publish_definition(replace(V2, version=3), semantic_hash="example-project-decisions-v3")
    code, moved_on = run("migrate", hold["work_key"], "--generation", str(hold["generation"]),
                         "--current-version", "2", "--by", "alice")
    assert code == 1 and "at version 3, not 2" in moved_on["error"]
    assert queue.retained_token(hold["work_key"]).definition_version == 1  # unchanged


@pytest.mark.online
def test_a_malformed_held_row_is_quarantined_listed_and_healed_by_the_next_write_on_neo4j(
    test_neo4j_repo, monkeypatch,
) -> None:
    # #1146: a malformed held row no longer stops `held` or the upgrade pass. It is quarantined,
    # listed by `quarantined`, and a new write to its target replaces it. #1154: the pass
    # report is stored per host and shown by `list`.
    graph = test_neo4j_repo
    queue = ProjectionLifecycleRepository(graph)
    registry = RuntimeExtensions((replace(EXTENSION, definition=V2),))
    timeline = DecisionTimeline(graph, registry.view_repository(graph))
    timeline.initialize()
    namespaces = [f"q-{i}" for i in range(5)]
    for namespace in namespaces:
        timeline.put(namespace=namespace, project="menhir",
                     decision=Decision("one", date(2026, 12, 2), "Pending at v1", "#1146"))
    queue.publish_definition(V2, semantic_hash="example-project-decisions-v2")
    tokens = sorted(queue.retained_work(definition_id=DEFINITION_ID, below_version=2), key=lambda t: t.work_key)
    keys = [token.work_key for token in tokens]
    bad_key = keys[2]
    graph.execute("MATCH (w:ProjectionWorkState {work_key:$key}) SET w.target_json = $bad",
                  {"key": bad_key, "bad": "{not json"})
    assert queue.retained_count(definition_id=DEFINITION_ID, below_version=2) == 5

    _use(monkeypatch, queue)
    runner = CliRunner()

    def run(*args: str) -> tuple[int, dict]:
        result = runner.invoke(app, ["projections", *args])
        return result.exit_code, json.loads(result.output)

    code, held = run("held", "--definition", DEFINITION_ID, "--limit", "2")
    assert code == 0 and held["next_after"] == keys[1]
    code, rest = run("held", "--definition", DEFINITION_ID, "--after", keys[1])
    assert code == 0 and [row["work_key"] for row in rest["held"]] == keys[3:]
    code, quarantined = run("quarantined", "--definition", DEFINITION_ID)
    (row,) = quarantined["quarantined"]
    assert code == 0 and row["work_key"] == bad_key and row["retained"] is True
    assert "not valid JSON" in row["reason"] and row["target_json"] == "{not json"
    assert queue.retained_count(definition_id=DEFINITION_ID, below_version=2) == 4

    (registration,) = registry.projection_workers()
    seen = []
    (report,) = prepare_projection_definitions(
        queue, (replace(registration, semantic_hash="example-project-decisions-v2",
                        on_retained_work=lambda t: seen.append(t.work_key)),),
    )
    assert (report.held, report.failed, report.note) == (4, 0, "") and sorted(seen) == keys[:2] + keys[3:]
    queue.record_preparation_report({**report.as_dict(), "failed": 2}, host="host-a")
    queue.record_preparation_report(report.as_dict(), host="host-a")
    # A standby or restarted host's `running` report does not erase that host's finished pass.
    queue.record_preparation_report({**report.as_dict(), "state": "running", "held": 0}, host="host-a")
    (kept,) = [row for row in queue.preparation_reports(definition_id=DEFINITION_ID) if row["host"] == "host-a"]
    assert (kept["state"], kept["held"]) == ("done", 4)
    graph.execute(
        "CREATE (:ProjectionPreparationReport {report_key:'stale', definition_id:$id, host:'gone', "
        "installed_version:2, state:'done', failed:9, note:'', updated_at: datetime() - duration({days: 31})})",
        {"id": DEFINITION_ID},
    )
    queue.record_preparation_report({**report.as_dict(), "failed": 1, "note": "retained_read_failed"}, host="host-b")
    code, listed = run("list")
    (summary,) = [row for row in listed["definitions"] if row["definition_id"] == DEFINITION_ID]
    assert summary["quarantined"] == 1
    assert [(row["host"], row["failed"]) for row in summary["preparation"]] == [("host-a", 0), ("host-b", 1)]
    assert listed["attention"] == [f"{DEFINITION_ID} on host-b (v2, done): failed=1 note=retained_read_failed"]

    # The bad row's target is still a real target: a write at the current version supersedes
    # the corrupt hold instead of being refused as held work.
    queue.dirty_targets(V2, [tokens[2].target], reason="decision_changed")
    assert queue.quarantined_work(definition_id=DEFINITION_ID) == ()
    pending = queue.pending(definition_id=DEFINITION_ID, definition_version=2)
    assert [token.work_key for token in pending] == [bad_key]
