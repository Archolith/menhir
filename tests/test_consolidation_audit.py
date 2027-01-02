"""Toggleable consolidation audit trail -- pure, offline.

The audit is behavior-neutral: OFF by default, a no-op that never records; ON, it writes one
structured lifecycle event per decision to the telemetry store under component='consolidation_audit',
readable back in oldest-first replay order. Emission must NEVER raise into the caller.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure import consolidation_audit as A
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from tests._erasure_fence_fakes import OpenGate


@pytest.fixture
def store(tmp_path: Path):
    db = tmp_path / "audit.db"
    return McpTelemetryStore(db)


@pytest.fixture(autouse=True)
def _restore_toggle():
    before = A.is_enabled()
    try:
        yield
    finally:
        A.set_enabled(before)


def test_default_off_is_noop(store):
    A.set_enabled(False)
    A.audit("fold", "abstain", pass_id="cap-x", details={"reason": "AMBIGUOUS_ANCHOR"})
    assert A.read_pass("cap-x", store=store) == []


def test_off_emit_never_raises_even_with_unserializable():
    A.set_enabled(False)
    # a non-JSON object must not raise even if it were serialized; OFF short-circuits before that.
    A.audit("view_write", "created", details={"obj": object()})


def test_on_emit_never_raises_with_unserializable(store, monkeypatch):
    # Force the module default store to the throwaway; ON path with junk must still not raise.
    monkeypatch.setattr("menhir.infrastructure.consolidation_audit.telemetry_store", store, raising=False)
    A.set_enabled(True)

    def _boom(*a, **k):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(store, "record_lifecycle_event", _boom, raising=False)
    # Even if the underlying recorder blows up, audit() swallows it.
    A.audit("fold", "anchor", pass_id="cap-boom", details={"obj": object()})


def test_on_records_shape_and_replay_order(store):
    A.set_enabled(True)
    pid = "cap-order"
    for ev, st in [("pass", "start"), ("perceive", "bound"), ("fold", "abstain"),
                   ("view_write", "stale_skipped"), ("reconcile_retire", "abstain")]:
        record_lifecycle_event(
            component=A.COMPONENT, event=ev, state=st, episode_uuid=pid,
            details={"slot": ["owned", "", "count", ""]}, store=store)
    rows = A.read_pass(pid, store=store)
    assert [(r["event"], r["state"]) for r in rows] == [
        ("pass", "start"), ("perceive", "bound"), ("fold", "abstain"),
        ("view_write", "stale_skipped"), ("reconcile_retire", "abstain"),
    ]
    assert all(r["component"] == "consolidation_audit" for r in rows)


def test_begin_pass_sets_ambient_id():
    pid = A.begin_pass()
    assert pid.startswith("cap-")
    assert A.current_pass_id() == pid
    given = A.begin_pass("cap-explicit")
    assert given == "cap-explicit" and A.current_pass_id() == "cap-explicit"


def test_read_pass_isolates_by_pass_id(store):
    A.set_enabled(True)
    for pid in ("cap-a", "cap-b"):
        record_lifecycle_event(component=A.COMPONENT, event="rebuild", state="done",
                               episode_uuid=pid, details=None, store=store)
    assert len(A.read_pass("cap-a", store=store)) == 1
    assert len(A.read_pass("cap-b", store=store)) == 1
    assert len(A.read_recent(store=store)) == 2



def _capture(monkeypatch):
    """Capture what audit() actually emits.

    audit() calls the module-level record_lifecycle_event WITHOUT a store argument, so it always
    writes to the default store -- pointing `telemetry_store` at a temp DB does not redirect it.
    Patching the function in the audit module's namespace is the seam that observes the real path.
    """
    seen: list[dict] = []

    def _rec(*, component, event, state, episode_uuid=None, details=None, **kw):
        seen.append({"component": component, "event": event, "state": state,
                     "pass_id": episode_uuid, "details": details})

    monkeypatch.setattr(
        "menhir.infrastructure.consolidation_audit.record_lifecycle_event", _rec, raising=True)
    return seen


def test_vetoed_gate_decisions_are_audited(monkeypatch):
    """A vetoed claim must leave a trace of HOW FAR the k samples agreed.

    Before this emit existed, only claims that already WON were explained: the `perceive` event
    fires after record_assertion, so an abstention -- by far the most common outcome -- was
    invisible after the fact. `vote_counts` is the load-bearing field; its descending order makes
    the modal reading leading, and the absent / conflicted sentinels are plain totals, never
    labels -- an interpretation label carries the memory's value and text.
    """
    from menhir.services.typed_scalar_perception import (
        TypedScalarDecision, bind_and_persist_typed_scalars, _VOTE_ABSENT, _VOTE_CONFLICTED)

    seen = _capture(monkeypatch)
    A.set_enabled(True)

    vetoed = TypedScalarDecision(
        source_key="ep-1:10:20:0", committed=False,
        reason="scattered: modal interpretation holds 3/9 (threshold 1.0)",
        veto="self_consistency", agreement=3 / 9, k=9,
        distribution={
            "user\x1fteam_size\x1f\x1fcount\x1f\x1fabsolute\x1f5\x1f": 2,
            "user\x1fteam_size\x1f\x1fcount\x1f\x1fabsolute\x1f7\x1f": 3,
            "user\x1fteam_size\x1f\x1fcount\x1f\x1fabsolute\x1f9\x1f": 1,
            _VOTE_ABSENT: 1,
            _VOTE_CONFLICTED: 2,
        },
        proposal=None,
    )
    out = bind_and_persist_typed_scalars(
        [vetoed],
        linked_entities_for_episode=lambda _u: [],
        record_assertion=lambda _a: {},
        rebuild_scalar_state=lambda _u: None,
        namespace="ns-test",
    )
    # behaviour is unchanged: a vetoed decision still persists nothing
    assert out["persisted"] == 0 and out["bound"] == 0

    assert [(e["event"], e["state"]) for e in seen] == [("gate", "self_consistency")]
    d = seen[0]["details"]
    # what is actually STORED (after filter_audit_details): counts only, no labels, no reason
    assert d == {
        "namespace": "ns-test",
        "source_key": "ep-1:10:20:0",
        "agreement": pytest.approx(3 / 9),
        "k": 9,
        "vote_counts": [3, 2, 1],
        "absent_votes": 1,
        "conflicted_votes": 2,
        "no_proposal": False,
    }
    assert not ({"reason", "distribution"} & set(d))


def test_gate_audit_is_noop_when_disabled(monkeypatch):
    """The whole trail is opt-in; a vetoed decision must record nothing when the toggle is OFF."""
    from menhir.services.typed_scalar_perception import (
        TypedScalarDecision, bind_and_persist_typed_scalars)

    seen = _capture(monkeypatch)
    A.set_enabled(False)
    bind_and_persist_typed_scalars(
        [TypedScalarDecision(source_key="s", committed=False, reason="r", veto="self_consistency",
                             agreement=0.0, k=3, distribution={}, proposal=None)],
        linked_entities_for_episode=lambda _u: [],
        record_assertion=lambda _a: {},
        rebuild_scalar_state=lambda _u: None,
        namespace="ns-test",
    )
    assert seen == []


def test_parse_stage_drops_are_attributable(monkeypatch):
    """A row the model emitted but we discarded must be distinguishable from one never emitted.

    Downstream the two look identical -- which is exactly what made the measured 72% "absence" band
    uninterpretable. `on_drop` is an injected seam so the function stays pure when it is omitted.
    """
    import json
    from collections import Counter
    from menhir.services.typed_scalar_perception import extract_typed_scalars_once

    class _Ep:
        def __init__(self, uuid, content):
            self.uuid, self.content = uuid, content

    ep = [_Ep("e1", "[2026-07-23] I have 37 coins. I have about 30 books. I said it. I said it.")]
    rows = [
        {"episode": 0, "subject": "user", "attribute": "coins", "operation": "absolute",
         "value_kind": "count", "value": 37, "stated_span": "I have 37 coins"},
        # hedged -> must not become an exact scalar
        {"episode": 0, "subject": "user", "attribute": "books", "operation": "absolute",
         "value_kind": "count", "value": 30, "stated_span": "I have about 30 books"},
        # span occurs twice -> not uniquely locatable
        {"episode": 0, "subject": "user", "attribute": "z", "operation": "absolute",
         "value_kind": "count", "value": 1, "stated_span": "I said it."},
        # not a number for a count kind
        {"episode": 0, "subject": "user", "attribute": "q", "operation": "absolute",
         "value_kind": "count", "value": "not-a-number", "stated_span": "I have 37 coins"},
        # a dict missing every required field, and a row that is not an object at all --
        # different failures, and easy to conflate: {"not": "a dict"} IS a dict.
        {"episode": 0, "subject": "user"},
        "not-an-object-at-all",
    ]
    drops: Counter = Counter()
    out = extract_typed_scalars_once(
        ep, lambda _s, _u: json.dumps(rows), on_drop=lambda r: drops.update((r,)))

    assert [(p.attribute, p.normalized_value) for p in out] == [("coins", "37")]
    assert dict(drops) == {
        "hedged_value": 1,
        "span_not_uniquely_located": 1,
        "value_failed_validation": 1,
        "missing_required_field": 1,
        "not_an_object": 1,
    }


def test_extract_audit_preserves_bounded_per_sample_proposal_identity(monkeypatch):
    """An audit replay must distinguish omission from quote-boundary/source-key fragmentation."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from menhir.services import typed_scalar_service as service_module
    from menhir.services.typed_scalar_perception import TypedScalarProposal

    seen = _capture(monkeypatch)
    A.set_enabled(True)
    proposal = TypedScalarProposal(
        subject_text="user",
        attribute="completed_lessons",
        scope="course",
        value_kind="count",
        unit="",
        operation="absolute",
        value=30,
        stated_span="30 lessons",
        episode_uuid="episode-1",
        span_start=17,
        span_end=27,
    )
    monkeypatch.setattr(
        service_module, "extract_typed_scalars_once",
        lambda *args, **kwargs: [proposal],
    )
    monkeypatch.setattr(service_module, "gate_typed_scalars", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        service_module,
        "bind_and_persist_typed_scalars",
        lambda *args, **kwargs: {"bound": 0},
    )

    service = service_module.TypedScalarPerceptionService.__new__(
        service_module.TypedScalarPerceptionService
    )
    monkeypatch.setattr(type(service), "ensure_activated", lambda self: None)
    monkeypatch.setattr(type(service), "_make_self_seam", lambda self: (lambda _ns: None))
    from menhir.infrastructure.publish_fence import GateFence

    service._adapter = MagicMock()
    service._adapter.read_gate_fence.return_value = GateFence(epoch=0)
    service._service = MagicMock()
    service._perceiver_version = "test"
    service._embed = None
    service._embed_version = None
    service._scalar_history_enabled = False

    service.perceive_and_persist(
        [SimpleNamespace(uuid="episode-1", content="I have completed 30 lessons")],
        lambda *_args: "[]",
        k=2,
        namespace="ns-audit", read_epoch=0,
    )

    extract = next(event for event in seen if event["event"] == "extract")
    details = extract["details"]
    assert [sample["kept"] for sample in details["samples"]] == [1, 1]
    summary = details["samples"][0]["proposals"][0]
    assert summary == {
        "source_key": proposal.source_key,
        "episode_uuid": "episode-1",
        "span_start": 17,
        "span_end": 27,
        "value_kind": "count",
        "operation": "absolute",
    }
    assert not {"attribute", "scope", "unit", "value", "when", "stated_span"} & set(summary)


def test_unreadable_response_is_distinguishable_from_genuine_silence():
    """A pass that could not be PARSED is not a pass that found nothing.

    Both yield zero rows, so before this they were the same event downstream. They are not the same:
    a well-formed `[]` is one sample voting "no claim here", while a truncated array (max_tokens=512
    at production settings, and a cut-off array never closes) is a LOST sample -- at threshold=1.0 it
    silently vetoes every claim in the batch by diluting the denominator. Attributing it is the
    difference between "the model disagrees" and "we never heard the model".
    """
    from collections import Counter
    from menhir.services.typed_scalar_perception import extract_typed_scalars_once

    class _Ep:
        def __init__(self, uuid, content):
            self.uuid, self.content = uuid, content

    ep = [_Ep("e1", "[2026-07-23] I have 37 coins.")]

    def _run(response: str) -> dict:
        drops: Counter = Counter()
        out = extract_typed_scalars_once(
            ep, lambda _s, _u: response, on_drop=lambda r: drops.update((r,)))
        assert out == []
        return dict(drops)

    # the model legitimately found nothing -- silence, and NOT a defect to report
    assert _run("[]") == {}
    # truncated mid-array: the realistic max_tokens failure
    assert _run('[{"episode": 0, "subject": "user", "attribute": "co') == {"malformed_json": 1}
    # valid JSON, wrong shape
    assert _run('{"episode": 0}') == {"not_a_json_array": 1}
    assert _run("I could not find any scalar claims.") == {"malformed_json": 1}


def test_consolidation_completion_budget_clears_measured_demand():
    """The extractor's completion cap must exceed real measured demand, with headroom.

    The extractor emits every claim it found in ONE JSON array, so this cap bounds CLAIMS PER CALL.
    A cut-off array never closes, so exceeding it does not lose the tail -- it loses the whole
    response (unparseable -> zero rows), and at threshold=1.0 that lost sample then votes `absent`
    against every claim the other samples found.

    Measured on the LME corpus (19 namespaces x k=3, unconstrained 8000 budget): p50 ~330, max 931.
    Demand is stochastic -- one namespace was observed at 761 and 931 on repeat runs of identical
    input at temp 0.7 -- so the cap is sized against the max plus margin, not against the median.
    Acceptance sweep at 2048: 0 truncated / 54 calls, highest completion 877.

    This test pins the floor so the cap cannot be quietly walked back to 512, which lost 3/19
    namespaces outright.
    """
    from menhir.config.settings_model import MemorySettings

    cap = MemorySettings.personal_memory_consolidation_max_tokens
    assert cap >= 1500, (
        f"completion cap {cap} is below measured LME demand (max 931 observed) plus margin; "
        "at 512 three of nineteen namespaces emitted ZERO claims"
    )


def test_extract_stays_pure_without_the_seam():
    """Omitting on_drop must change nothing -- 25 existing call sites rely on the pure contract."""
    import json
    from menhir.services.typed_scalar_perception import extract_typed_scalars_once

    class _Ep:
        def __init__(self, uuid, content):
            self.uuid, self.content = uuid, content

    ep = [_Ep("e1", "[2026-07-23] I have 37 coins.")]
    rows = [{"episode": 0, "subject": "user", "attribute": "coins", "operation": "absolute",
             "value_kind": "count", "value": 37, "stated_span": "I have 37 coins"},
            {"bad": "row"}]
    out = extract_typed_scalars_once(ep, lambda _s, _u: json.dumps(rows))
    assert [(p.attribute, p.normalized_value) for p in out] == [("coins", "37")]


class _StateAssertionSource:
    """Minimal assertion source for a real state rebuild."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def materializable_assertions_for_entity(self, subject_uuid: str, *, namespace=None) -> list[dict]:
        return [r for r in self._rows if r.get("subject_uuid") == subject_uuid]


class _StateViewSink(OpenGate):
    """Minimal View sink: writes always succeed, one pre-existing View per listed slot."""

    def __init__(self, views: list[dict]) -> None:
        self._views = views

    def record_scalar_state(self, **kwargs) -> dict:
        return {"view_key": "vk-new", "uuid": "u-new", "created": True, "superseded": False}

    def list_scalar_state_views(self, *, subject_uuid: str, namespace=None) -> list[dict]:
        return list(self._views)

    def retire_scalar_state(self, *, view_key: str) -> bool:
        return True


def _state_row(**over) -> dict:
    base = dict(
        assertion_id="a?", subject_uuid="ent-coins", subject_display="my coins",
        attribute="owned", scope="", value_kind="count", unit="", operation="absolute",
        value=37, valid_at="2020-01-01T00:00:00+00:00", learned_at="2020-01-01T00:00:00+00:00",
        evidence_tier="user", episode_uuid="ep-1", binding_pending=False,
    )
    base.update(over)
    return base


def test_state_rebuild_audit_carries_assertion_ids_and_no_memory_values(monkeypatch):
    """STATE emit sites identify a slot by assertion_ids only: never its value, text or slot."""
    from menhir.services.scalar_state_service import ScalarStateService

    canary = "CANARY-secret-value"
    rows = [
        _state_row(assertion_id="a-keep", attribute="owned", value=37),
        # an expired slot: the old value is the canary and must never reach the log.
        _state_row(assertion_id="a-old", attribute="seen", value_kind="status", value=canary),
        _state_row(assertion_id="a-end", attribute="seen", value_kind="status", operation="expire",
                   value=canary, valid_at="2022-01-01T00:00:00+00:00",
                   learned_at="2022-01-01T00:00:00+00:00"),
        # a delta with no anchor abstains; a stale View on both retired slots is reconciled away.
        _state_row(assertion_id="a-delta", attribute="tried", operation="delta", value=5),
    ]
    views = [
        {"view_key": "vk-tried", "uuid": "view-tried", "attribute": "tried", "scope": "",
         "value_kind": "count", "unit": "", "ss_value": 5},
        {"view_key": "vk-seen", "attribute": "seen", "scope": "", "value_kind": "status",
         "unit": "", "ss_value": canary},
    ]
    seen: list[dict] = []

    def _rec(event, state, **kwargs):
        seen.append({"event": event, "state": state, "slot": kwargs.get("slot"),
                     "details": kwargs.get("details") or {}})

    monkeypatch.setattr("menhir.infrastructure.consolidation_audit.audit", _rec)
    svc = ScalarStateService(_StateAssertionSource(rows), _StateViewSink(views))
    assert svc.rebuild_scalar_state("ent-coins")["complete"] is True

    # No STATE row carries a slot, a memory value, slot text or any other retired field.
    retired = {"slot", "value", "view_key", "valid_at", "expired_value", "retired_value",
               "winner_sig", "slot_key", "attribute", "scope", "unit"}
    for row in seen:
        assert row["slot"] is None, row
        assert not (set(row["details"]) & retired), row
        assert canary not in str(row["details"]), row
        # the rebuild summary row carries counts only; every per-slot STATE row names its claims.
        if (row["event"], row["state"]) != ("rebuild", "done"):
            assert "assertion_ids" in row["details"], row

    by_event = {(row["event"], row["state"]): row["details"] for row in seen}
    write = by_event[("view_write", "created")]
    assert write == {"assertion_ids": ["a-keep"], "effective_tier": "user", "uuid": "u-new"}
    assert by_event[("fold", "abstain")] == {"reason": "no_anchor", "assertion_ids": ["a-delta"]}
    assert by_event[("fold", "expiry")] == {"assertion_ids": ["a-end", "a-old"]}
    # the matching abstention / expiry names the retired slot, plus the View uuid only when present
    assert by_event[("reconcile_retire", "abstain")] == {
        "assertion_ids": ["a-delta"], "view_uuid": "view-tried"}
    assert by_event[("reconcile_retire", "expiry")] == {"assertion_ids": ["a-end", "a-old"]}


def test_stale_skipped_write_names_every_claim_of_the_slot(monkeypatch):
    """An expiry overtaken by a newer value is in the slot, though the folded state does not use it."""
    from menhir.services.scalar_state_service import ScalarStateService

    rows = [
        _state_row(assertion_id="a-end", operation="expire", valid_at="2021-01-01T00:00:00+00:00"),
        _state_row(assertion_id="a-new", value=40, valid_at="2022-01-01T00:00:00+00:00"),
    ]
    seen: dict[tuple[str, str], dict] = {}
    monkeypatch.setattr(
        "menhir.infrastructure.consolidation_audit.audit",
        lambda event, state, **kw: seen.update({(event, state): kw.get("details") or {}}))
    sink = _StateViewSink([])
    monkeypatch.setattr(
        sink, "record_scalar_state", lambda **kw: {"view_key": "vk", "stale_skipped": True})
    ScalarStateService(_StateAssertionSource(rows), sink).rebuild_scalar_state("ent-coins")
    assert seen[("view_write", "stale_skipped")] == {"assertion_ids": ["a-end", "a-new"]}


class _HistoryViewSink(OpenGate):
    """Minimal history sink: one slot's write fails with the configured message."""

    def __init__(self, fail_attribute: str, message: str) -> None:
        self._fail_attribute = fail_attribute
        self._message = message

    def record_scalar_history(self, **kwargs) -> dict:
        if kwargs.get("attribute") == self._fail_attribute:
            raise RuntimeError(self._message)
        return {"view_key": "vk-history", "uuid": "u-history", "created": True}

    def draw_scalar_history_entries(self, *, view_uuid: str, entries) -> dict:
        return {"history_entries": len(entries)}

    def list_scalar_history_views(self, *, subject_uuid: str, namespace=None) -> list[dict]:
        return []

    def retire_scalar_history(self, *, view_key: str) -> bool:
        return True


def test_history_rebuild_audit_carries_assertion_ids_and_no_memory_text(monkeypatch):
    """HISTORY emit sites identify slots by assertion_ids only: never text, values or slot keys."""
    from menhir.services.scalar_state_service import ScalarStateService

    canary = "canary-lowercase-write-failure"
    rows = [
        _state_row(assertion_id="a-ok", attribute="owned", value=37),
        _state_row(assertion_id="b-written", attribute="owned", value=38,
                   valid_at="2021-01-01T00:00:00+00:00"),
        _state_row(assertion_id="c-fail", attribute="explodes", value=5),
        _state_row(assertion_id="d-abstain-good", attribute="broken", value=7),
        _state_row(assertion_id="e-abstain-bad", attribute="broken", value=8, valid_at=None),
    ]
    seen: list[dict] = []

    def _rec(event, state, **kwargs):
        seen.append({"event": event, "state": state, "slot": kwargs.get("slot"),
                     "details": kwargs.get("details") or {}})

    monkeypatch.setattr("menhir.infrastructure.consolidation_audit.audit", _rec)
    sink = _HistoryViewSink("explodes", f"write failed for {canary}")
    svc = ScalarStateService(_StateAssertionSource(rows), sink)
    result = svc.rebuild_scalar_history("ent-coins")

    assert result["complete"] is False
    assert len(result["failed_slots"]) == 1
    failed = result["failed_slots"][0]
    assert len(failed["slot_key"]) == 5 and canary in failed["error"]

    retired = {"slot", "slot_key", "view_key", "value", "valid_at", "stated_span",
               "attribute", "scope", "unit", "error"}
    for row in seen:
        assert row["slot"] is None, row
        assert not (set(row["details"]) & retired), row
        assert canary not in str(row["details"]).lower(), row

    by_event = {(row["event"], row["state"]): row["details"] for row in seen}
    assert by_event[("history_write", "created")] == {
        "assertion_ids": ["a-ok", "b-written"], "entry_count": 2,
        "payload_entry_count": 2, "omitted_entry_count": 0, "uuid": "u-history"}
    assert by_event[("history_fold", "abstain")] == {
        "reason": "malformed_valid_at",
        "assertion_ids": ["d-abstain-good", "e-abstain-bad"],
        "malformed_assertion_ids": ["e-abstain-bad"]}
    assert by_event[("history_rebuild", "incomplete")] == {
        "written": 1, "retired": 0, "abstained": 1,
        "failed_slots": [{"assertion_ids": ["c-fail"], "error_type": "RuntimeError"}]}


def test_history_abstention_carries_sorted_assertion_ids():
    from menhir.domain.scalar_history import build_history

    rows = [
        _state_row(assertion_id="z-good", attribute="a", valid_at="2020-01-01T00:00:00+00:00"),
        _state_row(assertion_id="c-bad", attribute="a", valid_at=None),
        _state_row(assertion_id="a-bad", attribute="a", valid_at=None),
    ]
    abstention = build_history(rows).abstentions[0]
    assert abstention.assertion_ids == ("a-bad", "c-bad", "z-good")
