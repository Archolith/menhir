"""REST reader table of the erasure read-path test.

Each reader includes the shared router in a bare FastAPI app with the harness runtime, as
``tests/test_api_routes.py`` does; no backend is patched and the unset tier skips checks.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI

from menhir.api.routes import router
from tests._erasure_read_paths import RuntimeHarness
from tests._erasure_read_paths_writers import WriteIds

QUERY = "Harbor Relay green notebook shelf wake time"
LIMIT = 50
BIG_LIMIT = 200
VIEW_LIMIT = 500
MAX_TOKENS = 10_000
HEADER = "X-Menhir-Namespace"

Reader = Callable[[RuntimeHarness, WriteIds], Awaitable[str]]


def _fresh(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}"


@asynccontextmanager
async def _client(harness: RuntimeHarness) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(router)
    app.state.runtime_ctx = harness.ctx
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://testserver"
    ) as client:
        yield client


async def _send(
    client: httpx.AsyncClient, harness: RuntimeHarness, method: str, path: str, *,
    params: dict[str, object] | None = None, json: dict[str, object] | None = None,
    allow_404: bool = False, allow_unknown_subject: bool = False,
) -> str:
    response = await client.request(
        method, path, headers={HEADER: harness.namespace}, params=params, json=json
    )
    if response.status_code >= 400:
        if allow_404 and response.status_code == 404:
            return response.text
        if (
            allow_unknown_subject
            and response.status_code == 422
            and "unknown subject" in response.text
        ):
            return response.text
        raise AssertionError(f"{path} -> {response.status_code}: {response.text}")
    return response.text


async def _recall(harness: RuntimeHarness, ids: WriteIds) -> str:
    body = {
        "query": QUERY, "namespace": harness.namespace, "limit": LIMIT,
        "source_memory_limit": LIMIT, "counted_verdict_limit": LIMIT,
        "include_invalidated": True, "include_superseded": True,
    }
    async with _client(harness) as client:
        return await _send(client, harness, "POST", "/api/recall", json=body)


async def _recall_history(harness: RuntimeHarness, ids: WriteIds) -> str:
    body = {"query": QUERY, "namespace": harness.namespace, "limit": LIMIT}
    async with _client(harness) as client:
        return await _send(client, harness, "POST", "/api/recall/history", json=body)


async def _recall_timeline(harness: RuntimeHarness, ids: WriteIds) -> str:
    common = {"namespace": harness.namespace, "limit": LIMIT, "detail": "full",
              "facts": True, "history_limit": LIMIT}
    path = "/api/recall/timeline"
    async with _client(harness) as client:
        replies = [await _send(client, harness, "POST", path,
                               json={"query": QUERY, **common})]
        for subject in (ids.holder_uuid, ids.subject_uuid):
            replies.append(await _send(
                client, harness, "POST", path, json={"subject": subject, **common},
                allow_404=True, allow_unknown_subject=True))
        for view in ids.view_uuids:
            replies.append(await _send(
                client, harness, "POST", path,
                json={"subject": ids.subject_uuid, "history_view": view, **common},
                allow_404=True, allow_unknown_subject=True))
    return "\n".join(replies)


async def _entity_profile(harness: RuntimeHarness, ids: WriteIds) -> str:
    path = "/api/entities/profile"
    replies = []
    async with _client(harness) as client:
        for subject in (ids.holder_uuid, ids.subject_uuid):
            body = {"subject": subject, "namespace": harness.namespace, "changes": "all"}
            replies.append(await _send(client, harness, "POST", path, json=body,
                                       allow_404=True, allow_unknown_subject=True))
    return "\n".join(replies)


async def _list_entities(harness: RuntimeHarness, ids: WriteIds) -> str:
    body = {"namespace": harness.namespace, "limit": BIG_LIMIT}
    async with _client(harness) as client:
        return await _send(client, harness, "POST", "/api/entities/list", json=body)


async def _scalar_authority_contributors(harness: RuntimeHarness, ids: WriteIds) -> str:
    params = {"namespace": harness.namespace, "limit": LIMIT, "offset": 0}
    async with _client(harness) as client:
        replies = [
            await _send(client, harness, "GET",
                        f"/api/scalar-authority/{view}/contributors",
                        params=params, allow_404=True)
            for view in ids.view_uuids
        ]
    return "\n".join(replies)


async def _scalar_view_items(harness: RuntimeHarness, ids: WriteIds) -> str:
    params = {"namespace": harness.namespace, "limit": LIMIT, "offset": 0}
    async with _client(harness) as client:
        replies = [
            await _send(client, harness, "GET", f"/api/scalar-views/{view}/items",
                        params=params, allow_404=True)
            for view in ids.view_uuids
        ]
    return "\n".join(replies)


async def _context(harness: RuntimeHarness, ids: WriteIds) -> str:
    body = {"query": QUERY, "namespace": harness.namespace,
            "max_tokens": MAX_TOKENS, "include_scores": True}
    async with _client(harness) as client:
        return await _send(client, harness, "POST", "/api/context", json=body)


async def _bootstrap_flagged(harness: RuntimeHarness, ids: WriteIds) -> str:
    params = {"reader_id": _fresh("rest-reader"), "limit": LIMIT}
    async with _client(harness) as client:
        return await _send(client, harness, "GET", "/api/bootstrap/flagged",
                           params=params)


async def _bootstrap_context(harness: RuntimeHarness, ids: WriteIds) -> str:
    reader_id = _fresh("rest-reader")
    async with _client(harness) as client:
        await _send(client, harness, "GET", "/api/bootstrap/flagged",
                    params={"reader_id": reader_id, "limit": LIMIT})
        body = {"reader_id": reader_id, "namespace": harness.namespace, "query": QUERY,
                "limit": LIMIT, "recent_limit": LIMIT}
        return await _send(client, harness, "POST", "/api/bootstrap/context", json=body)


async def _views(harness: RuntimeHarness, ids: WriteIds) -> str:
    params = {"namespace": harness.namespace, "limit": VIEW_LIMIT}
    async with _client(harness) as client:
        return await _send(client, harness, "GET", "/api/views", params=params)


def _get(path: str, **params: object) -> Reader:
    """A reader of one GET route that takes no memory id."""
    async def read(harness: RuntimeHarness, ids: WriteIds) -> str:
        async with _client(harness) as client:
            return await _send(client, harness, "GET", path, params=params)

    return read


async def _phase3_status(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await _get("/api/phase3/status", namespace=harness.namespace)(harness, ids)


REST_READERS: dict[str, Reader] = {
    "recall": _recall, "recall_history": _recall_history, "recall_timeline": _recall_timeline,
    "entity_profile": _entity_profile, "list_entities": _list_entities, "views": _views,
    "scalar_authority_contributors": _scalar_authority_contributors, "context": _context,
    "scalar_view_items": _scalar_view_items, "bootstrap_flagged": _bootstrap_flagged,
    "bootstrap_context": _bootstrap_context,
    "tool_events_dirty": _get("/api/tool-events/dirty"),
    "tool_events_stale": _get("/api/tool-events/stale", limit=VIEW_LIMIT),
    "stale_verifications": _get("/api/tool-events/stale-verifications", limit=VIEW_LIMIT),
    "phase3_status": _phase3_status,
    "stats": _get("/api/stats", since_hours=168),
}

NOT_APPLICABLE: dict[str, str] = {
    "views": "ViewQueryRepository.list_counters returns counter rows, never memory text.",
    "tool_events_dirty": "Lists memories anchored to changed files; this setup anchors none.",
    "tool_events_stale": "Lists memories anchored to changed files; this setup anchors none.",
    "stale_verifications": "Lists checks of anchored memories; this setup anchors none.",
    "phase3_status": "Reports a flag and a count, never memory text.",
    "stats": "Reports counts and settings, never memory text.",
}
