"""E2d part 3: relation-said subject binding in ``_resolve_subject`` and the service wiring (offline)."""

from __future__ import annotations

import json
from dataclasses import dataclass

import pytest

from menhir.infrastructure.publish_fence import GateFence
from menhir.services.typed_scalar_perception import (
    TypedScalarDecision,
    TypedScalarPerceptionService,
    TypedScalarProposal,
    advisory_subject_uuid,
    bind_and_persist_typed_scalars,
    repair_pending_bindings,
)
from menhir.services.typed_scalar_rules import _resolve_subject

pytestmark = pytest.mark.unit

_FIXED_NOW = "2026-07-10T12:00:00+00:00"


# --------------------------------------------------------------------------- _resolve_subject

def test_unique_relation_match_binds() -> None:
    seen: list[tuple[str, str]] = []

    def seam(namespace, role):
        seen.append((namespace, role))
        return [{"uuid": "ent-bro", "name": "Brother Name"}]

    uuid, display = _resolve_subject(
        "my brother", [], "ns", None, lookup_relation_entities=seam
    )
    assert (uuid, display) == ("ent-bro", "Brother Name")
    assert seen == [("ns", "brother")]


def test_two_entities_with_brother_abstains() -> None:
    def seam(namespace, role):
        return [{"uuid": "ent-a", "name": "A"}, {"uuid": "ent-b", "name": "B"}]

    assert _resolve_subject("my brother", [], "ns", None, lookup_relation_entities=seam) == (
        None, None
    )


def test_zero_entities_abstains() -> None:
    assert _resolve_subject(
        "my brother", [], "ns", None, lookup_relation_entities=lambda ns, role: []
    ) == (None, None)


def test_no_seam_abstains_exactly_as_before() -> None:
    # No relation seam: a relation subject that matches no entity stays unbound (as it always did).
    assert _resolve_subject("my brother", [], "ns", None) == (None, None)


def test_local_exact_name_match_wins_over_relation_step() -> None:
    called: list[tuple[str, str]] = []

    def seam(namespace, role):
        called.append((namespace, role))
        return [{"uuid": "ent-relation", "name": "Other"}]

    uuid, display = _resolve_subject(
        "my brother",
        [{"uuid": "ent-local", "name": "my brother"}],
        "ns",
        None,
        lookup_namespace_entities=lambda ns, spellings: [],
        lookup_relation_entities=seam,
    )
    assert (uuid, display) == ("ent-local", "my brother")
    assert called == []                       # the relation step was never consulted


def test_namespace_ambiguity_abstains_without_consulting_relation_step() -> None:
    called: list[tuple[str, str]] = []

    def relation(namespace, role):
        called.append((namespace, role))
        return [{"uuid": "ent-relation", "name": "Other"}]

    def namespace_lookup(ns, spellings):
        return [{"uuid": "ent-a", "name": "my brother"}, {"uuid": "ent-b", "name": "My Brother"}]

    assert _resolve_subject(
        "my brother", [], "ns", None,
        lookup_namespace_entities=namespace_lookup, lookup_relation_entities=relation,
    ) == (None, None)
    assert called == []                       # ambiguity in the namespace pass blocks the relation step


def test_relation_seam_raising_abstains() -> None:
    def seam(namespace, role):
        raise RuntimeError("graph down")

    assert _resolve_subject("my brother", [], "ns", None, lookup_relation_entities=seam) == (
        None, None
    )


def test_blank_namespace_abstains_without_calling_seam() -> None:
    called: list[tuple[str, str]] = []
    assert _resolve_subject(
        "my brother", [], None, None,
        lookup_relation_entities=lambda ns, role: called.append((ns, role)) or [{"uuid": "x"}],
    ) == (None, None)
    assert called == []


def test_non_relation_subject_never_calls_relation_seam() -> None:
    called: list[tuple[str, str]] = []
    assert _resolve_subject(
        "Sam", [], "ns", None,
        lookup_relation_entities=lambda ns, role: called.append((ns, role)) or [],
    ) == (None, None)
    assert called == []


def test_blank_uuid_row_abstains() -> None:
    def seam(namespace, role):
        return [{"uuid": "  ", "name": "X"}]

    assert _resolve_subject("my brother", [], "ns", None, lookup_relation_entities=seam) == (
        None, None
    )


# --------------------------------------------------------------------------- bind_and_persist

def _record_sink():
    recorded: list = []

    def record(assertion):
        recorded.append(assertion)
        pending = assertion.subject_uuid.startswith("unbound:")
        return {"assertion_id": f"a{len(recorded)}", "binding_pending": pending,
                "binding_mismatch": False, "created": True}

    record.recorded = recorded
    return record


def _rebuild_sink():
    def rebuild(u, ns=None):
        rebuild.calls.append(u)
        return {"subject_uuid": u, "written": 1}

    rebuild.calls = []
    return rebuild


def _prop(**over) -> TypedScalarProposal:
    base = dict(
        subject_text="my brother", attribute="age", scope="", value_kind="count",
        unit="", operation="absolute", value=30, stated_span="my brother is 30",
        episode_uuid="ep-1", span_start=0, span_end=15, when="2026-07-01T00:00:00+00:00",
    )
    base.update(over)
    return TypedScalarProposal(**base)


def _decision(p: TypedScalarProposal) -> TypedScalarDecision:
    return TypedScalarDecision(
        source_key=p.source_key, committed=True, reason="unanimous", veto="commit",
        agreement=1.0, k=1, distribution={}, proposal=p,
    )


def test_bind_and_persist_binds_relation_subject() -> None:
    rec, reb = _record_sink(), _rebuild_sink()
    out = bind_and_persist_typed_scalars(
        [_decision(_prop())],
        linked_entities_for_episode=lambda e: [],
        record_assertion=rec, rebuild_scalar_state=reb, now=lambda: _FIXED_NOW,
        namespace="ns",
        lookup_relation_entities=lambda ns, role: [{"uuid": "ent-bro", "name": "Bro"}],
    )
    assert out["bound"] == 1 and reb.calls == ["ent-bro"]
    assert rec.recorded[0].subject_uuid == "ent-bro"
    assert rec.recorded[0].subject_display == "Bro"


def test_bind_and_persist_relation_ambiguity_is_advisory() -> None:
    rec, reb = _record_sink(), _rebuild_sink()
    d = _decision(_prop())
    out = bind_and_persist_typed_scalars(
        [d], linked_entities_for_episode=lambda e: [],
        record_assertion=rec, rebuild_scalar_state=reb, now=lambda: _FIXED_NOW, namespace="ns",
        lookup_relation_entities=lambda ns, role: [{"uuid": "a"}, {"uuid": "b"}],
    )
    assert out["bound"] == 0 and out["advisory"] == 1 and reb.calls == []
    assert rec.recorded[0].subject_uuid == advisory_subject_uuid(d.source_key)


def test_bind_and_persist_without_seam_abstains() -> None:
    rec, reb = _record_sink(), _rebuild_sink()
    out = bind_and_persist_typed_scalars(
        [_decision(_prop())], linked_entities_for_episode=lambda e: [],
        record_assertion=rec, rebuild_scalar_state=reb, now=lambda: _FIXED_NOW, namespace="ns",
    )
    assert out["bound"] == 0 and out["advisory"] == 1


def test_repair_binds_relation_subject() -> None:
    rec, reb = _record_sink(), _rebuild_sink()
    row = dict(
        assertion_id="a-sk-1", source_key="sk-1", subject_uuid="unbound:sk-1",
        subject_display="my brother", binding_pending=True, projection_pending=False,
        attribute="age", scope="", value_kind="count", unit="", operation="absolute", value=30,
        stated_span="my brother is 30", episode_uuid="ep-1", span_start=0, span_end=15,
        claim_ordinal=0, valid_at="2026-07-01T00:00:00+00:00",
        learned_at="2026-07-01T00:00:00+00:00", time_basis="explicit", perceiver_version="v1",
        namespace="tenant-a",
    )
    out = repair_pending_bindings(
        [row], linked_entities_for_episode=lambda e: [], record_assertion=rec,
        rebuild_scalar_state=reb,
        lookup_relation_entities=lambda ns, role: [{"uuid": "ent-bro", "name": "Bro"}],
    )
    assert out["repaired"] == 1 and reb.calls == ["ent-bro"]
    assert rec.recorded[0].subject_uuid == "ent-bro"


# --------------------------------------------------------------------------- service wiring

@dataclass
class _Ep:
    uuid: str
    content: str


def _llm(rows):
    return lambda system, user: json.dumps(rows)


class _FakeService:
    def rebuild_scalar_state(self, subject_uuid, *, namespace=None, as_of=None):
        return {"subject_uuid": subject_uuid, "written": 1}


class _Adapter:
    """Adapter with the relation seam, recording whether it was consulted."""

    def __init__(self):
        self.called = 0

    def activate_scalar_state(self):
        return {"queries_executed": 1}

    def scalar_state_schema_ready(self):
        return True

    def ensure_self_entity(self, namespace):
        return f"self-{namespace or 'default'}"

    def fetch_linked_entities_for_episode(self, episode_uuid):
        return []

    def read_gate_fence(self, namespace):
        return GateFence(epoch=0)

    def record_typed_assertion(self, assertion, *, read_epoch):
        return {"assertion_id": "a1", "binding_pending": False, "created": True}

    def mark_projection_complete(self, assertion_ids):
        return len(assertion_ids)

    def find_entities_by_relation_said_seam(self, namespace, role):
        self.called += 1
        return [{"uuid": "ent-bro", "name": "Bro"}]


def _row():
    return {
        "episode": 0, "subject": "my brother", "attribute": "age", "scope": "",
        "value_kind": "count", "unit": "", "operation": "absolute", "value": 30,
        "when": "2026-07-01", "stated_span": "my brother is 30",
    }


def _run_service(monkeypatch, mode: str) -> _Adapter:
    adapter = _Adapter()
    service = TypedScalarPerceptionService(adapter, _FakeService())
    monkeypatch.setenv("MENHIR_SUBJECT_RELATION_BINDING", mode)
    service.perceive_and_persist(
        [_Ep(uuid="ep-1", content="my brother is 30")], _llm([_row()]), k=1, namespace="ns", read_epoch=0
    )
    return adapter


def test_service_flag_on_passes_seam(monkeypatch) -> None:
    adapter = _run_service(monkeypatch, "on")
    assert adapter.called == 1


def test_service_flag_off_does_not_pass_seam(monkeypatch) -> None:
    adapter = _run_service(monkeypatch, "off")
    assert adapter.called == 0
