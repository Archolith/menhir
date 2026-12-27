"""The consolidation and recall audit trails must never persist memory text, values or slots.

Rows are written through the REAL emit sites into a real temp sqlite store, then EVERY column of
every lifecycle_events row is searched for canaries planted in attribute, scope, unit, value, when
and an exception message. A separate AST check pins every emit site to details keys that
audit_details allows, with no slot= keyword anywhere.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from menhir.infrastructure import audit_details
from menhir.infrastructure import consolidation_audit as A
from menhir.infrastructure.audit_trail import RECALL
from menhir.infrastructure.telemetry import record_lifecycle_event
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService
from tests._erasure_fence_fakes import OpenGate

CANARY_ATTR = "canaryattr942"
CANARY_SCOPE = "canaryscope942"
CANARY_UNIT = "canaryunit942"
CANARY_VALUE = "canaryvalue942"
CANARY_WHEN = "canarywhen942"
CANARY_ERROR = "canaryerror942"
CANARY_RELATED = "canaryrelated942"
CANARY_VIEWKEY = "canaryviewkey942"
CANARY_NUMBER = 942942942
CANARY_DATE = "1942-09-04"
CANARIES = (
    CANARY_ATTR, CANARY_SCOPE, CANARY_UNIT, CANARY_VALUE, CANARY_WHEN, CANARY_ERROR,
    CANARY_RELATED, CANARY_VIEWKEY, str(CANARY_NUMBER)[:6], CANARY_DATE,
)


@pytest.fixture(autouse=True)
def _restore_toggle():
    before, before_pass = A.is_enabled(), A.current_pass_id()
    try:
        yield
    finally:
        A.set_enabled(before)
        A._current_pass.set(before_pass)


class _StateAssertionSource:
    """Minimal assertion source for a real state/history rebuild."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def materializable_assertions_for_entity(
        self, subject_uuid: str, *, namespace=None
    ) -> list[dict]:
        return [r for r in self._rows if r.get("subject_uuid") == subject_uuid]


class _StateViewSink(OpenGate):
    """Minimal View sink: writes always succeed, one pre-existing View per listed slot."""

    def __init__(self, views: list[dict]) -> None:
        self._views = views

    def record_scalar_state(self, **kwargs) -> dict:
        return {"view_key": f"{CANARY_VIEWKEY}-state-new", "uuid": "u-new",
                "created": True, "superseded": False}

    def list_scalar_state_views(self, *, subject_uuid: str, namespace=None) -> list[dict]:
        return list(self._views)

    def retire_scalar_state(self, *, view_key: str) -> bool:
        return True


class _HistorySink(OpenGate):
    """Minimal history sink: optional configured write failure and pre-existing Views."""

    def __init__(
        self, *, fail_attribute: str | None = None, message: str = "", views: list[dict] | None = None
    ) -> None:
        self._fail_attribute = fail_attribute
        self._message = message
        self._views = list(views or [])

    def record_scalar_history(self, **kwargs) -> dict:
        if self._fail_attribute is not None and kwargs.get("attribute") == self._fail_attribute:
            raise RuntimeError(self._message)
        return {"view_key": f"{CANARY_VIEWKEY}-history", "uuid": "u-history", "created": True}

    def draw_scalar_history_entries(self, *, view_uuid: str, entries) -> dict:
        return {"history_entries": len(entries)}

    def list_scalar_history_views(self, *, subject_uuid: str, namespace=None) -> list[dict]:
        return list(self._views)

    def retire_scalar_history(self, *, view_key: str) -> bool:
        return True


def _state_row(**over) -> dict:
    base = dict(
        assertion_id="a?",
        subject_uuid="ent-coins",
        subject_display="my coins",
        attribute="owned",
        scope="",
        value_kind="count",
        unit="",
        operation="absolute",
        value=37,
        valid_at="2020-01-01T00:00:00+00:00",
        learned_at="2020-01-01T00:00:00+00:00",
        evidence_tier="user",
        episode_uuid="ep-1",
        binding_pending=False,
    )
    base.update(over)
    return base


def _proposal():
    from menhir.services.typed_scalar_perception import TypedScalarProposal

    return TypedScalarProposal(
        subject_text="user",
        attribute=CANARY_ATTR,
        scope=CANARY_SCOPE,
        value_kind="status",
        unit=CANARY_UNIT,
        operation="absolute",
        value=CANARY_VALUE,
        stated_span="canary span",
        episode_uuid="ep-1",
        span_start=0,
        span_end=11,
        when=CANARY_WHEN,
    )


def _commit_decision(proposal):
    from menhir.services.typed_scalar_perception import TypedScalarDecision

    label = "\x1f".join(
        ("user", CANARY_ATTR, CANARY_SCOPE, "status", CANARY_UNIT, CANARY_VALUE, CANARY_WHEN)
    )
    return TypedScalarDecision(
        source_key="ep-1:0:11:0",
        committed=True,
        reason="",
        veto=None,
        agreement=1.0,
        k=1,
        distribution={label: 2, "other-label": 1},
        proposal=proposal,
    )


def _emit_extract(monkeypatch) -> None:
    from menhir.services import typed_scalar_service as service_module

    proposal = _proposal()
    monkeypatch.setattr(
        service_module, "extract_typed_scalars_once", lambda *args, **kwargs: [proposal]
    )
    monkeypatch.setattr(service_module, "gate_typed_scalars", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        service_module, "bind_and_persist_typed_scalars", lambda *args, **kwargs: {"bound": 0}
    )
    service = service_module.TypedScalarPerceptionService.__new__(
        service_module.TypedScalarPerceptionService
    )
    monkeypatch.setattr(type(service), "ensure_activated", lambda self: None)
    monkeypatch.setattr(type(service), "_make_self_seam", lambda self: (lambda _ns: None))
    service._adapter = MagicMock()
    service._service = MagicMock()
    service._perceiver_version = "test"
    service._embed = None
    service._embed_version = None
    service._scalar_history_enabled = False
    service.perceive_and_persist(
        [SimpleNamespace(uuid="ep-1", content="canary")],
        lambda *_args: "[]",
        k=2,
        namespace="ns-audit",
        read_epoch=0,
    )


def _emit_gate_and_perceive(record_assertion) -> None:
    from menhir.services.typed_scalar_perception import bind_and_persist_typed_scalars

    proposal = _proposal()
    bind_and_persist_typed_scalars(
        [_commit_decision(proposal)],
        linked_entities_for_episode=lambda _u: [],
        record_assertion=record_assertion,
        rebuild_scalar_state=lambda _u: {"complete": True},
        namespace="ns-audit",
    )


def _emit_state_rebuild() -> None:
    from menhir.services.scalar_state_service import ScalarStateService

    seen_slot = CANARY_ATTR + "_seen"
    tried_slot = CANARY_ATTR + "_tried"
    rows = [
        _state_row(
            assertion_id="a-keep",
            attribute=CANARY_ATTR,
            scope=CANARY_SCOPE,
            value_kind="status",
            unit=CANARY_UNIT,
            value=CANARY_VALUE,
        ),
        _state_row(
            assertion_id="a-old",
            attribute=seen_slot,
            scope=CANARY_SCOPE,
            value_kind="status",
            unit=CANARY_UNIT,
            value=f"{CANARY_VALUE}-old",
            valid_at=f"{CANARY_DATE}T00:00:00+00:00",
            learned_at=f"{CANARY_DATE}T00:00:00+00:00",
        ),
        _state_row(
            assertion_id="a-end",
            attribute=seen_slot,
            scope=CANARY_SCOPE,
            value_kind="status",
            operation="expire",
            unit=CANARY_UNIT,
            value=f"{CANARY_VALUE}-end",
            valid_at=f"{CANARY_DATE}T02:00:00+00:00",
            learned_at=f"{CANARY_DATE}T02:00:00+00:00",
        ),
        _state_row(
            assertion_id="a-delta",
            attribute=tried_slot,
            scope=CANARY_SCOPE,
            operation="delta",
            unit=CANARY_UNIT,
            value=CANARY_NUMBER,
            valid_at=f"{CANARY_DATE}T03:00:00+00:00",
            learned_at=f"{CANARY_DATE}T03:00:00+00:00",
        ),
    ]
    views = [
        {"view_key": f"{CANARY_VIEWKEY}-tried", "uuid": "view-tried", "attribute": tried_slot,
         "scope": CANARY_SCOPE, "value_kind": "count", "unit": CANARY_UNIT,
         "ss_value": CANARY_NUMBER},
        {"view_key": f"{CANARY_VIEWKEY}-seen", "uuid": "view-seen", "attribute": seen_slot,
         "scope": CANARY_SCOPE, "value_kind": "status", "unit": CANARY_UNIT,
         "ss_value": CANARY_VALUE},
    ]
    svc = ScalarStateService(_StateAssertionSource(rows), _StateViewSink(views))
    assert svc.rebuild_scalar_state("ent-coins")["complete"] is True


def _emit_history_rebuild() -> None:
    from menhir.services.scalar_state_service import ScalarStateService

    owned_slot = CANARY_ATTR + "_owned"
    explodes_slot = CANARY_ATTR + "_explodes"
    broken_slot = CANARY_ATTR + "_broken"
    rows = [
        _state_row(assertion_id="h-ok", attribute=owned_slot, scope=CANARY_SCOPE,
                   unit=CANARY_UNIT, value=CANARY_NUMBER,
                   valid_at=f"{CANARY_DATE}T00:00:00+00:00",
                   learned_at=f"{CANARY_DATE}T00:00:00+00:00"),
        _state_row(
            assertion_id="h-written", attribute=owned_slot, scope=CANARY_SCOPE,
            unit=CANARY_UNIT, value=CANARY_NUMBER + 1,
            valid_at=f"{CANARY_DATE}T01:00:00+00:00",
            learned_at=f"{CANARY_DATE}T01:00:00+00:00",
        ),
        _state_row(assertion_id="h-fail", attribute=explodes_slot, scope=CANARY_SCOPE,
                   unit=CANARY_UNIT, value=CANARY_NUMBER + 2,
                   valid_at=f"{CANARY_DATE}T02:00:00+00:00",
                   learned_at=f"{CANARY_DATE}T02:00:00+00:00"),
        _state_row(assertion_id="h-abstain-good", attribute=broken_slot, scope=CANARY_SCOPE,
                   unit=CANARY_UNIT, value=CANARY_NUMBER + 3,
                   valid_at=f"{CANARY_DATE}T03:00:00+00:00",
                   learned_at=f"{CANARY_DATE}T03:00:00+00:00"),
        _state_row(assertion_id="h-abstain-bad", attribute=broken_slot, scope=CANARY_SCOPE,
                   unit=CANARY_UNIT, value=CANARY_NUMBER + 4, valid_at=CANARY_WHEN),
    ]
    sink = _HistorySink(fail_attribute=explodes_slot, message=f"write failed for {CANARY_ERROR}")
    svc = ScalarStateService(_StateAssertionSource(rows), sink)
    result = svc.rebuild_scalar_history("ent-coins")
    assert result["complete"] is False
    assert CANARY_ERROR in result["failed_slots"][0]["error"]

    retire_rows = [_state_row(assertion_id="r-good", attribute=owned_slot, scope=CANARY_SCOPE,
                              unit=CANARY_UNIT, value=CANARY_NUMBER,
                              valid_at=f"{CANARY_DATE}T00:00:00+00:00",
                              learned_at=f"{CANARY_DATE}T00:00:00+00:00")]
    retire_sink = _HistorySink(
        views=[{"view_key": f"{CANARY_VIEWKEY}-gone", "uuid": "view-gone",
                "attribute": CANARY_ATTR + "_gone", "scope": CANARY_SCOPE,
                "value_kind": "count", "unit": CANARY_UNIT, "ss_value": CANARY_NUMBER}]
    )
    retire_svc = ScalarStateService(_StateAssertionSource(retire_rows), retire_sink)
    retired = retire_svc.rebuild_scalar_history("ent-coins")
    assert retired["complete"] is True
    assert retired["retired"] == 1


def _emit_bind_repair() -> None:
    """Drive the pending-binding repair emit site with canary-bearing row fields."""
    from menhir.services.typed_scalar_persistence import repair_pending_bindings

    row = {
        "assertion_id": "bind-repair-1",
        "source_key": "ep-1:0:11:0",
        "subject_uuid": "ent-coins",
        "subject_display": CANARY_VALUE,
        "attribute": CANARY_ATTR,
        "scope": CANARY_SCOPE,
        "value_kind": "count",
        "unit": CANARY_UNIT,
        "operation": "absolute",
        "value": CANARY_NUMBER,
        "stated_span": f"I own {CANARY_NUMBER} rare coins",
        "episode_uuid": "ep-1",
        "valid_at": f"{CANARY_DATE}T00:00:00+00:00",
        "learned_at": f"{CANARY_DATE}T00:00:00+00:00",
        "namespace": "ns-audit",
        "binding_pending": False,
        "projection_pending": True,
    }
    result = repair_pending_bindings(
        [row],
        linked_entities_for_episode=lambda _episode: [],
        record_assertion=lambda _assertion: {},
        rebuild_scalar_state=lambda _subject, _namespace: {"complete": True},
    )
    assert result["rebuilt"] == 1


def _stored_rows(store: McpTelemetryStore) -> list[dict]:
    """Persisted rows, after draining writes offloaded off the event loop.

    The recall emit sites run inside `asyncio.run`, so the store queues them for the telemetry
    writer thread instead of writing inline; this raw sqlite read bypasses the store's own
    reading seam (which drains), so drain first or the rows are simply not there yet.
    """
    TELEMETRY_WRITER.drain(5.0)
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute("SELECT * FROM lifecycle_events")]


def _assert_no_canary(rows: list[dict]) -> None:
    for row in rows:
        text = " ".join(str(value) for value in row.values()).lower()
        for canary in CANARIES:
            assert canary not in text, (canary, row)


def test_consolidation_audit_rows_never_contain_memory_text(
    monkeypatch, tmp_path: Path
) -> None:
    store = McpTelemetryStore(tmp_path / "audit.db")
    monkeypatch.setattr(
        "menhir.infrastructure.consolidation_audit.record_lifecycle_event",
        functools.partial(record_lifecycle_event, store=store),
    )
    A.set_enabled(True)
    # Inside a pass the rows are stored as written; outside one, telemetry redaction would
    # hide a leak from this scan.
    A.begin_pass("pass-942")

    _emit_extract(monkeypatch)
    _emit_gate_and_perceive(
        lambda _assertion: {
            "assertion_id": "assert-1",
            "binding_pending": False,
            "binding_mismatch": False,
        }
    )
    _emit_state_rebuild()
    _emit_history_rebuild()
    _emit_bind_repair()

    def _count(event: str) -> int:
        return sum(1 for row in _stored_rows(store) if row["event"] == event)

    # A late extract/gate write after the source episode is erased: the erasure refusal result.
    # It must leave its OWN rows, not hide behind the pre-erase pass's rows.
    extract_before, gate_before = _count("extract"), _count("gate")
    _emit_extract(monkeypatch)
    _emit_gate_and_perceive(
        lambda _assertion: {
            "assertion_id": "",
            "binding_pending": False,
            "binding_mismatch": False,
        }
    )
    assert _count("extract") > extract_before
    assert _count("gate") > gate_before

    rows = _stored_rows(store)
    assert rows
    event_names = {row["event"] for row in rows}
    for expected in (
        "extract", "gate", "perceive", "fold", "view_write", "reconcile_retire",
        "history_write", "history_fold", "history_reconcile_retire", "history_rebuild",
        "bind_repair",
    ):
        assert expected in event_names, expected
    # D2: the slot's assertion ids are stored readable on pass rows.
    assert any("a-keep" in row["details_json"] for row in rows)
    pairs = {(row["event"], row["status"]) for row in rows}
    assert ("fold", "abstain") in pairs
    assert ("fold", "expiry") in pairs
    assert ("view_write", "created") in pairs
    assert ("reconcile_retire", "abstain") in pairs
    assert ("reconcile_retire", "expiry") in pairs
    assert ("history_reconcile_retire", "vanished") in pairs
    _assert_no_canary(rows)


# ---------------------------------------------------------------------------
# Recall channel: the authority/observation lane annotations and the frontier
# suppression decisions must hold ids and counts only, never slot text/values.
# ---------------------------------------------------------------------------


@pytest.fixture
def recall_store(monkeypatch, tmp_path: Path) -> McpTelemetryStore:
    """Real RECALL channel writes into a real temp sqlite store."""
    store = McpTelemetryStore(tmp_path / "audit.db")
    monkeypatch.setattr(
        "menhir.infrastructure.audit_trail.record_lifecycle_event",
        functools.partial(record_lifecycle_event, store=store),
    )
    before = RECALL.is_enabled()
    RECALL.set_enabled(True)
    try:
        yield store
    finally:
        RECALL.set_enabled(before)


def _recent_days(days: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.strftime("%Y-%m-%dT00:00:00+00:00")


def _recall_service(stub_graphiti_client, stub_memory_graph_adapter) -> RecallService:
    stub_graphiti_client.search_scored_results = []
    stub_memory_graph_adapter.candidate_metadata = []
    return RecallService(
        graphiti_client=stub_graphiti_client,
        graph_adapter=stub_memory_graph_adapter,
        scoring_service=ScoringService(),
        scalar_view_authority_enabled=True,
    )


def _recall_observation(**over) -> dict:
    hit = {
        "assertion_id": "obs-aid-1", "stated_span": "I own 20 rare coins", "cosine": 0.99,
        "subject_uuid": "ent-coins", "subject_display": "user",
        "attribute": CANARY_ATTR, "scope": CANARY_SCOPE, "value_kind": "count",
        "unit": CANARY_UNIT, "namespace": "proj", "evidence_tier": "agent",
        "operation": "absolute", "value": CANARY_VALUE, "valid_at": _recent_days(4),
    }
    hit.update(over)
    return hit


def _stale_related_row() -> dict:
    """A newer related slot whose ATTRIBUTE NAME is a canary: only the count may be stored."""
    return {
        "assertion_id": "stale-aid-1", "subject_uuid": "ent-coins", "subject_display": "user",
        "attribute": f"{CANARY_ATTR}_{CANARY_RELATED}", "scope": CANARY_SCOPE,
        "value_kind": "count", "unit": CANARY_UNIT, "value": CANARY_VALUE,
        "operation": "absolute", "evidence_tier": "user", "stated_span": "I own 21 rare coins",
        "episode_uuid": "ep-current", "valid_at": _recent_days(2),
    }


def _emit_recall_as_of(stub_graphiti_client, stub_memory_graph_adapter) -> None:
    from menhir.domain.scalar_state_fold import FoldResult, FoldedScalarState

    stub_memory_graph_adapter.search_assertion_embeddings = (
        lambda vec, *, limit, namespaces: [_recall_observation()])
    state = FoldedScalarState(
        subject_uuid="ent-coins", subject_display="user", attribute=CANARY_ATTR,
        scope=CANARY_SCOPE, value_kind="count", unit=CANARY_UNIT, value=CANARY_VALUE,
        valid_at=_recent_days(3), contributor_ids=["a-old"], effective_tier="agent",
        episode_uuids=[], anchor_value=CANARY_VALUE,
    )
    stub_memory_graph_adapter.scalar_state_service = lambda: SimpleNamespace(
        fold_entity=lambda subject_uuid, *, namespace, as_of: FoldResult(states=[state]))
    stub_memory_graph_adapter.assertions_have_user_foundation = (
        lambda *, assertion_ids, namespace: True)
    stub_memory_graph_adapter.newer_subject_assertions = lambda **kwargs: [_stale_related_row()]
    svc = _recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    asyncio.run(svc.recall(
        f"how many rare coins did I own as of {_recent_days(1)[:10]}", namespace="proj"))


def _emit_recall_expiry(stub_graphiti_client, stub_memory_graph_adapter) -> None:
    from menhir.domain.scalar_state_fold import Expiry

    stub_memory_graph_adapter.search_assertion_embeddings = (
        lambda vec, *, limit, namespaces: [_recall_observation()])
    stub_memory_graph_adapter.fetch_current_scalar_view_for_slot = lambda **kw: None
    expiry = Expiry(
        slot_key=("ent-coins", CANARY_ATTR, CANARY_SCOPE, "count", CANARY_UNIT),
        subject_uuid="ent-coins", subject_display="user", valid_at=_recent_days(3),
        expired_value=CANARY_VALUE, contributor_ids=["exp-aid"], episode_uuids=[])
    stub_memory_graph_adapter.scalar_state_service = lambda: SimpleNamespace(
        current_authority=lambda subj, *, namespace, as_of: {},
        current_expiries=lambda subj, *, namespace, as_of: {
            (CANARY_ATTR, CANARY_SCOPE, "count", CANARY_UNIT): expiry})
    stub_memory_graph_adapter.assertions_have_user_foundation = (
        lambda *, assertion_ids, namespace: True)
    stub_memory_graph_adapter.newer_subject_assertions = lambda **kwargs: [_stale_related_row()]
    svc = _recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    asyncio.run(svc.recall("how many rare coins now", namespace="proj"))


def _emit_recall_current(
    stub_graphiti_client, stub_memory_graph_adapter, *, view_valid_at: str
) -> None:
    stub_memory_graph_adapter.search_assertion_embeddings = (
        lambda vec, *, limit, namespaces: [_recall_observation()])
    stub_memory_graph_adapter.fetch_current_scalar_view_for_slot = lambda **kw: {
        "uuid": "view-owned-current", "value": CANARY_VALUE, "view_key": CANARY_VIEWKEY,
        "name": "user's owned: 37. current owned = 37.", "attribute": CANARY_ATTR,
        "subject_uuid": "ent-coins", "namespace": "proj", "scope": CANARY_SCOPE,
        "value_kind": "count", "unit": CANARY_UNIT, "valid_at": view_valid_at,
        "recall_eligible": True,
    }
    stub_memory_graph_adapter.scalar_state_service = lambda: SimpleNamespace(
        current_authority=lambda subj, *, namespace, as_of: {
            (CANARY_ATTR, CANARY_SCOPE, "count", CANARY_UNIT): "user"},
        current_expiries=lambda subj, *, namespace, as_of: {})
    stub_memory_graph_adapter.newer_subject_assertions = lambda **kwargs: [_stale_related_row()]
    svc = _recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    asyncio.run(svc.recall("how many rare coins now", namespace="proj"))


def test_recall_authority_and_observation_lane_audit_rows_never_contain_memory_text(
    recall_store, stub_graphiti_client, stub_memory_graph_adapter
) -> None:
    _emit_recall_as_of(stub_graphiti_client, stub_memory_graph_adapter)
    _emit_recall_expiry(stub_graphiti_client, stub_memory_graph_adapter)
    _emit_recall_current(
        stub_graphiti_client, stub_memory_graph_adapter, view_valid_at=_recent_days(3))
    # A malformed View valid_at (the `when` canary) must not reach the row either.
    _emit_recall_current(
        stub_graphiti_client, stub_memory_graph_adapter, view_valid_at=CANARY_WHEN)

    rows = _stored_rows(recall_store)
    assert rows
    assert {row["phase"] for row in rows} == {RECALL.component}
    event_names = {row["event"] for row in rows}
    assert "authority_annotation" in event_names
    assert "observation_lane" in event_names
    assert ("observation_lane", "surfaced") in {(row["event"], row["status"]) for row in rows}
    annotations = [
        json.loads(row["details_json"]) for row in rows if row["event"] == "authority_annotation"
    ]
    assert {a["kind"] for a in annotations} == {"as_of", "expiry", "current"}
    counted = [
        a for a in annotations
        if isinstance(a.get("related_stale_count"), int) and a["related_stale_count"] >= 1
    ]
    assert len(counted) >= 3, annotations
    _assert_no_canary(rows)


def test_recall_observation_lane_rollback_audit_row_never_contains_error_text(
    recall_store, stub_graphiti_client, stub_memory_graph_adapter
) -> None:
    stub_memory_graph_adapter.search_assertion_embeddings = (
        lambda vec, *, limit, namespaces: [_recall_observation()])

    def _explode(**_kwargs):
        raise RuntimeError(f"authority read failed: {CANARY_ERROR}")

    stub_memory_graph_adapter.fetch_current_scalar_view_for_slot = _explode
    stub_memory_graph_adapter.scalar_state_service = lambda: SimpleNamespace(
        current_authority=lambda subj, *, namespace, as_of: {},
        current_expiries=lambda subj, *, namespace, as_of: {})
    svc = _recall_service(stub_graphiti_client, stub_memory_graph_adapter)
    asyncio.run(svc.recall("how many rare coins now", namespace="proj"))

    rows = _stored_rows(recall_store)
    rolled = [
        row for row in rows
        if (row["event"], row["status"]) == ("observation_lane", "rolled_back")
    ]
    assert rolled, rows
    details = json.loads(rolled[0]["details_json"])
    assert details["error_type"] == "RuntimeError"
    assert details["stage"] == "authority"
    _assert_no_canary(rows)


def test_recall_suppression_audit_rows_never_contain_slot_text(recall_store) -> None:
    from menhir.domain.self_identity import self_uuid_for_namespace
    from menhir.services.recall_support_frontier import RecallFrontierMixin

    ns = "team"
    row = {
        "candidate_uuid": "m", "subject_uuid": self_uuid_for_namespace(ns),
        "subject_display": "user", "attribute": CANARY_ATTR, "scope": CANARY_SCOPE,
        "value_kind": "measurement", "unit": CANARY_UNIT,
        "view_value": str(CANARY_NUMBER), "stale_value": str(CANARY_NUMBER + 1),
        "stale_span": f"I weigh {CANARY_NUMBER + 1} {CANARY_VALUE} kg",
        "view_key": CANARY_VIEWKEY, "evidence_tier": "user",
        "view_current": True, "is_sole_current": True,
        "view_valid_at": f"{CANARY_DATE}T12:00:00Z",
        "stale_valid_at": f"{CANARY_DATE}T06:00:00Z",
    }
    backend = SimpleNamespace(suppressible_provenance=lambda **_: [row])
    service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=backend))
    candidates = [
        {"uuid": "m", "name": "weight",
         "content": f"user weighs {CANARY_NUMBER + 1} {CANARY_VALUE} kg"}
    ]

    asyncio.run(RecallFrontierMixin._plan_view_authority_suppression(
        service, "What is my weight now?", ns, candidates))

    rows = _stored_rows(recall_store)
    assert rows
    event_names = {row["event"] for row in rows}
    for expected in ("intent", "provenance", "gate", "result"):
        assert expected in event_names, expected
    assert {row["phase"] for row in rows} == {RECALL.component}
    _assert_no_canary(rows)


def _audit_aliases(tree: ast.AST) -> set[str]:
    aliases = {"_audit", "_authority_audit"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module not in (
            "menhir.infrastructure",
            "menhir.infrastructure.consolidation_audit",
            "menhir.infrastructure.audit_trail",
        ):
            continue
        for alias in node.names:
            if alias.name in ("consolidation_audit", "RECALL"):
                aliases.add(alias.asname or alias.name)
    return aliases


def _event_label(call: ast.Call) -> str:
    if call.args:
        first = call.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
        return ast.unparse(first)
    return "<missing>"


def _pass_result_keys() -> set[str]:
    return {
        # pass_details (pass/start)
        "source", "k", "namespaces", "scalar_state", "scalar_perceiver_version",
        "scalar_threshold", "counting", "counting_perceiver_version",
        # result scalars (pass/complete)
        "llm_calls", "scalar_llm_calls",
        "scalar_repair_refused", "scalar_namespaces_dirty", "scalar_namespaces_processed",
        "scalar_namespaces_failed", "scalar_namespaces_erase_refused", "scalar_rebuilds_failed",
        "scalar_batches", "scalar_states_written", "scalar_advisory", "scalar_evidence_rows",
        "scalar_decisions", "scalar_assertions_committed", "scalar_assertions_persisted",
        "scalar_binding_mismatched", "scalar_views_rebuilt", "scalar_counters_retired",
        "scalar_prior_version_carried", "scalar_prior_version_retired", "scalar_repaired",
        "scalar_repair_pending", "scalar_delete_repaired", "scalar_delete_repair_failed",
        "scalar_due_claimed", "scalar_recon_repaired", "scalar_orphans_repaired",
        "scalar_orphans_unresolved",
        "counting_namespaces_dirty", "counting_namespaces_processed", "counting_namespaces_failed",
        "counting_namespaces_busy", "counting_namespaces_fenced",
        "counting_namespaces_erase_refused", "counting_rebuilds_failed", "counting_batches",
        "counting_occurrences_stored", "counting_evidence_rows", "counting_advisory",
        "counting_llm_calls", "counting_reversion_carried", "counting_decided_counted",
        "counting_decided_uncertain", "counting_decided_repeat", "counting_decided_same_event",
        "counting_decided_swapped", "counting_decided_deferred", "counting_gate_dropped",
        "counting_sweep_namespaces", "counting_sweep_subjects_rebuilt", "counting_sweep_failed",
        "counting_sweep_refused",
    }


def _non_literal_allow_table() -> dict[tuple[str, str], set[str]]:
    return {
        ("services/scheduler_tasks_consolidate.py", "pass"): _pass_result_keys(),
        ("services/scalar_state_service_rebuild.py", "view_write"): {
            "assertion_ids", "view_uuid",
        },
        ("services/scalar_state_service_rebuild.py", "reconcile_retire"): {
            "assertion_ids", "view_uuid",
        },
        ("services/scalar_state_service_rebuild.py", "history_reconcile_retire"): {
            "assertion_ids", "view_uuid",
        },
        ("services/scalar_state_service_repair.py", "audit_name"): {
            "absorbed_uuid", "merge_op_id", "retired_absorbed", "retired_history",
            "rebound", "history_errored", "split_op_id",
        },
    }


def test_audit_emit_sites_are_slot_free_and_use_allowlisted_details() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "menhir"
    rules = audit_details._RULES
    allow_table = _non_literal_allow_table()
    for keys in allow_table.values():
        assert keys <= set(rules)

    sites = 0
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = _audit_aliases(tree)
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr == "audit"
                and isinstance(func.value, ast.Name)
                and func.value.id in aliases
            ):
                continue
            sites += 1
            assert not any(kw.arg == "slot" for kw in node.keywords), (
                f"slot= keyword at {rel}:{node.lineno}"
            )
            details = next((kw for kw in node.keywords if kw.arg == "details"), None)
            if details is None:
                continue
            event = _event_label(node)
            if isinstance(details.value, ast.Dict):
                for key in details.value.keys:
                    assert key is not None, f"** unpacking at {rel}:{node.lineno}"
                    assert isinstance(key, ast.Constant) and isinstance(key.value, str), (
                        f"non-string-constant key at {rel}:{node.lineno}"
                    )
                    assert key.value in rules, (
                        f"details key {key.value!r} at {rel}:{node.lineno} not in _RULES"
                    )
            else:
                allowed = allow_table.get((rel, event))
                assert allowed is not None, (
                    f"non-literal details at {rel}:{node.lineno} event={event!r} "
                    "missing from the allow table"
                )
                assert allowed <= set(rules), (
                    f"allow table keys for {rel} {event!r} not in _RULES"
                )
    assert sites >= 25, f"expected at least 25 emit sites, found {sites}"


def _audit_call_receivers(tree: ast.AST) -> list[str]:
    return [
        ast.unparse(node.func.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "audit"
    ]


def test_recall_emit_receivers_are_the_aliases_the_ast_check_tracks() -> None:
    """The recall emit sites call `_authority_audit.audit` (pipeline) and `_audit.audit`
    (support frontier): both are the RECALL channel imported under those local names, which the
    alias set above resolves; a receiver outside it would go silently unchecked."""
    services = Path(__file__).resolve().parents[1] / "src" / "menhir" / "services"
    for name, alias in (
        ("recall_pipeline_run.py", "_authority_audit"),
        ("recall_support_frontier.py", "_audit"),
    ):
        path = services / name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        assert alias in _audit_aliases(tree), f"{alias} not resolved in {name}"
        receivers = _audit_call_receivers(tree)
        assert receivers and set(receivers) == {alias}, (name, sorted(set(receivers)))
