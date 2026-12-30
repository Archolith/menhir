"""View writers obey an erase (ADR 0028 step 3): offline tests with fake stores."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from examples.decision_timeline import DEFINITION, EXTENSION, VIEW_KIND, _target
from menhir import extensions as extension_module
from menhir.domain.projection_lifecycle import ProjectionWorkToken
from menhir.extensions import RuntimeExtensions
from menhir.infrastructure import publish_fence
from menhir.infrastructure.falkor import FalkorLiteRepository, NamespaceFenceLocks
from menhir.infrastructure.falkor_atomic import FalkorWritePlan
from menhir.infrastructure.publish_fence import NEW_TEXT, CopyFenced, GateFence
from menhir.infrastructure.temporal_repository import TemporalRepository
from menhir.infrastructure.view_repository import ViewRepository
from menhir.infrastructure.view_write_repository_core import ViewWriteConflict
from menhir.infrastructure.view_write_repository_provenance import FACT_REFUSED_GENERIC
from menhir.services import candidate_approval, verifier_sync
from menhir.services import counting_consolidation_rebuild as counting
from menhir.services.event_fold import fold_events_to_timeline
from menhir.services.failure_counter_bridge import sync_failure_counters
from menhir.services.instability_counter_bridge import sync_instability_counters
from menhir.services.maintenance_scheduler_runloop import MaintenanceRunLoopMixin
from menhir.services.saga_reconcile_outcomes import CLOSED_UNAPPLIED, FAILED
from menhir.services.typed_scalar_perception import bind_and_persist_typed_scalars
from menhir.services.view_projection_repair import ViewProjectionRepairService
from tests.test_episode_admission_link import _adapter, _evidence, _Intake, _session
from tests.test_ingest_apply_projections import Env
from tests.test_metric_write_coordinator import coord  # noqa: F401 - a fixture
from tests.test_scalar_history_service import (
    FakeViewSink,
    _assertion,
    _make_lifecycle_service,
)
from tests.test_typed_scalar_bind_persist import _decision, _prop
from tests.test_view_projection_repair import _claim

_SECRET = "secret-text-that-must-not-be-logged"
_NOW = "2026-07-10T12:00:00+00:00"


class _Graph:
    """Answers the fence read and the current-version read; every other statement returns no row."""

    def __init__(self, *, epoch: int = 0, erasing: int = 0,
                 current: dict[str, Any] | None = None) -> None:
        self.epoch, self.erasing, self.current = epoch, erasing, current
        self.queries: list[str] = []

    def execute(self, query: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.queries.append(query)
        if query == publish_fence.GATE_CYPHER:
            return [{"epoch": self.epoch, "erasing_ops": self.erasing}]
        if "AS sig" in query and self.current is not None:
            return [dict(self.current)]
        return []


def _falkor(graph: _Graph) -> FalkorLiteRepository:
    repo = FalkorLiteRepository.__new__(FalkorLiteRepository)
    repo.fence_locks = NamespaceFenceLocks()
    repo.execute = graph.execute  # type: ignore[method-assign]
    return repo


def _write(views: ViewRepository, read_epoch: Any, **over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "kind": "counter", "key": "k", "subject": "user", "name": "n", "summary": "s", "sig": "s1",
        "extra_props": {}, "namespace": "ns", "valid_at": _NOW, "source": "test", "source_confidence": 0.5,
        "episode_uuids": [], "name_embedding": None}
    args.update(over)
    return views._write_version(read_epoch=read_epoch, **args)


def _counter(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record_counter(subject="user", counter="widgets", value=2, namespace="ns", **kwargs)


def _state(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record_scalar_state(
        subject="user", subject_uuid="e1", attribute="wake", scope="", value_kind="clock_time",
        unit="", value="07:30", namespace="ns", **kwargs)


def _history(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record_scalar_history(
        subject="user", subject_uuid="e1", attribute="wake", scope="", value_kind="clock_time",
        unit="", entries=[], history_signature="h", operation_counts={}, entry_count=0,
        first_valid_at=_NOW, last_valid_at=_NOW, namespace="ns", **kwargs)


def _timeline(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record_timeline(subject="user", entries=[], namespace="ns", **kwargs)


def _metric(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record_metric(
        subject="user", counter="c", value=1, receipt_op_id="op", namespace="ns", **kwargs)


def _generic(views: ViewRepository, **kwargs: Any) -> Any:
    return views.record("counter", subject="user", counter="widgets", value=2, **kwargs)


@pytest.mark.parametrize(
    "entry", [_generic, _counter, _state, _history, _timeline, _metric])
@pytest.mark.parametrize("bad", ["missing", None, True])
def test_every_view_writer_requires_an_epoch(entry, bad) -> None:
    graph = _Graph()
    kwargs = {} if bad == "missing" else {"read_epoch": bad}
    with pytest.raises(TypeError):
        entry(ViewRepository(graph), **kwargs)
    assert graph.queries == []


def test_provenance_writers_and_event_fold_require_an_epoch() -> None:
    graph = _Graph()
    views = ViewRepository(graph)
    for method in (views._refresh_fact_provenance, views._replace_fact_provenance):
        with pytest.raises(TypeError):
            method("u", [], _NOW, summary_template=None, refresh_props=None, namespace="ns")
        with pytest.raises(TypeError):
            method("u", [], _NOW, summary_template=None, refresh_props=None, namespace="ns",
                   read_epoch=None)
    with pytest.raises(TypeError):
        fold_events_to_timeline(graph_adapter=views, subject="user", events=[])
    assert graph.queries == []


_STATEMENTS = {
    "create": ({}, None),
    "scalar_create_and_supersede": ({"kind": "scalar_state"}, {"uuid": "old", "sig": "other"}),
    "touch": ({}, {"uuid": "old", "sig": "s1"}),
    "refresh": ({"episode_uuids": ["ep"]}, {"uuid": "old", "sig": "s1"}),
    "replace": ({"replace_provenance": True}, {"uuid": "old", "sig": "s1"}),
}


@pytest.mark.parametrize("dialect", ["neo4j", "falkor"])
@pytest.mark.parametrize("path", sorted(_STATEMENTS))
def test_each_locking_statement_checks_the_fence_before_it_writes(dialect, path) -> None:
    over, current = _STATEMENTS[path]
    graph = _Graph(current=current)
    views = ViewRepository(graph if dialect == "neo4j" else _falkor(graph))
    with pytest.raises(ValueError):
        _write(views, 0, **over)
    locking = [q for q in graph.queries if "MERGE (f:EvidenceNamespaceFence" in q]
    assert locking
    # No erase-marker predicate: an erase deletes its source's assertions in its own statement,
    # and the self entity's marker is permanent, so a predicate would block it for good.
    assert not any("ErasureMarker" in q for q in locking)
    for query in locking:
        lock = query.index("SET f.lock_nonce")
        check = query.index("coalesce(size(f.erasing_ops), 0) = 0", lock)
        assert query.index("coalesce(f.erasure_epoch, 0) = $read_epoch", check)
        after_lock = query[lock + len("SET f.lock_nonce"):check]
        for write in ("CREATE (", "SET n", "SET n:", "REMOVE ", "DELETE ", "MERGE (n"):
            assert write not in after_lock, (path, write)


@pytest.mark.parametrize(
    ("erasing", "epoch", "read_epoch", "reason"),
    [(1, 5, 4, "erasing_ops"), (0, 5, 4, "epoch_moved"), (1, 0, NEW_TEXT, "erasing_ops")])
def test_a_refused_write_names_the_fence_first(erasing, epoch, read_epoch, reason) -> None:
    views = ViewRepository(_Graph(erasing=erasing, epoch=epoch))
    views._diagnose_refusal = lambda **_: pytest.fail("the fence is named before other reasons")
    with pytest.raises(CopyFenced) as refused:
        _write(views, read_epoch, episode_uuids=["ep"])
    assert refused.value.reason == reason


def test_an_open_fence_leaves_the_old_reasons_and_new_text_stays_retryable() -> None:
    views = ViewRepository(_Graph(epoch=7))
    views._diagnose_refusal = lambda **_: FACT_REFUSED_GENERIC
    with pytest.raises(ViewWriteConflict):
        _write(views, NEW_TEXT, episode_uuids=["ep"])
    with pytest.raises(ValueError) as failed:
        _write(views, 7, episode_uuids=["ep"])
    assert not isinstance(failed.value, ViewWriteConflict)


def test_a_refused_falkor_plan_step_is_required_and_checks_the_fence() -> None:
    graph = _Graph(current={"uuid": "old", "sig": "s1"})
    plan = FalkorWritePlan(reader=lambda q, p: graph.execute(q, p))
    _write(ViewRepository(plan), 0)
    (step,) = plan.steps
    # One required row: a fence that matches nothing fails the whole composed command.
    assert step.required == 1
    assert step.query.index("erasing_ops") < step.query.index("SET n.last_accessed")
    assert step.params["read_epoch"] == 0


# ---- the service ---------------------------------------------------------------------------


class _LoggingSink(FakeViewSink):
    def __init__(self, log: list[Any], erasing: set[str] = frozenset()) -> None:
        super().__init__()
        self.log, self.erasing = log, set(erasing)

    def read_gate_fence(self, namespace):
        self.log.append(("gate", namespace))
        return GateFence(epoch=9, erasing_ops=int(namespace in self.erasing))


def _logged_service(rows, **sink_kwargs):
    svc, _sink, source = _make_lifecycle_service(rows=rows, scalar_history_enabled=True)
    log: list[Any] = []
    sink = _LoggingSink(log, **sink_kwargs)
    svc._views = sink
    read = source.materializable_assertions_for_entity

    def rows_read(subject_uuid, *, namespace=None):
        log.append(("rows", namespace))
        return [r for r in read(subject_uuid) if (r.get("namespace") or "default") == namespace]

    source.materializable_assertions_for_entity = rows_read
    return svc, sink, source, log


def test_the_gate_is_read_once_before_the_rows_and_reaches_both_projections() -> None:
    svc, sink, _source, log = _logged_service([_assertion(operation="absolute")])
    svc.rebuild_scalar_projections("ent-postcards", history_enabled=True)
    assert log[0] == ("gate", "default")
    assert [entry for entry in log if entry[0] == "gate"] == [("gate", "default")]
    written = sink.scalar_states + sink.scalar_histories
    assert len(written) == 2 and {w["read_epoch"] for w in written} == {9}


@pytest.mark.parametrize("namespace", [None, "default", "ns"])
def test_a_rebuild_retires_the_blank_namespace_copy_of_a_view_it_wrote(namespace) -> None:
    rows = [_assertion(operation="absolute", namespace=namespace or "default")]
    svc, sink, _source, _log = _logged_service(rows)
    silo = namespace or "default"
    slot = {k: rows[0][k] for k in ("subject_uuid", "attribute", "scope", "value_kind", "unit")}
    for kind in ("state", "history"):
        setattr(sink, f"_{kind}_views", [
            {**slot, "view_key": f"{ns}::ent::{kind}"} for ns in ("", silo)])
        setattr(sink, f"record_scalar_{kind}", lambda kind=kind, **_: {
            "uuid": f"u-{kind}", "view_key": f"{silo}::ent::{kind}", "created": True})
    svc.rebuild_scalar_projections("ent-postcards", namespace=namespace, history_enabled=True)
    copies = ["::ent::state"] if silo == "default" else []
    assert sink.retired_state_keys == copies
    assert sink.retired_history_keys == [k.replace("state", "history") for k in copies]


def test_a_refused_history_write_propagates() -> None:
    svc, sink, _source, _log = _logged_service([_assertion(operation="absolute")])

    def refuse(**_):
        raise CopyFenced("epoch_moved")

    sink.record_scalar_history = refuse
    with pytest.raises(CopyFenced):
        svc.rebuild_scalar_projections("ent-postcards", history_enabled=True)


def test_an_unscoped_rebuild_reads_only_the_default_namespace() -> None:
    svc, sink, _source, log = _logged_service([
        _assertion(assertion_id="other", namespace="tenant-b", value=99, operation="absolute",
                   episode_uuid=None),
        _assertion(assertion_id="mine", value=3, operation="absolute"),
    ])
    svc.rebuild_scalar_state("ent-postcards", namespace=None)
    assert ("rows", "default") in log and ("rows", None) not in log
    assert [w["value"] for w in sink.scalar_states] == [3]


def _two_namespaces() -> list[dict[str, Any]]:
    return [
        _assertion(assertion_id=ns, subject_uuid="absorbed", namespace=ns, operation="absolute")
        for ns in ("tenant-a", "tenant-b")
    ]


def test_an_unscoped_merge_rebuilds_every_namespace_it_moved() -> None:
    svc, _sink, source, log = _logged_service(_two_namespaces())
    svc.handle_merge(absorbed_uuid="absorbed", survivor_uuid="survivor", merge_op_id="m1")
    assert {("rows", "tenant-a"), ("rows", "tenant-b")} <= set(log)
    assert ("m1", "ENTITY_MERGE", None) in source.receipts


def test_one_refused_namespace_withholds_the_merge_receipt() -> None:
    svc, _sink, source, _log = _logged_service(_two_namespaces(), erasing={"tenant-b"})
    with pytest.raises(CopyFenced):
        svc.handle_merge(absorbed_uuid="absorbed", survivor_uuid="survivor", merge_op_id="m1")
    assert source.receipts == set()


def test_an_unmerge_refuses_before_restore_and_keeps_every_marker_after_a_late_refusal() -> None:
    svc, sink, source, _log = _logged_service(_two_namespaces())
    svc.handle_merge(absorbed_uuid="absorbed", survivor_uuid="survivor", merge_op_id="m1")
    source.receipts.clear()
    sink.erasing = {"tenant-b"}
    moved = list(source.rebinds)
    with pytest.raises(CopyFenced):
        svc.handle_unmerge(survivor_uuid="survivor", absorbed_uuid="absorbed",
                           merge_op_id="m1", unmerge_op_id="u1")
    assert source.rebinds == moved and source.intents == set() and source.receipts == set()

    sink.erasing = set()
    original = sink.record_scalar_state

    def refuse_b(**kwargs):
        if kwargs.get("namespace") == "tenant-b":
            raise CopyFenced("epoch_moved")
        return original(**kwargs)

    sink.record_scalar_state = refuse_b
    with pytest.raises(CopyFenced):
        svc.handle_unmerge(survivor_uuid="survivor", absorbed_uuid="absorbed",
                           merge_op_id="m1", unmerge_op_id="u1")
    assert source.receipts == set()
    assert {("u1", "ENTITY_UNMERGE", "tenant-a"), ("u1", "ENTITY_UNMERGE", "tenant-b")} <= (
        source.intents)


# ---- callers -------------------------------------------------------------------------------


def _quiet(caplog) -> None:
    assert _SECRET not in caplog.text
    assert not [r for r in caplog.records if r.exc_info]


def _refuse(exc: Exception | None = None) -> None:
    try:
        raise RuntimeError(_SECRET)
    except RuntimeError as cause:
        raise (exc or CopyFenced("erasing_ops")) from cause


_REFUSALS = pytest.mark.parametrize(
    ("refusal", "reason"),
    [(CopyFenced("erasing_ops"), "erasing_ops"), (ViewWriteConflict(_SECRET), "ViewWriteConflict")],
    ids=["fenced", "conflict"])


def test_deletion_repair_counts_a_refusal_and_goes_on(caplog) -> None:
    caplog.set_level(logging.INFO)
    svc, _sink, source, _log = _logged_service(
        [_assertion(subject_uuid="s2", operation="absolute", namespace="tenant-a")],
        erasing={"tenant-b"})
    source._pending_repairs = [
        {"repair_key": "r1", "subject_uuid": "s1", "namespace": "tenant-b"},
        {"repair_key": "r2", "subject_uuid": "s2", "namespace": "tenant-a"},
    ]
    out = svc.repair_pending_deletions()
    assert out["refused"] == ["r1"] and out["repaired"] == ["r2"] and out["failed"] == []
    assert [r["repair_key"] for r in source._pending_repairs] == ["r1"]
    _quiet(caplog)


def test_typed_persistence_keeps_the_projection_pending(caplog) -> None:
    caplog.set_level(logging.INFO)
    marked: list[Any] = []
    rebuilt: list[str] = []

    def rebuild(subject_uuid):
        rebuilt.append(subject_uuid)
        if len(rebuilt) == 1:
            _refuse()
        return {"complete": True}

    out = bind_and_persist_typed_scalars(
        [_decision(_prop()), _decision(_prop(episode_uuid="ep-2", span_start=20, span_end=33))],
        linked_entities_for_episode=lambda e: [{"uuid": "ent-1", "name": "User"}],
        record_assertion=lambda a: {"assertion_id": a.episode_uuid, "binding_pending": False},
        rebuild_scalar_state=rebuild, mark_projection_complete=marked.append,
        now=lambda: _NOW)
    assert out["refused"] == 1 and len(rebuilt) == 2 and marked == [["ep-2"]]
    assert out["results"][0]["projection_incomplete"] is True
    _quiet(caplog)


class _Rebuilder:
    def __init__(self) -> None:
        self.seen: list[str] = []

    def rebuild_scalar_state(self, subject, *, namespace=None, **_):
        self.seen.append(subject)
        if subject == "a":
            _refuse()
        return {"complete": True, "written": [], "results": []}


def test_counting_rebuilds_skip_a_refused_subject(caplog) -> None:
    caplog.set_level(logging.INFO)
    service = _Rebuilder()
    failed: set[tuple[str, str]] = set()
    done = counting._rebuild_subjects(
        service, "ns", {"a", "b"}, history=False, failed=failed)
    assert done == {"b"} and failed == {("ns", "a")}
    _quiet(caplog)


class _QueueStore:
    def __init__(self, claims) -> None:
        self.claims = claims
        self.released: list[str] = []
        self.failed: list[str] = []

    def claim_pending(self, **_):
        return self.claims

    def release(self, claim):
        self.released.append(claim.repair_key)
        return True

    def fail(self, claim, **_):
        self.failed.append(claim.repair_key)
        return True

    def complete(self, claim, **_):
        return True


def test_view_repair_queue_releases_a_refused_claim_and_goes_on(caplog) -> None:
    caplog.set_level(logging.INFO)
    store = _QueueStore([
        _claim(repair_key="r1", subject_uuid="a"), _claim(repair_key="r2", subject_uuid="b")])
    rebuilder = _Rebuilder()
    service = ViewProjectionRepairService(store, scalar_rebuilder=rebuilder)
    summary = service.run_pending(owner_id="w")
    assert summary["refused"] == 1 and summary["failed"] == 0
    assert store.released == ["r1"] and store.failed == [] and rebuilder.seen == ["a", "b"]
    _quiet(caplog)


class _Verifiers:
    def __init__(self) -> None:
        self.stamps: list[tuple[str, str]] = []

    def list_verifiers(self):
        return [{"uuid": v, "verifier_kind": "fixed", "register_subject": v,
                 "register_counter": "c", "verifier_params": "{}"} for v in ("v1", "v2")]

    def stamp_probe(self, *, verifier_uuid, status, at):
        self.stamps.append((verifier_uuid, status))

    def stamp_verifier(self, **_):
        return None

    def ensure_verified_edge(self, **_):
        return True

    def flag_referencing_beliefs(self, **_):
        return 0


@_REFUSALS
def test_verifier_sync_reports_a_refused_register_and_runs_the_next(
        caplog, refusal, reason) -> None:
    caplog.set_level(logging.INFO)
    written: list[str] = []

    class Counters:
        def record_counter(self, *, subject, read_epoch, **_):
            assert read_epoch is NEW_TEXT
            if subject == "v1":
                _refuse(refusal)
            written.append(subject)
            return {"uuid": "reg"}

    repo = _Verifiers()
    results = verifier_sync.sync_verifiers(
        repo=repo, graph_adapter=Counters(), context=None,
        executors={"fixed": lambda params, ctx: verifier_sync.VerifierResult(
            ok=True, value=1.0, display="1")})
    assert written == ["v2"]
    assert [(r["status"], r["error"]) for r in results if r["verifier"] == "v1"] == [
        ("error", f"register write refused: {reason}")]
    assert [s for v, s in repo.stamps if v == "v1"][-1] == "error"
    _quiet(caplog)


def _refuse_metric(coord, monkeypatch, exc) -> None:  # noqa: F811
    def refuse(**_: Any) -> None:
        raise exc

    monkeypatch.setattr(coord.graph_adapter, "record_metric", refuse)


def _tally(coord) -> Any:  # noqa: F811
    return coord.record_run_tally(subject="s", counter="c", value=4.0, namespace="ns")


@pytest.mark.parametrize(
    "exc", [CopyFenced("erasing_ops"), ViewWriteConflict("lost")], ids=["fenced", "conflict"])
def test_a_refused_metric_write_closes_its_row_so_the_counter_can_be_written_again(
        coord, monkeypatch, exc) -> None:  # noqa: F811
    with monkeypatch.context() as patch:
        _refuse_metric(coord, patch, exc)
        with pytest.raises(type(exc)):
            _tally(coord)
    assert coord.journal.list_by_state("PREPARED") == []
    (row,) = coord.journal.list_by_state("FAILED")
    assert "not applied" in row["last_error"]
    assert coord.journal.get(_tally(coord)["op_id"])["state"] == "COMMITTED"


@pytest.mark.parametrize(
    "exc", [CopyFenced("erasing_ops"), ViewWriteConflict("lost")], ids=["fenced", "conflict"])
def test_a_metric_write_refused_after_the_erase_deleted_the_counter_closes_its_row(
        coord, monkeypatch, exc) -> None:  # noqa: F811
    _tally(coord)

    def erase_then_refuse(**_: Any) -> None:
        coord.graph_adapter.metrics.clear()
        raise exc

    with monkeypatch.context() as patch:
        patch.setattr(coord.graph_adapter, "record_metric", erase_then_refuse)
        with pytest.raises(type(exc)):
            coord.record_run_tally(subject="s", counter="c", value=5.0, namespace="ns")
    assert coord.journal.list_by_state("PREPARED") == []
    assert len(coord.journal.list_by_state("FAILED")) == 1
    assert coord.journal.get(_tally(coord)["op_id"])["state"] == "COMMITTED"


@pytest.mark.parametrize("landed", [False, True])
def test_a_metric_replay_refused_by_an_erase_is_closed_only_when_nothing_was_written(
        coord, monkeypatch, caplog, landed) -> None:  # noqa: F811
    coord.graph_adapter.fail_next = True
    with pytest.raises(RuntimeError):
        _tally(coord)
    caplog.set_level(logging.INFO)
    (row,) = coord.journal.list_by_state("PREPARED")

    def refuse(**_: Any) -> None:
        if landed:  # the first writer's statement lands after the precondition read
            coord.graph_adapter.metrics[row["target_key"]] = {
                "uuid": row["target_uuid"], "value": 4.0, "receipt_op_id": row["op_id"]}
        _refuse()

    monkeypatch.setattr(coord.graph_adapter, "record_metric", refuse)
    outcome, detail = coord.replay_prepared_row(row, owner_token=row["owner_token"])
    assert detail == {"observed_error": "refused: erasing_ops"}
    assert outcome == (FAILED if landed else CLOSED_UNAPPLIED)
    assert coord.journal.get(row["op_id"])["state"] == ("PREPARED" if landed else "FAILED")


# ---- the other callers ---------------------------------------------------------------------


def test_the_flag_sweep_leaves_a_refused_namespace_unmarked(caplog) -> None:
    caplog.set_level(logging.INFO)
    service = _Rebuilder()
    graph = MagicMock()
    graph.counting_flag_sweep_targets.return_value = ["closed", "open"]
    graph.counting_sweep_subjects.side_effect = (
        lambda namespace, **_: ["a", "b"] if namespace == "closed" else ["b"])
    graph.scalar_state_service.return_value = service
    failed: set[tuple[str, str]] = set()
    counts = counting.sweep_counting_flag_state(
        graph, enabled=True, namespaces=None, scalar_history_enabled=False,
        rebuilds_failed=failed)
    assert service.seen == ["a", "b", "b"] and failed == {("closed", "a")}
    assert counts == {
        "counting_sweep_namespaces": 1, "counting_sweep_subjects_rebuilt": 2,
        "counting_sweep_failed": 0, "counting_sweep_refused": 1}
    assert [c.args[0] for c in graph.mark_counting_flag_state.call_args_list] == ["open"]
    _quiet(caplog)


def test_a_counting_page_keeps_the_marker_of_a_refused_subject(caplog) -> None:
    caplog.set_level(logging.INFO)
    graph = MagicMock()
    rows = [{"subject_uuid": "a", "assertion_id": "1"}, {"subject_uuid": "b", "assertion_id": "2"}]
    failed: set[tuple[str, str]] = set()
    done = counting._rebuild_page(
        graph, _Rebuilder(), "ns", set(), rows, history=False, failed=failed)
    assert done == {"b"} and failed == {("ns", "a")}
    graph.mark_projection_complete.assert_called_once_with(["2"])
    _quiet(caplog)


def test_reconcile_replays_skip_a_refused_op_and_go_on(caplog) -> None:
    caplog.set_level(logging.INFO)
    svc, *_ = _logged_service([])

    def refuse_first(**kwargs: Any) -> None:
        if "a" in (kwargs.get("merge_op_id"), kwargs.get("unmerge_op_id")):
            _refuse()

    svc.handle_merge = svc.handle_unmerge = refuse_first
    repaired: list[str] = []
    errored: list[str] = []
    for op_id in ("a", "b"):
        svc._replay_unmerge(
            {"op_id": op_id, "merge_op_id": "m"}, namespace="ns",
            repaired=repaired, errored=errored)
    assert (repaired, errored) == (["b"], ["a"])
    merged: list[str] = []
    refused: list[str] = []
    for op_id in ("a", "b"):
        svc._replay_merge_chain(
            {"op_id": op_id, "survivor_uuid": "s"}, downstream={}, visited=set(), namespace="ns",
            repaired=merged, errored=refused, downstream_replayed=[])
    assert (merged, refused) == (["b"], ["a"])
    _quiet(caplog)


def test_a_refused_approval_projection_keeps_the_rows_pending(caplog) -> None:
    caplog.set_level(logging.INFO)
    adapter = MagicMock()
    adapter.scalar_state_service.return_value.rebuild_scalar_state.side_effect = CopyFenced("erasing_ops")
    asyncio.run(candidate_approval._project(adapter, "s", ["1"], namespace="ns"))
    adapter.mark_projection_complete.assert_not_called()
    _quiet(caplog)


def test_a_refused_intake_audit_does_not_stop_the_ingest(caplog) -> None:
    caplog.set_level(logging.INFO)
    adapter = _adapter(evidence=_evidence(role="assistant"))
    adapter.record_admission_audit.side_effect = CopyFenced("erasing_ops")
    asyncio.run(_Intake(adapter).queue_episode_for_enrichment(
        episode="I have 20 coins", session=_session(), source="user",
        turn_evidence_uuid="turn-1"))
    adapter.record_admission_audit.assert_called_once()
    _quiet(caplog)


def test_a_refused_temporal_audit_keeps_the_reminder(caplog) -> None:
    caplog.set_level(logging.INFO)
    calls: list[Any] = []

    def recorder(**kwargs: Any) -> None:
        calls.append(kwargs)
        raise CopyFenced("erasing_ops")

    repo = TemporalRepository(MagicMock())
    out = repo.create_temporal(
        content="x", target_date="2027-01-01", source="user", namespace="ns",
        audit_recorder=recorder)
    assert out and len(calls) == 1
    _quiet(caplog)


@_REFUSALS
@pytest.mark.parametrize("bridge", ["failure", "instability"])
def test_a_refused_counter_does_not_stop_the_next(caplog, bridge, refusal, reason) -> None:
    caplog.set_level(logging.INFO)
    store, coordinator = MagicMock(), MagicMock()
    coordinator.record_telemetry_absolute.side_effect = [refusal, {}]
    if bridge == "failure":
        store.fold_failures_bounded.return_value = {"cutoff_id": 1, "groups": [
            {"operation": o, "error_type": "e", "count": 1} for o in ("a", "b")]}
        out = sync_failure_counters(store=store, coordinator=coordinator)
    else:
        store.fold_revisions_bounded.return_value = {"cutoff_id": 1, "groups": [
            {"node_uuid": n, "field": "content", "count": 1} for n in ("a", "b")]}
        out = sync_instability_counters(store=store, coordinator=coordinator)
    assert len(out) == 1 and coordinator.record_telemetry_absolute.call_count == 2
    assert reason in caplog.text
    _quiet(caplog)


def test_an_ingest_apply_pass_counts_refused_claims(tmp_path) -> None:
    env = Env(tmp_path, [("a", "s1")], ["a"])
    sha = env.dry()["manifest_sha256"]
    run_pending = env.service.run_pending
    first = [True]

    def refuse_once(**kwargs: Any) -> dict[str, Any]:
        if first and first.pop():
            return {"claimed": 1, "complete": 0, "failed": 0, "terminal_not_rebuildable": 0,
                    "lost_claim": 0, "refused": 1, "results": []}
        return run_pending(**kwargs)

    env.service.run_pending = refuse_once
    report = env.apply(sha)
    assert report.refused == 1 and report.state == "APPLIED"


# ------------------------------------------------------------------ projection extensions


def _token(namespace: str = "ns", *, present: bool = True) -> ProjectionWorkToken:
    return ProjectionWorkToken(
        work_key=f"work-{namespace}", definition_id=DEFINITION.definition_id,
        definition_version=DEFINITION.version,
        target=_target(namespace, "proj"), generation=1, target_present=present, reason="test")


def _worker(monkeypatch: pytest.MonkeyPatch, materialize: Any) -> Any:
    monkeypatch.setattr(extension_module, "_process_registry", extension_module._UNBOUND)
    registry = RuntimeExtensions((replace(EXTENSION, materialize=materialize),))
    return registry.projection_workers()[0].materializer


class _DecisionGraph(_Graph):
    """One decision row; an erase starts and finishes while the materializer reads it."""

    def execute(self, query: str, params: Any = None, **kwargs: Any) -> list[dict[str, Any]]:
        if "ExampleProjectDecision" in query:
            self.epoch += 2
            return [{"decision_id": "d", "when": "2026-12-01", "decision": "x", "source": "s"}]
        return super().execute(query, params, **kwargs)


def test_an_extension_that_passes_no_epoch_cannot_write_rows_an_erase_removed(monkeypatch) -> None:
    graph = _DecisionGraph(epoch=4)
    worker = _worker(monkeypatch, EXTENSION.materialize)
    with pytest.raises(CopyFenced, match="epoch_moved"):
        worker(graph, _token())


@pytest.mark.parametrize("present", [True, False])
def test_an_open_erase_holds_an_extension_rebuild_but_not_a_removal(monkeypatch, present) -> None:
    calls: list[Any] = []
    worker = _worker(monkeypatch, lambda views, token: calls.append(token) or "hash")
    if present:
        with pytest.raises(CopyFenced, match="erasing_ops"):
            worker(_Graph(erasing=1), _token())
    else:
        assert worker(_Graph(erasing=1), _token(present=False)) == "hash"
    assert len(calls) == (0 if present else 1)


def test_an_extension_must_name_an_epoch_to_write_in_another_namespace(monkeypatch) -> None:
    def materialize(views: ViewRepository, _token: Any) -> str:
        views.record(VIEW_KIND.name, subject="proj", namespace="other", entries=[])
        return "hash"

    with pytest.raises(ValueError, match="work token's namespace"):
        _worker(monkeypatch, materialize)(_Graph(), _token())


@pytest.mark.parametrize("record", [_counter, _state, _history, _timeline, _metric])
def test_the_built_in_record_methods_take_the_epoch_of_the_work_token(monkeypatch, record) -> None:
    seen: list[Any] = []

    def write(self: ViewRepository, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["read_epoch"])
        return {"uuid": "v", "view_key": "k", "created": True, "superseded": False}

    monkeypatch.setattr(ViewRepository, "_write_version", write)

    def materialize(views: ViewRepository, _token: Any) -> str:
        record(views)
        record(views, read_epoch=2)
        return "hash"

    assert _worker(monkeypatch, materialize)(_Graph(epoch=4), _token()) == "hash"
    assert seen == [4, 2]
    with pytest.raises(ValueError, match="work token's namespace"):
        _worker(monkeypatch, materialize)(_Graph(epoch=4), _token("other"))


@pytest.mark.parametrize("record", [_counter, _timeline])
def test_a_built_in_record_method_is_refused_when_an_erase_ran_since(monkeypatch, record) -> None:
    graph = _Graph(epoch=4)

    def materialize(views: ViewRepository, _token: Any) -> str:
        graph.epoch += 2
        record(views)
        return "hash"

    with pytest.raises(CopyFenced, match="epoch_moved"):
        _worker(monkeypatch, materialize)(graph, _token())


async def test_a_projection_held_by_an_erase_does_not_stop_the_other_namespaces() -> None:
    done: list[str] = []

    class _Worker:
        def pending_tokens(self, *, limit: int) -> tuple[ProjectionWorkToken, ...]:
            return _token("erasing"), _token("open")

        def commit_tokens(self, tokens: Any, *, operation_id: str) -> None:
            if tokens[0].target.namespace == "erasing":
                raise CopyFenced("erasing_ops")
            done.append(tokens[0].target.namespace)

    loop = SimpleNamespace(_lease_is_provable=lambda: True, _stop_event=asyncio.Event())
    result = await MaintenanceRunLoopMixin._reconcile_projection(loop, _Worker(), "op")
    assert done == ["open"]
    assert result == {"applied": 1, "superseded": 0, "refused": 1}
