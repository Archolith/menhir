"""Every stored recall query is scrubbed, owned by the silo it ran in, and erasable."""

from __future__ import annotations

import asyncio
import functools
import json
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from menhir.domain import recall_secret_guard
from menhir.domain.recall import RecallResult, SourceMemory
from menhir.infrastructure.telemetry import record_mcp_event
from menhir.infrastructure.telemetry.async_writer import TELEMETRY_WRITER
from menhir.infrastructure.telemetry.erasure_purge import ErasureSubjects, purge_content
from menhir.infrastructure.telemetry.schema_migrations import ensure_lineage_columns
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.mcp import feedback
from menhir.services import recall_pipeline_history

pytestmark = pytest.mark.unit

# Match the fixture-only drain budget in test_telemetry_off_loop_writer.py;
# loaded Windows shards can miss a 5-second barrier before the SQLite read.
_WRITER_DRAIN_TIMEOUT_S = 30.0

#: Built at runtime so no literal credential sits in the repository.
TOKEN = "ghp_" + "a1B2c3D4e5F6" * 3
QUERY = f"deploy with {TOKEN} please"


@pytest.fixture
def store(tmp_path, monkeypatch) -> McpTelemetryStore:
    monkeypatch.setenv("MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "true")
    monkeypatch.delenv("MENHIR_PRIVACY_REDACT", raising=False)
    monkeypatch.delenv("MENHIR_SECRET_POLICY", raising=False)
    s = McpTelemetryStore(db_path=tmp_path / "telemetry.db")
    s._ensure_ready()
    session = SimpleNamespace(session_id="sess-1", client_id="client-1")
    with (
        patch("menhir.mcp.telemetry.telemetry_store", s),
        patch("menhir.mcp.service_access.get_request_session", return_value=session),
    ):
        yield s


def _sql(store: McpTelemetryStore, sql: str, *params: object) -> list[sqlite3.Row]:
    TELEMETRY_WRITER.drain_strict(_WRITER_DRAIN_TIMEOUT_S)
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def _rows(store: McpTelemetryStore) -> list[sqlite3.Row]:
    return _sql(store, "SELECT * FROM recall_query_log ORDER BY id")


def _purge(store: McpTelemetryStore, **subjects: frozenset[str]) -> None:
    TELEMETRY_WRITER.drain_strict(_WRITER_DRAIN_TIMEOUT_S)
    with sqlite3.connect(store.db_path) as conn:
        purge_content(conn, ErasureSubjects(**subjects))


@pytest.mark.parametrize("namespace", [None, "", "  "])
def test_unscoped_query_is_owned_by_default_and_purged_with_it(store, namespace) -> None:
    feedback.attach_recall_receipt(
        "recall_memories", {"query": "sky"}, log_context={"namespace": namespace})
    assert [(r["namespace"], r["query"]) for r in _rows(store)] == [("default", "sky")]
    _purge(store, namespaces=frozenset({"default"}))
    assert _rows(store)[0]["query"] is None


@pytest.mark.asyncio
async def test_recall_history_query_is_owned_by_the_namespace_it_ran_in(store) -> None:
    from menhir.mcp.tools.recall.recall_history import RecallHistoryTool

    tool = RecallHistoryTool()
    backend = SimpleNamespace(recall_history=AsyncMock(
        return_value={"query": "sky", "memories": [{"uuid": "e1", "content": "blue"}]}))
    with patch.object(tool, "get_backend", return_value=backend):
        await tool.endpoint(query="sky", namespace="ns-b", limit=500)
    (row,) = await asyncio.to_thread(_rows, store)
    assert (row["operation"], row["namespace"], row["query"]) == ("recall_history", "ns-b", "sky")
    assert row["result_limit"] == 50  # the applied limit, not the requested one
    _purge(store, namespaces=frozenset({"default"}))
    assert _rows(store)[0]["query"] == "sky"
    _purge(store, namespaces=frozenset({"ns-b"}))
    assert _rows(store)[0]["query"] is None


def test_session_erasure_reaches_the_query(store) -> None:
    feedback.attach_recall_receipt("recall_memories", {"query": "sky"}, log_context={"namespace": "n"})
    _purge(store, session_ids=frozenset({"other"}))
    assert _rows(store)[0]["query"] == "sky"
    _purge(store, session_ids=frozenset({"sess-1"}))
    assert _rows(store)[0]["query"] is None


def test_credentials_are_redacted_on_the_mcp_and_api_paths(store) -> None:
    from menhir.api.routes_recall import _log_api_recall_query

    feedback.attach_recall_receipt("recall_memories", {"query": QUERY}, log_context=None)
    _log_api_recall_query(SimpleNamespace(query=QUERY, preset="p", limit=3), {"results": []}, None)
    rows = _rows(store)
    assert len(rows) == 2
    for row in rows:
        assert TOKEN not in row["query"] and row["query"].startswith("deploy with [REDACTED:")


def test_failed_scan_stores_no_text_but_keeps_the_row(store, monkeypatch) -> None:
    def boom(_text: str):
        raise RuntimeError("down")

    monkeypatch.setattr("menhir.domain.secret_scrub.redact", boom)
    store.record_recall_query(query=QUERY)
    (row,) = _rows(store)
    assert row["query"] is None and row["query_sha256"]


def test_off_policy_stores_text_as_given(store, monkeypatch) -> None:
    monkeypatch.setenv("MENHIR_SECRET_POLICY", "off")
    store.record_recall_query(query=QUERY)
    assert _rows(store)[0]["query"] == QUERY


_LEGACY = [
    ("recall_history", None), ("recall_history", ""), ("recall_memories", None),
    ("recall_memories", " "), ("recall_history", "ns-a"), ("api_recall", "ns-a"),
]
_OWNED = [
    ("default", None), ("default", None), ("default", "q"),
    ("default", "q"), ("ns-a", "q"), ("ns-a", "q"),
]


def _insert_legacy(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO recall_query_log (operation, namespace, query) VALUES (?, ?, 'q')", _LEGACY)


@pytest.mark.parametrize("trigger_present", [False, True])
def test_unowned_rows_get_an_owner_or_lose_their_text(store, trigger_present) -> None:
    """Without the trigger: the migration of old rows. With it: an older writer's inserts."""
    with sqlite3.connect(store.db_path) as conn:
        if not trigger_present:
            conn.execute("DROP TRIGGER trg_recall_query_log_namespace_lineage")
        _insert_legacy(conn)
        for _ in range(0 if trigger_present else 2):  # twice: idempotent
            ensure_lineage_columns(conn)
    assert [(r["namespace"], r["query"]) for r in _rows(store)] == _OWNED


def test_old_recall_audit_rows_lose_the_raw_query(store) -> None:
    rows = [
        ("recall_audit", json.dumps({"query": "raw", "candidates": 2})),
        ("recall_audit", json.dumps({"query": None, "candidates": 3})),
        ("recall_audit", "{not json"),
        ("consolidation", json.dumps({"query": "kept"})),
        ("recall_audit", None),
    ]
    with sqlite3.connect(store.db_path) as conn:
        conn.executemany(
            "INSERT INTO lifecycle_events (recorded_at, phase, event, status, episode_uuid, details_json) "
            "VALUES ('t', ?, 'intent', 's', 'rq-1', ?)", rows)
        ensure_lineage_columns(conn)
        ensure_lineage_columns(conn)
    got = [r["details_json"] for r in _sql(store, "SELECT details_json FROM lifecycle_events ORDER BY id")]
    assert [json.loads(got[0]), json.loads(got[1])] == [{"candidates": 2}, {"candidates": 3}]
    assert got[2:] == ["{not json", json.dumps({"query": "kept"}), None]


@pytest.mark.asyncio
async def test_receipt_is_written_off_the_loop_and_ratable_at_once(store) -> None:
    from menhir.infrastructure.telemetry.recall_store_receipts import (
        TelemetryRecallReceiptsMixin,
    )

    threads: list[int] = []
    real = TelemetryRecallReceiptsMixin.record_recall_receipt

    def spy(self, **kwargs):
        threads.append(threading.get_ident())
        return real(self, **kwargs)

    with patch.object(TelemetryRecallReceiptsMixin, "record_recall_receipt", spy):
        token = feedback.mint_recall_receipt("recall_memories")
        rated = store.record_recall_feedback(
            score_label="useful", score_value=1.0, token=token, session_id="sess-1"
        )
    assert rated is not None and rated["token"] == token
    assert threads and threading.get_ident() not in threads


def test_failed_scan_withholds_every_section(monkeypatch) -> None:
    def boom(_text: str):
        raise RuntimeError("down")

    monkeypatch.setattr(recall_secret_guard, "redact", boom)
    memory = SourceMemory(uuid="u", content=QUERY, reference_time=None, cosine=1.0, source=None)
    out = recall_secret_guard.scrub_recall_result(RecallResult(
        query=QUERY, preset="p", results=[], candidates_evaluated=0, nodes_touched=0, note=QUERY,
        search_error=QUERY, warden_notice=QUERY, query_hint=QUERY, source_memories=(memory,),
    ))
    assert TOKEN not in repr(out)


def test_history_embed_refusal_is_scrubbed(monkeypatch) -> None:
    service = MagicMock()
    service.graphiti_client.embed_query = AsyncMock(side_effect=RuntimeError("down"))
    monkeypatch.setattr(recall_pipeline_history, "embed_refusal_note", lambda *_: "embeddings are down")
    out = asyncio.run(recall_pipeline_history.run_recall_history(service, QUERY))
    assert out.note == "embeddings are down"
    assert TOKEN not in repr(out) and "[REDACTED:" in out.query


def test_background_event_payload_holds_no_query_text(store) -> None:
    emit = functools.partial(record_mcp_event, store=store)
    emit(kind="background", operation="assertion_shadow", payload={"query": QUERY[:60], "candidates": 2})
    (row,) = _sql(store, "SELECT * FROM mcp_events")
    assert "deploy" not in repr(tuple(row)) and '"candidates"' in row["payload_preview"]


def test_padded_namespaces_are_canonicalized_and_erasable(store) -> None:
    """A legacy spelling is invisible to an exact-match erase until it is rewritten."""
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TRIGGER trg_recall_query_log_namespace_lineage")
        conn.executemany(
            "INSERT INTO recall_query_log (operation, namespace, query) VALUES (?, ?, 'q')",
            [
                ("recall_memories", " Alpha "),
                ("recall_history", "\t"),
                ("recall_memories", "beta"),
            ],
        )
        ensure_lineage_columns(conn)
        ensure_lineage_columns(conn)  # idempotent
    assert [(r["namespace"], r["query"]) for r in _rows(store)] == [
        ("Alpha", "q"), ("default", None), ("beta", "q"),
    ]
    _purge(store, namespaces=frozenset({"Alpha"}))
    assert [r["query"] for r in _rows(store)] == [None, None, "q"]


def test_rating_fails_closed_while_a_receipt_is_still_queued(store, monkeypatch) -> None:
    """A queued receipt is not in the table yet, so an implicit rating must not pick an older one."""
    from menhir.infrastructure.telemetry.async_writer import TelemetryDrainTimeout

    older = feedback.mint_recall_receipt("recall_memories")
    assert older is not None
    newer = feedback.mint_recall_receipt("recall_history")
    assert newer is not None
    TELEMETRY_WRITER.drain_strict(_WRITER_DRAIN_TIMEOUT_S)

    monkeypatch.setattr(TELEMETRY_WRITER, "drain", lambda _timeout: False)
    with pytest.raises(TelemetryDrainTimeout):
        store.record_recall_feedback(score_label="useful", score_value=1.0, session_id="sess-1")
    with pytest.raises(TelemetryDrainTimeout):
        store.record_recall_feedback(
            score_label="useful", score_value=1.0, token=newer, session_id="sess-1"
        )
    monkeypatch.undo()
    assert [r["rated_at"] for r in _sql(store, "SELECT rated_at FROM recall_receipts ORDER BY id")] == [
        None, None,
    ]

    rated = store.record_recall_feedback(
        score_label="useful", score_value=1.0, token=newer, session_id="sess-1"
    )
    assert rated is not None and rated["token"] == newer
    assert [r["rated_at"] is not None for r in _sql(
        store, "SELECT rated_at FROM recall_receipts ORDER BY id")] == [False, True]
