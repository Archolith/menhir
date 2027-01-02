"""A delete keeps the subject's surviving value history visible as the settings say (#1919).

Both engines; the adapter is built by ``build_graph_adapter``, as the running app builds it.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.config.settings import MemorySettings
from menhir.core.bootstrap import build_graph_adapter
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.timeline_service import _typed_histories
from tests._falkor_indexes import build_installed_indexes

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(
        tmp_path / "history-after-delete.rdb", database="menhir_history_after_delete_test"
    )
    try:
        build_installed_indexes(repo)
        yield repo
    finally:
        repo.close(force=True)


def _state(adapter: Any, subject: str, namespace: str, text: str, attribute: str,
           value: int, day: int) -> str:
    """Record one message and the value it states; returns the claim id."""
    at = f"2026-07-{day:02d}T00:00:00+00:00"
    turn = str(adapter.record_turn_evidence(text=text, role="user", namespace=namespace)["turn_id"])
    rec = adapter.record_typed_assertion(
        TypedAssertion(
            subject_uuid=subject, subject_display="user", attribute=attribute, scope="",
            value_kind="count", unit="", operation="absolute", value=value,
            stated_span=text, span_start=0, span_end=len(text), episode_uuid=turn,
            valid_at=at, learned_at=at, evidence_tier="user", perceiver_version="v1",
            namespace=namespace,
        ),
        read_epoch=int(adapter.read_gate_fence(namespace).epoch),
    )
    assert rec["binding_pending"] is False
    return str(rec["assertion_id"])


def _audiences(store: Any, subject: str, namespace: str) -> dict[str, str]:
    rows = store.execute(
        "MATCH (v:Entity {view_kind:'scalar_history', view_subject_uuid:$s, group_id:$ns}) "
        "WHERE coalesce(v.view_current, true) "
        "RETURN v.ss_attribute AS attribute, v.view_audience AS audience",
        params={"s": subject, "ns": namespace},
    )
    return {str(r["attribute"]): str(r["audience"]) for r in rows}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["delete", "erase"])
@pytest.mark.parametrize("history_on", [True, False])
async def test_surviving_history_follows_the_setting_after_a_delete(
    store: Any, tmp_path: Path, route: str, history_on: bool,
) -> None:
    settings = (MemorySettings() if history_on
                else MemorySettings(personal_memory_scalar_history_enabled=False))
    adapter = build_graph_adapter(store, settings)
    adapter.bootstrap_phase_one()
    adapter.activate_scalar_state()
    namespace = f"history-delete-{uuidlib.uuid4().hex[:10]}"
    subject = str(adapter.ensure_self_entity(namespace))
    for value, day in ((20, 1), (30, 2)):
        _state(adapter, subject, namespace, f"I own {value} coins", "owned", value, day)
    claim = _state(adapter, subject, namespace, "I own 37 coins", "owned", 37, 3)
    for value, day in ((5, 1), (6, 2)):
        _state(adapter, subject, namespace, f"I sold {value} coins", "sold", value, day)
    rebuilt = adapter.scalar_state_service(
        scalar_history_enabled=history_on
    ).rebuild_scalar_projections(subject, namespace=namespace, history_enabled=True)
    assert rebuilt["complete"] is True
    audience = "RECALL" if history_on else "OPERATOR"
    expected = {"owned": audience, "sold": audience}
    assert _audiences(store, subject, namespace) == expected

    if route == "delete":
        assert adapter.delete_memory(claim)
    else:
        db = tmp_path / "erase.db"
        McpTelemetryStore(db_path=db)._ensure_ready()
        coordinator = ErasureCoordinator(
            graph_adapter=adapter,
            journal=GraphOperationsJournal(db_path=db),
            subjects=ErasureSubjectStore(db_path=db),
        )
        outcome = coordinator.erase_memory(claim)
        assert outcome["reason"] == ERASED

    assert _audiences(store, subject, namespace) == expected
    histories, _note = await _typed_histories(
        adapter, subject_uuid=subject, namespace=namespace, history_view=None,
        history_offset=None, history_limit=16,
    )
    listed = sorted([str(e.value) for e in h.entries] for h in histories if h.kind == "scalar")
    assert listed == ([["20", "30"], ["5", "6"]] if history_on else [])
