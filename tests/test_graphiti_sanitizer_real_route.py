"""The payload sanitizer runs on Graphiti 1.0.1's real combined-extraction route.

1.0.1 calls ``clients.complete_prompt``; a sanitizer that wraps only ``llm_client`` is
silently skipped. These tests drive the real ``extract_nodes_and_edges`` through a real
``GraphitiClients`` and a real ``LLMRuntime`` around a fake ``LLMClient``.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

pytest.importorskip("graphiti_core")

from graphiti_core.nodes import EpisodeType, EpisodicNode  # noqa: E402

import menhir.infrastructure.graphiti_extraction_policy as policy  # noqa: E402
from tests._graphiti_clients import FakeLLMClient, make_clients  # noqa: E402

_TEXT = "user: Alice uses Neo4j."

# The edge names Neo4j but the entity list omits it; the sanitizer must close the endpoint.
_OPEN_PAYLOAD = {
    "extracted_entities": [{"name": "Alice", "entity_type_id": 0}],
    "edges": [
        {
            "source_entity_name": "Alice",
            "target_entity_name": "Neo4j",
            "relation_type": "USES",
            "fact": "Alice uses Neo4j",
            "episode_indices": [0],
        }
    ],
}


@pytest.fixture(autouse=True)
def _reset_receipt():
    policy.clear_extraction_receipt()
    yield
    policy.clear_extraction_receipt()


def _episode() -> EpisodicNode:
    return EpisodicNode(
        name="ep",
        group_id="g",
        source=EpisodeType.message,
        source_description="test",
        content=_TEXT,
        valid_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@pytest.mark.asyncio
async def test_sanitizer_rewrites_the_reply_on_the_real_route() -> None:
    llm = FakeLLMClient(_OPEN_PAYLOAD)
    receipt = policy.begin_extraction_receipt("ep-real-route", _TEXT)

    nodes, edges, _ = await policy._run_graphiti_combined_extraction(
        make_clients(llm), _episode(), [], None, None, None, receipt
    )

    assert llm.calls, "the fake model must have been reached through the runtime"
    assert {n.name for n in nodes} == {"Alice", "Neo4j"}
    assert len(edges) == 1
    assert receipt.raw_entity_count == 1
    assert receipt.raw_edge_count == 1
    assert receipt.endpoints_synthesized == 1


@pytest.mark.asyncio
async def test_non_object_reply_raises_the_shape_error_on_the_real_route() -> None:
    llm = FakeLLMClient(["not", "an", "object"])
    receipt = policy.begin_extraction_receipt("ep-real-route-shape", _TEXT)

    with pytest.raises(policy.CombinedExtractionShapeError):
        await policy._run_graphiti_combined_extraction(
            make_clients(llm), _episode(), [], None, None, None, receipt
        )
