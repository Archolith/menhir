"""Offline fold baselines (#727 A0): exact output of the pure folds and the service rebuild paths.

No Neo4j, no network. Goldens live in tests/fixtures/view_baselines/.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from menhir.domain.scalar_state_fold import fold_assertions
from menhir.services.event_fold import fold_events_to_timeline
from menhir.services.scalar_state_service import ScalarStateService
from tests.view_baselines import corpus
from tests.view_baselines.golden import assert_matches_golden
from tests.view_baselines.normalize import normalize
from menhir.infrastructure.publish_fence import NEW_TEXT
from tests._erasure_fence_fakes import OpenGate

KEEP = [corpus.subject_uuid(ns, s) for ns in corpus.NAMESPACES for s in ("me", "cat")]

# counting modes: (label, include_occurrences/counting_enabled, count_match)
MODES = (("off", False, False), ("on", True, False), ("match", True, True))


def _norm(obj: Any) -> Any:
    return normalize(obj, keep=KEEP, float_dp=6)


def _fold_dict(result: Any) -> dict[str, Any]:
    return dataclasses.asdict(result)


def test_fold_assertions_baseline():
    out: dict[str, Any] = {}
    for ns in (corpus.NS_A, corpus.NS_MATCH):
        for subject in corpus.subjects(ns):
            rows = corpus.offline_rows(ns, subject)
            for label, include, match in MODES:
                out[f"{ns}/{subject}/{label}"] = _fold_dict(fold_assertions(
                    rows, as_of=corpus.AS_OF, include_occurrences=include, count_match=match))
    # corpus sanity: the baseline must exercise the paths it claims to
    me = out[f"{corpus.NS_A}/me/on"]
    by_attr = {(s["attribute"], s["scope"], s["unit"]): s for s in me["states"]}
    assert by_attr[("owned", "", "")]["value"] == 40            # 37 anchor + 3 delta; backdated 25 loses
    assert ("wake", "", "") not in by_attr and me["expiries"]    # retraction -> Expiry, no state
    assert any(a["reason"] == "no_anchor" for a in me["abstentions"])
    assert by_attr[("museum_visits", "", "")]["basis"] == "counted"
    assert ("gym_sessions", "", "") in by_attr and by_attr[("gym_sessions", "", "")]["basis"] == "stated"
    assert ("museum_visits", "", "") not in {
        (s["attribute"], s["scope"], s["unit"]) for s in out[f"{corpus.NS_A}/me/off"]["states"]}
    assert_matches_golden("fold_assertions", _norm(out))


class _Source:
    def __init__(self, namespace: str) -> None:
        self._ns = namespace

    def _rows(self, subject_uuid: str) -> list[dict[str, Any]]:
        for subject in corpus.subjects(self._ns):
            if corpus.subject_uuid(self._ns, subject) == subject_uuid:
                return corpus.offline_rows(self._ns, subject)
        return []

    def materializable_assertions_for_entity(self, subject_uuid, *, namespace=None):
        return self._rows(subject_uuid)


class _Sink(OpenGate):
    """Recording sink: every write kwarg is kept; view_key is deterministic and no uuid is returned
    (so no provenance edges are drawn and nothing is retired)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record_scalar_state(self, **kwargs):
        kwargs.pop("read_epoch")
        self.calls.append({"method": "record_scalar_state", **kwargs})
        return {"view_key": f"state|{kwargs['subject_uuid']}|{kwargs['attribute']}|{kwargs['scope']}"
                            f"|{kwargs['unit']}", "created": True}

    def record_scalar_history(self, **kwargs):
        kwargs.pop("read_epoch")
        self.calls.append({"method": "record_scalar_history", **kwargs})
        return {"view_key": f"history|{kwargs['subject_uuid']}|{kwargs['attribute']}|{kwargs['scope']}"
                            f"|{kwargs['unit']}", "created": True}

    def list_scalar_state_views(self, *, subject_uuid, namespace=None):
        return []

    def list_scalar_history_views(self, *, subject_uuid, namespace=None):
        return []

    def retire_scalar_state(self, *, view_key):
        self.calls.append({"method": "retire_scalar_state", "view_key": view_key})
        return True

    def retire_scalar_history(self, *, view_key):
        self.calls.append({"method": "retire_scalar_history", "view_key": view_key})
        return True


def _rebuild_all(method: str, **service_kwargs: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for ns in (corpus.NS_A, corpus.NS_MATCH):
        for subject in corpus.subjects(ns):
            sink = _Sink()
            service = ScalarStateService(_Source(ns), sink, **service_kwargs)
            res = getattr(service, method)(
                corpus.subject_uuid(ns, subject), namespace=ns, as_of=corpus.AS_OF)
            out[f"{ns}/{subject}"] = {"calls": sink.calls, "result": res}
    return out


@pytest.mark.parametrize("label,counting,match", MODES)
def test_rebuild_scalar_state_baseline(label, counting, match):
    out = _rebuild_all(
        "rebuild_scalar_state", scalar_history_enabled=False, counting_enabled=counting,
        count_match=match)
    writes = out[f"{corpus.NS_A}/me"]["calls"]
    assert writes, "rebuild wrote nothing"
    assert_matches_golden(f"rebuild_scalar_state_{label}", _norm(out))


@pytest.mark.parametrize("label,counting,match", MODES)
def test_rebuild_scalar_history_baseline(label, counting, match):
    out = _rebuild_all(
        "rebuild_scalar_history", scalar_history_enabled=True, counting_enabled=counting,
        count_match=match)
    assert out[f"{corpus.NS_A}/me"]["calls"], "history rebuild wrote nothing"
    assert_matches_golden(f"rebuild_scalar_history_{label}", _norm(out))


class _TimelineAdapter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def record_timeline(self, **kwargs):
        kwargs.pop("read_epoch")
        self.calls.append(kwargs)
        return {"created": True}


def test_timeline_fold_baseline():
    adapter = _TimelineAdapter()
    res = fold_events_to_timeline(
        graph_adapter=adapter, subject=corpus.TIMELINE_SUBJECT,
        events=list(corpus.TIMELINE_EVENTS), namespace=corpus.NS_A, source=corpus.SOURCE, embed=None, read_epoch=NEW_TEXT)
    assert res["entries"] == 5                                   # one duplicate (when, identity) dropped
    assert adapter.calls[0]["name_embedding"] is None
    assert_matches_golden("fold_timeline", _norm({"calls": adapter.calls, "result": res}))
