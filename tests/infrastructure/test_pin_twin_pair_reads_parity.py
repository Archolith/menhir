"""Pin twin pair reads return the same answer on both engines, whichever twin holds the flag.

A flagged pair is listed exactly once: a Graphiti twin is suppressed only when its
same-tenant queue twin would itself be returned by the same read
(user_flagged, allowed bootstrap scope, tenant scope, visibility). Seeding the twins
directly (rather than flagging through the repository) isolates the read path.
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

    repo = FalkorLiteRepository(tmp_path / "parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; every node stamped with it is deleted on teardown."""
    value = f"pair-{uuidlib.uuid4().hex}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _seed_twin_pair(
    store: Any,
    namespace: str,
    queue_uuid: str,
    twin_uuid: str,
    *,
    content: str = "twin pin",
    queue_flagged: bool = True,
    twin_flagged: bool = False,
    queue_bootstrap_scope: str = "general",
    twin_bootstrap_scope: str = "general",
) -> None:
    """Queue twin (namespace only, NO group_id) and its Graphiti twin (group_id + namespace)."""
    store.execute(
        "CREATE (q:Episodic {"
        "uuid: $uuid, namespace: $ns, user_flagged: $queue_flagged, "
        "bootstrap_scope: $queue_scope, resolved_episode_uuid: $twin, "
        "scope: 'SESSION', freshness: 'ACTIVE', memory_retired: false, "
        "content: $content, name: $content})",
        params={
            "uuid": queue_uuid, "ns": namespace, "queue_flagged": queue_flagged,
            "queue_scope": queue_bootstrap_scope, "twin": twin_uuid,
            "content": content,
        },
    )
    store.execute(
        "CREATE (g:Episodic {"
        "uuid: $uuid, group_id: $ns, namespace: $ns, user_flagged: $twin_flagged, "
        "bootstrap_scope: $twin_scope, memory_retired: false, "
        "scope: 'SESSION', freshness: 'ACTIVE', content: $content, name: $content})",
        params={
            "uuid": twin_uuid, "ns": namespace, "twin_flagged": twin_flagged,
            "twin_scope": twin_bootstrap_scope, "content": content,
        },
    )


def _version_uuid_count(version: str) -> int:
    """``fetch_flagged_memory_bootstrap_version`` is ``<key>:<count>:<digest>``."""
    return int(version.rsplit(":", 2)[1])


def _assert_pair_read_once(
    store: Any,
    ns: str,
    queue_uuid: str,
    twin_uuid: str,
    *,
    queue_flagged: bool,
    twin_flagged: bool,
    queue_bootstrap_scope: str = "general",
    twin_bootstrap_scope: str = "general",
    expected_uuid: str,
) -> None:
    _seed_twin_pair(
        store, ns, queue_uuid, twin_uuid,
        queue_flagged=queue_flagged, twin_flagged=twin_flagged,
        queue_bootstrap_scope=queue_bootstrap_scope,
        twin_bootstrap_scope=twin_bootstrap_scope,
    )
    repo = build_graph_backend(store).memory_queries()

    rows = repo.fetch_flagged_memories(namespace=ns)
    counts = repo.fetch_flagged_pin_counts(namespace=ns)
    version = repo.fetch_flagged_memory_bootstrap_version(namespace=ns)

    version_count = _version_uuid_count(version)
    assert len(rows) == sum(counts.values()) == version_count == 1
    assert [row["uuid"] for row in rows] == [expected_uuid]
    assert counts == {"general": 1}


def test_only_graphiti_twin_flagged_is_listed_once(store: Any, ns: str) -> None:
    queue_uuid = f"q-{uuidlib.uuid4().hex}"
    twin_uuid = f"g-{uuidlib.uuid4().hex}"
    # The queue twin exists but is NOT flagged; only the Graphiti twin is pinned.
    # The old exclusion dropped g merely because q existed; q is not in the pin set.
    _assert_pair_read_once(
        store, ns, queue_uuid, twin_uuid,
        queue_flagged=False, twin_flagged=True,
        expected_uuid=twin_uuid,
    )


def test_only_queue_twin_flagged_is_listed_once(store: Any, ns: str) -> None:
    queue_uuid = f"q-{uuidlib.uuid4().hex}"
    twin_uuid = f"g-{uuidlib.uuid4().hex}"
    _assert_pair_read_once(
        store, ns, queue_uuid, twin_uuid,
        queue_flagged=True, twin_flagged=False,
        expected_uuid=queue_uuid,
    )


def test_both_twins_flagged_are_listed_once(store: Any, ns: str) -> None:
    queue_uuid = f"q-{uuidlib.uuid4().hex}"
    twin_uuid = f"g-{uuidlib.uuid4().hex}"
    _assert_pair_read_once(
        store, ns, queue_uuid, twin_uuid,
        queue_flagged=True, twin_flagged=True,
        expected_uuid=queue_uuid,
    )


def test_both_flagged_but_queue_scope_not_allowed_lists_graphiti_twin(
    store: Any, ns: str
) -> None:
    queue_uuid = f"q-{uuidlib.uuid4().hex}"
    twin_uuid = f"g-{uuidlib.uuid4().hex}"
    # q is flagged but its bootstrap_scope is outside the read's allowed scopes
    # (general read, no workspace), so q is not in the pin set and g is listed.
    _assert_pair_read_once(
        store, ns, queue_uuid, twin_uuid,
        queue_flagged=True, twin_flagged=True,
        queue_bootstrap_scope="workspace:other",
        twin_bootstrap_scope="general",
        expected_uuid=twin_uuid,
    )


def test_startup_pin_and_recent_lanes_agree_on_admitted_memory(
    store: Any, ns: str,
) -> None:
    from datetime import UTC, datetime, timedelta

    from menhir.infrastructure.cypher_dialect import dialect_for

    current = datetime.now(UTC) - timedelta(days=1)
    future = current + timedelta(days=3)
    when = "$when" if dialect_for(store).native else "datetime($when)"
    rows = (
        ("withheld-marker", current, False, 100),
        ("future", future, False, 90),
        ("activation-pending", current, True, 80),
        ("ready", current, False, 1),
    )
    for kind, clock, pending, priority in rows:
        store.execute(
            "CREATE (:Episodic {namespace: $ns, uuid: $uuid, user_flagged: true, "
            "bootstrap_scope: 'general', name: $name, content: $name, "
            f"valid_at: {when}, created_at: {when}, "
            "activation_pending: $pending, pin_priority: $priority})",
            params={
                "ns": ns, "uuid": f"{ns}-{kind}", "name": kind, "when": clock.isoformat(),
                "pending": pending, "priority": priority,
            },
        )
    store.execute(
        "CREATE (:ErasureMarker {namespace: $ns, subject_uuid: $uuid})",
        params={"ns": ns, "uuid": f"{ns}-withheld-marker"},
    )

    repo = build_graph_backend(store).memory_queries()
    expected = [f"{ns}-ready"]
    assert [r["uuid"] for r in repo.fetch_flagged_memories(limit=1, namespace=ns)] == expected
    assert [r["uuid"] for r in repo.fetch_recent_memories(limit=1, namespace=ns)] == expected
    assert repo.fetch_flagged_pin_counts(namespace=ns) == {"general": 1}
    assert _version_uuid_count(repo.fetch_flagged_memory_bootstrap_version(namespace=ns)) == 1

    # Hold this synthetic namespace temporarily, with no effect on an unrelated scope.
    store.execute(
        "CREATE (:EvidenceNamespaceFence {namespace: $ns, namespace_key: $ns, "
        "erasing_ops: ['startup-read-test']})",
        params={"ns": ns},
    )
    assert repo.fetch_flagged_memories(namespace=ns) == []
    assert repo.fetch_recent_memories(namespace=ns) == []
    assert repo.fetch_flagged_pin_counts(namespace=ns) == {}
    assert _version_uuid_count(repo.fetch_flagged_memory_bootstrap_version(namespace=ns)) == 0


def test_marked_same_scope_queue_twin_withholds_startup_copy(store: Any, ns: str) -> None:
    queue_uuid, twin_uuid = f"{ns}-queue", f"{ns}-twin"
    _seed_twin_pair(store, ns, queue_uuid, twin_uuid, queue_flagged=False, twin_flagged=True)
    store.execute(
        "CREATE (:ErasureMarker {namespace: $ns, subject_uuid: $uuid})",
        params={"ns": ns, "uuid": queue_uuid},
    )
    repo = build_graph_backend(store).memory_queries()
    assert repo.fetch_flagged_memories(namespace=ns) == []
    assert repo.fetch_recent_memories(namespace=ns) == []
    assert repo.fetch_flagged_pin_counts(namespace=ns) == {}
    assert _version_uuid_count(repo.fetch_flagged_memory_bootstrap_version(namespace=ns)) == 0
