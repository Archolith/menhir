"""Two perceiver versions left live over one counting turn: the later reading is retired per
namespace, under the counting fence, and the subjects it belonged to are rebuilt.

The picker is pure and gets rows oldest reading first; the step is driven with a fake graph that
hands out an incarnation and epoch per claim and keeps the watermark's owed rebuild list.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
from menhir.services.counting_consolidation import (
    _overlap_losers,
    _resolve_overlapping_versions,
)

pytestmark = pytest.mark.unit


def _row(assertion_id, version, *, namespace="ns", episode="t1", start=0, end=10):
    return {"namespace": namespace, "assertion_id": assertion_id,
            "subject_uuid": f"subj-{assertion_id}", "episode_uuid": episode,
            "perceiver_version": version, "span_start": start, "span_end": end}


def _overlapping_rows(namespace):
    """One old-version row and the newer reading that covers half of it, oldest first."""
    return [_row(f"old-{namespace}", "v1", namespace=namespace),
            _row(f"new-{namespace}", "v2", namespace=namespace, start=5, end=15)]


class _State:
    """Fake scalar state service: every rebuild completes unless it was told to fail."""

    def __init__(self, graph, failures, mode):
        self.graph = graph
        self.failures = set(failures)
        self.mode = mode

    def rebuild_scalar_state(self, subject, *, namespace=None, **_kw):
        return self._rebuild(namespace, subject)

    def rebuild_scalar_projections(self, subject, *, namespace=None, **_kw):
        return self._rebuild(namespace, subject)

    def _rebuild(self, namespace, subject):
        self.graph.rebuilds.append((namespace, subject))
        if (namespace, subject) in self.failures:
            if self.mode == "raise":
                raise RuntimeError("database error")
            return {"complete": False}
        return {"complete": True}


class _Graph:
    """Fake graph for the resolve step: the read returns `rows`, claims carry the watermark's
    owed rebuild list, and releases record what the claim rebuilt."""

    def __init__(self, rows=(), *, owed=None, busy=(), retired=None, claim_errors=None,
                 retire_errors=None, read_error=None):
        self.rows = list(rows)
        self.owed = {ns: list(s) for ns, s in (owed or {}).items()}
        self.busy = set(busy)
        self.retired = dict(retired or {})
        self.claim_errors = dict(claim_errors or {})
        self.retire_errors = dict(retire_errors or {})
        self.read_error = read_error
        self.reads: list[list[str] | None] = []
        self.claims: list[str] = []
        self.retires: list[dict[str, object]] = []
        self.releases: list[dict[str, object]] = []
        self.rebuilds: list[tuple[str | None, str]] = []

    def overlapping_version_occurrences(self, namespaces):
        self.reads.append(namespaces)
        if self.read_error is not None:
            raise self.read_error
        return list(self.rows)

    def claim_counting_namespace(self, namespace, *, run_id, lease_seconds, now):
        self.claims.append(namespace)
        if namespace in self.claim_errors:
            raise self.claim_errors[namespace]
        if namespace in self.busy:
            return None
        return {"incarnation": f"inc-{namespace}", "epoch": 9,
                "rebuild_subjects": list(self.owed.get(namespace, []))}

    def retire_overlapping_version_occurrences(self, namespace, pairs, *, run_id, incarnation,
                                               epoch):
        self.retires.append({"namespace": namespace, "pairs": list(pairs), "run_id": run_id,
                             "incarnation": incarnation, "epoch": epoch})
        if namespace in self.retire_errors:
            raise self.retire_errors[namespace]
        return list(self.retired.get(namespace, [f"subj-{loser}" for loser, _ in pairs]))

    def release_counting_claim(self, namespace, *, run_id, incarnation, rebuilt_subjects=None):
        self.releases.append({"namespace": namespace, "incarnation": incarnation,
                              "rebuilt_subjects": list(rebuilt_subjects or [])})


def _resolve(graph, *, namespaces=None, limit=50, history=False, failed=None, failures=(),
             mode="raise"):
    failed = set() if failed is None else failed
    _resolve_overlapping_versions(
        graph, _State(graph, failures, mode), namespaces=namespaces, run_id="run-1", limit=limit,
        lease_seconds=30, history=history, failed=failed)
    return failed


@pytest.mark.parametrize("rows,expected", [
    pytest.param([_row("a", "v1", start=0, end=10), _row("b", "v2", start=5, end=15)],
                 {"ns": [("b", "a")]}, id="different-versions-later-loses"),
    pytest.param([_row("a", "v1", start=0, end=10), _row("b", "v1", start=5, end=15)],
                 {}, id="same-version"),
    pytest.param([_row("a", "v1", start=0, end=10), _row("b", "v2", start=10, end=20)],
                 {}, id="no-overlap"),
    pytest.param([_row("a", "v1", start=None, end=None), _row("b", "v2", start=5, end=15)],
                 {"ns": [("b", "a")]}, id="missing-span-earlier"),
    pytest.param([_row("a", "v1", start=0, end=10), _row("b", "v2", start=None, end=None)],
                 {"ns": [("b", "a")]}, id="missing-span-later"),
    pytest.param([_row("a", "v1", episode="t1"), _row("b", "v2", episode="t2")],
                 {}, id="different-episodes"),
    pytest.param([_row("a", "v1", namespace="p"), _row("b", "v2", namespace="q")],
                 {}, id="different-namespaces"),
])
def test_the_picker_retires_the_later_row_of_two_overlapping_versions(rows, expected):
    assert _overlap_losers(rows) == expected


def test_a_new_sentence_wide_row_after_two_old_rows_loses_alone():
    # Fails if the older rows were paired with each other or if the new row kept a stale sibling.
    rows = [_row("a", "v1", start=0, end=10), _row("b", "v1", start=10, end=20),
            _row("new", "v2", start=None, end=None)]
    assert _overlap_losers(rows) == {"ns": [("new", "a")]}


def test_a_loser_is_never_kept_as_a_winner():
    # B loses to A and must not then retire C, which only overlaps B and not A.
    rows = [_row("a", "v1", start=0, end=10), _row("b", "v2", start=5, end=15),
            _row("c", "v1", start=12, end=20)]
    assert _overlap_losers(rows) == {"ns": [("b", "a")]}


def test_no_losers_claims_no_namespace():
    graph = _Graph([_row("a", "v1"), _row("b", "v1", start=5, end=15)])
    assert _resolve(graph) == set()
    assert graph.reads == [None] and graph.claims == [] and graph.retires == []


def test_a_failed_read_is_swallowed():
    graph = _Graph(_overlapping_rows("q"), read_error=RuntimeError("listing timed out"))
    assert _resolve(graph) == set()
    assert graph.claims == [] and graph.retires == [] and graph.rebuilds == []


@pytest.mark.parametrize("namespaces", [None, ["q"]])
def test_the_reader_is_given_the_namespaces(namespaces):
    graph = _Graph(_overlapping_rows("q"))
    _resolve(graph, namespaces=namespaces)
    assert graph.reads == [namespaces]


def test_a_busy_claim_writes_nothing_and_the_next_namespace_still_runs():
    graph = _Graph(_overlapping_rows("busy") + _overlapping_rows("q"), busy={"busy"})
    _resolve(graph)
    assert graph.claims == ["busy", "q"]
    assert [r["namespace"] for r in graph.retires] == ["q"]
    assert [r["namespace"] for r in graph.releases] == ["q"]


@pytest.mark.parametrize("error", [
    pytest.param(RuntimeError("database error"), id="error"),
    pytest.param(CountingFenceLost("counting fence lost for 'e'"), id="fence-lost"),
])
def test_an_error_in_one_namespace_stops_only_that_namespace(error):
    graph = _Graph(_overlapping_rows("e") + _overlapping_rows("q"), retire_errors={"e": error})
    assert _resolve(graph) == set()
    assert [r["namespace"] for r in graph.retires] == ["e", "q"]
    assert [r["namespace"] for r in graph.releases] == ["e", "q"]
    assert graph.releases[0]["rebuilt_subjects"] == []
    assert [ns for ns, _ in graph.rebuilds] == ["q"]


def test_the_write_uses_the_claims_epoch_and_incarnation():
    graph = _Graph(_overlapping_rows("q"))
    _resolve(graph)
    assert graph.retires == [{"namespace": "q", "pairs": [("new-q", "old-q")], "run_id": "run-1",
                              "incarnation": "inc-q", "epoch": 9}]


def test_rebuilds_the_retired_subjects_plus_the_owed_ones_and_releases_them():
    graph = _Graph(_overlapping_rows("q"), owed={"q": ["w1"]}, retired={"q": ["r1"]})
    assert _resolve(graph) == set()
    assert graph.rebuilds == [("q", "r1"), ("q", "w1")]
    assert graph.releases == [{"namespace": "q", "incarnation": "inc-q",
                               "rebuilt_subjects": ["r1", "w1"]}]


@pytest.mark.parametrize("mode", ["raise", "incomplete"])
def test_a_failed_rebuild_is_not_released_as_rebuilt_and_stays_failed(mode):
    graph = _Graph(_overlapping_rows("q"), owed={"q": ["w1"]}, retired={"q": ["r1"]})
    failed = _resolve(graph, failures={("q", "r1")}, mode=mode)
    assert graph.rebuilds == [("q", "r1"), ("q", "w1")]
    assert failed == {("q", "r1")}
    assert graph.releases == [{"namespace": "q", "incarnation": "inc-q",
                               "rebuilt_subjects": ["w1"]}]


def test_the_limit_caps_the_claimed_namespaces():
    rows = _overlapping_rows("a") + _overlapping_rows("b") + _overlapping_rows("c")
    graph = _Graph(rows)
    _resolve(graph, limit=2)
    assert graph.claims == ["a", "b"] and [r["namespace"] for r in graph.retires] == ["a", "b"]


def test_a_second_run_with_an_empty_read_writes_nothing():
    graph = _Graph(_overlapping_rows("q"))
    _resolve(graph)
    assert [r["namespace"] for r in graph.retires] == ["q"]

    graph.rows = []
    graph.claims.clear()
    graph.retires.clear()
    graph.releases.clear()
    graph.rebuilds.clear()
    assert _resolve(graph) == set()
    assert graph.claims == [] and graph.retires == [] and graph.releases == []
