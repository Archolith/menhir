"""Tests for REST API routes against the backend/provider seam."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.routes import router
from menhir.api.server_support import register_exception_handlers
from menhir.domain.erasure import own_erase_id
from menhir.domain.erased_write import erased_write_refusal
from menhir.domain.recall import InvalidQueryPresetError


@pytest.fixture
def fake_backend():
    backend = SimpleNamespace()
    backend.recall = AsyncMock(
        return_value={
            "query": "test",
            "preset": "knowledge",
            "results": [
                {
                    "uuid": "node-1",
                    "name": "Miso",
                    "content": "Dog named Miso",
                    "scope": "PERSISTENT",
                    "memory_type": "pet",
                    "final_score": 0.98,
                }
            ],
            "candidates_evaluated": 1,
        }
    )
    backend.build_context = AsyncMock(
        return_value={
            "query": "test",
            "context": "Some context",
            "token_estimate": 50,
            "memory_count": 2,
            "truncated": False,
            "preset": "knowledge",
        }
    )
    backend.queue_episode = AsyncMock(
        return_value={
            "episode_id": "ep-123",
            "status": "queued",
            "nodes_touched": 0,
            "edges_touched": 0,
        }
    )
    backend.delete_memory = AsyncMock(return_value=True)
    backend.erase_memory = AsyncMock(return_value={"reason": "erased"})
    backend.flag_memory = AsyncMock(return_value=True)
    backend.unflag_memory = AsyncMock(return_value=True)
    backend.fetch_operation_stats = AsyncMock(return_value=[])
    backend.fetch_enrichment_rate = AsyncMock(return_value={"total": 10, "successes": 8})
    backend.get_queue_depth = AsyncMock(return_value=5)
    backend.scheduler_status_snapshot = AsyncMock(return_value={"running": True})
    backend.delete_namespace = AsyncMock(return_value={"namespace": "ns-bench", "deleted": 7})
    backend.fetch_flagged_memories = AsyncMock(
        return_value=[{"uuid": "pin-1", "content": "general pin", "bootstrap_scope": "general"}]
    )
    backend.fetch_flagged_memory_bootstrap_version = AsyncMock(
        return_value="workspace:alpha:1:digest"
    )
    backend.fetch_recent_memories = AsyncMock(
        return_value=[{"uuid": "recent-1", "content": "alpha recent", "user_flagged": False}]
    )
    return backend


def test_recall_preserves_verifier_review_warning(client, fake_backend) -> None:
    memory = fake_backend.recall.return_value["results"][0]
    memory.update(needs_review=True, review_reason="verifier value changed to false",
                  review_flagged_at="2026-10-05T00:00:00Z")
    response = client.post("/api/recall", json={"query": "config"})
    assert response.status_code == 200
    row = response.json()["results"][0]
    assert row["needs_review"] is True
    assert row["review_reason"] == memory["review_reason"]
    assert row["review_flagged_at"] == memory["review_flagged_at"]
    assert "current truth" in row["review_advisory"]


def test_recall_returns_changed_values_only_where_there_are_some(client, fake_backend) -> None:
    change = {"subject": "user", "name": "rare coins owned", "old_value": "20", "old_date": "2026-01-01",
              "new_value": "37", "new_date": "2026-02-01", "rank": 1}
    result = fake_backend.recall.return_value
    plain = client.post("/api/recall", json={"query": "coins"}).json()
    assert "changed_values" not in plain["results"][0]
    result["results"][0].update(changed_values=[{**change, "lines": [0]}])
    message = {"uuid": "t", "content": "I own 20 rare coins", "reference_time": None, "cosine": .9, "source": None}
    result["source_memories"] = [{**message, "changed_values": [{**change, "lines": []}]}, message]
    labelled = client.post("/api/recall", json={"query": "coins"}).json()
    assert labelled["results"][0]["changed_values"] == [change]
    assert [m.get("changed_values") for m in labelled["source_memories"]] == [[change], None]


def test_recall_preserves_verifier_observation_and_failed_probe(client, fake_backend) -> None:
    evidence = dict(verifier_uuid="v1", register_subject="config", register_counter="enabled", value=0.0,
                    display="false", last_verified_at="2026-10-05T00:00:00Z",
                    last_probe_at="2026-10-05T01:00:00Z", last_probe_status="source_unavailable")
    fake_backend.recall.return_value["results"][0]["verifier_evidence"] = [evidence]
    response = client.post("/api/recall", json={"query": "config"})
    assert response.status_code == 200
    assert response.json()["results"][0]["verifier_evidence"] == [evidence]


@pytest.fixture
def fake_runtime_ctx():
    capabilities = SimpleNamespace(
        startup_mode="full",
        neo4j_ready=True,
        embedder_ready=True,
        llm_ready=True,
        scheduler_ready=True,
        reads_ready=True,
        queue_writes_ready=True,
        enrichment_ready=True,
        graphiti_ready=True,
        failures=[],
    )
    graph_adapter = SimpleNamespace(
        list_scalar_dirty_namespaces=lambda *, perceiver_version, limit=500: ["ns-bench"],
        count_turn_evidence=lambda ns: 2,
        list_counters=lambda *, namespace=None, limit=100: [
            {"subject": "movies", "counter": "watchlist", "value": 20,
             "valid_at": "2026-07-01T00:00:00Z"},
            {"subject": "perception", "counter": "abstain_bikes", "value": 1,
             "valid_at": "2026-07-01T00:00:00Z"},
        ],
        counter_history=lambda *, subject, counter, namespace=None: [
            {"value": 20, "current": True, "valid_at": "2026-07-02T00:00:00Z", "expired_at": None},
            {"value": 25, "current": False, "valid_at": "2026-07-01T00:00:00Z",
             "expired_at": "2026-07-02T00:00:00Z"},
        ],
        purge_turn_evidence=lambda ns: 3,
        fetch_scalar_authority_contributors=lambda **kwargs: {
            "contributors": [{"assertion_id": "a1", "relation": "CURRENT_ANCHOR"}],
            "total": 1, "next_offset": None,
        },
        record_turn_evidence=Mock(return_value={
            "turn_id": "te-1", "created": True, "recorded_at": "2026-07-07T00:00:00Z",
        }),
    )
    built = SimpleNamespace(
        ingest_service=SimpleNamespace(
            enrichment_enabled=lambda: True,
            wait_for_episode_processing=AsyncMock(return_value={"processing_state": "READY"}),
        ),
        scheduler=SimpleNamespace(status_snapshot=lambda: {"running": True}),
        graph_adapter=graph_adapter,
        settings=SimpleNamespace(
            personal_memory_consolidation_chat_model="pm-model",
            personal_memory_scalar_state_enabled=True,
            personal_memory_scalar_state_perceiver_version="v2",
            personal_memory_scalar_history_enabled=True,
        ),
    )
    return SimpleNamespace(
        built=built,
        session=SimpleNamespace(session_id="process-session", user_id="claude-code"),
        capabilities=capabilities,
    )


@pytest.fixture
def client(fake_backend, fake_runtime_ctx):
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = fake_runtime_ctx
    from menhir.api import routes_bootstrap, routes_ingest, routes_mutations, routes_recall

    _patches = [
        patch.object(m, "_get_backend", return_value=fake_backend)
        for m in (routes_bootstrap, routes_ingest, routes_mutations, routes_recall)
    ]
    for _patch in _patches:
        _patch.start()
    try:
        yield TestClient(app)
    finally:
        for _patch in _patches:
            _patch.stop()


class TestHealth:
    def test_health_ok(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["services"]["neo4j"] == "ok"

    def test_health_starting(self):
        app = FastAPI()
        app.include_router(router)
        c = TestClient(app)
        resp = c.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "starting"


class TestRecall:
    @pytest.mark.parametrize("payload", [{}, {"limit": 10}, {"limit": 20}])
    def test_recall_keeps_explicit_limit_and_returns_cap_note(self, client, fake_backend, payload):
        if not payload:
            fake_backend.recall.return_value["note"] = "Reranking capped the default result limit at 7."
        response = client.post("/api/recall", json={"query": "test query", **payload})

        assert response.status_code == 200
        kwargs = fake_backend.recall.await_args.kwargs
        assert kwargs["limit"] == payload.get("limit", 10)
        if payload:
            assert kwargs["limit_is_explicit"] is True
            assert "note" not in response.json()
        else:
            assert "limit_is_explicit" not in kwargs
            assert response.json()["note"] == fake_backend.recall.return_value["note"]

    def test_recall_basic(self, client, fake_backend):
        resp = client.post("/api/recall", json={"query": "test query"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["query"] == "test"
        assert data["preset"] == "knowledge"
        assert data["results"][0]["uuid"] == "node-1"
        assert data["results"][0]["temporal_facts"] == []
        fake_backend.recall.assert_awaited_once_with(
            "test query", preset="knowledge", limit=10, include_session=True,
            include_invalidated=False, namespace=None,
        )

    def test_recall_can_request_historical_source_time_evidence(self, client, fake_backend):
        response = client.post(
            "/api/recall",
            json={"query": "What changed?", "include_invalidated": True},
        )

        assert response.status_code == 200
        assert fake_backend.recall.await_args.kwargs["include_invalidated"] is True

    def test_recall_threads_source_and_belief_time_without_conflating_them(
        self, client, fake_backend
    ):
        fake_backend.recall.return_value["results"][0]["temporal_facts"] = [{
            "fact": "French press ratio uses 5 oz of water",
            "valid_at": "2023-06-30T11:33:00Z",
            "invalid_at": None,
            "created_at": "2026-07-30T05:00:00Z",
            "expired_at": None,
            "is_current_belief": True,
            "temporal_role": "current_belief",
        }]

        data = client.post("/api/recall", json={"query": "French press ratio"}).json()
        temporal_fact = data["results"][0]["temporal_facts"][0]

        assert temporal_fact["fact"] == "French press ratio uses 5 oz of water"
        assert temporal_fact["valid_at"] == "2023-06-30T11:33:00Z"
        assert temporal_fact["created_at"] == "2026-07-30T05:00:00Z"

    def test_recall_threads_structured_authority_layer(self, client, fake_backend):
        fake_backend.recall.return_value["authority_layer"] = [{
            "kind": "current", "status": "leads", "subject_uuid": "ent-self",
            "attribute": "owned", "scope": "", "value_kind": "count", "unit": "",
            "value": 37, "valid_at": "2026-07-02T00:00:00Z", "view_uuid": "view-37",
            "has_foundation": True, "contributors": [], "contributors_total": 0,
            "contributors_truncated": False, "next_offset": None,
        }]

        data = client.post("/api/recall", json={"query": "how many now"}).json()

        assert data["authority_layer"][0]["status"] == "leads"
        assert data["authority_layer"][0]["value"] == 37

    def test_synthetic_authority_unavailable_total_remains_null(self, client, fake_backend):
        fake_backend.recall.return_value["authority_layer"] = [{
            "kind": "as_of", "status": "advisory", "subject_uuid": "ent-self",
            "attribute": "owned", "scope": "", "value_kind": "count", "unit": "",
            "value": 37, "has_foundation": True, "contributors": [], "contributors_total": None,
            "contributors_truncated": True, "next_offset": None,
        }]

        response = client.post("/api/recall", json={"query": "how many at the time"})

        assert response.status_code == 200
        verdict = response.json()["authority_layer"][0]
        assert verdict["contributors_total"] is None
        assert verdict["contributors_truncated"] and "next_offset" not in verdict
        assert "view_uuid" not in verdict

    def test_scalar_authority_contributor_expansion(self, client):
        response = client.get(
            "/api/scalar-authority/view-37/contributors",
            params={"namespace": "proj", "limit": 1, "offset": 0},
        )

        assert response.status_code == 200
        assert response.json()["contributors"][0]["relation"] == "CURRENT_ANCHOR"

    def test_bootstrap_context_requires_matching_flagged_receipt(self, client):
        response = client.post(
            "/api/bootstrap/context",
            json={"reader_id": "fresh-reader", "workspace": "alpha", "namespace": "alpha"},
        )

        assert response.status_code == 409

    def test_bootstrap_flagged_reports_workspace_total(self, client, fake_backend):
        fake_backend.fetch_flagged_memories.return_value = [
            {"uuid": f"pin-{idx}", "content": "A pinned rule"} for idx in range(10)
        ]
        fake_backend.fetch_flagged_memory_bootstrap_version.return_value = "workspace:team:tools:12:digest"

        response = client.get("/api/bootstrap/flagged", params={"workspace": "team:tools", "limit": 10})

        assert response.status_code == 200
        payload = response.json()
        assert payload["flagged_count"] == 10
        assert payload["flagged_total"] == 12
        assert payload["truncated"] is True
        assert payload["items"][0]["content"] == "A pinned rule"

    def test_bootstrap_flagged_reports_a_workspace_with_no_pins(self, client, fake_backend):
        fake_backend.fetch_flagged_pin_counts = AsyncMock(return_value={"general": 3})

        response = client.get("/api/bootstrap/flagged", params={"workspace": "tpyo"})

        assert response.status_code == 200
        payload = response.json()
        assert payload["workspace_pin_count"] == 0
        assert "workspace:tpyo" in payload["workspace_notice"]

    def test_flag_forwards_pin_priority_and_rejects_out_of_range(self, client, fake_backend):
        resp = client.post("/api/memory/some-uuid/flag", params={"pin_priority": 7})
        assert resp.status_code == 200
        assert resp.json()["pin_priority"] == 7
        fake_backend.flag_memory.assert_awaited_with("some-uuid", pin_priority=7)

        fake_backend.flag_memory.reset_mock()
        resp = client.post("/api/memory/some-uuid/flag", params={"pin_priority": 101})
        assert resp.status_code == 422
        fake_backend.flag_memory.assert_not_awaited()

    def test_bootstrap_flagged_receipt_unlocks_scoped_context(self, client):
        flagged = client.get(
            "/api/bootstrap/flagged", headers={"X-Menhir-Namespace": "alpha"},
            params={"reader_id": "scoped-reader", "workspace": "alpha"},
        )
        context = client.post(
            "/api/bootstrap/context", headers={"X-Menhir-Namespace": "alpha"},
            json={"reader_id": "scoped-reader", "workspace": "alpha", "namespace": "alpha"},
        )

        assert flagged.status_code == 200
        assert flagged.json()["bootstrap_selection"] == "workspace:alpha"
        assert context.status_code == 200
        assert context.json()["bootstrap_verified"] is True
        assert context.json()["recent"][0]["uuid"] == "recent-1"

    def test_bootstrap_context_recent_limit_zero_skips_recent_fetch(
        self, client, fake_backend
    ):
        fake_backend.fetch_recent_memories.reset_mock()
        flagged = client.get(
            "/api/bootstrap/flagged", headers={"X-Menhir-Namespace": "alpha"},
            params={"reader_id": "zero-recent-reader", "workspace": "alpha"},
        )
        assert flagged.status_code == 200
        context = client.post(
            "/api/bootstrap/context", headers={"X-Menhir-Namespace": "alpha"},
            json={
                "reader_id": "zero-recent-reader",
                "workspace": "alpha",
                "namespace": "alpha",
                "recent_limit": 0,
            },
        )
        assert context.status_code == 200
        assert context.json()["recent"] == []
        fake_backend.fetch_recent_memories.assert_not_awaited()

    def test_context_forwards_warden_status_and_notice(self, client, fake_backend):
        fake_backend.build_context.return_value = {
            "query": "status check",
            "context": "ctx",
            "token_estimate": 10,
            "memory_count": 1,
            "memory_ids": ["m1"],
            "truncated": False,
            "preset": "knowledge",
            "warden_status": {"state": "executed", "refused": 0},
            "warden_notice": "1 memory flagged",
        }
        resp = client.post(
            "/api/context",
            json={"query": "status check", "include_warden_status": True},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["warden_status"] == {"state": "executed", "refused": 0}
        assert body["warden_notice"] == "1 memory flagged"

        resp_without = client.post(
            "/api/context",
            json={"query": "status check", "include_warden_status": False},
        )
        assert resp_without.status_code == 200
        body_without = resp_without.json()
        assert "warden_status" not in body_without
        assert body_without["warden_notice"] == "1 memory flagged"

    def test_bootstrap_context_defensively_excludes_legacy_structure(
        self, client, fake_backend
    ):
        fake_backend.fetch_recent_memories.return_value = [
            {
                "uuid": "legacy-directory",
                "content": "Directory: src/legacy",
                "source": "project-scan",
                "structure_role": None,
                "user_flagged": False,
            },
            {
                "uuid": "recent-1",
                "content": "semantic recent",
                "source": "codex",
                "structure_role": None,
                "user_flagged": False,
            },
        ]
        flagged = client.get(
            "/api/bootstrap/flagged", headers={"X-Menhir-Namespace": "alpha"},
            params={"reader_id": "legacy-filter-reader", "workspace": "alpha"},
        )
        context = client.post(
            "/api/bootstrap/context", headers={"X-Menhir-Namespace": "alpha"},
            json={
                "reader_id": "legacy-filter-reader",
                "workspace": "alpha",
                "namespace": "alpha",
            },
        )

        assert flagged.status_code == 200
        assert context.status_code == 200
        assert [row["uuid"] for row in context.json()["recent"]] == ["recent-1"]

    def test_recall_with_preset(self, client, fake_backend):
        resp = client.post("/api/recall", json={"query": "test", "preset": "recent", "limit": 5})
        assert resp.status_code == 200
        fake_backend.recall.assert_awaited_once_with(
            "test", preset="recent", limit=5, limit_is_explicit=True, include_session=True,
            include_invalidated=False, namespace=None,
        )

    def test_recall_invalid_preset_returns_422(self, client, fake_backend):
        fake_backend.recall.side_effect = InvalidQueryPresetError(
            "Invalid preset 'brief'. Use: recent, knowledge, emotional, connected, conflict."
        )

        resp = client.post("/api/recall", json={"query": "test", "preset": "brief"})

        assert resp.status_code == 422
        assert resp.json()["detail"] == (
            "Invalid preset 'brief'. Use: recent, knowledge, emotional, connected, conflict."
        )


class TestContext:
    def test_context_basic(self, client, fake_backend):
        resp = client.post("/api/context", json={"query": "how does X work"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["context"] == "Some context"
        assert data["memory_count"] == 2
        fake_backend.build_context.assert_awaited_once_with(
            "how does X work",
            max_tokens=2000,
            preset="knowledge",
            include_scores=False,
            namespace=None,
        )

    def test_context_invalid_preset_returns_422(self, client, fake_backend):
        fake_backend.build_context.side_effect = InvalidQueryPresetError(
            "Invalid preset 'brief'. Use: recent, knowledge, emotional, connected, conflict."
        )

        resp = client.post("/api/context", json={"query": "how", "preset": "brief"})

        assert resp.status_code == 422
        assert resp.json()["detail"] == (
            "Invalid preset 'brief'. Use: recent, knowledge, emotional, connected, conflict."
        )


class TestIngest:
    @pytest.mark.parametrize(
        ("reason", "status", "code"),
        [
            ("retry_key_erased", 410, "erased"),
            ("source_marked", 410, "erased"),
            ("erasing_ops", 503, "erase_in_progress"),
        ],
    )
    def test_ingest_of_erased_content_answers_410_or_503(
        self, client, fake_backend, reason, status, code
    ):
        register_exception_handlers(client.app)
        fake_backend.queue_episode.side_effect = erased_write_refusal(reason)

        response = client.post("/api/memory", json={"episode": "remember this"})

        assert response.status_code == status
        assert (response.json()["code"], response.json()["reason"]) == (code, reason)
        assert response.headers.get("Retry-After") == ("5" if status == 503 else None)

    def test_ingest_returns_saved_id_when_scheduling_is_deferred(self, client, fake_backend):
        fake_backend.queue_episode.return_value = {
            "episode_id": "ep-123",
            "status": "queued",
            "processing_state": "PENDING",
            "warning": "Memory saved. Enrichment is pending queue recovery. Do not resubmit.",
        }

        response = client.post("/api/memory", json={"episode": "saved memory"})

        assert response.status_code == 200
        assert response.json()["episode_id"] == "ep-123"
        assert response.json()["status"] == "queued"
        assert "pending queue recovery" in response.json()["warning"]

    def test_ingest_wait_preserves_storage_failure(self, client, fake_backend):
        fake_backend.queue_episode.return_value = {
            "episode_id": "",
            "status": "failed",
            "error": "storage unavailable",
        }

        response = client.post("/api/memory?wait=true", json={"episode": "unsaved memory"})

        assert response.status_code == 200
        assert response.json()["episode_id"] == ""
        assert response.json()["status"] == "failed"
        assert response.json()["error"] == "storage unavailable"
        assert response.json()["warning"] is None

    def test_ingest_memory_uses_caller_session_defaults(self, client, fake_backend):
        resp = client.post("/api/memory", json={"episode": "user said hello"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["episode_id"] == "ep-123"
        assert data["status"] == "queued"
        assert "session_id" in data
        fake_backend.queue_episode.assert_awaited_once()
        assert fake_backend.queue_episode.await_args.kwargs["user_id"] == "remote-api"

    @pytest.mark.parametrize(
        ("size", "expected_status"),
        [(47_999, 200), (48_000, 200), (48_001, 422)],
    )
    def test_ingest_enforces_episode_hard_char_bound(
        self, client, fake_backend, size, expected_status
    ):
        resp = client.post("/api/memory", json={"episode": "x" * size})
        assert resp.status_code == expected_status
        assert fake_backend.queue_episode.await_count == (1 if expected_status == 200 else 0)

    def test_ingest_rejects_empty_episode(self, client, fake_backend):
        resp = client.post("/api/memory", json={"episode": ""})
        assert resp.status_code == 422
        fake_backend.queue_episode.assert_not_awaited()

    @pytest.mark.parametrize(
        ("size", "expected_status"),
        [(49_999, 200), (50_000, 200), (50_001, 422)],
    )
    def test_ingest_enforces_diff_hard_char_bound(
        self, client, fake_backend, size, expected_status
    ):
        resp = client.post("/api/memory", json={"episode": "x", "diff": "d" * size})
        assert resp.status_code == expected_status
        assert fake_backend.queue_episode.await_count == (1 if expected_status == 200 else 0)

    def test_ingest_with_explicit_session(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={
                "episode": "test",
                "session_id": "my-session",
                "user_id": "claude",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["session_id"] == "my-session"
        fake_backend.queue_episode.assert_awaited_once_with(
            "test",
            user_id="claude",
            session_id="my-session",
            source="remote-api",
            diff=None,
            namespace=None,
            occurred_at=None,
            turn_evidence_uuid=None,
        )

    def test_ingest_wait_uses_episode_processing_wait(self, client, fake_runtime_ctx):
        resp = client.post("/api/memory?wait=true", json={"episode": "user said hello"})
        assert resp.status_code == 200
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing.assert_awaited_once_with(
            "ep-123",
            timeout_s=60.0,
        )


    def test_ingest_forwards_user_statement(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "User has 20 coins", "user_statement": "I have 20 coins"},
        )
        assert resp.status_code == 200
        assert fake_backend.queue_episode.await_args.kwargs["user_statement"] == "I have 20 coins"

    def test_ingest_forwards_store_only_only_when_set(self, client, fake_backend):
        assert client.post("/api/memory", json={"episode": "x", "store_only": True}).status_code == 200
        assert fake_backend.queue_episode.await_args.kwargs["store_only"] is True
        client.post("/api/memory", json={"episode": "x"})
        assert "store_only" not in fake_backend.queue_episode.await_args.kwargs

    def test_ingest_rejects_user_statement_with_turn_evidence_uuid(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "x", "user_statement": "I have 20 coins", "turn_evidence_uuid": "te-1"},
        )
        assert resp.status_code == 400
        fake_backend.queue_episode.assert_not_awaited()

    def test_ingest_rejects_bad_namespace_in_body(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "user said hello", "namespace": "my.project"},
        )
        assert resp.status_code == 400
        assert "my.project" in resp.json()["detail"]
        fake_backend.queue_episode.assert_not_awaited()

    def test_ingest_rejects_bad_namespace_in_header(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "user said hello"},
            headers={"x-menhir-namespace": "my.project"},
        )
        assert resp.status_code == 400
        assert "my.project" in resp.json()["detail"]
        fake_backend.queue_episode.assert_not_awaited()

    def test_ingest_rejects_padded_namespace_with_suggestion(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "user said hello", "namespace": " team-notes "},
        )
        assert resp.status_code == 400
        assert "Did you mean" in resp.json()["detail"]
        fake_backend.queue_episode.assert_not_awaited()

    @pytest.mark.parametrize(
        ("body_namespace", "expected_namespace"),
        [("team-notes", "team-notes"), ("default", "default"), (None, None)],
    )
    def test_ingest_forwards_good_namespace_unchanged(
        self, client, fake_backend, body_namespace, expected_namespace
    ):
        payload: dict[str, object] = {"episode": "user said hello"}
        if body_namespace is not None:
            payload["namespace"] = body_namespace
        resp = client.post("/api/memory", json=payload)
        assert resp.status_code == 200
        assert fake_backend.queue_episode.await_args.kwargs["namespace"] == expected_namespace

    def test_ingest_rejects_unparseable_occurred_at(self, client, fake_backend):
        resp = client.post(
            "/api/memory",
            json={"episode": "user said hello", "occurred_at": "last tuesday"},
        )
        assert resp.status_code == 400
        assert "ISO-8601" in resp.json()["detail"]
        fake_backend.queue_episode.assert_not_awaited()

    @pytest.mark.parametrize(
        "occurred_at",
        ["2026-03-04T09:30:00Z", "2026-03-04", ""],
    )
    def test_ingest_accepts_iso_occurred_at_and_forwards_it(
        self, client, fake_backend, occurred_at
    ):
        resp = client.post(
            "/api/memory",
            json={"episode": "user said hello", "occurred_at": occurred_at},
        )
        assert resp.status_code == 200
        assert fake_backend.queue_episode.await_args.kwargs["occurred_at"] == occurred_at


class TestDeleteAndFlag:
    def test_delete_memory(self, client, fake_backend):
        fake_backend.erase_memory = AsyncMock(return_value={"reason": "erased"})
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == {"uuid": "some-uuid", "deleted": True, "reason": "erased"}
        fake_backend.erase_memory.assert_awaited_once_with("some-uuid")

    def test_delete_memory_graph_already_absent_is_deleted(self, client, fake_backend):
        fake_backend.erase_memory = AsyncMock(return_value={"reason": "graph_already_absent"})
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == {
            "uuid": "some-uuid",
            "deleted": True,
            "reason": "graph_already_absent",
        }

    @pytest.mark.parametrize(
        "reason",
        [
            "nothing_to_erase",
            "residual_content_after_purge",
            "erased_incomplete",
            "prepare_failed",
            "invalid_target",
            "some_reason_added_later",
        ],
    )
    def test_delete_memory_reports_unsuccessful_reason(self, client, fake_backend, reason):
        fake_backend.erase_memory = AsyncMock(return_value={"reason": reason})
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == {"uuid": "some-uuid", "deleted": False, "reason": reason}

    def test_delete_memory_reports_why_an_erase_was_incomplete(self, client, fake_backend):
        # A pinned client naming another namespace's evidence gets the generic `erased_incomplete`;
        # only this list names why.
        fake_backend.erase_memory = AsyncMock(return_value={
            "reason": "erased_incomplete", "incomplete_reasons": ["foreign_target"]})
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == {
            "uuid": "some-uuid",
            "deleted": False,
            "reason": "erased_incomplete",
            "incomplete_reasons": ["foreign_target"],
        }

    def test_delete_memory_without_reason_is_not_deleted(self, client, fake_backend):
        fake_backend.erase_memory = AsyncMock(return_value={})
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == {"uuid": "some-uuid", "deleted": False, "reason": None}

    @pytest.mark.parametrize(
        ("outcome", "expected"),
        [
            (
                {"reason": "erased", "op_id": "op-1"},
                {"uuid": "some-uuid", "deleted": True, "reason": "erased", "op_id": "op-1"},
            ),
            (
                {"reason": "nothing_to_erase", "op_id": "op-1"},
                {
                    "uuid": "some-uuid",
                    "deleted": False,
                    "reason": "nothing_to_erase",
                    "op_id": "op-1",
                },
            ),
            (
                {
                    "reason": "erased_incomplete",
                    "op_id": "op-1",
                    "incomplete_reasons": ["unaddressable_content"],
                },
                {
                    "uuid": "some-uuid",
                    "deleted": False,
                    "reason": "erased_incomplete",
                    "op_id": "op-1",
                    "incomplete_reasons": ["unaddressable_content"],
                },
            ),
            (
                {"reason": "residual_content_after_purge", "op_id": "op-1", "residual": {"memory": 1}},
                {
                    "uuid": "some-uuid",
                    "deleted": False,
                    "reason": "residual_content_after_purge",
                    "op_id": "op-1",
                },
            ),
        ],
        ids=["erased", "nothing_to_erase", "erased_incomplete", "residual"],
    )
    def test_delete_memory_reports_its_own_erase_id(self, client, fake_backend, outcome, expected):
        fake_backend.erase_memory = AsyncMock(return_value=outcome)
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert resp.json() == expected

    @pytest.mark.parametrize(
        "outcome",
        [
            {"reason": "erased_incomplete", "incomplete_reasons": ["foreign_target"]},
            {"reason": "erased"},
            {"reason": "invalid_target"},
            {"reason": "erased", "op_id": ""},
        ],
        ids=["foreign_target", "no_op_id", "never_started", "empty_op_id"],
    )
    def test_delete_memory_omits_op_id_without_its_own_erase(
        self, client, fake_backend, outcome
    ):
        fake_backend.erase_memory = AsyncMock(return_value=outcome)
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        assert "op_id" not in resp.json()

    @pytest.mark.parametrize("reason", ["erase_in_progress", "erase_needs_operator"])
    def test_delete_memory_never_reports_the_blocking_erases_id(
        self, client, fake_backend, reason
    ):
        from menhir.services.erasure_resend import unfinished_reply

        fake_backend.erase_memory = AsyncMock(return_value=unfinished_reply(reason, "op-other"))
        resp = client.delete("/api/memory/some-uuid")
        assert resp.status_code == 200
        body = resp.json()
        assert body["reason"] == reason
        assert "op_id" not in body

    def test_delete_memory_namespace_erase_unfinished_is_refused(
        self, fake_backend, fake_runtime_ctx
    ):
        from menhir.api.server_support import register_exception_handlers
        from menhir.services.erasure_resend import unfinished_reply

        outcome = unfinished_reply("namespace_erase_unfinished", "op-1")
        fake_backend.erase_memory = AsyncMock(return_value=outcome)
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(router)
        app.state.runtime_ctx = fake_runtime_ctx
        from menhir.api import (
            routes_bootstrap,
            routes_ingest,
            routes_mutations,
            routes_recall,
        )

        _patches = [
            patch.object(m, "_get_backend", return_value=fake_backend)
            for m in (routes_bootstrap, routes_ingest, routes_mutations, routes_recall)
        ]
        for _patch in _patches:
            _patch.start()
        try:
            resp = TestClient(app).delete("/api/memory/some-uuid")
        finally:
            for _patch in _patches:
                _patch.stop()
        assert resp.status_code == 409
        body = resp.json()
        assert body["error"] == "EraseRefused"
        assert body["code"] == "erase_refused"
        assert body["detail"] == outcome["diagnostics"]["message"]
        assert body["reason"] == "namespace_erase_unfinished"
        assert body["op_id"] == "op-1"
        assert "deleted" not in body

    def test_flag_memory(self, client, fake_backend):
        resp = client.post("/api/memory/some-uuid/flag")
        assert resp.status_code == 200
        assert resp.json()["flagged"] is True
        fake_backend.flag_memory.assert_awaited_once_with("some-uuid")

    def test_unflag_memory(self, client, fake_backend):
        resp = client.post("/api/memory/some-uuid/unflag")
        assert resp.status_code == 200
        assert resp.json()["unflagged"] is True
        fake_backend.unflag_memory.assert_awaited_once_with("some-uuid")


class TestTurnEvidence:
    def _record_mock(self, fake_runtime_ctx):
        return fake_runtime_ctx.built.graph_adapter.record_turn_evidence

    def test_accepts_old_payload_shape(self, client, fake_runtime_ctx):
        # Back-compat: a pre-provenance client sends no source_client/hook_version and still works;
        # those kwargs are forwarded as None.
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "role": "user", "declarant": "user", "session_id": "s1", "namespace": "proj",
            "source_kind": "claude_code_hook", "triage_reason": ["number", "i_have"],
            "triage_version": "claude-hook-v1",
        })
        assert resp.status_code == 200
        assert resp.json()["turn_id"] == "te-1" and resp.json()["created"] is True
        kwargs = self._record_mock(fake_runtime_ctx).call_args.kwargs
        assert kwargs["source_client"] is None and kwargs["hook_version"] is None
        assert kwargs["source_kind"] == "claude_code_hook"

    def test_accepts_new_metadata_fields(self, client, fake_runtime_ctx):
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "session_id": "s1", "namespace": "proj",
            "source_kind": "claude_code_hook", "source_client": "claude_code",
            "hook_version": "menhir-turn-evidence-hook-v1",
            "triage_reason": ["number"], "triage_version": "claude-hook-v1",
            "metadata": {"project_root": "/repo", "git_branch": "main",
                         "git_commit": "abc1234", "prompt_hash": "deadbeef"},
        })
        assert resp.status_code == 200
        kwargs = self._record_mock(fake_runtime_ctx).call_args.kwargs
        assert kwargs["source_client"] == "claude_code"
        assert kwargs["hook_version"] == "menhir-turn-evidence-hook-v1"
        assert kwargs["metadata"]["git_branch"] == "main"
        assert kwargs["metadata"]["project_root"] == "/repo"

    def test_dotted_capture_namespace_is_still_accepted(self, client, fake_runtime_ctx):
        """Capture hooks send raw folder names; a 400 here would lose the capture."""
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "role": "user", "session_id": "s1", "namespace": "cth.mcp.delegate",
        })
        assert resp.status_code == 200
        assert self._record_mock(fake_runtime_ctx).call_args.kwargs["namespace"] == (
            "cth.mcp.delegate"
        )

    def test_accepts_replay_world_time(self, client, fake_runtime_ctx):
        self._record_mock(fake_runtime_ctx).return_value = {
            "turn_id": "te-historic",
            "created": True,
            "recorded_at": "2026-07-29T13:00:00Z",
            "occurred_at": "2023-11-30T20:25:00Z",
        }
        resp = client.post("/api/turn-evidence", json={
            "text": "I have added 25 postcards.",
            "namespace": "proj",
            "occurred_at": "2023-11-30T20:25:00Z",
        })

        assert resp.status_code == 200
        assert resp.json()["occurred_at"] == "2023-11-30T20:25:00Z"
        assert self._record_mock(fake_runtime_ctx).call_args.kwargs["occurred_at"] == (
            "2023-11-30T20:25:00Z"
        )

    def test_missing_text_returns_400(self, client):
        resp = client.post("/api/turn-evidence", json={"text": "   "})
        assert resp.status_code == 400

    def test_blank_declarant_is_normalised_to_none(self, client, fake_runtime_ctx):
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "role": "user", "declarant": "   ", "session_id": "s1", "namespace": "proj",
        })
        assert resp.status_code == 200
        kwargs = self._record_mock(fake_runtime_ctx).call_args.kwargs
        assert kwargs["declarant"] is None

    def test_invalid_declarant_is_rejected(self, client, fake_runtime_ctx):
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "role": "user", "declarant": "bogus", "session_id": "s1", "namespace": "proj",
        })
        assert resp.status_code == 400
        self._record_mock(fake_runtime_ctx).assert_not_called()

    def test_declarant_is_case_normalised_not_rejected(self, client, fake_runtime_ctx):
        """Catches 'User' returning 400 instead of reaching the repository as 'user'."""
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.",
            "role": "user", "declarant": " User ", "session_id": "s1", "namespace": "proj",
        })
        assert resp.status_code == 200
        assert self._record_mock(fake_runtime_ctx).call_args.kwargs["declarant"] == "user"

    def test_refused_write_is_503_with_retry_after(self, client, fake_runtime_ctx):
        """Catches a write refused by a running erase not answering 503 with Retry-After."""
        register_exception_handlers(client.app)
        self._record_mock(fake_runtime_ctx).side_effect = erased_write_refusal("erasing_ops")
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.", "role": "user", "namespace": "proj",
        })
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "5"
        assert "not stored" in resp.json()["detail"]
        assert "movies" not in resp.json()["detail"]
        assert resp.json()["code"] == "erase_in_progress"
        assert resp.json()["reason"] == "erasing_ops"

    def test_erased_write_is_410_without_retry_after(self, client, fake_runtime_ctx):
        register_exception_handlers(client.app)
        self._record_mock(fake_runtime_ctx).side_effect = erased_write_refusal("retry_key_erased")
        resp = client.post("/api/turn-evidence", json={
            "text": "I have 25 movies on my watch list.", "role": "user", "namespace": "proj",
        })
        assert resp.status_code == 410
        assert "Retry-After" not in resp.headers
        assert (resp.json()["code"], resp.json()["reason"]) == ("erased", "retry_key_erased")
        assert "movies" not in resp.text and "proj" not in resp.text


class TestStats:
    def test_stats(self, client, fake_backend):
        resp = client.get("/api/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert data["queue_depth"] == 5
        assert data["enrichment_enabled"] is True
        assert data["scheduler"]["running"] is True
        fake_backend.fetch_operation_stats.assert_awaited_once_with(since_hours=24)
        fake_backend.fetch_enrichment_rate.assert_awaited_once_with(since_hours=24)
        fake_backend.get_queue_depth.assert_awaited_once()
        fake_backend.scheduler_status_snapshot.assert_awaited_once()


class TestPhase3:
    def test_run_invokes_consolidation_and_reports_metrics(self, client):
        consolidate = AsyncMock(
            return_value={
                "namespaces_dirty": 1,
                "namespaces_processed": 1,
                "views_written": 2,
                "abstained": 0,
                "corrections_applied": 0,
                "llm_calls": 6,
                "scalar_llm_calls": 3,
                "scalar_namespaces_processed": 1,
                "scalar_states_written": 2,
                "scalar_advisory": 1,
                "scalar_repair_pending": 0,
            }
        )
        with patch(
            "menhir.infrastructure.sync_llm.make_sync_chat",
            return_value=lambda prompt, user: "x",
        ), patch(
            "menhir.infrastructure.view_embedder.make_view_embedder", return_value=None
        ), patch(
            "menhir.services.scheduler_tasks.consolidate_personal_memory", new=consolidate
        ):
            resp = client.post("/api/phase3/run", json={"namespace": "ns-bench", "k": 3})
        assert resp.status_code == 200
        data = resp.json()
        assert data["phase3_selected"] is True
        assert data["views_written"] == 2
        assert data["llm_calls"] == 6
        assert data["scalar_llm_calls"] == 3
        assert data["scalar_enabled"] is True
        assert data["scalar_states_written"] == 2
        assert consolidate.await_args.kwargs["namespaces"] == ["ns-bench"]
        assert consolidate.await_args.kwargs["k"] == 3
        assert consolidate.await_args.kwargs["enable_scalar_state"] is True
        assert consolidate.await_args.kwargs["scalar_state_perceiver_version"] == "v2"
        assert consolidate.await_args.kwargs["scalar_history_enabled"] is True

    def test_run_ignores_retired_counter_state_field(self, client):
        consolidate = AsyncMock(return_value={"scalar_namespaces_processed": 1, "llm_calls": 3})
        with patch(
            "menhir.infrastructure.sync_llm.make_sync_chat",
            return_value=lambda prompt, user: "x",
        ), patch(
            "menhir.infrastructure.view_embedder.make_view_embedder", return_value=None
        ), patch(
            "menhir.services.scheduler_tasks.consolidate_personal_memory", new=consolidate
        ):
            resp = client.post(
                "/api/phase3/run",
                json={"namespace": "ns-bench", "counter_state": True},
            )
        assert resp.status_code == 200
        assert "enable_counter_state" not in consolidate.await_args.kwargs
        assert consolidate.await_args.kwargs["enable_scalar_state"] is True
        assert "enable_event_history" not in consolidate.await_args.kwargs

    def test_run_503_when_no_chat_provider(self, client):
        with patch(
            "menhir.infrastructure.sync_llm.make_sync_chat", return_value=None
        ), patch(
            "menhir.infrastructure.view_embedder.make_view_embedder", return_value=None
        ):
            resp = client.post("/api/phase3/run", json={"namespace": "ns-bench"})
        assert resp.status_code == 503

    def test_run_requires_namespace(self, client):
        resp = client.post("/api/phase3/run", json={"namespace": ""})
        assert resp.status_code == 422

    def test_run_reports_archived_event_history_fields_as_fixed_defaults(self, client):
        consolidate = AsyncMock(return_value={})
        with patch(
            "menhir.infrastructure.sync_llm.make_sync_chat",
            return_value=lambda prompt, user: "x",
        ), patch(
            "menhir.infrastructure.view_embedder.make_view_embedder", return_value=None
        ), patch(
            "menhir.services.scheduler_tasks.consolidate_personal_memory", new=consolidate
        ):
            resp = client.post("/api/phase3/run", json={"namespace": "ns-bench"})
        assert resp.status_code == 200
        kwargs = consolidate.await_args.kwargs
        assert "enable_event_history" not in kwargs
        assert "event_batch_size" not in kwargs
        data = resp.json()
        assert data["event_history_enabled"] is False
        assert data["event_dirty_after"] is None
        for key in (
            "event_namespaces_processed",
            "event_namespaces_failed",
            "event_assertions_recorded",
            "event_assertions_created",
            "event_views_rebuilt",
            "event_llm_calls",
        ):
            assert data[key] == 0

    def test_status_reports_dirty_and_evidence(self, client):
        resp = client.get("/api/phase3/status", params={"namespace": "ns-bench"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["dirty"] is True
        assert data["turn_evidence"] == 2

    def test_views_splits_user_views_from_perception_receipts(self, client):
        resp = client.get("/api/views", params={"namespace": "ns-bench"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1
        view = data["views"][0]
        assert view["subject"] == "movies"
        assert view["value"] == 20
        # history carries the superseded 25 with expired_at set
        assert len(view["superseded"]) == 1
        assert view["superseded"][0]["value"] == 25
        assert view["superseded"][0]["expired_at"] is not None
        assert len(data["receipts"]) == 1
        assert data["receipts"][0]["subject"] == "perception"

    def test_reset_purges_partition_and_turn_evidence(self, client, fake_backend):
        fake_backend.reset_namespace = AsyncMock(return_value={
            "namespace": "ns-bench", "nodes_deleted": 7, "turn_evidence_deleted": 3,
        })
        resp = client.post("/api/phase3/reset", params={"namespace": "ns-bench"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["nodes_deleted"] == 7
        assert data["turn_evidence_deleted"] == 3
        fake_backend.reset_namespace.assert_awaited_once_with("ns-bench")

    def test_reset_reply_carries_the_erase_id_when_the_backend_returns_one(
        self, client, fake_backend
    ):
        fake_backend.reset_namespace = AsyncMock(return_value={
            "namespace": "ns-bench", "nodes_deleted": 7, "turn_evidence_deleted": 3,
            "op_id": "erase-1234",
        })
        resp = client.post("/api/phase3/reset", params={"namespace": "ns-bench"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["op_id"] == "erase-1234"
        assert data["nodes_deleted"] == 7
        assert data["turn_evidence_deleted"] == 3

    def test_reset_reply_omits_the_op_id_key_when_the_erase_has_none(
        self, client, fake_backend
    ):
        fake_backend.reset_namespace = AsyncMock(return_value={
            "namespace": "ns-bench", "nodes_deleted": 7, "turn_evidence_deleted": 3,
        })
        resp = client.post("/api/phase3/reset", params={"namespace": "ns-bench"})
        assert resp.status_code == 200
        data = resp.json()
        assert "op_id" not in data
        assert data["nodes_deleted"] == 7
        assert data["turn_evidence_deleted"] == 3

    def test_reset_refuses_default_namespace(self, client, fake_backend):
        fake_backend.reset_namespace = AsyncMock(side_effect=ValueError(
            "refusing to delete the default/shared namespace: 'default'"
        ))
        resp = client.post("/api/phase3/reset", params={"namespace": "default"})
        assert resp.status_code == 400


class TestRecallDefaults:
    def test_rest_recall_includes_fresh_session_memories_by_default(self, client, fake_backend):
        """Cold-start finding: write one memory, read it back over REST -> must not be empty."""
        client.post("/api/recall", json={"query": "fresh"})
        assert fake_backend.recall.await_args.kwargs["include_session"] is True

    def test_rest_recall_can_still_ask_for_promoted_only(self, client, fake_backend):
        client.post("/api/recall", json={"query": "fresh", "include_session": False})
        assert fake_backend.recall.await_args.kwargs["include_session"] is False


class TestMemoryWaitReportsTerminalState:
    """Cold-start finding: `?wait=true` said `queued` for a write whose enrichment had already
    failed for good; the only trace was in the server log."""

    def test_ready_after_wait(self, client, fake_runtime_ctx):
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing = AsyncMock(
            return_value={"processing_state": "READY"}
        )
        data = client.post("/api/memory?wait=true", json={"episode": "x"}).json()
        assert data["status"] == "ready" and data["error"] is None and data["timed_out"] is False

    def test_failed_after_wait_carries_error_and_retry_class(self, client, fake_runtime_ctx):
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing = AsyncMock(
            return_value={
                "processing_state": "FAILED",
                "processing_error": "CombinedExtractionCollapsedError: relationless_extraction",
            }
        )
        data = client.post("/api/memory?wait=true", json={"episode": "x"}).json()
        assert data["status"] == "failed"
        assert "relationless_extraction" in data["error"]
        assert data["retry"] in {"retryable", "manual_review", "terminal"}
        assert data["timed_out"] is False

    def test_timeout_keeps_pending_state_and_flags_it(self, client, fake_runtime_ctx):
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing = AsyncMock(
            return_value={"processing_state": "ENRICHING"}
        )
        data = client.post("/api/memory?wait=true", json={"episode": "x"}).json()
        assert data["status"] == "enriching" and data["timed_out"] is True

    def test_no_wait_keeps_queue_status(self, client, fake_runtime_ctx):
        data = client.post("/api/memory", json={"episode": "x"}).json()
        assert data["status"] == "queued" and data["timed_out"] is False and data["error"] is None


class TestMemoryWaitEntitiesLinked:
    def test_ready_counts_entities_on_the_resolved_graphiti_episode(self, client, fake_runtime_ctx):
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing = AsyncMock(
            return_value={"processing_state": "READY", "resolved_episode_uuid": "graphiti-ep-9"}
        )
        seen: list[str] = []

        def _fetch(uuid: str) -> list[str]:
            seen.append(uuid)
            return ["e1", "e2", "e3"]

        fake_runtime_ctx.built.graph_adapter = SimpleNamespace(fetch_linked_entity_uuids_for_episode=_fetch)
        data = client.post("/api/memory?wait=true", json={"episode": "x"}).json()
        assert data["status"] == "ready" and data["entities_linked"] == 3
        assert seen == ["graphiti-ep-9"], "must count on Graphiti's episode, not Menhir's anchor"

    def test_ready_with_zero_entities_is_visible(self, client, fake_runtime_ctx):
        fake_runtime_ctx.built.ingest_service.wait_for_episode_processing = AsyncMock(
            return_value={"processing_state": "READY", "resolved_episode_uuid": "graphiti-ep-0"}
        )
        fake_runtime_ctx.built.graph_adapter = SimpleNamespace(fetch_linked_entity_uuids_for_episode=lambda u: [])
        data = client.post("/api/memory?wait=true", json={"episode": "SMOKE TEST: meta"}).json()
        assert data["status"] == "ready" and data["entities_linked"] == 0

    def test_failed_or_unwaited_has_no_count(self, client, fake_runtime_ctx):
        data = client.post("/api/memory", json={"episode": "x"}).json()
        assert data["entities_linked"] is None


class TestBackendRefusalsOnNamedRoutes:
    """#132, REST surface. A backend ValueError is a refusal with a message the caller needs;
    without the app-level handler the catch-all answered 500 "An unexpected server error
    occurred" on every route that did not hand-roll its own mapping."""

    @pytest.fixture
    def app_client(self, fake_backend, fake_runtime_ctx):
        from menhir.api.server_support import register_exception_handlers

        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(router)
        app.state.runtime_ctx = fake_runtime_ctx
        from menhir.api import routes_bootstrap, routes_ingest, routes_mutations, routes_recall

        _patches = [
            patch.object(m, "_get_backend", return_value=fake_backend)
            for m in (routes_bootstrap, routes_ingest, routes_mutations, routes_recall)
        ]
        for _patch in _patches:
            _patch.start()
        try:
            # raise_server_exceptions=False: behave like uvicorn and return the 500 the
            # catch-all produces, instead of re-raising into the test.
            yield TestClient(app, raise_server_exceptions=False)
        finally:
            for _patch in _patches:
                _patch.stop()

    def test_flag_structural_refusal_is_400_with_the_message(self, app_client, fake_backend):
        fake_backend.flag_memory = AsyncMock(
            side_effect=ValueError(
                "Cannot flag structural graph node (role=file). Flag semantic memories only."
            )
        )
        resp = app_client.post("/api/memory/some-uuid/flag")
        assert resp.status_code == 400
        body = resp.json()
        assert body["code"] == "bad_request"
        assert "Cannot flag structural graph node (role=file)" in body["detail"]

    def test_unflag_ownership_refusal_is_403_with_the_message(self, app_client, fake_backend):
        fake_backend.unflag_memory = AsyncMock(
            side_effect=PermissionError("Refused: memory some-uuid belongs to another namespace.")
        )
        resp = app_client.post("/api/memory/some-uuid/unflag")
        assert resp.status_code == 403
        assert "belongs to another namespace" in resp.json()["detail"]

    def test_a_real_fault_is_still_a_500_without_its_message(self, app_client, fake_backend):
        fake_backend.flag_memory = AsyncMock(side_effect=RuntimeError("neo4j connection reset"))
        resp = app_client.post("/api/memory/some-uuid/flag")
        assert resp.status_code == 500
        assert "neo4j" not in resp.text
@pytest.mark.parametrize("state,note", [
    ({"status": "completed"}, "not an outstanding obligation"),
    ({"artifact_status": "historical", "superseded_by": "new"}, "not current guidance"),
    ({"status": "open"}, None), ({}, None),
])
def test_rest_recall_preserves_lifecycle(client, fake_backend, state, note):
    result = fake_backend.recall.return_value
    result["results"][0].update(state)
    response = client.post("/api/recall", json={"query": "test query"})
    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["content"] == "Dog named Miso"
    for key, value in state.items():
        assert item[key] == value
    if note:
        assert note in item["lifecycle_note"]
    else:
        assert item.get("lifecycle_note") is None
def test_rest_bootstrap_context_keeps_lifecycle_state(client, fake_backend):
    state = {"artifact_status": "historical", "superseded_by": "replacement"}
    fake_backend.recall.return_value["results"][0].update(state)
    fake_backend.fetch_recent_memories.return_value[0].update(status="completed")
    headers = {"X-Menhir-Namespace": "alpha"}
    flagged = client.get(
        "/api/bootstrap/flagged", headers=headers,
        params={"reader_id": "history-reader", "workspace": "alpha"},
    )
    assert flagged.status_code == 200
    response = client.post("/api/bootstrap/context", headers=headers, json={
        "reader_id": "history-reader", "workspace": "alpha", "namespace": "alpha", "query": "report",
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["relevant"][0]["superseded_by"] == "replacement"
    assert "not current guidance" in payload["relevant"][0]["lifecycle_note"]
    assert payload["recent"][0]["status"] == "completed"
    assert "not an outstanding obligation" in payload["recent"][0]["lifecycle_note"]


@pytest.mark.parametrize("show", [False, True])
def test_recall_warden_status_is_opt_in_but_notice_is_always_visible(client, fake_backend, show):
    fake_backend.recall.return_value.update(warden_status={"state": "failed"}, warden_notice="Warden checks failed.")
    response = client.post("/api/recall", json={"query": "config", "include_warden_status": show})
    assert response.status_code == 200
    payload = response.json()
    assert ("warden_status" in payload) is show
    assert payload["warden_notice"] == "Warden checks failed."
    assert fake_backend.recall.call_args.kwargs.get("include_warden_status", False) is show


@pytest.mark.parametrize("show", [False, True])
def test_context_forwards_optional_warden_status(client, fake_backend, show):
    response = client.post("/api/context", json={"query": "config", "include_warden_status": show})
    assert response.status_code == 200
    assert fake_backend.build_context.call_args.kwargs.get("include_warden_status", False) is show


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ({}, {}),
        ({"limit": 1}, {"limit": 1}),
        ({"counted_verdict_limit": 0}, {"counted_verdict_limit": 0}),
        ({"limit": 50, "counted_verdict_limit": 50}, {"limit": 50, "counted_verdict_limit": 50}),
    ],
)
def test_context_forwards_recall_limits_only_when_set(client, fake_backend, given, expected):
    response = client.post("/api/context", json={"query": "config", **given})
    assert response.status_code == 200
    kwargs = fake_backend.build_context.call_args.kwargs
    assert {k: v for k, v in kwargs.items() if k in {"limit", "counted_verdict_limit"}} == expected
    assert "limit_is_explicit" not in kwargs


@pytest.mark.parametrize(
    "given",
    [{"limit": 0}, {"limit": 51}, {"counted_verdict_limit": -1}, {"counted_verdict_limit": 51}],
)
def test_context_rejects_out_of_range_limits(client, fake_backend, given):
    fake_backend.build_context.reset_mock()
    response = client.post("/api/context", json={"query": "config", **given})
    assert response.status_code == 422
    fake_backend.build_context.assert_not_called()


def test_invalid_cutoff_returns_validation_error_and_future_annotation_is_serialized(client, fake_backend):
    from menhir.domain.temporal import InvalidTemporalCutoff

    fake_backend.recall.side_effect = InvalidTemporalCutoff("Invalid temporal cutoff")
    invalid = client.post("/api/recall", json={"query": "plans as of 2026-02-30"})
    assert invalid.status_code == 422 and "temporal cutoff" in invalid.json()["detail"]

    fake_backend.recall.side_effect = None
    fake_backend.recall.return_value = {"results": [
        {"uuid": "future", "name": "future", "content": "scheduled", "scope": "PERSISTENT",
         "memory_type": "SEMANTIC", "final_score": 0.8, "warden_label": "future",
         "temporal_facts": [{"fact": "scheduled", "temporal_role": "future", "is_current_belief": False}]}
    ]}
    response = client.post("/api/recall", json={"query": "plans as of 2099-01-01"})
    assert response.status_code == 200
    [row] = response.json()["results"]
    assert row["warden_label"] == "future"
    assert row["temporal_facts"][0]["is_current_belief"] is False


class TestOwnEraseId:
    def test_returns_the_outcomes_own_op_id(self):
        assert own_erase_id({"reason": "erased", "op_id": "op-1"}) == "op-1"
        assert own_erase_id({"reason": "residual_content_after_purge", "op_id": "op-2"}) == "op-2"

    @pytest.mark.parametrize(
        "outcome",
        [
            {},
            {"reason": "erased"},
            {"reason": "invalid_target"},
            {"reason": "prepare_failed"},
            {"reason": "erased", "op_id": ""},
            {"reason": "erased", "op_id": None},
            {"reason": "erased", "op_id": 7},
            {"reason": "erased", "dry_run": True},
        ],
        ids=[
            "empty",
            "no_op_id",
            "never_started",
            "prepare_failed",
            "empty_op_id",
            "null_op_id",
            "non_str_op_id",
            "dry_run",
        ],
    )
    def test_no_own_op_id_is_none(self, outcome):
        assert own_erase_id(outcome) is None

    @pytest.mark.parametrize(
        "reason",
        ["namespace_erase_unfinished", "erase_in_progress", "erase_needs_operator"],
    )
    def test_the_blocking_erases_id_is_never_its_own(self, reason):
        from menhir.services.erasure_resend import unfinished_reply

        assert own_erase_id(unfinished_reply(reason, "op-blocking")) is None

    def test_every_refusal_naming_a_blocking_erase_is_excluded(self):
        from menhir.domain.erasure import BLOCKING_ERASE_REASONS
        from menhir.services import erasure_resend

        assert BLOCKING_ERASE_REASONS == set(erasure_resend._MESSAGES)


@pytest.mark.parametrize("char", ["q", "😀"])
def test_recall_length_limit_precedes_backend(client, fake_backend, char) -> None:
    response = client.post("/api/recall", json={"query": char * 8001})
    assert response.status_code == 422
    fake_backend.recall.assert_not_awaited()

    query = char * 8000
    assert client.post("/api/recall", json={"query": query}).status_code == 200
    assert fake_backend.recall.await_args.args[0] == query


@pytest.mark.asyncio
async def test_oversized_recall_stops_before_pipeline(monkeypatch) -> None:
    from menhir.services import recall_service

    pipeline = AsyncMock()
    monkeypatch.setattr(recall_service, "run_recall", pipeline)
    service = recall_service.RecallService(
        graphiti_client=Mock(), graph_adapter=Mock(), scoring_service=Mock(),
    )
    with pytest.raises(ValueError, match="8000"):
        await service.recall("q" * 8001)
    pipeline.assert_not_awaited()


@pytest.mark.parametrize("field,value", [
    ("text", "x" * 48001), ("session_id", "s" * 513), ("source_id", "a" * 513),
    ("cwd", "/" * 4097), ("transcript_path", "/" * 4097), ("triage_reason", ["r"] * 65),
    ("triage_reason", ["x" * 513]), ("metadata", {"k": "€" * 5458 + "xx"}),
])
def test_turn_limits_precede_dispatch(client, fake_runtime_ctx, field, value):
    response = client.post("/api/turn-evidence", json={"text": "turn", field: value})
    assert response.status_code == 422
    fake_runtime_ctx.built.graph_adapter.record_turn_evidence.assert_not_called()


def test_turn_capture_accepts_full_input_budget(client, fake_runtime_ctx):
    body = {"text": "x" * 48000, "metadata": {"k": "€" * 5458 + "x"},
            "source_id": "/" * 4096, "transcript_path": "/" * 4096}
    assert client.post("/api/turn-evidence", json=body).status_code == 200
    assert fake_runtime_ctx.built.graph_adapter.record_turn_evidence.call_args.kwargs["text"] == body["text"]
