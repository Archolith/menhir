"""Entity-profile recall at scale on BOTH graph engines.

``build_recall_profiles`` fans out one bounded profile read per top-ranked typed entity
under a single wall-clock budget, and ``run_entity_profile_recall`` is the single-pass,
small-cap read it fans out. These tests seed one namespace with three typed person
entities, each carrying 10,000 MENTIONS edges from distinct episodes and 300 RELATES_TO
facts to other typed entities, plus the anchored self entity, and assert that:

* the fan-out returns exactly three compact profiles in ranked order, inside
  ``PROFILE_RECALL_BUDGET_S``, each capped at 5 relations and 3 names; and
* one recall profile read reports ``"facts"`` in ``truncated`` and finishes in under a
  second.

Both are wall-clock bounds, so they run in the serial ``timing`` lane, not beside other
workers' databases on a two-core CI runner.

All names are invented.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.domain.compact_profile import (
    MAX_COMPACT_NAMES,
    MAX_COMPACT_RELATIONS,
    CompactProfile,
)
from menhir.domain.self_identity import self_uuid_for_namespace
from menhir.infrastructure.evidence_lifecycle_schema import (
    ensure_evidence_lifecycle_schema,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services import recall_entity_profiles
from menhir.services.entity_profile_service import run_entity_profile_recall
from menhir.services.recall_entity_profiles import (
    PROFILE_RECALL_BUDGET_S,
    build_recall_profiles,
)
from tests._read_timing import fastest_async_read

pytestmark = [pytest.mark.online, pytest.mark.timing]

_NS = "default"
#: MENTIONS edges seeded per entity, each from its own episode.
_MENTIONS = 10_000
#: RELATES_TO facts seeded per entity, to other typed entities.
_FACTS = 300
#: Relation names cycled over the seeded facts.
_RELATIONS = ("FATHER_OF", "WORKS_AT", "USES")
#: Distinct surface names cycled over the seeded mentions (more than the compact cap).
_NAMES = 6
_BATCH = 1000
#: Slowest accepted fan-out: the budget plus scheduling slack for a shared CI runner. The deadline
#: only fires when the event loop is free (CI saw 1.61 s with every profile returned).
_FAN_OUT_LIMIT_S = PROFILE_RECALL_BUDGET_S + 0.5
#: How long to keep trying for one fan-out inside the limit. It takes about 0.3 s on an idle
#: Neo4j of CI's size, but a busy runner can slow every run for several seconds.
_FAN_OUT_RETRY_S = 30.0


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "recall-entity-profiles-scale.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _surface(name: str, role: str | None = None) -> str:
    payload: dict[str, Any] = {"k": "person", "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _cleanup(store: Any, tag: str) -> None:
    # Delete in batches: one DETACH DELETE of ~30,000 seeded nodes was a ~190k-command transaction
    # that CI's Neo4j could not apply, which left the shared database refusing every transaction.
    while True:
        rows = store.execute(
            "MATCH (n) WHERE n.test_tag = $t WITH n LIMIT 2000 DETACH DELETE n RETURN count(*) AS c",
            params={"t": tag},
        )
        if not rows or int(rows[0].get("c") or 0) == 0:
            return


def _seed_entities(store: Any, tag: str, uuids: list[str]) -> None:
    """Create the typed person entities, the anchored self entity and the fact endpoints."""
    store.execute(
        """
        CREATE (owner:Entity {uuid:$owner_uuid, name:'The Owner', test_tag:$t, namespace:$ns,
                              group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT',
                              entity_kind:'person', is_self:true})
        """,
        params={"owner_uuid": self_uuid_for_namespace(_NS), "t": tag, "ns": _NS},
    )
    for index, uuid in enumerate(uuids):
        store.execute(
            """
            CREATE (e:Entity {uuid:$e, name:$name, test_tag:$t, namespace:$ns,
                              group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT',
                              entity_kind:'person'})
            """,
            params={"e": uuid, "name": f"Person {index}", "t": tag, "ns": _NS},
        )
    store.execute(
        """
        UNWIND $rows AS row
        CREATE (:Entity {uuid: row.uuid, name: row.name, test_tag: $t, namespace: $ns,
                         group_id: $ns, freshness: 'ACTIVE', scope: 'PERSISTENT',
                         entity_kind: row.kind})
        """,
        params={
            "rows": [
                {"uuid": f"{tag}-other-{i}", "name": f"Other {i}",
                 "kind": "person" if i % 2 else "organization"}
                for i in range(_FACTS)
            ],
            "t": tag, "ns": _NS,
        },
    )


def _seed_mentions(store: Any, tag: str, uuid: str) -> None:
    """Seed ``_MENTIONS`` MENTIONS edges from distinct episodes, newest last."""
    for start in range(0, _MENTIONS, _BATCH):
        rows = [
            {
                "ep": f"{tag}-ep-{i}",
                "surf": [_surface(f"Person {i % _NAMES}",
                                  role="child" if i % 3 == 0 else None)],
                "valid_at": f"2026-01-01T00:00:00.{i:06d}Z",
            }
            for i in range(start, start + _BATCH)
        ]
        store.execute(
            """
            MATCH (e:Entity {uuid:$e})
            UNWIND $rows AS row
            CREATE (ep:Episodic {uuid: row.ep, test_tag: $t, group_id: $ns,
                                 namespace: $ns, created_at: row.ep,
                                 valid_at: row.valid_at})
            CREATE (ep)-[:MENTIONS {surfaces: row.surf}]->(e)
            """,
            params={"rows": rows, "t": tag, "e": uuid, "ns": _NS},
        )


def _seed_facts(store: Any, tag: str, uuid: str) -> None:
    """Seed ``_FACTS`` RELATES_TO facts from the entity to other typed entities."""
    rows = [
        {
            "uuid": f"{tag}-fact-{i}",
            "other": f"{tag}-other-{i}",
            "name": _RELATIONS[i % len(_RELATIONS)],
            "fact": f"Person relates to Other {i}",
            "valid_at": f"2026-02-01T00:00:00.{i:06d}Z",
        }
        for i in range(_FACTS)
    ]
    store.execute(
        """
        MATCH (e:Entity {uuid:$e})
        UNWIND $rows AS row
        MATCH (o:Entity {uuid: row.other})
        CREATE (e)-[:RELATES_TO {uuid: row.uuid, fact: row.fact, name: row.name,
                                 valid_at: row.valid_at, created_at: row.valid_at,
                                 episodes: [], group_id: $ns, namespace: $ns,
                                 test_tag: $t}]->(o)
        """,
        params={"rows": rows, "t": tag, "e": uuid, "ns": _NS},
    )


@pytest.fixture
def scale_graph(store: Any) -> Iterator[list[str]]:
    """Three typed person entities, each with 10,000 mentions and 300 facts."""
    # Startup creates this schema. Every mention looks up its namespace's erasure fence, which
    # scans all fences without the unique constraint.
    ensure_evidence_lifecycle_schema(store)
    tag = f"test-recall-profiles-scale-{uuidlib.uuid4()}"
    uuids = [f"{tag}-e{i}" for i in range(3)]
    _seed_entities(store, tag, uuids)
    for uuid in uuids:
        _seed_mentions(store, tag, uuid)
        _seed_facts(store, tag, uuid)
    yield uuids
    _cleanup(store, tag)


def _ranked(uuids: list[str]) -> list[SimpleNamespace]:
    """The ranked recall results naming the seeded typed entities."""
    return [
        SimpleNamespace(
            uuid=uuid, memory_type="SEMANTIC",
            metadata={"entity_kind": "person", "namespace": _NS},
        )
        for uuid in uuids
    ]


def _erasure_records(store: Any) -> dict[str, int]:
    """Counts of the erasure records every profile read consults, for the failure message."""
    return {
        label: int(store.execute(f"MATCH (n:{label}) RETURN count(n) AS c")[0]["c"])
        for label in ("EvidenceNamespaceFence", "ErasureMarker")
    }


async def _complete_fan_out(
    store: Any, adapter: MemoryGraphAdapter, uuids: list[str]
) -> list[CompactProfile]:
    """Repeat the fan-out until one run builds every profile inside ``_FAN_OUT_LIMIT_S``.

    Reads that really grew with the data are slow in every run, so they still fail; a busy
    runner is slow only for a while. A run that hits its budget returns fewer profiles by design
    and its reads keep their slots until they end, so each run waits for those reads first.
    """
    seen: list[str] = []
    give_up = time.perf_counter() + _FAN_OUT_RETRY_S
    while True:
        await asyncio.gather(*recall_entity_profiles._build_tasks, return_exceptions=True)
        started = time.perf_counter()
        profiles = await build_recall_profiles(adapter, _ranked(uuids), namespace=_NS)
        elapsed = time.perf_counter() - started
        returned = [profile.uuid for profile in profiles]
        assert returned == [uuid for uuid in uuids if uuid in returned], "profiles out of order"
        if returned == uuids and elapsed < _FAN_OUT_LIMIT_S:
            return profiles
        seen.append(f"{len(returned)} profile(s) in {elapsed:.2f}s")
        assert time.perf_counter() < give_up, (
            f"no run built every profile in time: {seen}; {_erasure_records(store)}"
        )
        await asyncio.sleep(1.0)


@pytest.mark.timeout(120)  # the retries alone may take 30 s of the default 60
async def test_recall_profiles_are_ranked_bounded_and_fast(
    store: Any, scale_graph: list[str]
) -> None:
    """Fails if the fan-out drops, reorders, over-caps or overruns its budget at scale."""

    adapter = MemoryGraphAdapter(neo4j=store)
    # Warm the query-plan cache with the timed read path: Neo4j compiles each query shape once
    # per server (~3 s cold), and the budget is for warm serving.
    await run_entity_profile_recall(adapter, subject=scale_graph[-1], namespace=_NS)
    profiles = await _complete_fan_out(store, adapter, scale_graph)
    for profile in profiles:
        assert len(profile.relations) <= MAX_COMPACT_RELATIONS
        assert len(profile.names) <= MAX_COMPACT_NAMES


async def test_recall_profile_reports_truncated_facts_and_is_fast(
    store: Any, scale_graph: list[str]
) -> None:
    """Fails if the 300-fact entity is not ``truncated`` on facts or reads slowly."""

    adapter = MemoryGraphAdapter(neo4j=store)
    # Warm the query-plan cache with the timed read path: Neo4j compiles each query shape once
    # per server (~3 s cold), and the budget is for warm serving.
    await run_entity_profile_recall(adapter, subject=scale_graph[-1], namespace=_NS)
    profile, elapsed = await fastest_async_read(
        lambda: run_entity_profile_recall(adapter, subject=scale_graph[0], namespace=_NS)
    )
    assert "facts" in profile.truncated
    assert elapsed < 1.0, f"recall profile read took {elapsed:.3f}s"