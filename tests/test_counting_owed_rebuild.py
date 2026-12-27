"""A rebuild that failed after a re-version retired rows is retried on the next pass, even when the
namespace has no new turns, and never costs a model call.

The fake graph lists a namespace as dirty from its cursor only and keeps the rebuild list on the
watermark across claims, as the real queries do.
"""

from __future__ import annotations

import pytest

from menhir.services.counting_consolidation import (
    CountingConsolidationConfig,
    run_counting_consolidation,
)
from menhir.services.lane_outcomes import failed_lanes
from tests.test_count_match_runner import _build_episodes, _Llm, _row
from tests.test_counting_reversion_safety import _OLD, _RevGraph, _RevPerception

pytestmark = pytest.mark.unit


@pytest.fixture
def perception(monkeypatch):
    import menhir.services.typed_scalar_perception as tsp

    monkeypatch.setattr(_RevPerception, "script", {
        "spend": 2, "spans": {"clean_turns": ["t1"], "proposed": [], "committed": []}})
    monkeypatch.setattr(tsp, "TypedScalarPerceptionService", _RevPerception)


class _Graph(_RevGraph):
    def __init__(self, *, dirty=(), owed=None, failures=None, mode="raise", **kw):
        super().__init__(**kw)
        self.unread = list(dirty)
        self.watermarks = {ns: list(s) for ns, s in (owed or {}).items()}
        #: (namespace, subject) -> how many more rebuilds of it fail
        self.failures = dict(failures or {})
        self.mode = mode

    def list_counting_dirty_namespaces(self, *, limit, **kw):
        return self.unread[:limit]

    def list_counting_owed_namespaces(self, *, limit):
        self._log("list_counting_owed_namespaces", limit=limit)
        return [ns for ns, s in self.watermarks.items() if s][:limit]

    def pending_decision_namespaces(self, **kw):
        return []

    def load_next_counting_batch(self, namespace, **kw):
        self._log("load_next_counting_batch", namespace)
        return [_row(1)] if namespace in self.unread else []

    def advance_counting_cursor(self, namespace, **kw):
        self.unread.remove(namespace)

    def claim_counting_namespace(self, namespace, **kw):
        self._log("claim_counting_namespace", namespace)
        return {"incarnation": f"inc-{namespace}", "epoch": 7,
                "rebuild_subjects": list(self.watermarks.get(namespace, []))}

    def retire_prior_version_occurrences(self, namespace, turn_ids, **kw):
        self.watermarks[namespace] = list(self.retire_subjects)
        return list(self.retire_subjects)

    def release_counting_claim(self, namespace, *, incarnation, rebuilt_subjects=(), **kw):
        self._log("release_counting_claim", namespace)
        assert incarnation == f"inc-{namespace}"
        self.watermarks[namespace] = [
            s for s in self.watermarks.get(namespace, []) if s not in rebuilt_subjects]

    def scalar_state_service(self, **kw):
        graph = self

        class _Service:
            def rebuild_scalar_state(self, subject, *, namespace=None, **_kw):
                graph._log("rebuild", namespace, subject)
                if graph.failures.get((namespace, subject), 0):
                    graph.failures[(namespace, subject)] -= 1
                    if graph.mode == "raise":
                        raise RuntimeError("database error")
                    return {"complete": False}
                return {"complete": True}

        return _Service()

    def owed_left(self):
        return {ns: s for ns, s in self.watermarks.items() if s}


def _run(graph, *, match=False, call_budget=None, max_namespaces=50, spent=0, namespaces=None,
         swept=None):
    llm = _Llm()
    llm.calls = spent
    out = run_counting_consolidation(
        graph, namespaces=namespaces, counting_llm=llm, build_episodes=_build_episodes, k=1,
        threshold=1.0, call_budget=call_budget, embed=None,
        config=CountingConsolidationConfig(
            perceiver_version="cv1", scalar_perceiver_version="sv1", batch_size=500, match=match,
            max_namespaces=max_namespaces),
        rebuilds_failed=swept)
    return out, llm.calls - spent


@pytest.mark.parametrize("match", [False, True])
@pytest.mark.parametrize("mode", ["raise", "incomplete"])
def test_a_failed_rebuild_is_retried_next_pass_without_new_turns(perception, mode, match):
    # Fails if a quiet namespace is not revisited: the subject's View would keep the retired row.
    graph = _Graph(dirty=["q"], prior=_OLD, retire_subjects=["s1", "s2"], mode=mode,
                   failures={("q", "s1"): 1})
    first, calls = _run(graph, match=match)
    assert calls == 2 and graph.owed_left() == {"q": ["s1"]}
    assert first["counting_rebuilds_failed"] == 1 and first["counting_namespaces_failed"] == 0
    assert graph.unread == []  # the page is not paid for again

    graph.calls.clear()
    out, calls = _run(graph, match=match)
    assert [c[1] for c in graph.of("rebuild")] == [("q", "s1")]
    assert calls == 0 and graph.owed_left() == {}
    assert out["counting_namespaces_dirty"] == 0 and out["counting_rebuilds_failed"] == 0

    graph.calls.clear()
    _run(graph, match=match)
    assert graph.of("claim_counting_namespace") == []


def test_an_owed_only_namespace_reads_no_page_and_decides_nothing(perception):
    # Fails if a rebuild that keeps failing spends re-decide attempts on every pass.
    graph = _Graph(owed={"q": ["s1"]}, failures={("q", "s1"): 99})
    for _ in range(3):
        _run(graph, match=True)
    assert len(graph.of("rebuild")) == 3 and graph.owed_left() == {"q": ["s1"]}
    for paid in ("load_next_counting_batch", "undecided_count_occurrences",
                 "redecide_count_occurrences"):
        assert graph.of(paid) == [], paid


@pytest.mark.parametrize("dirty", [[], ["q"]])
def test_a_spent_budget_does_not_hold_back_owed_rebuilds(perception, dirty):
    graph = _Graph(dirty=dirty, owed={"q": ["s1"]})
    _, calls = _run(graph, match=True, call_budget=5, spent=5)
    assert graph.owed_left() == {} and calls == 0
    assert graph.unread == dirty


def test_a_full_dirty_list_does_not_hold_back_owed_rebuilds(perception):
    graph = _Graph(dirty=["a", "b"], owed={"q": ["s1"]})
    _run(graph, max_namespaces=1)
    assert graph.owed_left() == {} and graph.unread == ["b"]


def test_one_failing_namespace_does_not_stop_the_others(perception):
    graph = _Graph(owed={"p": ["s1"], "q": ["s1"]}, failures={("p", "s1"): 99})
    _run(graph)
    assert graph.owed_left() == {"p": ["s1"]}
    assert [c[1][0] for c in graph.of("release_counting_claim")] == ["p", "q"]


def test_a_claim_error_or_a_live_owner_skips_only_that_namespace(perception):
    class _Claims(_Graph):
        def claim_counting_namespace(self, namespace, **kw):
            if namespace == "error":
                raise RuntimeError("database error")
            return None if namespace == "busy" else super().claim_counting_namespace(namespace, **kw)

    graph = _Claims(owed={"error": ["s1"], "busy": ["s1"], "q": ["s1"]})
    _run(graph)
    assert graph.owed_left() == {"error": ["s1"], "busy": ["s1"]}
    assert [c[1] for c in graph.of("rebuild")] == [("q", "s1")]


def test_a_failed_listing_still_runs_the_dirty_namespaces(perception):
    class _Listing(_Graph):
        def list_counting_owed_namespaces(self, *, limit):
            raise RuntimeError("listing timed out")

    graph = _Listing(dirty=["d"])
    out, _ = _run(graph)
    assert graph.unread == [] and out["counting_namespaces_processed"] == 1


def test_an_explicit_namespace_run_touches_no_other_namespace(perception):
    graph = _Graph(dirty=["d"], owed={"q": ["s1"]})
    _run(graph, namespaces=["d"])
    assert graph.of("list_counting_owed_namespaces") == []
    assert graph.owed_left() == {"q": ["s1"]}


@pytest.mark.parametrize("mode", ["raise", "incomplete"])
@pytest.mark.parametrize("namespaces", [None, ["q"]])
def test_a_failed_owed_rebuild_is_counted_and_logged(perception, caplog, mode, namespaces):
    # None: the scheduled retry. ["q"]: the owed step of a claimed namespace, as the API runs it.
    graph = _Graph(owed={"q": ["s1", "s2"]}, failures={("q", "s1"): 9}, mode=mode)
    out, _ = _run(graph, namespaces=namespaces)
    assert out["counting_rebuilds_failed"] == 1
    assert failed_lanes(out, ["q"]) == [
        {"lane": "counting", "namespaces": ["q"], "failed": 0, "rebuilds_failed": 1}]
    assert [r for r in caplog.records if "owed rebuild" in r.getMessage() and "s1" in r.getMessage()]


@pytest.mark.parametrize("mode", ["raise", "incomplete"])
def test_a_failed_page_rebuild_is_counted_and_logged(perception, caplog, mode):
    graph = _Graph(dirty=["q"], prior=_OLD, retire_subjects=["s1"], mode=mode,
                   failures={("q", "s1"): 1})
    out, _ = _run(graph, namespaces=["q"])
    assert out["counting_rebuilds_failed"] == 1 and out["counting_namespaces_processed"] == 1
    assert [r for r in caplog.records if "page rebuild" in r.getMessage() and "s1" in r.getMessage()]


def test_the_lane_keeps_the_sweeps_failures_until_it_rebuilds_the_subject(perception):
    graph = _Graph(owed={"q": ["s1"]})
    out, _ = _run(graph, swept={("q", "s1"), ("q", "s2")})
    assert out["counting_rebuilds_failed"] == 1      # s1 was rebuilt here, s2 was not


def test_a_subject_rebuilt_later_in_the_same_pass_is_not_reported(perception):
    # The retry fails, then the namespace's own owed step rebuilds the subject.
    graph = _Graph(dirty=["q"], owed={"q": ["s1"]}, failures={("q", "s1"): 1})
    out, _ = _run(graph)
    assert len(graph.of("rebuild")) == 2
    assert out["counting_rebuilds_failed"] == 0 and failed_lanes(out, ["q"]) == []
