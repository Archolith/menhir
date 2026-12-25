"""Online proof that in-scope deletes record where the departing subjects lived (#895).

Runs only with ``--run-online``: each behaviour is checked against the stood-up TEST Neo4j
(:7688) and against the embedded FalkorDB. The record table is read back from the autouse
``isolated_telemetry_db`` sidecar, which is the DB every ``record_departures()`` call without an
explicit path writes to.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.candidate_repository import CandidateRepository
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    KIND_REMINDER,
    KIND_RESOLVED_EPISODE,
    KIND_TWIN,
    fetch_departures,
)
from menhir.infrastructure.episode_maintenance import EpisodeMaintenanceRepository
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import (
    FalkorCandidateRepository,
    FalkorEpisodeMaintenanceRepository,
)
from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
    FalkorTodoRepository,
)
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.namespace_rebuild_erase import erase_namespace_for_rebuild
from menhir.infrastructure.todo_repository import TodoRepository

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def repo(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        falkor = FalkorLiteRepository(tmp_path / "departures.rdb")
        try:
            yield falkor
        finally:
            falkor.close()


def _is_falkor(repo: Any) -> bool:
    return isinstance(repo, FalkorLiteRepository)


def _ns() -> str:
    """A namespace no other test uses, so a sweep cannot see another test's node."""
    return f"dep-{uuid4().hex[:10]}"


def _instant(repo: Any, *, days_ago: int = 0) -> Any:
    """A timestamp both engines accept as a parameter (FalkorDB has no ``datetime()``)."""
    when = datetime.now(UTC) - timedelta(days=days_ago)
    return encode_instant(when) if _is_falkor(repo) else when


def _exists(repo: Any, label: str, uuid: str) -> bool:
    rows = repo.execute(f"MATCH (n:{label} {{uuid: $u}}) RETURN n.uuid AS u", {"u": uuid})
    return bool(rows)


def _rows(db: Path) -> list[tuple[str, str, str]]:
    """The recorded departures as sorted (subject_uuid, namespace, kind) triples."""
    return sorted(
        (row["subject_uuid"], row["namespace"], row["kind"]) for row in fetch_departures(db_path=db)
    )


def _fail_recording(
    monkeypatch: pytest.MonkeyPatch, repo: Any, *, neo4j_module: str, falkor_module: str
) -> None:
    """Make ``record_departures`` raise where the backend's deleting module imported it."""

    def _boom(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("departed_subjects unavailable")

    module = falkor_module if _is_falkor(repo) else neo4j_module
    monkeypatch.setattr(f"{module}.record_departures", _boom)


# 1 --------------------------------------------------------------------------- orphan cleanup
def _maintenance(repo: Any) -> Any:
    if _is_falkor(repo):
        return FalkorEpisodeMaintenanceRepository(repo)
    maintenance = EpisodeMaintenanceRepository()
    maintenance.neo4j = repo
    return maintenance


def _seed_orphan(repo: Any, uuid: str, namespace: str, session: str) -> None:
    """An old, empty, edgeless SESSION READY episode carrying twin lineage."""
    repo.execute(
        "CREATE (:Episodic {uuid: $u, scope: 'SESSION', processing_state: 'READY', "
        "user_flagged: false, content: '', session_id: $s, namespace: $ns, group_id: $ns, "
        "reserved_twin_uuids: [$twin], resolved_episode_uuid: $res, created_at: $at})",
        {
            "u": uuid,
            "s": session,
            "ns": namespace,
            "twin": f"{uuid}-twin",
            "res": f"{uuid}-res",
            "at": _instant(repo, days_ago=30),
        },
    )


def test_orphan_cleanup_records_node_twins_and_resolved_episode(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    session, namespace, uuid = _ns(), _ns(), f"ep-{uuid4().hex[:8]}"
    _seed_orphan(repo, uuid, namespace, session)

    assert _maintenance(repo).cleanup_orphan_episodes(session) == 1

    assert _rows(isolated_telemetry_db) == sorted(
        [
            (uuid, namespace, KIND_NODE),
            (f"{uuid}-twin", namespace, KIND_TWIN),
            (f"{uuid}-res", namespace, KIND_RESOLVED_EPISODE),
        ]
    )
    assert not _exists(repo, "Episodic", uuid)


def test_orphan_cleanup_record_failure_keeps_the_node(
    repo: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, namespace, uuid = _ns(), _ns(), f"ep-{uuid4().hex[:8]}"
    _seed_orphan(repo, uuid, namespace, session)
    _fail_recording(
        monkeypatch,
        repo,
        neo4j_module="menhir.infrastructure.episode_maintenance",
        falkor_module="menhir.infrastructure.falkor_backend.lifecycle_and_repairs",
    )

    assert _maintenance(repo).cleanup_orphan_episodes(session) == 0

    assert _exists(repo, "Episodic", uuid)
    assert _rows(isolated_telemetry_db) == []


def test_orphan_cleanup_dry_run_records_nothing(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    session, namespace, uuid = _ns(), _ns(), f"ep-{uuid4().hex[:8]}"
    _seed_orphan(repo, uuid, namespace, session)

    assert _maintenance(repo).cleanup_orphan_episodes(session, dry_run=True) >= 1

    assert _exists(repo, "Episodic", uuid)
    assert _rows(isolated_telemetry_db) == []


# 2 --------------------------------------------------------------------------- candidate reject
def _candidates(repo: Any) -> Any:
    return FalkorCandidateRepository(repo) if _is_falkor(repo) else CandidateRepository(repo)


def _seed_candidate(repo: Any, uuid: str, *, namespace: str, group_id: str) -> None:
    repo.execute(
        "CREATE (:Entity {uuid: $u, scope: 'CANDIDATE', name: 'candidate', "
        "namespace: $ns, group_id: $g})",
        {"u": uuid, "ns": namespace, "g": group_id},
    )


def test_reject_candidate_records_the_candidates_namespace(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    namespace, uuid = _ns(), f"cand-{uuid4().hex[:8]}"
    _seed_candidate(repo, uuid, namespace=namespace, group_id=namespace)

    assert _candidates(repo).reject_candidate(uuid, namespace=namespace) is True

    assert _rows(isolated_telemetry_db) == [(uuid, namespace, KIND_NODE)]
    assert not _exists(repo, "Entity", uuid)


def test_reject_candidate_with_blank_namespace_records_default(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    uuid = f"cand-{uuid4().hex[:8]}"
    _seed_candidate(repo, uuid, namespace="", group_id=f"tenant-{uuid4().hex[:6]}")

    assert _candidates(repo).reject_candidate(uuid) is True

    assert _rows(isolated_telemetry_db) == [(uuid, "default", KIND_NODE)]
    assert not _exists(repo, "Entity", uuid)


def test_reject_candidate_from_another_namespace_records_and_deletes_nothing(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    namespace, uuid = _ns(), f"cand-{uuid4().hex[:8]}"
    _seed_candidate(repo, uuid, namespace=namespace, group_id=namespace)

    assert _candidates(repo).reject_candidate(uuid, namespace=_ns()) is False

    assert _exists(repo, "Entity", uuid)
    assert _rows(isolated_telemetry_db) == []


def test_reject_candidate_record_failure_leaves_the_node(
    repo: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    namespace, uuid = _ns(), f"cand-{uuid4().hex[:8]}"
    _seed_candidate(repo, uuid, namespace=namespace, group_id=namespace)
    _fail_recording(
        monkeypatch,
        repo,
        neo4j_module="menhir.infrastructure.candidate_repository",
        falkor_module="menhir.infrastructure.falkor_backend.lifecycle_and_repairs",
    )

    with pytest.raises(RuntimeError, match="departed_subjects unavailable"):
        _candidates(repo).reject_candidate(uuid, namespace=namespace)

    assert _exists(repo, "Entity", uuid)
    assert _rows(isolated_telemetry_db) == []


# 3 --------------------------------------------------------------------------- todo delete
def _todos(repo: Any) -> Any:
    return FalkorTodoRepository(repo) if _is_falkor(repo) else TodoRepository(repo)


def _seed_todo_with_reminder(
    repo: Any, todo_uuid: str, todo_ns: str, reminder_uuid: str, reminder_ns: str
) -> None:
    repo.execute(
        "CREATE (n:Todo {uuid: $t, namespace: $tns, group_id: $tns, content: 'call back', "
        "status: 'open', priority: 'normal', created_at: $at}) "
        "CREATE (r:Entity {uuid: $r, type: 'TEMPORAL', namespace: $rns, group_id: $rns, "
        "status: 'open'}) "
        "CREATE (n)-[:HAS_REMINDER]->(r)",
        {
            "t": todo_uuid,
            "tns": todo_ns,
            "r": reminder_uuid,
            "rns": reminder_ns,
            "at": _instant(repo),
        },
    )


def test_delete_todo_records_the_todo_and_its_reminder_namespace(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    todo_ns, reminder_ns = _ns(), _ns()
    todo, reminder = f"todo-{uuid4().hex[:8]}", f"rem-{uuid4().hex[:8]}"
    _seed_todo_with_reminder(repo, todo, todo_ns, reminder, reminder_ns)

    assert _todos(repo).delete_todo(todo) is True

    assert _rows(isolated_telemetry_db) == sorted(
        [(todo, todo_ns, KIND_NODE), (reminder, reminder_ns, KIND_REMINDER)]
    )
    assert not _exists(repo, "Todo", todo)
    assert not _exists(repo, "Entity", reminder)


def test_delete_todo_record_failure_leaves_both_nodes(
    repo: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    todo_ns, reminder_ns = _ns(), _ns()
    todo, reminder = f"todo-{uuid4().hex[:8]}", f"rem-{uuid4().hex[:8]}"
    _seed_todo_with_reminder(repo, todo, todo_ns, reminder, reminder_ns)
    _fail_recording(
        monkeypatch,
        repo,
        neo4j_module="menhir.infrastructure.todo_repository_read",
        falkor_module="menhir.infrastructure.falkor_backend.todos_and_artifacts_todo_read",
    )

    with pytest.raises(RuntimeError, match="departed_subjects unavailable"):
        _todos(repo).delete_todo(todo)

    assert _exists(repo, "Todo", todo)
    assert _exists(repo, "Entity", reminder)
    assert _rows(isolated_telemetry_db) == []


# 4 --------------------------------------------------------------------------- replay reset
def _seed_interrupted_replay(repo: Any, namespace: str) -> tuple[str, str]:
    """A queue node whose publish never linked, and the twin it reserved."""
    queue, twin = f"{namespace}-q", f"{namespace}-t"
    repo.execute(
        "CREATE (:Episodic {uuid: $q, namespace: $ns, processing_state: 'ENRICHING', "
        "reserved_twin_uuids: [$t]}) CREATE (:Episodic {uuid: $t, group_id: $ns})",
        {"q": queue, "t": twin, "ns": namespace},
    )
    return queue, twin


def test_replay_reset_records_the_queue_node_and_its_reserved_twin(
    repo: Any, isolated_telemetry_db: Path
) -> None:
    namespace = _ns()
    queue, twin = _seed_interrupted_replay(repo, namespace)

    build_graph_backend(repo).reset_incomplete_replay_episode(queue)

    assert not _exists(repo, "Episodic", queue)
    assert _rows(isolated_telemetry_db) == sorted(
        [(queue, namespace, KIND_NODE), (twin, namespace, KIND_TWIN)]
    )


def test_replay_reset_record_failure_leaves_both_nodes(
    repo: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    namespace = _ns()
    queue, twin = _seed_interrupted_replay(repo, namespace)
    _fail_recording(
        monkeypatch,
        repo,
        neo4j_module="menhir.infrastructure.neo4j_backend.timeline_replay",
        falkor_module="menhir.infrastructure.falkor_backend.timeline_replay",
    )

    with pytest.raises(RuntimeError, match="departed_subjects unavailable"):
        build_graph_backend(repo).reset_incomplete_replay_episode(queue)

    assert _exists(repo, "Episodic", queue)
    assert _exists(repo, "Episodic", twin)
    assert _rows(isolated_telemetry_db) == []


# 5 --------------------------------------------------------------------------- rebuild erase (Neo4j)
def _seed_rebuild_pair(repo: Any, namespace: str) -> tuple[str, str, str]:
    """A planned queue node, its twin, and an entity only the twin mentions."""
    queue, twin, entity = f"{namespace}-q", f"{namespace}-t", f"{namespace}-ent"
    repo.execute(
        "CREATE (:Episodic {uuid: $q, group_id: $g, processing_state: 'READY', "
        "resolved_episode_uuid: $t, content: 'queue text'}) "
        "CREATE (:Episodic {uuid: $t, group_id: $g, menhir_memory_uuid: $q, "
        "ingest_graphiti_publish_seq: 7, content: 'twin text'})",
        {"q": queue, "t": twin, "g": namespace},
    )
    repo.execute(
        "CREATE (e:Entity {uuid: $e, name: 'departing', group_id: $g, summary: 's'}) "
        "WITH e MATCH (t:Episodic {uuid: $t}) "
        "CREATE (t)-[:MENTIONS {uuid: $m, group_id: $g}]->(e)",
        {"e": entity, "t": twin, "g": namespace, "m": f"{namespace}-mention"},
    )
    return queue, twin, entity


def test_rebuild_erase_record_failure_leaves_the_graph_unchanged(
    test_neo4j_repo: Any, isolated_telemetry_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = test_neo4j_repo
    namespace = _ns()
    queue, twin, entity = _seed_rebuild_pair(repo, namespace)
    _fail_recording(
        monkeypatch,
        repo,
        neo4j_module="menhir.infrastructure.namespace_rebuild_erase",
        falkor_module="menhir.infrastructure.namespace_rebuild_erase",
    )

    with pytest.raises(RuntimeError, match="departed_subjects unavailable"):
        erase_namespace_for_rebuild(repo, namespace, [(queue, twin)], run_id="run-1")

    assert _exists(repo, "Episodic", twin)
    assert _exists(repo, "Entity", entity)
    assert _rows(isolated_telemetry_db) == []


def test_rebuild_erase_records_the_twins_and_the_deleted_entities(
    test_neo4j_repo: Any, isolated_telemetry_db: Path
) -> None:
    repo = test_neo4j_repo
    namespace = _ns()
    queue, twin, entity = _seed_rebuild_pair(repo, namespace)

    result = erase_namespace_for_rebuild(repo, namespace, [(queue, twin)], run_id="run-1")

    assert result.twins_deleted == 1
    assert result.entities_deleted == 1
    assert not _exists(repo, "Episodic", twin)
    assert not _exists(repo, "Entity", entity)
    assert _rows(isolated_telemetry_db) == sorted(
        [(twin, namespace, KIND_TWIN), (entity, namespace, KIND_NODE)]
    )
