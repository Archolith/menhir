"""Retire nomination and retire_memory answer the SAME on BOTH engines (#1229).

FalkorDB evaluates a pattern comprehension inside a list-predicate lambda
(``all(x IN nodes WHERE <retention guard over x>)``) without binding the lambda variable, so the
retention-protection pattern matched graph-wide: one flagged source episode anywhere made every
candidate look protected. Each test plants such an unrelated flagged source and asserts the
engine-independent answer.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "retire-parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    value = f"retire-parity-{uuidlib.uuid4()}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuidlib.uuid4()}"


def _entity(store: Any, ns: str, uuid: str) -> None:
    store.execute(
        "CREATE (n:Entity {uuid: $uuid, name: $uuid, scope: 'PERSISTENT', "
        "namespace: $ns, group_id: $ns})",
        params={"uuid": uuid, "ns": ns},
    )


def _episode(
    store: Any, ns: str, uuid: str, *, flagged: bool = False, resolved: str | None = None
) -> None:
    store.execute(
        "CREATE (e:Episodic {uuid: $uuid, content: $uuid, name: $uuid, "
        "processing_state: 'COMPLETED', processing_status: 'completed', "
        "user_flagged: $flagged, resolved_episode_uuid: $resolved, "
        "namespace: $ns, group_id: $ns})",
        params={"uuid": uuid, "flagged": flagged, "resolved": resolved, "ns": ns},
    )


def _retention_source(store: Any, episode: str, entity: str) -> None:
    store.execute(
        "MATCH (a:Episodic {uuid: $a}), (b:Entity {uuid: $b}) CREATE (a)-[:RETENTION_SOURCE]->(b)",
        params={"a": episode, "b": entity},
    )


def _nominated(store: Any, ns: str) -> dict[str, list[str]]:
    rows = build_graph_backend(store).nominate_retire_candidates(
        namespace=ns, idle_days=0, max_edge_count=100, scan_cap=500
    )
    return {row["uuid"]: sorted(row["pair_uuids"]) for row in rows}


def _retired(store: Any, uuid: str) -> bool:
    rows = store.execute(
        "MATCH (n {uuid: $u}) RETURN coalesce(n.memory_retired, false) AS r", params={"u": uuid}
    )
    return bool(rows[0]["r"])


def test_nominate_ignores_unrelated_flagged_source(store: Any, ns: str) -> None:
    flagged_src = _uid("ep-flagged-src")
    protected = _uid("ent-protected")
    idle = _uid("ent-idle")
    _episode(store, ns, flagged_src, flagged=True)
    _entity(store, ns, protected)
    _entity(store, ns, idle)
    _retention_source(store, flagged_src, protected)
    got = _nominated(store, ns)
    assert idle in got
    assert protected not in got
    assert flagged_src not in got
    assert got[idle] == [idle]


def test_nominate_episode_pair(store: Any, ns: str) -> None:
    flagged_src = _uid("ep-flagged-src")
    protected = _uid("ent-protected")
    _episode(store, ns, flagged_src, flagged=True)
    _entity(store, ns, protected)
    _retention_source(store, flagged_src, protected)
    # A clean pair nominates, each half listing both members, despite the unrelated flagged source.
    twin_b = _uid("ep-twin-b")
    twin_a = _uid("ep-twin-a")
    _episode(store, ns, twin_b)
    _episode(store, ns, twin_a, resolved=twin_b)
    # A pair whose twin is flagged is refused for both halves.
    bad_b = _uid("ep-bad-b")
    bad_a = _uid("ep-bad-a")
    _episode(store, ns, bad_b, flagged=True)
    _episode(store, ns, bad_a, resolved=bad_b)
    got = _nominated(store, ns)
    both = sorted([twin_a, twin_b])
    assert got.get(twin_a) == both
    assert got.get(twin_b) == both
    assert bad_a not in got
    assert bad_b not in got


def test_retire_memory_ignores_unrelated_flagged_source(store: Any, ns: str) -> None:
    mq = build_graph_backend(store).memory_queries()
    flagged_src = _uid("ep-flagged-src")
    protected = _uid("ent-protected")
    idle = _uid("ent-idle")
    _episode(store, ns, flagged_src, flagged=True)
    _entity(store, ns, protected)
    _entity(store, ns, idle)
    _retention_source(store, flagged_src, protected)
    refused = mq.retire_memory(protected)
    assert refused["status"] == "refused"
    assert refused["code"] == "retention_protected"
    assert not _retired(store, protected)
    done = mq.retire_memory(idle)
    assert done["status"] == "retired"
    assert _retired(store, idle)


def test_retire_memory_episode_pair(store: Any, ns: str) -> None:
    mq = build_graph_backend(store).memory_queries()
    flagged_src = _uid("ep-flagged-src")
    protected = _uid("ent-protected")
    _episode(store, ns, flagged_src, flagged=True)
    _entity(store, ns, protected)
    _retention_source(store, flagged_src, protected)
    twin_b = _uid("ep-twin-b")
    twin_a = _uid("ep-twin-a")
    _episode(store, ns, twin_b)
    _episode(store, ns, twin_a, resolved=twin_b)
    done = mq.retire_memory(twin_a)
    assert done["status"] == "retired"
    assert _retired(store, twin_a)
    assert _retired(store, twin_b)
