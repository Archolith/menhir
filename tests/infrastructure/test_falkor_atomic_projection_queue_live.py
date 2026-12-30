"""Live proof that Falkor commits a source edit and its queued fold together, or not at all.

The offline composition tests pin the command's shape; only a real embedded store can show
that a failed postcondition actually rolls the preceding writes back. Each case asserts the
durable state of BOTH the source row and the projection work row after the attempt.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.projection import ProjectionDefinition, ProjectionTarget
from menhir.domain.projection_lifecycle import (
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_atomic import FalkorAtomicWriteRolledBack
from menhir.infrastructure.falkor_backend.projection_lifecycle import (
    FalkorProjectionLifecycleRepository,
)
from menhir.infrastructure.projection_lifecycle_repository_encoding import _target_json, _work_key

pytestmark = pytest.mark.online


def _definition(version: int = 1) -> ProjectionDefinition:
    return ProjectionDefinition(
        definition_id="decision-timeline",
        version=version,
        input_assertion_types=frozenset({"scalar"}),
        output_view_kind="decision_timeline",
        assertion_id_resolver=lambda assertion: str(assertion),
        assertion_type_resolver=lambda _assertion: "scalar",
        target_resolver=lambda _assertion: None,
        fold=lambda _target, _assertions, _as_of: None,  # type: ignore[arg-type]
    )


def _target() -> ProjectionTarget:
    return ProjectionTarget(namespace="tenant-a", subject_id="proj", key=("owned", "pre-1920"))


@pytest.fixture
def falkor_repo(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "atomic-queue.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _published(repo: FalkorLiteRepository, version: int = 1) -> FalkorProjectionLifecycleRepository:
    lifecycle = FalkorProjectionLifecycleRepository(repo)
    lifecycle.activate()
    lifecycle.publish_definition(_definition(version), semantic_hash="atomic-queue-v1")
    return lifecycle


def _put(lifecycle: FalkorProjectionLifecycleRepository, definition: ProjectionDefinition) -> None:
    """The shipped decision timeline's put(): queue the fold, then write the source row."""

    def work(tx: Any) -> None:
        lifecycle.dirty_target_in_transaction(tx, definition, _target(), reason="decision_changed")
        tx.execute(
            "MERGE (n:ExampleProjectDecision {decision_id: $id}) SET n.when = $when",
            {"id": "d1", "when": "2026-12-04"},
        )

    lifecycle._repo.execute_atomic_writes(work)


def _source_rows(repo: FalkorLiteRepository) -> list[dict[str, Any]]:
    return repo.execute("MATCH (n:ExampleProjectDecision) RETURN n.decision_id AS decision_id")


def _work_row(repo: FalkorLiteRepository) -> dict[str, Any] | None:
    rows = repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "RETURN w.generation AS generation, w.reason AS reason",
        {"work_key": _work_key("decision-timeline", _target())},
    )
    return dict(rows[0]) if rows else None


def test_the_source_edit_and_the_queued_fold_both_land(falkor_repo: FalkorLiteRepository) -> None:
    lifecycle = _published(falkor_repo)
    _put(lifecycle, _definition())
    assert [row["decision_id"] for row in _source_rows(falkor_repo)] == ["d1"]
    work = _work_row(falkor_repo)
    assert work is not None
    assert work["generation"] == 1
    assert work["reason"] == "decision_changed"


def test_a_stale_definition_version_rolls_back_the_source_edit_too(
    falkor_repo: FalkorLiteRepository,
) -> None:
    # Published at v1; the host queues against v2, so the in-command guard finds no row.
    lifecycle = _published(falkor_repo, version=1)
    with pytest.raises(Exception) as caught:
        _put(lifecycle, _definition(version=2))
    assert not isinstance(caught.value, AssertionError)
    assert _source_rows(falkor_repo) == [], "the source edit must not survive a refused queue write"
    assert _work_row(falkor_repo) is None


def test_retained_work_rolls_back_the_source_edit_too(falkor_repo: FalkorLiteRepository) -> None:
    lifecycle = _published(falkor_repo)
    lifecycle.dirty_targets(_definition(), [_target()], reason="first")
    # An older pending generation held for version review: requeueing it must be refused.
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "SET w.review_generation = w.generation, w.review_definition_version = w.definition_version",
        {"work_key": _work_key("decision-timeline", _target())},
    )
    before = _work_row(falkor_repo)
    with pytest.raises(Exception) as caught:
        _put(lifecycle, _definition())
    assert not isinstance(caught.value, AssertionError)
    assert _source_rows(falkor_repo) == []
    assert _work_row(falkor_repo) == before, "retained work must keep its generation"


def test_a_callback_that_raises_writes_nothing(falkor_repo: FalkorLiteRepository) -> None:
    lifecycle = _published(falkor_repo)

    def work(tx: Any) -> None:
        lifecycle.dirty_target_in_transaction(tx, _definition(), _target(), reason="decision_changed")
        tx.execute("MERGE (n:ExampleProjectDecision {decision_id: 'd1'}) SET n.when = '2026-12-04'")
        raise StaleProjectionDefinitionError("host abandoned the change")

    with pytest.raises(StaleProjectionDefinitionError):
        falkor_repo.execute_atomic_writes(work)
    assert _source_rows(falkor_repo) == []
    assert _work_row(falkor_repo) is None


def test_a_decision_made_on_a_snapshot_commits_with_its_write(
    falkor_repo: FalkorLiteRepository,
) -> None:
    """The host branches on a real read; the read is re-checked inside the commit."""
    lifecycle = _published(falkor_repo)
    falkor_repo.execute("MERGE (n:Seed {id: 's'}) SET n.amount = 7")

    def work(plan: Any) -> None:
        rows = plan.snapshot("MATCH (n:Seed {id: 's'}) RETURN n.amount AS amount", order_by=["amount"])
        plan.execute(
            "MERGE (n:Derived {id: 's'}) SET n.doubled = $doubled",
            {"doubled": rows[0]["amount"] * 2},
        )

    falkor_repo.execute_atomic_writes(work)
    assert falkor_repo.execute("MATCH (n:Derived {id: 's'}) RETURN n.doubled AS doubled") == [
        {"doubled": 14}
    ]
    assert _work_row(falkor_repo) is None, "this plan queued no projection work"
    _ = lifecycle


def test_a_snapshot_that_changed_before_commit_rolls_the_write_back(
    falkor_repo: FalkorLiteRepository,
) -> None:
    _published(falkor_repo)
    falkor_repo.execute("MERGE (n:Seed {id: 's'}) SET n.amount = 7")

    def work(plan: Any) -> None:
        rows = plan.snapshot("MATCH (n:Seed {id: 's'}) RETURN n.amount AS amount", order_by=["amount"])
        # The input moves after the plan read it, so the commit-time re-read must not match.
        falkor_repo.execute("MATCH (n:Seed {id: 's'}) SET n.amount = 99")
        plan.execute(
            "MERGE (n:Derived {id: 's'}) SET n.doubled = $doubled",
            {"doubled": rows[0]["amount"] * 2},
        )

    with pytest.raises(FalkorAtomicWriteRolledBack):
        falkor_repo.execute_atomic_writes(work)
    assert falkor_repo.execute("MATCH (n:Derived) RETURN n.doubled AS doubled") == []
    assert falkor_repo.execute("MATCH (n:Seed {id: 's'}) RETURN n.amount AS amount") == [
        {"amount": 99}
    ], "the unrelated concurrent edit is not undone -- only the plan's own write is refused"


def test_an_empty_snapshot_must_still_be_empty_at_commit(
    falkor_repo: FalkorLiteRepository,
) -> None:
    _published(falkor_repo)

    def work(plan: Any) -> None:
        assert plan.snapshot("MATCH (n:Seed) RETURN n.id AS id", order_by=[]) == []
        falkor_repo.execute("MERGE (n:Seed {id: 'late'}) SET n.amount = 1")
        plan.execute("MERGE (n:Derived {id: 'from-empty'}) SET n.v = 1")

    with pytest.raises(FalkorAtomicWriteRolledBack):
        falkor_repo.execute_atomic_writes(work)
    assert falkor_repo.execute("MATCH (n:Derived) RETURN n.id AS id") == []


def test_an_erasure_queues_its_fold_and_removes_the_source_row_together(
    falkor_repo: FalkorLiteRepository,
) -> None:
    lifecycle = _published(falkor_repo)
    _put(lifecycle, _definition())

    def erase(tx: Any) -> None:
        lifecycle.dirty_target_in_transaction(tx, _definition(), _target(), reason="decision_erased")
        tx.execute("MATCH (n:ExampleProjectDecision {decision_id: 'd1'}) DELETE n")

    falkor_repo.execute_atomic_writes(erase)
    assert _source_rows(falkor_repo) == []
    work = _work_row(falkor_repo)
    assert work is not None
    assert work["generation"] == 2
    assert work["reason"] == "decision_erased"


def test_decision_timeline_view_commits_atomically_with_its_certification_receipt(
    falkor_repo: FalkorLiteRepository,
) -> None:
    from datetime import date

    from examples.decision_timeline import (
        DEFINITION,
        VIEW_KIND,
        Decision,
        DecisionTimeline,
        _materialize,
    )
    from menhir.extensions import ExtensionViewRepository
    from menhir.infrastructure.view_repository import ViewRepository

    views = ViewRepository(falkor_repo, kinds={VIEW_KIND.name: VIEW_KIND})
    timeline = DecisionTimeline(falkor_repo, views)  # type: ignore[arg-type]
    timeline.initialize()

    timeline.put(
        namespace="tenant-a",
        project="proj",
        decision=Decision("d1", date(2026, 12, 4), "Use FalkorDBLite", "adr-1"),
    )
    lifecycle = FalkorProjectionLifecycleRepository(falkor_repo)
    (token,) = lifecycle.pending(definition_id=DEFINITION.definition_id, definition_version=1)
    cert = lifecycle.commit(
        token,
        derivation_id="deriv-1",
        materialize=lambda tx, tok: _materialize(
            ExtensionViewRepository(
                tx, kinds={VIEW_KIND.name: VIEW_KIND}, namespace=tok.target.namespace), tok
        ),
    )
    current = timeline.current(namespace="tenant-a", project="proj")
    assert current is not None
    assert len(current["entries"]) == 1
    assert current["entries"][0]["id"] == "d1"
    assert cert.projection_hash == VIEW_KIND.signature({"entries": current["entries"]})

    # A second put + commit supersedes the View version and advances certification atomically.
    timeline.put(
        namespace="tenant-a",
        project="proj",
        decision=Decision("d2", date(2026, 12, 5), "Bound write plans", "adr-2"),
    )
    (token2,) = lifecycle.pending(definition_id=DEFINITION.definition_id, definition_version=1)
    cert2 = lifecycle.commit(
        token2,
        derivation_id="deriv-2",
        materialize=lambda tx, tok: _materialize(
            ExtensionViewRepository(
                tx, kinds={VIEW_KIND.name: VIEW_KIND}, namespace=tok.target.namespace), tok
        ),
    )
    current2 = timeline.current(namespace="tenant-a", project="proj")
    assert current2 is not None
    assert [e["id"] for e in current2["entries"]] == ["d1", "d2"]
    assert cert2.projection_hash == VIEW_KIND.signature({"entries": current2["entries"]})
    # Exactly one current version and one superseded version exist.
    versions = falkor_repo.execute(
        "MATCH (n:Entity {is_view: true, view_kind: $k}) RETURN n.view_current AS cur",
        params={"k": VIEW_KIND.name},
    )
    assert sorted(bool(v["cur"]) for v in versions) == [False, True]


def test_view_commit_rolls_back_both_view_and_receipt_on_stale_snapshot_or_cert_failure(
    falkor_repo: FalkorLiteRepository,
) -> None:
    from datetime import date

    from examples.decision_timeline import (
        DEFINITION,
        VIEW_KIND,
        Decision,
        DecisionTimeline,
        _materialize,
    )
    from menhir.domain.projection_lifecycle import (
        ProjectionLifecycleCorruptionError,
        StaleProjectionWorkError,
    )
    from menhir.extensions import ExtensionViewRepository
    from menhir.infrastructure.view_repository import ViewRepository

    views = ViewRepository(falkor_repo, kinds={VIEW_KIND.name: VIEW_KIND})
    timeline = DecisionTimeline(falkor_repo, views)  # type: ignore[arg-type]
    timeline.initialize()
    timeline.put(
        namespace="tenant-a",
        project="proj",
        decision=Decision("d1", date(2026, 12, 4), "Initial", "adr-1"),
    )
    lifecycle = FalkorProjectionLifecycleRepository(falkor_repo)
    (token,) = lifecycle.pending(definition_id=DEFINITION.definition_id, definition_version=1)

    # 1. Stale snapshot: mutate the decision row after _materialize snapshotted it.
    def materialize_then_mutate(tx: Any, tok: Any) -> str:
        digest = _materialize(ExtensionViewRepository(
                tx, kinds={VIEW_KIND.name: VIEW_KIND}, namespace=tok.target.namespace), tok)
        falkor_repo.execute(
            "MATCH (n:ExampleProjectDecision {decision_id: 'd1'}) SET n.decision = 'Mutated'"
        )
        return digest

    with pytest.raises(StaleProjectionWorkError):
        lifecycle.commit(token, derivation_id="deriv-stale", materialize=materialize_then_mutate)
    assert timeline.current(namespace="tenant-a", project="proj") is None
    assert falkor_repo.execute("MATCH (r:ProjectionDerivationReceipt) RETURN r") == []

    # 2. Certification fence failure: bump work generation after materialize so cert step fails,
    #    proving FalkorDBLite rolls back the View write staged before the cert step.
    def materialize_then_bump_work(tx: Any, tok: Any) -> str:
        digest = _materialize(ExtensionViewRepository(
                tx, kinds={VIEW_KIND.name: VIEW_KIND}, namespace=tok.target.namespace), tok)
        falkor_repo.execute(
            "MATCH (w:ProjectionWorkState {work_key: $k}) SET w.generation = w.generation + 1",
            params={"k": tok.work_key},
        )
        return digest

    with pytest.raises(ProjectionLifecycleCorruptionError):
        lifecycle.commit(token, derivation_id="deriv-fenced", materialize=materialize_then_bump_work)
    assert timeline.current(namespace="tenant-a", project="proj") is None
    assert falkor_repo.execute("MATCH (r:ProjectionDerivationReceipt) RETURN r") == []


@pytest.mark.parametrize("finished", [False, True], ids=["open", "finished"])
def test_an_erase_during_an_extension_fold_rolls_the_commit_back(
    falkor_repo: FalkorLiteRepository, finished: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from datetime import date

    from examples.decision_timeline import (
        DEFINITION, EXTENSION, VIEW_KIND, Decision, DecisionTimeline,
    )
    from menhir.domain.projection_lifecycle import StaleProjectionWorkError
    from menhir import extensions as extension_module
    from menhir.extensions import RuntimeExtensions
    from menhir.infrastructure.publish_fence import CopyFenced
    from menhir.infrastructure.view_repository import ViewRepository

    timeline = DecisionTimeline(  # type: ignore[arg-type]
        falkor_repo, ViewRepository(falkor_repo, kinds={VIEW_KIND.name: VIEW_KIND}))
    timeline.initialize()
    timeline.put(
        namespace="tenant-a", project="proj",
        decision=Decision("d1", date(2026, 12, 4), "Erased", "adr-1"),
    )
    lifecycle = FalkorProjectionLifecycleRepository(falkor_repo)
    (token,) = lifecycle.pending(definition_id=DEFINITION.definition_id, definition_version=1)
    erase = {"on": True}

    def fence(ops: list[str]) -> None:
        falkor_repo.execute(
            "MERGE (f:EvidenceNamespaceFence {namespace_key: 'tenant-a'}) "
            "SET f.erasing_ops = $ops, f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1",
            params={"ops": ops},
        )

    def materialize(views: Any, tok: Any) -> str:
        digest = EXTENSION.materialize(views, tok)
        if erase["on"]:
            fence(["op-1"])
            if finished:
                fence([])
        return digest

    monkeypatch.setattr(extension_module, "_process_registry", extension_module._UNBOUND)
    registry = RuntimeExtensions((replace(EXTENSION, materialize=materialize),))
    (worker,) = registry.projection_workers()
    with pytest.raises(StaleProjectionWorkError):
        lifecycle.commit(token, derivation_id="d1", materialize=worker.materializer)
    assert timeline.current(namespace="tenant-a", project="proj") is None
    assert falkor_repo.execute("MATCH (r:ProjectionDerivationReceipt) RETURN r") == []

    erase["on"] = False
    if not finished:
        with pytest.raises(CopyFenced):
            lifecycle.commit(token, derivation_id="d2", materialize=worker.materializer)
        fence([])
    assert lifecycle.pending(
        definition_id=DEFINITION.definition_id, definition_version=1) == (token,)
    lifecycle.commit(token, derivation_id="d3", materialize=worker.materializer)
    assert timeline.current(namespace="tenant-a", project="proj") is not None


def test_falkor_corrupt_generation_does_not_starve_valid_work(falkor_repo: FalkorLiteRepository) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    bad, = lifecycle.dirty_targets(definition, [_target()], reason="old")
    other = ProjectionTarget(namespace="tenant-a", subject_id="other", key=("owned",))
    good, = lifecycle.dirty_targets(definition, [other], reason="new")
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $key}) SET w.target_json = '{', w.dirty_at = '0000'",
        {"key": bad.work_key},
    )
    scope = definition.definition_id
    assert lifecycle.pending(definition_id=scope, limit=1) == (good,)
    assert lifecycle.quarantined_pending_count(definition_id=scope) == 1
    assert lifecycle.pending(definition_id=scope, limit=1) == (good,)


def test_falkor_changed_receipt_invalidates_certificate(falkor_repo: FalkorLiteRepository) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    token, = lifecycle.dirty_targets(definition, [_target()], reason="new")
    lifecycle.commit(token, derivation_id="d", materialize=lambda tx, work: "hash")
    falkor_repo.execute("MATCH (r:ProjectionDerivationReceipt) SET r.derivation_id = 'other'")
    result = lifecycle.assess_freshness(
        definition_id=definition.definition_id, target=_target(), current_projection_hash="hash",
    )
    assert result.state == "stale"
    assert "derivation_receipt_id_mismatch" in result.reason


def _work_generation_and_target_json(
    falkor_repo: FalkorLiteRepository, work_key: str,
) -> dict[str, Any]:
    rows = falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "RETURN w.generation AS generation, w.target_json AS target_json",
        {"work_key": work_key},
    )
    return dict(rows[0])


def test_a_quarantined_hold_is_superseded_by_dirty_targets(
    falkor_repo: FalkorLiteRepository,
) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    lifecycle.dirty_targets(definition, [_target()], reason="first")
    work_key = _work_key(definition.definition_id, _target())
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "SET w.review_generation = w.generation, "
        "w.review_definition_version = w.definition_version, "
        "w.quarantine_generation = w.generation, w.target_json = '{'",
        {"work_key": work_key},
    )
    (token,) = lifecycle.dirty_targets(definition, [_target()], reason="second")
    assert token.generation == 2
    row = _work_generation_and_target_json(falkor_repo, work_key)
    assert row["generation"] == 2
    assert row["target_json"] == _target_json(_target())


def test_a_quarantined_hold_is_superseded_by_reconcile_all_targets(
    falkor_repo: FalkorLiteRepository,
) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    lifecycle.dirty_targets(definition, [_target()], reason="first")
    work_key = _work_key(definition.definition_id, _target())
    canonical = _target_json(_target())
    pretty = json.dumps(json.loads(canonical), indent=2)
    assert pretty != canonical
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "SET w.review_generation = w.generation, "
        "w.review_definition_version = w.definition_version, "
        "w.quarantine_generation = w.generation, w.target_json = $pretty",
        {"work_key": work_key, "pretty": pretty},
    )
    (token,) = lifecycle.reconcile_all_targets(definition, [])
    assert token.generation == 2
    assert token.target_present is False
    row = _work_generation_and_target_json(falkor_repo, work_key)
    assert row["generation"] == 2
    assert row["target_json"] == canonical


def test_a_retained_hold_without_quarantine_is_not_superseded(
    falkor_repo: FalkorLiteRepository,
) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    lifecycle.dirty_targets(definition, [_target()], reason="first")
    work_key = _work_key(definition.definition_id, _target())
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "SET w.review_generation = w.generation, "
        "w.review_definition_version = w.definition_version",
        {"work_key": work_key},
    )
    with pytest.raises(StaleProjectionWorkError):
        lifecycle.dirty_targets(definition, [_target()], reason="second")
    assert _work_generation_and_target_json(falkor_repo, work_key)["generation"] == 1


def test_a_hold_quarantined_at_an_older_generation_is_still_retained(
    falkor_repo: FalkorLiteRepository,
) -> None:
    lifecycle = _published(falkor_repo)
    definition = _definition()
    lifecycle.dirty_targets(definition, [_target()], reason="first")
    work_key = _work_key(definition.definition_id, _target())
    falkor_repo.execute(
        "MATCH (w:ProjectionWorkState {work_key: $work_key}) "
        "SET w.review_generation = w.generation, "
        "w.review_definition_version = w.definition_version, "
        "w.quarantine_generation = w.generation - 1",
        {"work_key": work_key},
    )
    with pytest.raises(StaleProjectionWorkError):
        lifecycle.dirty_targets(definition, [_target()], reason="second")
    assert _work_generation_and_target_json(falkor_repo, work_key)["generation"] == 1
