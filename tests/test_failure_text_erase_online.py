"""Online proof that erasing memory A clears the failure text of messages that were shown A (#895).

Each case runs on Neo4j and on the embedded FalkorDB, with the real ``ErasureCoordinator``, the
worker's real epoch read and the real failure reporting, and a per-test SQLite sidecar.
"""
# ruff: noqa: F811

from __future__ import annotations

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.departed_subjects import KIND_NODE, Departure, record_departures
from menhir.infrastructure.publish_fence import ClaimFence
from menhir.infrastructure.telemetry.recorders import (
    record_failure_event,
    record_lifecycle_event,
    record_mcp_event,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import enrichment_steps_failure
from menhir.services.enrichment_steps_context import EnrichmentContext
from menhir.services.erasure_coordinator import (
    ERASED,
    GRAPH_ALREADY_ABSENT,
    NOTHING_TO_ERASE,
)
from menhir.services.failure_text import with_failure_text_epoch
from tests.test_departed_erase_online import _Rig, rig  # noqa: F401

pytestmark = pytest.mark.online

CANARY = "CANARY-the-erased-message"


@pytest.fixture(autouse=True)
def _record_in_the_rig(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    store = McpTelemetryStore(db_path=rig.db)
    monkeypatch.setattr(
        enrichment_steps_failure, "record_failure_event", partial(record_failure_event, store=store)
    )
    # The other two records of the same failure, so the scan of the whole sidecar covers them.
    for name, recorder in (
        ("record_mcp_event", record_mcp_event), ("record_lifecycle_event", record_lifecycle_event)
    ):
        monkeypatch.setattr(enrichment_steps_failure, name, partial(recorder, store=store))


def _message(rig: _Rig, uuid: str, namespace: str) -> None:
    rig.repo.execute(
        "CREATE (:Episodic {uuid: $u, namespace: $ns, group_id: $ns, content: $u, "
        "processing_state: 'READY'})",
        params={"u": uuid, "ns": namespace},
    )


def _start(rig: _Rig, uuid: str, namespace: str) -> EnrichmentContext:
    """The state the worker holds once it has read the epoch and before it loads any context."""
    unused: dict[str, Any] = dict.fromkeys(
        ("graphiti_client", "lifecycle_service", "llm", "ingest_gate")
    )
    ctx = EnrichmentContext(
        episode_uuid=uuid, claimed={"source": "test"}, started=0.0, processing_attempts=1,
        worker_id="w", graph_adapter=rig.adapter, processing_steps_total=1,
        settings_record_revisions=False, ready_warning_ms=1, graphiti_add_episode_timeout_s=1.0,
        graphiti_episode_max_estimated_tokens=1, get_queue_depth=lambda: 0,
        claim_fence=ClaimFence(
            q_uuid=uuid, worker_id="w", claim_started_at=None, namespace_key=namespace,
            reserved_twin_uuid=f"{uuid}-twin",
        ),
        **unused,
    )
    return asyncio.run(with_failure_text_epoch(ctx))


def _fail(ctx: EnrichmentContext) -> None:
    enrichment_steps_failure._report_enrichment_failure(
        ctx, ValueError(f"bad reply: {CANARY}"), error_type="ValueError",
        classification="retryable", duration_ms=5,
    )


def _record(rig: _Rig, uuid: str) -> SimpleNamespace:
    rows = rig.sql(
        "SELECT error, details_json, recorded_at, classification, error_type FROM failure_events "
        "WHERE episode_uuid = ?", uuid,
    )
    assert len(rows) == 1
    error, details, when, kind, error_type = rows[0]
    assert when and kind == "retryable" and error_type == "ValueError"
    return SimpleNamespace(text=f"{error} {details}", error=error, details=details)


def _holders(rig: _Rig) -> set[str]:
    """Every sidecar table and episode that still holds the canary, whatever the column."""
    found: set[str] = set()
    for (table,) in rig.sql("SELECT name FROM sqlite_master WHERE type = 'table'"):
        found.update(f"{table}: {row}" for row in rig.sql(f"SELECT * FROM {table}")
                     if CANARY in str(row))
    return found


def _erase(rig: _Rig, uuid: str, **kwargs: Any) -> None:
    assert rig.coord.erase_memory(uuid, **kwargs)["reason"] in (
        ERASED, GRAPH_ALREADY_ABSENT, NOTHING_TO_ERASE
    )


def test_erase_clears_the_failure_text_of_other_messages_in_the_namespace(rig: _Rig) -> None:
    a, b, c = (f"{rig.ns}-{name}" for name in "abc")
    _message(rig, a, rig.ns)
    _message(rig, b, rig.ns)
    _message(rig, c, rig.other)
    _fail(_start(rig, b, rig.ns))
    _fail(_start(rig, c, rig.other))
    rig.sql(
        "INSERT INTO episode_task_events (recorded_at, phase, episode_uuid, details_json) "
        "VALUES ('t', 'failed', ?, ?)", b, json.dumps({"error": CANARY}),
    )
    assert CANARY in _record(rig, b).text  # recorded in full until the erase

    _erase(rig, a, caller_namespace=rig.ns)

    assert CANARY not in _record(rig, b).text
    assert CANARY in _record(rig, c).text
    holders = _holders(rig)
    assert len(holders) == 1 and c in holders.pop()


def test_an_extraction_started_before_the_erase_stores_no_text_after_it(rig: _Rig) -> None:
    a, b, c = (f"{rig.ns}-{name}" for name in "abc")
    for uuid in (a, b, c):
        _message(rig, uuid, rig.ns)
    in_flight = _start(rig, b, rig.ns)
    _erase(rig, a, caller_namespace=rig.ns)
    _fail(in_flight)
    _fail(_start(rig, c, rig.ns))

    assert CANARY not in _record(rig, b).text
    assert CANARY in _record(rig, c).text  # started after the erase, so it was never shown A


def test_an_extraction_started_while_the_erase_is_open_stores_no_text(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = f"{rig.ns}-a", f"{rig.ns}-b"
    _message(rig, a, rig.ns)
    _message(rig, b, rig.ns)
    started: list[EnrichmentContext] = []
    fence_type = type(rig.coord._erasure_fence())
    seal = fence_type.seal_memory

    def seal_then_start(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = seal(self, *args, **kwargs)
        started.append(_start(rig, b, rig.ns))
        return result

    monkeypatch.setattr(fence_type, "seal_memory", seal_then_start)
    _erase(rig, a, caller_namespace=rig.ns)
    assert started and started[0].failure_text_epoch is None
    _fail(started[0])

    assert CANARY not in _record(rig, b).text


def test_text_stored_before_namespaces_were_recorded(rig: _Rig) -> None:
    """Kept only for a message that is known to live in another namespace."""
    a, here, away, gone = (f"{rig.ns}-{name}" for name in ("a", "here", "away", "gone"))
    _message(rig, a, rig.ns)
    _message(rig, here, rig.ns)
    _message(rig, away, rig.other)
    for uuid in (here, away, gone):
        rig.sql(
            "INSERT INTO failure_events (recorded_at, operation, episode_uuid, classification, "
            "error_type, error, details_json) VALUES ('t', 'episode_enrichment', ?, 'retryable', "
            "'ValueError', ?, ?)", uuid, CANARY, json.dumps({"response_preview": CANARY}),
        )

    _erase(rig, a, caller_namespace=rig.ns)

    assert CANARY not in _record(rig, here).text
    assert CANARY not in _record(rig, gone).text
    assert CANARY in _record(rig, away).text


def test_a_target_that_already_left_the_graph(rig: _Rig) -> None:
    b, late = f"{rig.ns}-b", f"{rig.ns}-late"
    _message(rig, b, rig.ns)
    _message(rig, late, rig.ns)
    _fail(_start(rig, b, rig.ns))
    in_flight = _start(rig, late, rig.ns)

    _erase(rig, f"{rig.ns}-unknown", caller_namespace=rig.ns)
    assert CANARY in _record(rig, b).text  # nothing says this id was ever here

    departed = f"{rig.ns}-departed"
    record_departures([Departure(departed, rig.ns, KIND_NODE)], db_path=rig.db)
    _erase(rig, departed, caller_namespace=rig.other)
    assert CANARY in _record(rig, b).text  # another namespace's caller clears nothing here

    departed = f"{rig.ns}-departed-2"
    record_departures([Departure(departed, rig.ns, KIND_NODE)], db_path=rig.db)
    _erase(rig, departed, caller_namespace=rig.ns)
    _fail(in_flight)
    assert CANARY not in _record(rig, b).text
    assert CANARY not in _record(rig, late).text


def test_a_failed_lookup_leaves_the_erase_to_be_retried(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = f"{rig.ns}-a", f"{rig.ns}-b"
    _message(rig, a, rig.ns)
    _message(rig, b, rig.ns)
    rig.sql(
        "INSERT INTO failure_events (recorded_at, operation, episode_uuid, classification, "
        "error_type, error) VALUES ('t', 'episode_enrichment', ?, 'retryable', 'ValueError', ?)",
        b, CANARY,
    )

    def unreachable(*_args: Any, **_kwargs: Any) -> set[str]:
        raise ConnectionError("graph unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(type(rig.coord._erasure_fence()), "episodes_outside", unreachable)
        with pytest.raises(ConnectionError):
            rig.coord.erase_memory(a, caller_namespace=rig.ns)
    assert rig.row()["state"] == "PREPARED"
    assert CANARY in _record(rig, b).text

    assert rig.replay() == "REPLAYED"
    assert CANARY not in _record(rig, b).text
