"""Release epoch for an erased subject (#883, sidecar step A).

``erased_subject_release`` records that history for an id may be written again by a writer that
read at or after this erase epoch. A BEFORE INSERT trigger on ``graphiti_observations`` ignores
an observation naming a released subject while its ``gate_epoch`` is below the release epoch.
"""

from __future__ import annotations

import ast
import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from menhir.domain.graphiti_observation import (
    GraphitiObservation,
    ObservationChatAttempt,
)
from menhir.domain.self_identity import self_uuids_for_namespace
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure.erasure_subjects import (
    ErasureSubjectStore,
    release_self_subjects,
)
from menhir.infrastructure.pending_actions import PendingActionStore
from menhir.infrastructure.telemetry.erasure_denylist import (
    RELEASE_TABLE,
    TRIGGER_PREFIX,
    drop_erasure_denylist_triggers,
)
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services import lifecycle_decay
from menhir.services.lifecycle_service import LifecycleService
from tests.test_lifecycle_service import _FakeLLM

NS = "ns-a"
RELEASE_TRIGGER = TRIGGER_PREFIX + "ins_graphiti_observations_release_epoch"


def _obs(capture_id: str) -> GraphitiObservation:
    return GraphitiObservation(
        namespace=NS,
        source_episode_uuid="ep-1",
        capture_id=capture_id,
        chat_attempts=[
            ObservationChatAttempt(
                request_sha256="r" * 64, ordinal=0, outcome="ok", response=None
            )
        ],
    )


def _subjects(*uuids: str) -> list[store.ObservationSubject]:
    return [store.ObservationSubject(u, "candidate") for u in uuids]


def _sidecar(tmp_path: Path) -> Path:
    db = tmp_path / "telemetry.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    return db


def _release(db: Path, subject: str, epoch: int) -> None:
    sql = f"INSERT INTO {RELEASE_TABLE} (subject_value, epoch) VALUES (?, ?)"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(sql, (subject, epoch))
        conn.commit()


def _count(db: Path, table: str) -> int:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _trigger_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    return {str(r[0]) for r in rows}


def test_released_subject_refused_below_epoch_and_accepted_at_or_after(tmp_path: Path) -> None:
    db = _sidecar(tmp_path)
    _release(db, "released-uuid", 5)
    with pytest.raises(store.ObservationTooOld):
        store.stage(_obs("early"), _subjects("ep-1", "released-uuid"), [], 4, db_path=db)
    store.stage(_obs("at"), _subjects("ep-1", "released-uuid"), [], 5, db_path=db)
    store.stage(_obs("after"), _subjects("ep-1", "released-uuid"), [], 6, db_path=db)
    assert _count(db, "graphiti_observations") == 2


def test_subject_without_a_release_row_is_unaffected(tmp_path: Path) -> None:
    db = _sidecar(tmp_path)
    _release(db, "released-uuid", 5)
    store.stage(_obs("plain"), _subjects("ep-1", "plain-uuid"), [], 0, db_path=db)
    assert _count(db, "graphiti_observations") == 1


def test_drop_denylist_triggers_removes_the_release_epoch_trigger(tmp_path: Path) -> None:
    db = _sidecar(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert RELEASE_TRIGGER in _trigger_names(conn)
        assert drop_erasure_denylist_triggers(conn) > 0
        conn.commit()
        assert RELEASE_TRIGGER not in _trigger_names(conn)


# --- Sidecar step B: releasing a namespace's self ids (#883) ----------------------------------

SELF_NS = "default"


def _keep_db(tmp_path: Path) -> Path:
    db = tmp_path / "telemetry.db"
    ErasureSubjectStore(db_path=db).ensure_ready()
    return db


def _journal(db: Path, *op_ids: str) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS graph_operations (op_id TEXT, operation_kind TEXT)"
        )
        conn.executemany(
            "INSERT INTO graph_operations (op_id, operation_kind) VALUES (?, 'EXPLICIT_ERASURE')",
            [(op_id,) for op_id in op_ids],
        )


def _release_self(db: Path, namespaces: list[str], epoch: int) -> int:
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        return release_self_subjects(conn, namespaces=namespaces, epoch=epoch)


def _release_epochs(db: Path) -> dict[str, int]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(f"SELECT subject_value, epoch FROM {RELEASE_TABLE}").fetchall()
    return {str(row[0]): int(row[1]) for row in rows}


def _denied(db: Path, subject: str) -> bool:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute(
            "SELECT 1 FROM erased_subject_denylist WHERE subject_value = ?", (subject,)
        ).fetchone()
    return row is not None


@pytest.mark.parametrize(("epoch_a", "epoch_b"), [(9, 5), (5, 9)])
def test_self_id_stays_denied_until_every_op_naming_it_is_purged(
    tmp_path: Path, epoch_a: int, epoch_b: int
) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-a", "op-b")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-a", [("DERIVED_UUID", self_id)])
    subjects.record_subjects("op-b", [("DERIVED_UUID", self_id)])
    subjects.mark_purged("op-a")
    assert _release_self(db, [SELF_NS], epoch_a) == 0
    assert _denied(db, self_id)
    assert _release_epochs(db) == {self_id: epoch_a}
    subjects.mark_purged("op-b")
    assert _release_self(db, [SELF_NS], epoch_b) == 1
    assert not _denied(db, self_id)
    assert _release_epochs(db) == {self_id: max(epoch_a, epoch_b)}


def test_non_self_uuid_is_never_released(tmp_path: Path) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    subjects.record_subjects("op-1", [("DERIVED_UUID", "stranger-uuid")])
    subjects.mark_purged("op-1")
    assert _release_self(db, [SELF_NS, ""], 7) == 0
    assert _denied(db, "stranger-uuid")
    assert _release_epochs(db) == {}


@pytest.mark.parametrize("epoch", [0, -3])
def test_non_positive_epoch_writes_nothing(tmp_path: Path, epoch: int) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-1", [("DERIVED_UUID", self_id)])
    subjects.mark_purged("op-1")
    assert _release_self(db, [SELF_NS], epoch) == 0
    assert _release_epochs(db) == {}
    assert _denied(db, self_id)


def test_default_and_blank_namespace_release_the_same_self_ids(tmp_path: Path) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, inferred_id = self_uuids_for_namespace(SELF_NS)
    assert self_uuids_for_namespace("") == (self_id, inferred_id)
    subjects.record_subjects(
        "op-1", [("DERIVED_UUID", self_id), ("DERIVED_UUID", inferred_id)]
    )
    subjects.mark_purged("op-1")
    assert _release_self(db, [""], 4) == 2
    assert _release_epochs(db) == {self_id: 4, inferred_id: 4}
    assert not _denied(db, self_id)
    assert not _denied(db, inferred_id)


def test_flagged_self_id_without_denylist_row_still_gets_a_release_row(tmp_path: Path) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-1", [("FLAGGED_UUID", self_id)])
    assert not _denied(db, self_id)
    assert _release_self(db, [SELF_NS], 3) == 1
    assert _release_epochs(db) == {self_id: 3}


# --- Sidecar step C: revisions honour the release epoch (#883) -----------------------------


def _revision(db: Path, node_uuid: str, read_epoch: int | None) -> bool:
    return McpTelemetryStore(db_path=db).record_memory_revision_unless_erased(
        node_uuid=node_uuid,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
        read_epoch=read_epoch,
    )


def test_released_purged_self_id_requires_read_epoch_at_or_after_release(
    tmp_path: Path,
) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-1", [("DERIVED_UUID", self_id)])
    subjects.mark_purged("op-1")
    release_epoch = 5
    assert _release_self(db, [SELF_NS], release_epoch) == 1
    assert not _revision(db, self_id, release_epoch - 1)
    assert not _revision(db, self_id, 0)
    assert not _revision(db, self_id, None)
    assert _revision(db, self_id, release_epoch)
    assert _revision(db, self_id, release_epoch + 1)


def test_purged_self_id_without_release_row_is_refused_for_any_read_epoch(
    tmp_path: Path,
) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-1")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-1", [("DERIVED_UUID", self_id)])
    subjects.mark_purged("op-1")
    assert _release_epochs(db) == {}
    assert not _revision(db, self_id, 10**9)


def test_release_row_does_not_override_an_unpurged_row_from_a_second_op(
    tmp_path: Path,
) -> None:
    db = _keep_db(tmp_path)
    _journal(db, "op-a", "op-b")
    subjects = ErasureSubjectStore(db_path=db)
    self_id, _inferred = self_uuids_for_namespace(SELF_NS)
    subjects.record_subjects("op-a", [("DERIVED_UUID", self_id)])
    subjects.record_subjects("op-b", [("DERIVED_UUID", self_id)])
    subjects.mark_purged("op-a")
    assert _release_self(db, [SELF_NS], 5) == 0
    assert _release_epochs(db) == {self_id: 5}
    assert not _revision(db, self_id, 6)


# --- 883 D: the rehydrate and decay revision writers pass the epoch they read ----------


def _decay_service(adapter, graphiti, tmp_path: Path, llm) -> LifecycleService:
    return LifecycleService(
        graph_adapter=adapter,
        graphiti_client=graphiti,
        llm=llm,
        pending_actions=PendingActionStore(db_path=tmp_path / "pending.db"),
    )


def _active_candidate(**extra: object) -> dict[str, object]:
    old = datetime.now(timezone.utc) - timedelta(days=400)
    return {
        "uuid": "a-1", "name": "A", "content": "x" * 240, "summary": None, "type": "SEMANTIC",
        "scope": "PERSISTENT", "sharpness": 0.0, "edge_count": 2, "freshness": "ACTIVE",
        "user_flagged": False, "last_accessed": old, "created_at": old, **extra,
    }


def _capture_revision_epoch(epochs: list[int | None]):
    def record(
        *, node_uuid: str, field: str, old_value: str | None, new_value: str | None,
        changed_by: str, read_epoch: int | None = None,
    ) -> bool:
        epochs.append(read_epoch)
        return True

    return record


@pytest.mark.asyncio
async def test_rehydrate_revision_is_written_with_the_epoch_it_read(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path: Path, monkeypatch
) -> None:
    """The merged body is archived under the epoch the rehydrate read the node at."""
    stub_memory_graph_adapter.candidate_metadata = [{
        "uuid": "n-1", "name": "Node", "scope": "PERSISTENT", "type": "SEMANTIC",
        "content": "summary 2", "summary": None, "freshness": "COMPRESSED",
        "original_content": "the body", "fence_epoch": 7,
    }]
    epochs: list[int | None] = []
    monkeypatch.setattr(
        lifecycle_decay, "record_memory_revision_unless_erased", _capture_revision_epoch(epochs)
    )
    svc = _decay_service(
        stub_memory_graph_adapter,
        stub_graphiti_client,
        tmp_path,
        _FakeLLM(merge_return="merged"),
    )

    assert await svc.rehydrate_node("n-1", new_context="Y", source_episode_uuid="ep-1") is True

    assert epochs == [7]


@pytest.mark.asyncio
async def test_decay_revision_is_written_with_the_epoch_the_candidate_read(
    stub_memory_graph_adapter, stub_graphiti_client, tmp_path: Path, monkeypatch
) -> None:
    """The decay archive row carries the candidate's fence epoch, not the writer's default."""
    stub_memory_graph_adapter.decay_candidates_by_freshness = {
        "ACTIVE": [_active_candidate(fence_epoch=9)],
    }
    stub_graphiti_client.count_similar_by_cosine_results = 4
    epochs: list[int | None] = []
    monkeypatch.setattr(
        lifecycle_decay, "record_memory_revision_unless_erased", _capture_revision_epoch(epochs)
    )
    svc = _decay_service(
        stub_memory_graph_adapter,
        stub_graphiti_client,
        tmp_path,
        _FakeLLM(compress_return="gist"),
    )

    await svc.apply_decay()

    assert epochs == [9]


# --- 883: writers that skip the epoch check may only write fixed words ------------------


def _calls_of(name: str) -> list[tuple[str, dict[str, ast.expr]]]:
    """Every call of ``name`` in the services, as (file:line, keyword arguments)."""
    root = Path(lifecycle_decay.__file__).parent
    found = []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            called = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if called == name:
                assert not node.args and all(k.arg for k in node.keywords), path.name
                keywords = {str(k.arg): k.value for k in node.keywords}
                found.append((f"{path.name}:{node.lineno}", keywords))
    return found


def test_unchecked_history_writers_carry_no_memory_text() -> None:
    """A released self id accepts these writes at any epoch, so they must never hold text.

    A writer that archives text must use ``record_memory_revision_unless_erased``.
    """
    revisions = _calls_of("record_memory_revision")
    assert revisions, "the scan found no caller; the guard would pass vacuously"
    for where, keywords in revisions:
        assert ast.unparse(keywords["field"]) == "'scope'", where
        for value in (keywords["old_value"], keywords["new_value"]):
            assert ast.unparse(value) in {
                "None", "'SESSION'", "NodeScope.SESSION", "NodeScope.PERSISTENT"
            }, where
    actions = _calls_of("record_lifecycle_action")
    assert actions, "the scan found no caller; the guard would pass vacuously"
    for where, keywords in actions:
        assert "notes" not in keywords, where
