"""Recall keeps a fact current until a replacement that starts later takes over, on both engines.

Real ``RecallService.recall`` on real graph rows. Only the search hits are stubbed.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

pytestmark = [pytest.mark.online, pytest.mark.asyncio]


def _days(count: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=count)).isoformat()


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "future-replacement.rdb")
    try:
        yield repo
    finally:
        repo.close()


async def _recall(store: Any, stub: Any, *, change_in: int, reason: str | None) -> dict[str, Any]:
    """Recall a person who lives in Paris and moves to Rome ``change_in`` days from now."""
    ns = f"future-{uuid4().hex}"
    d = dialect_for(store)
    start, learned, change = _days(-400), _days(-1), _days(change_in)

    def at(value: str | None) -> object:
        return None if value is None else d.instant_value(value)

    names = ("person", "paris", "rome")
    for name in names:
        store.execute(
            f"""
            CREATE (:Entity {{uuid: $uuid, name: $name, content: $name, scope: 'PERSISTENT',
                    type: 'SEMANTIC', freshness: 'ACTIVE', namespace: $ns, group_id: $ns,
                    created_at: {d.instant_parameter("created")}}})
            """,
            params={"uuid": f"{ns}-{name}", "name": name, "ns": ns, "created": at(start)},
        )
    for city, begins, ends, expired, why, created in (
        ("paris", start, change, learned, reason, start), ("rome", change, None, None, None, learned),
    ):
        store.execute(
            f"""
            MATCH (a:Entity {{uuid: $person}}), (b:Entity {{uuid: $city}})
            CREATE (a)-[r:RELATES_TO {{uuid: $uuid, fact: $fact, namespace: $ns, group_id: $ns,
                    created_at: {d.instant_parameter("created")}, valid_at: {d.instant_parameter("start")},
                    invalid_at: {d.instant_parameter("end")}, expired_at: {d.instant_parameter("expired")}}}]->(b)
            SET r.ended_by_reason = $reason
            """,
            params={
                "person": f"{ns}-person", "city": f"{ns}-{city}", "uuid": f"{ns}-fact-{city}",
                "fact": f"lives in {city}", "ns": ns, "created": at(created), "start": at(begins),
                "end": at(ends), "expired": at(expired), "reason": why,
            },
        )
    stub.search_scored_results = [(f"{ns}-{name}", name, 0.85) for name in names]
    service = RecallService(
        graphiti_client=stub, graph_adapter=MemoryGraphAdapter(store), scoring_service=ScoringService(),
    )
    result = await service.recall(
        "where does the person live now", namespace=ns, include_warden_status=True, update_access=False)
    assert result.search_error is None
    assert result.warden_status is not None and not result.warden_status.metadata_gaps
    return {item.uuid.removeprefix(f"{ns}-"): item for item in result.results}


def _roles(item: Any) -> dict[str, str]:
    return {fact.fact: fact.temporal_role for fact in item.temporal_facts}


@pytest.mark.parametrize("reason", ["newer_candidate", None])
async def test_old_fact_stays_current_before_the_change(
    store: Any, stub_graphiti_client: Any, reason: str | None
) -> None:
    items = await _recall(store, stub_graphiti_client, change_in=60, reason=reason)
    assert set(items) == {"person", "paris", "rome"}
    assert _roles(items["person"]) == {"lives in paris": "current_belief", "lives in rome": "future"}
    labels = {name: getattr(item.warden_label, "value", item.warden_label) for name, item in items.items()}
    assert labels["rome"] == "future"
    assert labels["person"] not in ("future", "historical")
    assert labels["paris"] not in ("future", "historical")


async def test_old_fact_is_replaced_after_the_change(store: Any, stub_graphiti_client: Any) -> None:
    items = await _recall(store, stub_graphiti_client, change_in=-1, reason="newer_candidate")
    roles = _roles(items["person"])
    assert roles["lives in rome"] == "current_belief"
    assert roles.get("lives in paris") in (None, "superseded_belief")
    label = items["paris"].warden_label if "paris" in items else "historical"
    assert getattr(label, "value", label) == "historical"
