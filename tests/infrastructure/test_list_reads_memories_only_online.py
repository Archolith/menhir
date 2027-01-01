"""List reads return memories only on both engines (#898).

Recent, by-scope and by-type listings must exclude captured-message projections and
their Graphiti copies, current and legacy structure rows, raw-capture copies, and a
queue projection in another namespace. Excluded rows are stamped newer than the
ordinary memory so they would take a page slot if they were not filtered first.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]

_ORDINARY_EPISODIC = ("ordinary-queue", "ordinary-copy")
_ORDINARY_ENTITY = "entity-ordinary"
_EXCLUDED_SUFFIXES = (
    "projection-queue",
    "projection-copy",
    "structure-current",
    "structure-legacy",
    "raw-capture",
    "foreign-projection",
    "entity-structure",
    "entity-raw-capture",
)

#: The ordinary rows are oldest and the excluded rows strictly newer, so a leaked
#: excluded row would outrank the ordinary memory and take the only page slot.
_STAMP_DAYS = {
    "entity-ordinary": 0,
    "ordinary-queue": 1,
    "ordinary-copy": 2,
    "structure-current": 10,
    "structure-legacy": 11,
    "raw-capture": 12,
    "projection-queue": 13,
    "projection-copy": 14,
    "foreign-projection": 15,
    "entity-structure": 16,
    "entity-raw-capture": 17,
}


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "list-reads.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; seeded rows and the foreign namespace are removed."""
    value = f"list-reads-{uuidlib.uuid4().hex}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace IN $namespaces OR n.group_id IN $namespaces "
        "OR n.uuid STARTS WITH $ns DETACH DELETE n",
        params={"namespaces": [value, f"{value}-other"], "ns": value},
    )


def _uid(ns: str, suffix: str) -> str:
    return f"{ns}-{suffix}"


def _stamp(suffix: str) -> str:
    return (datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=_STAMP_DAYS[suffix])).isoformat()


def _episodic_row(
    uuid: str,
    namespace: str,
    content: str,
    stamp: str,
    *,
    group_id: str | None = None,
    resolved_episode_uuid: str | None = None,
    is_evidence_projection: bool = False,
    structure_role: str | None = None,
    source: str | None = None,
    raw_capture: bool = False,
) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "namespace": namespace,
        "group_id": group_id,
        "content": content,
        "stamp": stamp,
        "resolved_episode_uuid": resolved_episode_uuid,
        "is_evidence_projection": is_evidence_projection,
        "structure_role": structure_role,
        "source": source,
        "raw_capture": raw_capture,
    }


def _entity_row(
    uuid: str,
    namespace: str,
    content: str,
    stamp: str,
    *,
    structure_role: str | None = None,
    raw_capture: bool = False,
) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "namespace": namespace,
        "group_id": namespace,
        "content": content,
        "stamp": stamp,
        "structure_role": structure_role,
        "raw_capture": raw_capture,
    }


def _seed(store: Any, ns: str) -> None:
    native = dialect_for(store).native
    stamp = "row.stamp" if native else "datetime(row.stamp)"
    other_ns = f"{ns}-other"
    episodic_rows = [
        _episodic_row(
            _uid(ns, "ordinary-queue"), ns, "ordinary memory", _stamp("ordinary-queue"),
            resolved_episode_uuid=_uid(ns, "ordinary-copy"),
        ),
        _episodic_row(
            _uid(ns, "ordinary-copy"), ns, "ordinary memory", _stamp("ordinary-copy"),
            group_id=ns,
        ),
        _episodic_row(
            _uid(ns, "projection-queue"), ns, "captured message", _stamp("projection-queue"),
            resolved_episode_uuid=_uid(ns, "projection-copy"),
            is_evidence_projection=True,
        ),
        _episodic_row(
            _uid(ns, "projection-copy"), ns, "captured message", _stamp("projection-copy"),
            group_id=ns,
        ),
        _episodic_row(
            _uid(ns, "structure-current"), ns, "src/a.py", _stamp("structure-current"),
            structure_role="file",
        ),
        _episodic_row(
            _uid(ns, "structure-legacy"), ns, "File: a.py", _stamp("structure-legacy"),
            source="project-scan",
        ),
        _episodic_row(
            _uid(ns, "raw-capture"), ns, "raw capture", _stamp("raw-capture"),
            raw_capture=True,
        ),
        _episodic_row(
            _uid(ns, "foreign-projection"), other_ns, "foreign projection",
            _stamp("foreign-projection"),
            resolved_episode_uuid=_uid(ns, "ordinary-copy"),
            is_evidence_projection=True,
        ),
    ]
    store.execute(
        "UNWIND $rows AS row "
        "CREATE (:Episodic {uuid: row.uuid, namespace: row.namespace, group_id: row.group_id, "
        "type: 'FACT', scope: 'PERSISTENT', freshness: 'ACTIVE', memory_retired: false, "
        f"created_at: {stamp}, valid_at: {stamp}, "
        "name: row.content, content: row.content, "
        "resolved_episode_uuid: row.resolved_episode_uuid, "
        "is_evidence_projection: row.is_evidence_projection, "
        "structure_role: row.structure_role, source: row.source, raw_capture: row.raw_capture})",
        params={"rows": episodic_rows},
    )
    entity_rows = [
        _entity_row(
            _uid(ns, _ORDINARY_ENTITY), ns, "ordinary entity", _stamp(_ORDINARY_ENTITY),
        ),
        _entity_row(
            _uid(ns, "entity-structure"), ns, "src/a.py", _stamp("entity-structure"),
            structure_role="file",
        ),
        _entity_row(
            _uid(ns, "entity-raw-capture"), ns, "raw capture", _stamp("entity-raw-capture"),
            raw_capture=True,
        ),
    ]
    store.execute(
        "UNWIND $rows AS row "
        "CREATE (:Entity {uuid: row.uuid, namespace: row.namespace, group_id: row.group_id, "
        "type: 'FACT', scope: 'PERSISTENT', freshness: 'ACTIVE', memory_retired: false, "
        f"created_at: {stamp}, valid_at: {stamp}, "
        "name: row.content, content: row.content, "
        "structure_role: row.structure_role, raw_capture: row.raw_capture})",
        params={"rows": entity_rows},
    )


def _read(repo: Any, read: str, namespace: str | None, *, limit: int) -> list[dict[str, Any]]:
    if read == "recent":
        return repo.fetch_recent_memories(limit=limit, namespace=namespace)
    if read == "by_scope":
        return repo.fetch_memories_by_scope("PERSISTENT", limit=limit, namespace=namespace)
    return repo.fetch_memories_by_type("FACT", limit=limit, namespace=namespace)


def _ordinary_uuids(read: str, ns: str) -> set[str]:
    """Rows the read may return: the Episodic pair and ordinary entity for memory reads."""
    entity = {f"{ns}-{_ORDINARY_ENTITY}"}
    if read == "by_type":
        return entity
    return {f"{ns}-{suffix}" for suffix in _ORDINARY_EPISODIC} | entity


def _excluded_uuids(ns: str) -> set[str]:
    return {f"{ns}-{suffix}" for suffix in _EXCLUDED_SUFFIXES}


@pytest.fixture
def seeded(store: Any, ns: str) -> str:
    _seed(store, ns)
    return ns


@pytest.mark.parametrize("read", ["recent", "by_scope", "by_type"])
def test_list_read_returns_memories_only(store: Any, seeded: str, read: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    returned = {row["uuid"] for row in _read(repo, read, seeded, limit=50)}
    assert returned == _ordinary_uuids(read, seeded)
    assert returned.isdisjoint(_excluded_uuids(seeded))


@pytest.mark.parametrize("read", ["recent", "by_scope", "by_type"])
def test_newer_excluded_rows_do_not_take_the_only_slot(
    store: Any, seeded: str, read: str
) -> None:
    repo = build_graph_backend(store).memory_queries()
    rows = _read(repo, read, seeded, limit=1)
    assert len(rows) == 1
    assert rows[0]["uuid"] in _ordinary_uuids(read, seeded)


@pytest.mark.parametrize("read", ["recent", "by_scope"])
@pytest.mark.parametrize("namespaced", [True, False])
def test_unlinked_copy_of_a_captured_message_is_left_out(
    store: Any, seeded: str, read: str, namespaced: bool
) -> None:
    """A retry can unlink a copy and leave it in place, so no queue node points to it."""
    store.execute(
        "MATCH (q:Episodic {uuid: $queue}) REMOVE q.resolved_episode_uuid",
        params={"queue": _uid(seeded, "projection-queue")},
    )
    store.execute(
        "MATCH (c:Episodic {uuid: $copy}) SET c.name = $name",
        params={
            "copy": _uid(seeded, "projection-copy"),
            "name": f"evidence-projection-{uuidlib.uuid4()}",
        },
    )
    # Only the exact name Menhir writes counts: a memory that merely starts like it stays listed.
    store.execute(
        "MATCH (m:Episodic {uuid: $memory}) SET m.name = 'evidence-projection-design notes'",
        params={"memory": _uid(seeded, "ordinary-copy")},
    )
    repo = build_graph_backend(store).memory_queries()
    rows = _read(repo, read, seeded if namespaced else None, limit=50)
    returned = {row["uuid"] for row in rows if str(row["uuid"] or "").startswith(seeded)}
    assert returned == _ordinary_uuids(read, seeded)


@pytest.mark.parametrize("read", ["recent", "by_scope"])
def test_copy_of_an_erased_memory_is_left_out(store: Any, seeded: str, read: str) -> None:
    store.execute(
        "MATCH (q:Episodic {uuid: $queue}) SET q.processing_substage = 'deleted_by_user'",
        params={"queue": _uid(seeded, "ordinary-queue")},
    )
    repo = build_graph_backend(store).memory_queries()
    returned = {row["uuid"] for row in _read(repo, read, seeded, limit=50)}
    assert _uid(seeded, "ordinary-copy") not in returned
    assert _uid(seeded, _ORDINARY_ENTITY) in returned


@pytest.mark.parametrize("read", ["recent", "by_scope"])
@pytest.mark.parametrize("namespaced", [True, False])
@pytest.mark.parametrize("sign", ["erased_at", "substage"])
def test_blank_row_of_an_erased_memory_is_left_out(
    store: Any, seeded: str, read: str, namespaced: bool, sign: str
) -> None:
    """An erase can keep a content-less row; with no erase marker left, either sign hides it."""
    stamp = "$stamp" if dialect_for(store).native else "datetime($stamp)"
    erased = f"erased_at: {stamp}" if sign == "erased_at" else "processing_substage: 'deleted_by_user'"
    blank = _uid(seeded, "blank")
    store.execute(
        "CREATE (:Episodic {uuid: $uuid, namespace: $ns, type: 'FACT', scope: 'PERSISTENT', "
        "freshness: 'ACTIVE', memory_retired: false, processing_state: 'FAILED', "
        f"created_at: {stamp}, valid_at: {stamp}, {erased}}})",
        params={"uuid": blank, "ns": seeded, "stamp": "2020-03-01T00:00:00+00:00"},
    )
    repo = build_graph_backend(store).memory_queries()
    rows = _read(repo, read, seeded if namespaced else None, limit=50)
    returned = {row["uuid"] for row in rows if str(row["uuid"] or "").startswith(seeded)}
    assert returned == _ordinary_uuids(read, seeded)
    if namespaced:
        # The blank row is the newest, so it would take the only slot if it were cut too late.
        assert _read(repo, read, seeded, limit=1)[0]["uuid"] in _ordinary_uuids(read, seeded)


def test_by_scope_without_namespace_excludes_non_memories(store: Any, seeded: str) -> None:
    repo = build_graph_backend(store).memory_queries()
    rows = repo.fetch_memories_by_scope("PERSISTENT", limit=50, namespace=None)
    returned = {
        row["uuid"] for row in rows if str(row["uuid"] or "").startswith(seeded)
    }
    assert returned == _ordinary_uuids("by_scope", seeded)
