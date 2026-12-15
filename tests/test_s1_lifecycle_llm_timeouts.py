"""S1 W15: timeouts bound only the LLM calls inside correlation and rehydration.

The outer correlation and rehydrate calls run graph writes in worker threads; a timeout around
them would abandon a write that keeps running. The bound sits on the model call alone, so the
write either completes or never starts.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from menhir.services import correlation_service, lifecycle_decay
from menhir.services.correlation_service import CorrelationService
from tests.test_decay_rehydrate_base import _compressed_node, _service
from tests.test_lifecycle_service import _FakeLLM

pytestmark = pytest.mark.unit


async def _hang(*_args: object, **_kwargs: object) -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_hung_identity_judge_blocks_the_merge_in_bounded_time(monkeypatch) -> None:
    monkeypatch.setattr(correlation_service, "_LLM_CALL_TIMEOUT_S", 0.05)
    repo = MagicMock()
    repo.fetch_entity_merge_metadata.return_value = [
        {"uuid": "s", "name": "S", "scope": "PERSISTENT"},
        {"uuid": "a", "name": "A", "scope": "SESSION"},
    ]
    repo.check_ineligible_node_veto.return_value = False
    repo.check_co_mention_veto.return_value = False
    repo.check_anchor_project_veto.return_value = False
    llm = MagicMock()
    llm.confirm_same_entity = AsyncMock(side_effect=_hang)
    svc = CorrelationService(repo, MagicMock(), llm=llm)

    started = time.monotonic()
    result = await svc._handle_merge_proposal("s", "a", 0.97)

    assert time.monotonic() - started < 5
    assert result != "merged"
    repo.merge_entities.assert_not_called()


@pytest.mark.asyncio
async def test_hung_rehydrate_merge_queues_llm_failed_in_bounded_time(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(lifecycle_decay, "_LLM_CALL_TIMEOUT_S", 0.05)
    stub_memory_graph_adapter.candidate_metadata = [_compressed_node(original_content="body")]
    llm = _FakeLLM()
    llm.merge_content = _hang  # type: ignore[method-assign]
    svc = _service(stub_memory_graph_adapter, stub_graphiti_client, tmp_path, llm)
    upserts: list[dict[str, object]] = []
    monkeypatch.setattr(
        svc.pending_actions, "upsert", lambda *a, **kw: upserts.append(kw)
    )

    started = time.monotonic()
    updated = await svc.rehydrate_node("n-1", new_context="ctx", source_episode_uuid="ep-1")

    assert time.monotonic() - started < 5
    assert updated is False
    assert [u.get("failure_reason") for u in upserts] == ["llm_failed"]
