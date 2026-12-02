"""archolith-menhir-client against a mock transport: paths, headers, bodies and errors."""

from __future__ import annotations

import json

import httpx
import pytest

from menhir_client import CLIENT_OPERATIONS, MenhirClient, MenhirError


def _client(handler, **kwargs) -> MenhirClient:
    http = httpx.AsyncClient(base_url="http://menhir.test", transport=httpx.MockTransport(handler))
    return MenhirClient("http://menhir.test", http_client=http, **kwargs)


@pytest.mark.asyncio
async def test_calls_the_mapped_operation_and_drops_unset_arguments() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"items": []})

    async with _client(handler) as client:
        assert await client.recall("why", namespace="ns") == {"items": []}
        await client.add_memory("decided X", namespace="ns")
    (path, body), (add_path, add_body) = seen
    assert path == "/api/internal/backend/recall"
    assert body == {"query": "why", "namespace": "ns", "preset": "knowledge", "include_invalidated": False}
    assert add_path == "/api/internal/backend/queue_episode"
    assert add_body["user_id"] == "menhir-client" and add_body["session_id"].startswith("menhir-client-")


@pytest.mark.asyncio
async def test_an_explicit_recall_limit_is_marked_explicit() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async with _client(handler) as client:
        await client.recall("why", limit=25)
    assert bodies[0]["limit"] == 25 and bodies[0]["limit_is_explicit"] is True


@pytest.mark.asyncio
async def test_identity_headers_are_sent_only_when_given() -> None:
    headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers)
        return httpx.Response(200, json=[])

    async with _client(handler) as bare:
        await bare.list_todos()
    async with _client(handler, api_key="tok", client_name="bench", user_id="alice", session_id="s1") as named:
        await named.list_todos()
    first, second = headers
    assert "authorization" not in first and "x-menhir-user-id" not in first and "x-menhir-client-name" not in first
    assert first["user-agent"].startswith("archolith-menhir-client/")
    assert second["authorization"] == "Bearer tok"
    assert (second["x-menhir-client-name"], second["x-menhir-user-id"], second["x-menhir-session-id"]) == (
        "bench", "alice", "s1",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 500])
async def test_errors_raise_menhir_error_with_the_detail(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": "nope"})

    async with _client(handler) as client:
        with pytest.raises(MenhirError) as caught:
            await client.get_todo("t1")
    assert (caught.value.status_code, caught.value.detail) == (status, "nope")


@pytest.mark.asyncio
async def test_empty_responses_are_none_and_close_todo_is_bool() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/close_todo"):
            return httpx.Response(200, json=True)
        return httpx.Response(200)

    async with _client(handler) as client:
        assert await client.get_memory("m1") is None
        assert await client.close_todo("t1") is True


def test_every_public_method_has_an_operation() -> None:
    public = {name for name in dir(MenhirClient) if not name.startswith("_")} - {"aclose"}
    assert public == set(CLIENT_OPERATIONS)
