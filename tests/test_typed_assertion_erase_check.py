"""ADR 0028 step 3, offline: what the scalar, counting and repair callers do with an open erase or a
refused typed-assertion write. The engine counterexamples are in
``test_typed_assertion_erase_online.py``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure import consolidation_audit
from menhir.infrastructure.publish_fence import CopyFenced, GateFence
from menhir.services.counting_consolidation import (
    CountingConsolidationConfig,
    run_counting_consolidation,
)
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)
from menhir.services.typed_scalar_persistence import (
    bind_and_persist_typed_scalars,
    repair_pending_bindings,
)
from menhir.services.typed_scalar_rules import (
    extract_typed_scalars_once,
    gate_typed_scalars,
)
from menhir.services.typed_scalar_service import TypedScalarPerceptionService
from tests.test_counting_consolidation import (
    _Ep,
    _Llm,
    _row,
    _run,
    _RunnerGraph,
    fake_perception,
)
from tests.test_typed_scalar_bind_persist import (
    _FakeAdapter,
    _FakeService,
    _pending_row,
)

__all__ = ["fake_perception"]

pytestmark = pytest.mark.unit

_VERSION = "0.2.0"


# ------------------------------------------------------------------ scalar loop
class _ScalarGraph:
    """One page per namespace; records what the runner did after it."""

    def __init__(self, namespaces: list[str], *, erasing: set[str] = frozenset()) -> None:
        self.pages = {
            ns: [[{"uuid": f"{ns}-t1", "valid_at": "2026-07-01T00:00:00Z",
                   "cursor_at": "2026-07-01T00:00:00Z", "content": "I wake at 07:30"}]]
            for ns in namespaces
        }
        self.erasing = erasing
        self.loads: list[str] = []
        self.advances: list[str] = []
        self.retired: list[str] = []
        self.counters: list[str] = []
        self.due: list[Any] = []

    def scalar_state_service(self, **_):
        return SimpleNamespace(
            activate_due_assertions=lambda **kw: self.due.append(kw) or {
                "claimed": 0, "repaired": [], "failed": []},
            repair_incomplete_reconciliations=lambda **_: {"repaired": 0},
            repair_orphaned_assertions=lambda **_: {"repaired": [], "unresolved": []},
        )

    def read_gate_fence(self, namespace):
        return GateFence(epoch=7, erasing_ops=int(namespace in self.erasing))

    def load_next_scalar_batch(self, namespace, **_):
        self.loads.append(namespace)
        return self.pages[namespace].pop(0) if self.pages[namespace] else []

    def advance_scalar_cursor(self, namespace, **_):
        self.advances.append(namespace)

    def retire_counters_superseded_by_scalar(self, *, namespace):
        self.counters.append(namespace)
        return 0

    def evidence_exists(self):
        return True

    def scalar_prior_version_rows(self, *a, **k):
        return []

    def scalar_owed_subjects(self, *a, **k):
        return []

    def retire_scalar_prior_version(self, namespace, *a, **k):
        self.retired.append(namespace)
        return {"retired": 0, "subjects": []}


def _scalar(monkeypatch, graph, namespaces, *, refuse: set[str] = frozenset()):
    import menhir.services.typed_scalar_perception as tsp

    perceived: list[tuple[str, int]] = []
    repairs: list[Any] = []

    class _Service:
        def __init__(self, *a, **k):
            pass

        def ensure_activated(self):
            pass

        def perceive_and_persist(self, episodes, llm, *, read_epoch, namespace, **kw):
            llm.calls += 1
            perceived.append((namespace, read_epoch))
            if namespace in refuse:
                raise CopyFenced("epoch_moved")
            return {"bound": 1}

        def repair_pending_bindings(self, **kw):
            repairs.append(kw)
            return {}

    monkeypatch.setattr(tsp, "TypedScalarPerceptionService", _Service)
    llm = _Llm()
    out = run_scalar_consolidation(
        graph, scalar_targets=namespaces, namespaces=namespaces, counting_llm=llm,
        build_episodes=lambda rows: [_Ep(str(r["uuid"]), str(r["content"])) for r in rows],
        k=1, threshold=1.0, call_budget=None, embed=None,
        config=ScalarConsolidationConfig(perceiver_version=_VERSION))
    return SimpleNamespace(out=out, llm=llm, perceived=perceived, repairs=repairs)


def test_an_open_erase_stops_the_scalar_namespace_before_any_model_call(monkeypatch):
    graph = _ScalarGraph(["a"], erasing={"a"})
    run = _scalar(monkeypatch, graph, ["a"])
    assert run.llm.calls == 0 and graph.loads == [] and graph.advances == []
    assert graph.retired == [] and graph.counters == []
    assert run.out["scalar_namespaces_erase_refused"] == 1
    assert run.out["scalar_namespaces_processed"] == 0


def test_a_refused_scalar_namespace_does_not_stop_the_others_or_the_repairs(monkeypatch):
    graph = _ScalarGraph(["a", "b"])
    run = _scalar(monkeypatch, graph, ["a", "b"], refuse={"a"})
    assert run.perceived == [("a", 7), ("b", 7)]
    assert graph.advances == ["b"] and graph.retired == ["b"] and graph.counters == ["b"]
    assert run.out["scalar_namespaces_erase_refused"] == 1
    assert run.out["scalar_namespaces_processed"] == 1
    assert run.out["scalar_namespaces_failed"] == 0
    assert len(run.repairs) == 1 and len(graph.due) == 1


# ------------------------------------------------------------------ counting loop
class _ErasingGraph(_RunnerGraph):
    def read_gate_fence(self, namespace):
        return GateFence(epoch=0, erasing_ops=1)


def test_an_open_erase_stops_the_counting_namespace_before_any_model_call(fake_perception):
    graph = _ErasingGraph(pages=[[_row(1)]])
    out, llm = _run(graph, namespaces=["a"])
    assert llm.calls == 0 and all(not s.persisted for s in fake_perception.instances)
    assert graph.of("load_next_counting_batch") == []
    assert graph.of("advance_counting_cursor") == []
    assert len(graph.of("release_counting_claim")) == 1
    assert out["counting_namespaces_erase_refused"] == 1


def test_an_open_erase_also_skips_the_counting_decision_sweeps(fake_perception):
    graph = _ErasingGraph()

    def sweep(*a, **k):
        raise AssertionError("a sweep ran for an erasing namespace")

    graph.undecided_count_occurrences = sweep
    graph.redecide_count_occurrences = sweep
    out = run_counting_consolidation(
        graph, namespaces=["a"], counting_llm=_Llm(), build_episodes=lambda rows: [],
        k=1, threshold=1.0, call_budget=None, embed=None,
        config=CountingConsolidationConfig(perceiver_version="cv1", match=True))
    assert out["counting_namespaces_erase_refused"] == 1
    assert out["counting_namespaces_failed"] == 0


def test_a_counting_refusal_is_reported_in_its_own_key_and_the_claim_released(
    fake_perception, monkeypatch,
):
    def refuse(self, episodes, llm, **kwargs):
        raise CopyFenced("epoch_moved")

    monkeypatch.setattr(fake_perception, "perceive_and_persist", refuse)
    graph = _RunnerGraph(pages=[[_row(1)], ], claims=[])
    out, _ = _run(graph, namespaces=["a"])
    assert out["counting_namespaces_erase_refused"] == 1
    assert out["counting_namespaces_failed"] == 0 and out["counting_namespaces_fenced"] == 0
    assert graph.of("advance_counting_cursor") == []
    assert graph.of("retire_prior_version_occurrences") == []
    assert len(graph.of("release_counting_claim")) == 1


# ------------------------------------------------------------------ persist path
def _two_decisions():
    episodes = [SimpleNamespace(uuid="ep-1", content="I wake at 07:30."),
                SimpleNamespace(uuid="ep-2", content="I sleep at 22:15.")]
    rows = [
        {"episode": i, "subject": "my cat", "attribute": attribute, "scope": "",
         "value_kind": "clock_time", "unit": "", "operation": "absolute", "value": value,
         "when": "2026-07-01", "stated_span": span}
        for i, (attribute, value, span) in enumerate((
            ("wake", "07:30", "I wake at 07:30"), ("sleep", "22:15", "I sleep at 22:15")))
    ]
    import json

    samples = [extract_typed_scalars_once(episodes, lambda s, u: json.dumps(rows))]
    decisions = [d for d in gate_typed_scalars(samples, threshold=1.0) if d.committed]
    assert len(decisions) == 2
    return decisions


def _persist(monkeypatch, record):
    audits: list[str] = []
    rebuilt: list[str] = []
    monkeypatch.setattr(
        consolidation_audit, "audit",
        lambda stage, *a, **k: audits.append(str(k.get("episode_uuid"))) if stage == "perceive"
        else None)
    out = bind_and_persist_typed_scalars(
        _two_decisions(),
        linked_entities_for_episode=lambda _e: [{"uuid": "ent-cat", "name": "my cat"}],
        record_assertion=record,
        rebuild_scalar_state=lambda u: rebuilt.append(u) or {"written": 1},
        episode_reference_time=lambda _e: None,
        namespace="ns", perceiver_version="v1",
        now=lambda: "2026-07-01T00:00:00+00:00",
    )
    return out, audits, rebuilt


def test_a_marked_source_skips_only_its_own_reading_before_the_audit(monkeypatch):
    def record(assertion):
        if assertion.episode_uuid == "ep-1":
            raise CopyFenced("source_marked")
        return {"assertion_id": "a1", "binding_pending": False}

    out, audits, rebuilt = _persist(monkeypatch, record)
    assert out["refused"] == 1 and out["persisted"] == 1
    assert audits == ["ep-2"] and rebuilt == ["ent-cat"]
    assert len(out["results"]) == 1


@pytest.mark.parametrize("reason", ["epoch_moved", "erasing_ops", "source_rederive_pending"])
def test_every_other_refusal_reaches_the_caller_before_audit_or_rebuild(monkeypatch, reason):
    def record(assertion):
        raise CopyFenced(reason)

    audits: list[str] = []
    rebuilt: list[str] = []
    with pytest.raises(CopyFenced):
        _, audits, rebuilt = _persist(monkeypatch, record)
    assert audits == [] and rebuilt == []


# ------------------------------------------------------------------ pending-binding repair
def test_a_refused_repair_row_is_not_audited_rebuilt_or_marked_complete(monkeypatch):
    audits: list[str] = []
    monkeypatch.setattr(consolidation_audit, "audit", lambda stage, *a, **k: audits.append(stage))
    rebuilt: list[str] = []
    complete: list[str] = []
    attempted: list[str] = []

    def record(assertion):
        raise CopyFenced("epoch_moved")

    out = repair_pending_bindings(
        [_pending_row()],
        linked_entities_for_episode=lambda _e: [{"uuid": "ent-1", "name": "my car"}],
        record_assertion=record,
        rebuild_scalar_state=lambda u, ns: rebuilt.append(u),
        mark_attempted=attempted.extend,
        mark_projection_complete=complete.extend,
        lookup_namespace_entities=lambda *a, **k: [{"uuid": "ent-1", "name": "my car"}],
        resolve_self_subject=lambda _ns: ("ent-1", "user"),
    )
    assert out["refused"] == 1 and out["errored"] == 0 and out["repaired"] == 0
    assert audits == [] and rebuilt == [] and complete == []
    assert attempted == [_pending_row()["assertion_id"]]


@pytest.mark.parametrize("gate,moved_to", [
    (GateFence(epoch=0, erasing_ops=1), None),
    (GateFence(epoch=0), "another-namespace"),
])
def test_repair_records_nothing_without_a_usable_epoch_for_the_row(gate, moved_to):
    """An open erase refuses the namespace's rows; a row whose namespace had no gate read is
    refused too, never defaulted to an epoch."""
    row = _pending_row(subject_display="my car", namespace="tenant-a")

    class _Adapter(_FakeAdapter):
        def read_gate_fence(self, namespace):
            return gate

        def pending_advisory_assertions(self, *, namespaces=None, limit=200, assertion_ids=None):
            if assertion_ids is None:
                return [row]
            return [{**row, "namespace": moved_to} if moved_to else row]

    adapter = _Adapter(entities=[{"uuid": "ent-1", "name": "my car"}])
    out = TypedScalarPerceptionService(adapter, _FakeService()).repair_pending_bindings()
    assert out["refused"] == 1 and out["repaired"] == 0
    assert adapter.recorded == []
