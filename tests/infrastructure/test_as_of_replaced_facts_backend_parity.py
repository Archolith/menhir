"""Recall for a past world-time date keeps an entity whose fact was replaced later (#1898).

Real ``RecallService.recall`` on real graph rows, on both engines. Only the search hits are stubbed.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

pytestmark = [pytest.mark.online, pytest.mark.asyncio]

LEARNED, REPLACED = "2025-01-02T00:00:00+00:00", "2026-06-02T00:00:00+00:00"
#: (entity, start, end, expired): every entity gets its facts as RELATES_TO edges to one peer.
FACTS = [
    ("replaced", "2025-01-01T00:00:00+00:00", "2026-06-01T00:00:00+00:00", True),
    ("replaced", "2026-06-01T00:00:00+00:00", None, False),
    ("started-later", "2026-02-01T00:00:00+00:00", "2026-06-01T00:00:00+00:00", True),
    ("started-later", "2026-06-01T00:00:00+00:00", None, False),
    ("unknown-start", None, "2026-06-01T00:00:00+00:00", True),
    ("unknown-start", "2026-06-01T00:00:00+00:00", None, False),
    ("ended-before", "2024-01-01T00:00:00+00:00", "2024-06-01T00:00:00+00:00", True),
    ("ended-before", "2024-06-01T00:00:00+00:00", "2025-02-01T00:00:00+00:00", False),
    ("ended-by-replacement", "2025-01-01T00:00:00+00:00", "2026-06-01T00:00:00+00:00", True),
    ("ended-by-replacement", "2025-01-01T00:00:00+00:00", "2025-02-01T00:00:00+00:00", False),
    ("steady", "2025-01-01T00:00:00+00:00", None, False),
]
ENTITIES = list(dict.fromkeys(entity for entity, *_ in FACTS))


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "as-of-replaced.rdb")
    try:
        yield repo
    finally:
        repo.close()


async def _recalled(store: Any, stub: Any, query: str) -> set[str]:
    ns = f"as-of-{uuid4().hex}"
    d = dialect_for(store)

    def at(value: str | None) -> object:
        return None if value is None else d.instant_value(value)

    created = d.instant_parameter("created")
    for name in ("peer", *ENTITIES):
        store.execute(
            f"""
            CREATE (:Entity {{uuid: $uuid, name: $name, content: $name, scope: 'PERSISTENT',
                    type: 'SEMANTIC', freshness: 'ACTIVE', namespace: $ns, group_id: $ns,
                    created_at: {created}}})
            """,
            params={"uuid": f"{ns}-{name}", "name": f"deploy target {name}", "ns": ns, "created": at(LEARNED)},
        )
    for index, (entity, start, end, expired) in enumerate(FACTS):
        store.execute(
            f"""
            MATCH (a:Entity {{uuid: $entity}}), (b:Entity {{uuid: $peer}})
            CREATE (a)-[:RELATES_TO {{uuid: $uuid, fact: $fact, namespace: $ns, group_id: $ns,
                    created_at: {created}, valid_at: {d.instant_parameter("start")},
                    invalid_at: {d.instant_parameter("end")}, expired_at: {d.instant_parameter("expired")}}}]->(b)
            """,
            params={
                "entity": f"{ns}-{entity}", "peer": f"{ns}-peer", "uuid": f"{ns}-fact-{index}",
                "fact": f"the deploy target is host {index}", "ns": ns, "created": at(LEARNED),
                "start": at(start), "end": at(end), "expired": at(REPLACED if expired else None),
            },
        )
    stub.search_scored_results = [(f"{ns}-{name}", f"deploy target {name}", 0.85) for name in ENTITIES]
    service = RecallService(
        graphiti_client=stub, graph_adapter=MemoryGraphAdapter(store), scoring_service=ScoringService(),
    )
    result = await service.recall(query, namespace=ns, include_warden_status=True, update_access=False)
    assert result.search_error is None
    assert result.warden_status is not None and not result.warden_status.metadata_gaps
    return {item.uuid.removeprefix(f"{ns}-") for item in result.results}


async def test_past_date_keeps_an_entity_whose_fact_was_replaced_later(
    store: Any, stub_graphiti_client: Any
) -> None:
    kept = await _recalled(store, stub_graphiti_client, "what was the deploy target as of 2025-09-01")
    # Left out: every fact of "started-later" began after the date, and "ended-before" ended before it.
    assert kept == {"replaced", "unknown-start", "ended-by-replacement", "steady"}


@pytest.mark.parametrize(
    "query",
    ["what is the deploy target", "what did we know about the deploy target as of 2025-09-01"],
)
async def test_other_questions_keep_every_entity(
    store: Any, stub_graphiti_client: Any, query: str
) -> None:
    assert await _recalled(store, stub_graphiti_client, query) == set(ENTITIES)
