"""The sidecar half of clearing failure text when a memory is erased (#895)."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.observability import LLMUsageEvent
from menhir.infrastructure.telemetry import failure_text
from menhir.infrastructure.telemetry.recorders import record_failure_event
from menhir.infrastructure.telemetry.schema_migrations import ensure_lineage_columns
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import enrichment_steps_failure, ingest_worker
from menhir.services.enrichment_failures import CLEARED_ERROR_LABEL
from menhir.services.failure_text import plan_failure_text_clear, with_failure_text_epoch
from tests.test_fence_chain_and_reason_classification import _claimed, _FakeAdapter, _FakeSvc

SECRET = "quoted from the erased message"


@pytest.fixture
def store(tmp_path: Path) -> McpTelemetryStore:
    made = McpTelemetryStore(db_path=tmp_path / "t.db")
    made._ensure_ready()
    return made


@pytest.fixture
def conn(store: McpTelemetryStore) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(store.db_path)) as opened:
        yield opened


def _fail(
    store: McpTelemetryStore, uuid: str, namespace: str | None, epoch: int | None,
    *, operation: str = "episode_enrichment", error: str = SECRET, error_type: str = "ValueError",
) -> None:
    assert record_failure_event(
        operation=operation, episode_uuid=uuid, error=error, error_type=error_type,
        details={"preview": SECRET}, namespace=namespace, gate_epoch=epoch, store=store,
    )


def _texts(conn: sqlite3.Connection) -> dict[str, tuple[str, str | None]]:
    rows = conn.execute("SELECT episode_uuid, error, details_json FROM failure_events").fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def test_an_erase_clears_every_failure_text_of_its_namespace(store, conn) -> None:
    """Also at the erase's own epoch: a restored graph repeats epochs (review F1)."""
    for uuid, epoch in (("older", 1), ("same", 4), ("reset-graph", 9), ("unread", None)):
        _fail(store, uuid, "ns", epoch)
    _fail(store, "other", "elsewhere", 1)

    assert failure_text.clear_failure_text(conn, {"ns": 4}, unplaced=()) == 4
    conn.commit()

    texts = _texts(conn)
    assert {uuid for uuid, text in texts.items() if text == (ERASED_MARKER, None)} == {
        "older", "same", "reset-graph", "unread"
    }
    assert SECRET in texts["other"][0]
    assert failure_text.clear_failure_text(conn, {"ns": 4}, unplaced=()) == 0


def test_a_late_record_below_the_floor_is_stored_without_text(store, conn) -> None:
    failure_text.clear_failure_text(conn, {"ns": 4}, unplaced=())
    failure_text.clear_failure_text(conn, {"ns": 2}, unplaced=())  # a floor never goes down
    conn.commit()
    for uuid, epoch in (("late", 3), ("unread", None), ("fresh", 4)):
        _fail(store, uuid, "ns", epoch)

    texts = _texts(conn)
    assert texts["late"] == texts["unread"] == (ERASED_MARKER, None)
    assert SECRET in texts["fresh"][0] and SECRET in str(texts["fresh"][1])


def test_unplaced_retry_and_lifecycle_records(store, conn) -> None:
    retry = "scheduler_retry_failed_enrichments"
    _fail(store, "copied", None, None, operation=retry)
    _fail(store, "fixed", None, None, operation=retry, error="backoff", error_type="backoff")
    _fail(store, "unrelated", None, None, operation="something_else")
    for uuid, details in (
        ("copied", f'{{"error": "{SECRET}", "error_type": "X"}}'), ("fixed", '{"error_type": "X"}')
    ):
        conn.execute(
            "INSERT INTO lifecycle_events (recorded_at, phase, event, status, episode_uuid, "
            "details_json) VALUES ('t', 'c', 'episode_failed', 'failed', ?, ?)", (uuid, details),
        )
    unplaced = failure_text.unplaced_rows(conn)
    assert sorted((row.table, row.episode_uuid) for row in unplaced) == [
        ("failure_events", "copied"), ("lifecycle_events", "copied")
    ]

    failure_text.clear_failure_text(conn, {"ns": 1}, unplaced=unplaced)
    conn.commit()

    texts = _texts(conn)
    assert texts["copied"][0] == ERASED_MARKER
    assert texts["fixed"][0] == "backoff" and texts["fixed"][1]
    assert SECRET in texts["unrelated"][0]
    assert conn.execute("SELECT DISTINCT details_json FROM lifecycle_events").fetchall() == [
        ('{"error_type":"X"}',), ('{"error_type": "X"}',)
    ]


@pytest.mark.parametrize(
    ("table", "columns", "values"),
    [
        ("episode_task_events", "recorded_at, phase", "'t', 'failed'"),
        ("lifecycle_events", "recorded_at, phase, event, status",
         "'t', 'c', 'circuit_breaker_requeue', 'completed'"),
    ],
)
def test_older_events_that_repeated_the_text(conn, table: str, columns: str, values: str) -> None:
    for uuid in ("here", "away"):
        conn.execute(
            f"INSERT INTO {table} ({columns}, episode_uuid, details_json) VALUES ({values}, ?, ?)",
            (uuid, f'{{"error": "{SECRET}", "call_id": "1"}}'),
        )
    here = [row for row in failure_text.unplaced_rows(conn) if row.episode_uuid == "here"]

    assert failure_text.clear_failure_text(conn, {"ns": 1}, unplaced=here) == 1

    found = dict(conn.execute(f"SELECT episode_uuid, details_json FROM {table}").fetchall())
    assert found["here"] == '{"call_id":"1"}'
    assert SECRET in found["away"]


def test_a_failed_model_call_stores_a_code_and_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[dict[str, object]] = []
    on_message: list[dict[str, object]] = []
    monkeypatch.setattr(
        ingest_worker, "record_episode_task_event", lambda **kwargs: stored.append(kwargs)
    )
    monkeypatch.setattr(ingest_worker, "record_llm_usage_event", lambda **_kwargs: True)
    worker = SimpleNamespace(
        _job_llm_call_counts={},
        graph_adapter=SimpleNamespace(
            increment_episode_llm_usage=lambda *_a, **kwargs: on_message.append(kwargs)
        ),
    )
    ingest_worker.IngestWorkerMixin._record_episode_llm_usage(
        worker, "ep",
        LLMUsageEvent(kind="chat", phase="failed", error=SECRET, error_code="BadRequestError:400"),
        budget_key=None,
    )
    assert stored[0]["details"] == {"error_code": "BadRequestError:400"}
    assert on_message[0]["error"] == CLEARED_ERROR_LABEL


def test_a_sidecar_from_before_the_columns_is_upgraded(store, conn) -> None:
    conn.execute(f"DROP TRIGGER {failure_text._TRIGGER}")
    conn.execute("DROP INDEX idx_failure_events_namespace")
    conn.execute("ALTER TABLE failure_events DROP COLUMN gate_epoch")
    conn.execute("ALTER TABLE failure_events DROP COLUMN namespace")
    ensure_lineage_columns(conn)
    failure_text.clear_failure_text(conn, {"ns": 2}, unplaced=())
    conn.commit()
    _fail(store, "late", "ns", 1)
    assert _texts(conn)["late"] == (ERASED_MARKER, None)


def test_a_failed_epoch_read_does_not_fail_the_enrichment() -> None:
    def unreachable(_key: str) -> None:
        raise ConnectionError

    ctx = SimpleNamespace(
        episode_uuid="ep", claim_fence=SimpleNamespace(namespace_key="ns"),
        graph_adapter=SimpleNamespace(backend=SimpleNamespace(read_gate_fence=unreachable)),
    )
    assert asyncio.run(with_failure_text_epoch(ctx)) is ctx


def test_the_worker_reads_the_epoch_before_any_step_and_records_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[object] = []
    records: list[dict[str, object]] = []
    adapter = _FakeAdapter(_claimed())

    def read(key: str) -> SimpleNamespace:
        order.append(key)
        return SimpleNamespace(erasing_ops=[], epoch=7)

    async def first_step(ctx: object) -> bool:
        order.append(ctx.failure_text_epoch)
        raise ValueError(SECRET)

    adapter.backend.read_gate_fence = read
    monkeypatch.setattr(ingest_worker, "finalize_from_link", first_step)
    for name in ("record_lifecycle_event", "record_mcp_event"):
        monkeypatch.setattr(enrichment_steps_failure, name, lambda **_kwargs: True)
    monkeypatch.setattr(
        enrichment_steps_failure, "record_failure_event", lambda **kwargs: records.append(kwargs)
    )
    asyncio.run(_FakeSvc(adapter)._process_pending_episode("ep-1"))

    assert order == ["ns-key", 7]
    assert [(row["namespace"], row["gate_epoch"]) for row in records] == [("ns-key", 7)]


def test_a_departed_target_is_cleared_beside_a_sealed_one(
    store, conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_text, "departed_namespaces", lambda *_args: {"left", "sealed"})
    bumped: list[set[str]] = []
    fence = SimpleNamespace(
        bump_epochs=lambda keys: bumped.append(set(keys)) or dict.fromkeys(keys, 1),
        clear_error_text=lambda *_args: 0,
    )

    def plan(caller: str | None) -> dict[str, int]:
        return dict(plan_failure_text_clear(
            lambda: sqlite3.connect(store.db_path), fence, "op",
            sealed={"sealed": 2}, caller_namespace=caller,
        ).key_epochs)

    assert plan(None) == {"sealed": 2, "left": 1}
    assert plan("sealed") == {"sealed": 2}
    assert bumped == [{"left"}]
