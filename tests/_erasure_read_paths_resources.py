"""MCP resource reader table of the erasure read-path test, keyed by resource URI.

A resource takes its namespace from the client pin, not from an argument, and returns at most 10
rows (5 for search). Each reader sets the pin on the resource it reads, so rows of other tests in a
shared database cannot push the erased memory out of the page. The system resources refuse a pinned
client and are read unpinned.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from menhir.mcp.contracts_resource import BaseJsonResource
from menhir.mcp.resources import (
    DependencyHealthResource,
    LifecycleTraceResource,
    MemoriesByScopeResource,
    MemoriesBySearchResource,
    MemoriesByTypeResource,
    MemoryByUuidResource,
    ProcessingQueueResource,
    RecentMemoriesResource,
    SystemMetadataResource,
)
from tests._erasure_read_paths import RuntimeHarness
from tests._erasure_read_paths_readers import QUERY
from tests._erasure_read_paths_writers import WriteIds

Reader = Callable[[RuntimeHarness, WriteIds], Awaitable[str]]


async def _read(
    resource_type: type[BaseJsonResource], harness: RuntimeHarness, *args: str
) -> str:
    resource = resource_type()
    if not resource.refuse_when_pinned:
        resource.pinned_namespace = lambda: harness.namespace  # type: ignore[method-assign]
    payload = await resource.endpoint(*args)
    return json.dumps(payload, default=str, ensure_ascii=False)


def _entity_types(harness: RuntimeHarness) -> list[str]:
    rows = harness.ctx.built.neo4j.execute(
        "MATCH (e:Entity {group_id: $ns}) WHERE e.type IS NOT NULL RETURN DISTINCT e.type AS type",
        params={"ns": harness.namespace},
    )
    return sorted(str(row["type"]) for row in rows)


async def _node(harness: RuntimeHarness, ids: WriteIds) -> str:
    nodes = (
        ids.episode_a, ids.twin_a, ids.episode_b, ids.twin_b, ids.holder_uuid, ids.merged_uuid,
        ids.subject_uuid, ids.turn_a, ids.turn_b, *ids.view_uuids,
    )
    return "\n".join([await _read(MemoryByUuidResource, harness, node) for node in nodes])


async def _scope(harness: RuntimeHarness, ids: WriteIds) -> str:
    return "\n".join([
        await _read(MemoriesByScopeResource, harness, scope)
        for scope in ("SESSION", "PERSISTENT", "PROMOTED")
    ])


async def _type(harness: RuntimeHarness, ids: WriteIds) -> str:
    return "\n".join([
        await _read(MemoriesByTypeResource, harness, kind) for kind in _entity_types(harness)
    ])


async def _search(harness: RuntimeHarness, ids: WriteIds) -> str:
    return await _read(MemoriesBySearchResource, harness, QUERY)


def _plain(resource_type: type[BaseJsonResource]) -> Reader:
    async def read(harness: RuntimeHarness, ids: WriteIds) -> str:
        return await _read(resource_type, harness)

    return read


RESOURCE_READERS: dict[str, Reader] = {
    DependencyHealthResource.uri: _plain(DependencyHealthResource),
    SystemMetadataResource.uri: _plain(SystemMetadataResource),
    RecentMemoriesResource.uri: _plain(RecentMemoriesResource),
    LifecycleTraceResource.uri: _plain(LifecycleTraceResource),
    ProcessingQueueResource.uri: _plain(ProcessingQueueResource),
    MemoryByUuidResource.uri: _node,
    MemoriesByScopeResource.uri: _scope,
    MemoriesByTypeResource.uri: _type,
    MemoriesBySearchResource.uri: _search,
}

NOT_APPLICABLE: dict[str, str] = {
    DependencyHealthResource.uri: "Reports whether each service answers, never memory text.",
    SystemMetadataResource.uri: "Reports counts and settings, never memory text.",
    LifecycleTraceResource.uri: (
        "Renders processing events; their free-text details are not filled by this setup."
    ),
    ProcessingQueueResource.uri: (
        "Lists episodes still being processed, by id and state; this setup leaves none."
    ),
}
