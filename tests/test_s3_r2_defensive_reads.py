"""Scoped episode-source and history read contracts without a live datastore."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.config import MemorySettings
from menhir.core.backend_runtime import RuntimeProvider
from menhir.core.request_context import bind_request_session, reset_request_session
from menhir.domain.episode_nodes import EPISODE_RECALL_VISIBLE_FIELD
from menhir.domain.namespace import EPISODE_RECALL_NAMESPACE_FIELD, verified_memory_scope_cypher
from menhir.domain.recall import RecallHistoryResult
from menhir.infrastructure.erasure_fence_cypher import EPISODE_ERASURE_CLEAR
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.recall_support_pending import RecallPendingMixin


@pytest.mark.parametrize("native", [False, True])
def test_episode_embeddings_apply_fences_in_each_query_before_limit(native: bool) -> None:
    graph = MagicMock()
    graph.execute.return_value = []
    repo = MemoryQueryRepository(graph)
    repo._search_episode_embeddings_impl(
        [1.0, 0.0], namespace="default", resolved_only=True, include_retired=True, native=native,
    )
    query, params = graph.execute.call_args.args[0], graph.execute.call_args.kwargs["params"]
    assert verified_memory_scope_cypher("n") in query
    assert verified_memory_scope_cypher("g") in query
    assert set(params["tenant_namespaces"]) == {"", "default"}
    assert params["default_silo_spellings"] == params["tenant_namespaces"]
    for alias in ("n", "g", "_rt"):
        assert f"_episode_marker.subject_uuid = {alias}.uuid" in query
        assert f"{alias}.namespace" in query
    assert query.count(EPISODE_ERASURE_CLEAR) == 3
    assert query.rindex(EPISODE_ERASURE_CLEAR) < query.index("LIMIT $limit")
    assert "erasing_ops" in query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bound_client", "direct_client", "requested", "expected"),
    [
        (None, "pinned", None, "personal"),
        ("pinned", None, "alternate", "personal"),
        ("default-client", "pinned", "alternate", "default"),
        (None, None, "", ""),
        (None, None, None, None),
    ],
)
async def test_in_process_history_read_honors_caller_pin(
    bound_client, direct_client, requested, expected,
) -> None:
    service = SimpleNamespace(
        recall_history=AsyncMock(return_value=RecallHistoryResult(query="sample", memories=())),
    )
    backend = RuntimeProvider(
        SimpleNamespace(
            settings=MemorySettings(client_namespaces={
                "pinned": "personal", "default-client": "default",
            }),
            recall_service=service,
        ),
        process_session=SimpleNamespace(session_id="process"),
        caller_session=SimpleNamespace(client_name=direct_client) if direct_client else None,
    )
    token = bind_request_session(SimpleNamespace(client_name=bound_client)) if bound_client else None
    try:
        assert (await backend.recall_history("sample", namespace=requested, limit=4))["memories"] == []
    finally:
        if token is not None:
            reset_request_session(token)
    service.recall_history.assert_awaited_once_with("sample", namespace=expected, limit=4)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["poll", "refresh"])
@pytest.mark.parametrize("visibility", [False, None])
async def test_pending_wait_requires_affirmative_status_visibility(stage: str, visibility) -> None:
    row = {
        "uuid": "queue-test-1", "scope": "PERSISTENT", "processing_state": "PENDING",
        EPISODE_RECALL_NAMESPACE_FIELD: "personal",
    }
    hidden = {**row, "content": "synthetic content"}
    if visibility is not None:
        hidden[EPISODE_RECALL_VISIBLE_FIELD] = visibility
    support = RecallPendingMixin()
    support.graph_adapter = SimpleNamespace(
        fetch_relevant_pending_episodes=MagicMock(return_value=[row]),
        fetch_episode_processing=MagicMock(return_value=hidden),
        fetch_linked_entity_uuids_for_episodes=MagicMock(return_value={}),
    )
    support.ingest_service = SimpleNamespace(
        wait_for_episode_processing=AsyncMock(return_value=hidden if stage == "poll" else None)
    )
    assert await support._wait_for_pending_episodes("sample", 3, 1, namespace="personal") == ([], [])
