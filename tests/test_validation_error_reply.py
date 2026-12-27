"""The REST 422 reply must not echo the request back to the caller.

The validation handler used to put `exc.errors()` straight into the response body, which
echoed the caller's raw input and the `ctx` exception object. These tests build an app with
the real handlers and the real REST routes, and use `raise_server_exceptions=False` so a
non-serializable error entry shows up as a 500 instead of being re-raised into the test.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from menhir.api.routes import router
from menhir.api.server_support import register_exception_handlers

ENTRY_KEYS = {"type", "loc", "msg"}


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
    backend.queue_episode = AsyncMock(
        return_value={
            "episode_id": "ep-123",
            "status": "queued",
            "nodes_touched": 0,
            "edges_touched": 0,
        }
    )
    return backend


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
    built = SimpleNamespace(
        ingest_service=SimpleNamespace(),
        lifecycle_service=SimpleNamespace(),
    )
    return SimpleNamespace(
        built=built,
        session=SimpleNamespace(session_id="process-session", user_id="claude-code"),
        capabilities=capabilities,
    )


@pytest.fixture
def app_client(fake_backend, fake_runtime_ctx):
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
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
        # raise_server_exceptions=False: behave like uvicorn, so a non-serializable error
        # entry surfaces as the 500 it would be in production.
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        for _patch in _patches:
            _patch.stop()


def test_empty_source_memory_sources_is_422_not_500(app_client) -> None:
    response = app_client.post(
        "/api/recall",
        json={"query": "what do I know about Miso", "source_memory_sources": []},
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert errors
    for entry in errors:
        assert set(entry) == ENTRY_KEYS
    assert any("source_memory_sources" in entry["loc"] for entry in errors)


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/plain", b"what do I know about Miso"),
        ("application/octet-stream", b"\xff"),
    ],
)
def test_non_json_body_to_memory_is_422_not_500(
    app_client, content_type: str, body: bytes
) -> None:
    response = app_client.post(
        "/api/memory",
        content=body,
        headers={"Content-Type": content_type},
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert errors
    for entry in errors:
        assert set(entry) == ENTRY_KEYS


def test_wrong_typed_field_does_not_echo_the_private_sentence(app_client) -> None:
    private_sentence = "My passport number is X1234567 and it lives in the blue drawer."
    response = app_client.post(
        "/api/memory",
        # The sentence sits inside the wrong-typed value, which `input` would echo.
        json={"episode": {"note": private_sentence}},
    )

    assert response.status_code == 422
    assert private_sentence not in response.text
    assert "X1234567" not in response.text


def test_every_error_entry_has_exactly_type_loc_msg(app_client) -> None:
    response = app_client.post(
        "/api/recall",
        json={"query": 42, "limit": "many", "source_memory_sources": []},
    )

    assert response.status_code == 422
    errors = response.json()["errors"]
    assert len(errors) >= 2
    for entry in errors:
        assert set(entry) == ENTRY_KEYS
        assert isinstance(entry["type"], str)
        assert isinstance(entry["loc"], list)
        assert isinstance(entry["msg"], str)
