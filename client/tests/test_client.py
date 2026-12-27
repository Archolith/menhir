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
    assert body == {
        "query": "why", "namespace": "ns", "preset": "knowledge", "include_invalidated": False,
        "include_session": True, "wait_for_pending": True,
    }
    assert add_path == "/api/internal/backend/queue_episode"
    assert add_body["user_id"] == "menhir-client" and add_body["session_id"].startswith("menhir-client-")


@pytest.mark.asyncio
async def test_namespace_presence_survives_standalone_sdk_serialization() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/internal/backend/recall"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"items": []})

    async with _client(handler) as client:
        await client.recall("synthetic color note")
        await client.recall("synthetic color note", namespace=None)
        await client.recall("synthetic color note", namespace="")
        await client.recall("synthetic color note", namespace="default")
        await client.recall("synthetic color note", namespace="SampleSilo")
    assert all("namespace" not in body for body in bodies[:2])
    assert [body["namespace"] for body in bodies[2:]] == ["", "default", "SampleSilo"]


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


@pytest.mark.asyncio
async def test_a_redirect_is_an_error_not_a_lost_write() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(308, headers={"location": "https://menhir.test/api"})

    async with _client(handler) as client:
        with pytest.raises(MenhirError) as caught:
            await client.add_memory("decided X")
    assert caught.value.status_code == 308 and "https://menhir.test/api" in caught.value.detail


@pytest.mark.asyncio
async def test_a_failed_write_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "FAILED", "error": "queue full"})

    async with _client(handler) as client:
        with pytest.raises(MenhirError) as caught:
            await client.add_memory("decided X")
    assert caught.value.code == "write_failed" and "queue full" in caught.value.detail


@pytest.mark.asyncio
async def test_error_bodies_of_every_shape_become_menhir_errors() -> None:
    responses = iter([
        httpx.Response(422, json={"detail": [{"loc": ["body", "limit"], "msg": "bad"}]}),
        httpx.Response(403, json={"error": "forbidden", "detail": "no", "code": "unknown_client", "request_id": "r1"}),
        httpx.Response(502, text="<html>bad gateway</html>"),
        httpx.Response(200, text="not json"),
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return next(responses)

    caught = []
    async with _client(handler) as client:
        for _ in range(4):
            with pytest.raises(MenhirError) as info:
                await client.list_todos()
            caught.append(info.value)
    validation, refused, gateway, not_json = caught
    assert validation.status_code == 422 and '"limit"' in validation.detail
    assert (refused.code, refused.request_id, refused.detail) == ("unknown_client", "r1", "no")
    assert gateway.status_code == 502 and gateway.detail == "Bad Gateway"
    assert not_json.status_code is None and "not JSON" in not_json.detail


@pytest.mark.asyncio
async def test_a_transport_error_becomes_a_menhir_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with _client(handler) as client:
        with pytest.raises(MenhirError) as caught:
            await client.list_todos()
    assert caught.value.status_code is None and "ConnectError" in caught.value.detail
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


@pytest.mark.asyncio
async def test_base_url_and_timeout_apply_through_a_supplied_http_client() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.extensions["timeout"]))
        return httpx.Response(200, json=[])

    http = httpx.AsyncClient(base_url="http://elsewhere.test", transport=httpx.MockTransport(handler))
    async with MenhirClient("http://menhir.test/", http_client=http, timeout_s=7.5) as client:
        await client.list_todos()
    assert seen[0][0] == "http://menhir.test/api/internal/backend/list_todos"
    assert seen[0][1]["read"] == 7.5
    assert not http.is_closed  # the caller's client stays open
    await http.aclose()


@pytest.mark.asyncio
async def test_the_client_closes_only_the_pool_it_created() -> None:
    client = MenhirClient("http://menhir.test")
    await client.aclose()
    assert client._http.is_closed


@pytest.mark.asyncio
async def test_build_context_and_add_memory_share_the_header_session_id() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["x-menhir-session-id"], json.loads(request.content)))
        return httpx.Response(200, json={})

    async with _client(handler, session_id=" s1 ") as client:
        await client.build_context("q")
        await client.add_memory("t")
    assert [(header, body["session_id"]) for header, body in seen] == [("s1", "s1"), ("s1", "s1")]
