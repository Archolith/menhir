"""Startup publication and retained-work resolution for registered projections (#725 D5)."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from datetime import date

import pytest

from examples.decision_timeline import EXTENSION, Decision, DecisionTimeline
from menhir import extensions as extension_module
from menhir.domain.projection import ProjectionTarget
from menhir.domain.projection_lifecycle import (
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.extensions import RuntimeExtensions
from menhir.infrastructure.projection_lifecycle_repository import (
    ProjectionLifecycleRepository,
)
from menhir.services.projection_reconciliation import (
    ProjectionReconciler,
    ProjectionWorkerRegistration,
)
from menhir.services.projection_upgrade import prepare_projection_definitions

V2 = replace(EXTENSION.definition, version=2)


@pytest.fixture(autouse=True)
def isolated_process_registry(monkeypatch) -> None:
    monkeypatch.setattr(extension_module, "_process_registry", extension_module._UNBOUND)


def _token(key: str, namespace: str) -> ProjectionWorkToken:
    return ProjectionWorkToken(
        work_key=key, definition_id=V2.definition_id, definition_version=1,
        target=ProjectionTarget(subject_id="menhir", namespace=namespace),
        generation=1, target_present=True, reason="decision_changed",
    )


class FakeQueue:
    def __init__(self, retained=(), *, publish_error=None, resolve_errors=None) -> None:
        self.retained = list(retained)
        self.publish_error = publish_error
        self.resolve_errors = resolve_errors or {}
        self.calls: list[tuple] = []

    def activate(self) -> None:
        self.calls.append(("activate",))

    def publish_definition(self, definition, *, semantic_hash):
        self.calls.append(("publish", definition.version, semantic_hash))
        if self.publish_error is not None:
            raise self.publish_error

    def retained_work(self, *, definition_id, below_version, after_work_key="", limit=100):
        self.calls.append(("retained", below_version, after_work_key))
        rest = [t for t in self.retained if t.work_key > after_work_key]
        return tuple(sorted(rest, key=lambda t: t.work_key)[:limit])

    def _resolve(self, action, definition, token, reason):
        self.calls.append((action, token.work_key, reason))
        error = self.resolve_errors.get(token.work_key)
        if error is not None:
            raise error

    def migrate_retained_work(self, definition, token, *, reason):
        self._resolve("migrate", definition, token, reason)

    def retire_retained_work(self, definition, token, *, reason):
        self._resolve("retire", definition, token, reason)


def _registration(policy=None, *, semantic_hash="hash-v2", definition=V2) -> ProjectionWorkerRegistration:
    return ProjectionWorkerRegistration(
        definition, lambda _tx, _token: "", semantic_hash=semantic_hash, on_retained_work=policy,
    )


def test_registrations_without_a_semantic_hash_are_left_alone() -> None:
    queue = FakeQueue([_token("a", "x")])
    assert prepare_projection_definitions(queue, (_registration(semantic_hash=None),)) == ()
    assert queue.calls == []


def test_policy_choices_are_applied_and_counted() -> None:
    tokens = [_token(key, namespace) for key, namespace in
              (("a", "migrate"), ("b", "retire"), ("c", "hold"), ("d", "boom"), ("e", "bogus"), ("f", "race"))]

    def policy(token):
        name = token.target.namespace
        if name == "boom":
            raise RuntimeError("author bug")
        return {"migrate": "migrate", "retire": "retire", "hold": None, "bogus": "delete", "race": "migrate"}[name]

    queue = FakeQueue(tokens, resolve_errors={"f": StaleProjectionWorkError("resolved elsewhere")})
    (report,) = prepare_projection_definitions(queue, (_registration(policy),))
    assert (report.published, report.migrated, report.retired, report.held, report.failed, report.concurrent) == (
        True, 1, 1, 1, 2, 1,
    )
    assert ("migrate", "a", "extension_upgrade_migrate") in queue.calls
    assert ("retire", "b", "extension_upgrade_retire") in queue.calls
    assert not any(call[0] in {"migrate", "retire"} and call[1] in {"c", "d", "e"} for call in queue.calls)
    assert queue.calls[:2] == [("activate",), ("publish", 2, "hash-v2")]


def test_without_a_policy_all_retained_work_is_held() -> None:
    queue = FakeQueue([_token("a", "x"), _token("b", "y")])
    (report,) = prepare_projection_definitions(queue, (_registration(None),))
    assert (report.held, report.migrated, report.retired) == (2, 0, 0)


def test_paging_reaches_work_behind_a_full_page_of_held_items(monkeypatch) -> None:
    monkeypatch.setattr("menhir.services.projection_upgrade._PAGE", 2)
    queue = FakeQueue([_token(key, "hold" if key < "c" else "migrate") for key in "abcde"])
    (report,) = prepare_projection_definitions(
        queue, (_registration(lambda t: None if t.target.namespace == "hold" else "migrate"),),
    )
    assert (report.held, report.migrated) == (2, 3)
    assert [call[2] for call in queue.calls if call[0] == "retained"] == ["", "b", "d"]


def test_an_older_host_publishes_nothing_and_resolves_nothing() -> None:
    queue = FakeQueue([_token("a", "x")], publish_error=StaleProjectionDefinitionError("shared is 3"))
    (report,) = prepare_projection_definitions(queue, (_registration(lambda _t: "migrate"),))
    assert (report.published, report.note) == (False, "older_than_shared")
    assert not any(call[0] in {"retained", "migrate", "retire"} for call in queue.calls)


def test_a_changed_hash_without_a_version_bump_fails_startup() -> None:
    queue = FakeQueue(publish_error=ProjectionLifecycleCorruptionError("hash changed without a bump"))
    with pytest.raises(ProjectionLifecycleCorruptionError):
        prepare_projection_definitions(queue, (_registration(),))


def test_version_one_has_nothing_retained_to_read() -> None:
    queue = FakeQueue()
    (report,) = prepare_projection_definitions(queue, (_registration(definition=EXTENSION.definition),))
    assert report.published and not any(call[0] == "retained" for call in queue.calls)


@pytest.mark.parametrize(
    ("changes", "error", "message"),
    [
        ({"semantic_hash": " "}, ValueError, "semantic_hash"),
        ({"semantic_hash": None}, ValueError, "semantic_hash"),
        ({"on_retained_work": "migrate"}, TypeError, "on_retained_work"),
    ],
)
def test_registration_validates_upgrade_fields(changes, error, message) -> None:
    with pytest.raises(error, match=message):
        RuntimeExtensions((replace(EXTENSION, **changes),))


def test_registration_refuses_an_async_retained_work_policy() -> None:
    async def policy(_token):
        return "migrate"

    with pytest.raises(TypeError, match="on_retained_work"):
        RuntimeExtensions((replace(EXTENSION, on_retained_work=policy),))


def test_registration_carries_the_upgrade_fields_to_the_worker() -> None:
    def policy(_token):
        return None

    (registration,) = RuntimeExtensions((replace(EXTENSION, on_retained_work=policy),)).projection_workers()
    assert registration.semantic_hash == EXTENSION.semantic_hash
    assert registration.on_retained_work is policy


@pytest.mark.online
def test_upgrade_resolves_retained_work_against_neo4j(test_neo4j_repo) -> None:
    graph = test_neo4j_repo
    queue = ProjectionLifecycleRepository(graph)
    def policy(token):
        return {"upgrade-migrate": "migrate", "upgrade-retire": "retire"}.get(token.target.namespace)

    upgraded = replace(EXTENSION, definition=V2, semantic_hash="example-project-decisions-v2", on_retained_work=policy)
    v2 = RuntimeExtensions((upgraded,))  # the process registry this host binds
    timeline = DecisionTimeline(graph, v2.view_repository(graph))
    timeline.initialize()  # publishes v1, as a host still on v1 would have
    namespaces = ("upgrade-migrate", "upgrade-retire", "upgrade-hold")
    for namespace in namespaces:
        timeline.put(namespace=namespace, project="menhir",
                     decision=Decision("one", date(2026, 12, 2), "Pending at v1", "#725"))
    assert {t.definition_version for t in queue.pending(definition_id=V2.definition_id)} == {1}

    (registration,) = v2.projection_workers()
    (report,) = prepare_projection_definitions(queue, (registration,))
    assert (report.published, report.migrated, report.retired, report.held, report.failed) == (True, 1, 1, 1, 0)

    by_namespace = {t.target.namespace: t for t in queue.pending(definition_id=V2.definition_id)}
    assert by_namespace["upgrade-migrate"].definition_version == 2
    assert by_namespace["upgrade-migrate"].target_present is True
    assert by_namespace["upgrade-retire"].definition_version == 2
    assert by_namespace["upgrade-retire"].target_present is False
    assert by_namespace["upgrade-hold"].definition_version == 1
    (held,) = queue.retained_work(definition_id=V2.definition_id, below_version=2)
    assert held.target.namespace == "upgrade-hold"

    # A second start resolves nothing new and only sees the held item.
    (again,) = prepare_projection_definitions(queue, (registration,))
    assert (again.migrated, again.retired, again.held) == (0, 0, 1)

    # The v2 worker drains what was queued; the held v1 generation stays for review.
    worker = ProjectionReconciler(queue, V2, materializer=registration.materializer)
    assert len(worker.drain_pending(operation_id="after-upgrade")) == 2
    assert [t.target.namespace for t in queue.pending(definition_id=V2.definition_id)] == ["upgrade-hold"]

    # A host still on v1 restarting now publishes nothing and resolves nothing.
    (old,) = prepare_projection_definitions(queue, RuntimeExtensions((EXTENSION,)).projection_workers())
    assert (old.published, old.note) == (False, "older_than_shared")
    assert queue.retained_work(definition_id=V2.definition_id, below_version=2) == (held,)


@pytest.mark.parametrize("answer", [["migrate"], {"migrate": True}, 1, ("migrate",), "Migrate", b"migrate"])
def test_an_answer_of_the_wrong_type_fails_that_item_not_startup(answer) -> None:
    queue = FakeQueue([_token("a", "x"), _token("b", "y")])
    (report,) = prepare_projection_definitions(queue, (_registration(lambda _t: answer),))
    assert (report.failed, report.migrated, report.retired) == (2, 0, 0)


def test_a_newer_publication_stops_the_policy_for_the_rest() -> None:
    asked = []

    def policy(token):
        asked.append(token.work_key)
        return "migrate"

    queue = FakeQueue(
        [_token(key, "x") for key in "abcd"],
        resolve_errors={"b": StaleProjectionDefinitionError("shared is now 3")},
    )
    (report,) = prepare_projection_definitions(queue, (_registration(policy),))
    assert asked == ["a", "b"]
    assert (report.migrated, report.concurrent, report.note) == (1, 1, "superseded_during_startup")


def test_an_unreadable_retained_page_is_reported_and_the_next_definition_still_runs() -> None:
    class Unreadable(FakeQueue):
        def retained_work(self, *, definition_id, below_version, after_work_key="", limit=100):
            if definition_id == V2.definition_id:
                raise ProjectionLifecycleCorruptionError("malformed retained row")
            return ()

    other = replace(V2, definition_id="other.definition")
    queue = Unreadable()
    first, second = prepare_projection_definitions(queue, (_registration(), _registration(definition=other)))
    assert (first.failed, first.note) == (1, "retained_read_failed")
    assert (second.published, second.failed) == (True, 0)


def test_an_unexpected_repository_error_stops_startup() -> None:
    queue = FakeQueue([_token("a", "x")], resolve_errors={"a": RuntimeError("driver failure")})
    with pytest.raises(RuntimeError, match="driver failure"):
        prepare_projection_definitions(queue, (_registration(lambda _t: "migrate"),))


def test_paging_skips_nothing_while_resolved_work_leaves_the_retained_set(monkeypatch) -> None:
    class Draining(FakeQueue):
        def _resolve(self, action, definition, token, reason):
            super()._resolve(action, definition, token, reason)
            self.retained = [t for t in self.retained if t.work_key != token.work_key]

    monkeypatch.setattr("menhir.services.projection_upgrade._PAGE", 2)
    queue = Draining([_token(key, "x") for key in "abcde"])
    (report,) = prepare_projection_definitions(queue, (_registration(lambda _t: "retire"),))
    assert report.retired == 5 and queue.retained == []


class _AsyncCallable:
    async def __call__(self, _token):
        return "migrate"


class _Owner:
    async def decide(self, _token):
        return "migrate"


@pytest.mark.parametrize(
    "policy",
    [_AsyncCallable(), _Owner().decide, partial(_Owner.decide, _Owner())],
    ids=["async-call-object", "bound-async-method", "partial-of-async"],
)
def test_registration_refuses_every_shape_of_async_policy(policy) -> None:
    with pytest.raises(TypeError, match="on_retained_work"):
        RuntimeExtensions((replace(EXTENSION, on_retained_work=policy),))
