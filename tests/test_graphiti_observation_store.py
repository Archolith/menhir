"""Offline tests for the retained Graphiti observation store (#469 Phase 3)."""

from __future__ import annotations

import sqlite3
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from menhir.clock import utc_now_iso
from menhir.domain.graphiti_observation import GraphitiObservation, ObservationChatAttempt
from menhir.infrastructure import graphiti_observation_store as store
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.graphiti_request_log import (
    GraphitiRequestLog,
    SentRequest,
    capture_graphiti_requests,
    record_sent_request,
)
from menhir.infrastructure.publish_fence import PublishFenced
from menhir.infrastructure.telemetry import connect_telemetry_db
from menhir.infrastructure.telemetry.erasure_purge import (
    ErasureSubjects,
    count_residual_content,
    purge_content,
)
from menhir.services.ingest_worker import _find_fence_exception

NS = "ns-a"


class _Item:
    def __init__(self, uuid: str) -> None:
        self.uuid = uuid
        self.name = uuid
        self.summary = uuid
        self.labels: list[str] = []


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "telemetry.db"


def _obs(capture_id: str = "c1", *, namespace: str = NS, response: object = None) -> GraphitiObservation:
    return GraphitiObservation(
        namespace=namespace,
        source_episode_uuid="ep-1",
        capture_id=capture_id,
        chat_attempts=[
            ObservationChatAttempt(request_sha256="r" * 64, ordinal=0, outcome="ok", response=response)
        ],
    )


def _subjects(*uuids: str) -> list[store.ObservationSubject]:
    return [store.ObservationSubject(u, "candidate") for u in uuids]


def _vec(tag: str = "a", blob: bytes | None = b"\x00\x00\x80?") -> store.ObservationVector:
    return store.ObservationVector(tag * 64, "m", 1, blob)  # type: ignore[arg-type]


def _count(db: Path, table: str, where: str = "1=1") -> int:
    conn = sqlite3.connect(db)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}").fetchone()[0]
    finally:
        conn.close()


def _deny(db: Path, uuid: str) -> None:
    conn = connect_telemetry_db(db)
    try:
        conn.execute("INSERT INTO erased_subject_denylist (subject_value, op_id) VALUES (?, 'op')", (uuid,))
        conn.commit()
    finally:
        conn.close()


def test_stage_and_read_round_trip(db: Path) -> None:
    obs = _obs(response={"k": "v"})
    digest = store.stage(obs, _subjects("ep-1", "u1"), [_vec()], 0, db_path=db)
    assert digest == obs.digest()
    assert store.read(NS, None, digest, db_path=db) == obs.canonical_bytes()
    assert store.read("other-ns", None, digest, db_path=db) is None
    assert store.read(NS, None, "0" * 64, db_path=db) is None
    assert _count(db, "graphiti_replay_vectors") == 1
    assert _count(db, "graphiti_replay_subjects") == 2


def test_stage_is_idempotent(db: Path) -> None:
    obs = _obs()
    first = store.stage(obs, _subjects("ep-1"), [_vec()], 0, db_path=db)
    second = store.stage(obs, _subjects("ep-1"), [_vec()], 0, db_path=db)
    assert first == second
    assert _count(db, "graphiti_observations") == 1
    assert _count(db, "graphiti_replay_vectors") == 1


def test_digests_differ_by_capture_id_and_namespace() -> None:
    assert _obs("c1").digest() != _obs("c2").digest()
    assert _obs(namespace="x").digest() != _obs(namespace="y").digest()
    assert _obs("c1").digest() == _obs("c1").digest()


def test_denylisted_subject_refuses_and_rolls_back(db: Path) -> None:
    store.stage(_obs("seed"), _subjects("ep-1"), [], 0, db_path=db)
    _deny(db, "erased-uuid")
    with pytest.raises(store.StageRefused) as info:
        store.stage(_obs("c2"), _subjects("ep-1", "erased-uuid"), [_vec()], 0, db_path=db)
    assert info.value.reason == "stage_refused"
    assert _count(db, "graphiti_observations") == 1
    assert _count(db, "graphiti_replay_vectors") == 0
    assert _count(db, "graphiti_replay_subjects", "subject_uuid = 'erased-uuid'") == 0


def test_floor_refuses_old_epoch_only(db: Path) -> None:
    store.stage(_obs("seed"), _subjects("ep-1"), [], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        store.upsert_namespace_floor(conn, NS, 3)
        store.upsert_namespace_floor(conn, NS, 2)  # never lowers
        conn.commit()
        assert conn.execute("SELECT epoch FROM erasure_namespace_floor").fetchone()[0] == 3
    finally:
        conn.close()
    with pytest.raises(store.StageRefused):
        store.stage(_obs("old"), _subjects("ep-1"), [], 2, db_path=db)
    store.stage(_obs("new"), _subjects("ep-1"), [], 3, db_path=db)
    assert _count(db, "graphiti_observations") == 2
    assert _count(db, "graphiti_replay_subjects", "observation_sha256 = '%s'" % _obs("old").digest()) == 0


def test_vector_without_parent_payload_is_ignored(db: Path) -> None:
    store.stage(_obs("seed"), _subjects("ep-1"), [], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO graphiti_replay_vectors VALUES ('nope', 'i', ?, 'm', 1, x'00')", (NS,)
        )
        conn.commit()
    finally:
        conn.close()
    assert _count(db, "graphiti_replay_vectors") == 0


def test_null_vector_blob_is_refused(db: Path) -> None:
    with pytest.raises(store.StageRefused):
        store.stage(_obs(), _subjects("ep-1"), [_vec(blob=None)], 0, db_path=db)
    assert _count(db, "graphiti_observations") == 0
    assert _count(db, "graphiti_replay_subjects") == 0


def test_stage_refused_routes_as_a_publish_fence() -> None:
    err = store.StageRefused("payload_missing")
    assert isinstance(err, PublishFenced)
    assert _find_fence_exception(err) is err
    try:
        try:
            raise err
        except store.StageRefused as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert _find_fence_exception(outer) is err


def test_purge_nulls_payload_and_vector_then_drop(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1", "u1"), [_vec()], 0, db_path=db)
    other = store.stage(_obs("c2"), _subjects("ep-2"), [_vec("b")], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        subjects = ErasureSubjects(node_uuids=frozenset({"u1"}))
        result = purge_content(conn, subjects)
        assert result.rows_affected["graphiti_observations.payload"] == 1
        assert result.rows_affected["graphiti_replay_vectors.vector"] == 1
        assert count_residual_content(conn, subjects) == {}
        assert store.purged_digests(conn, subjects) == [digest]
        assert store.drop_purged([digest, other], conn=conn) > 0
        conn.commit()
    finally:
        conn.close()
    assert store.read(NS, None, digest, db_path=db) is None
    assert store.read(NS, None, other, db_path=db) is not None
    assert _count(db, "graphiti_observations") == 1
    assert _count(db, "graphiti_replay_subjects", "observation_sha256 = '%s'" % digest) == 0


def test_namespace_purge_reaches_by_namespace_column(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1"), [_vec()], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        subjects = ErasureSubjects(namespaces=frozenset({NS}))
        purge_content(conn, subjects)
        assert count_residual_content(conn, subjects) == {}
        conn.commit()
    finally:
        conn.close()
    assert store.read(NS, None, digest, db_path=db) is None


def test_read_enforces_hash_and_cap(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1"), [], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        conn.execute(
            "UPDATE graphiti_observations SET payload = ? WHERE observation_sha256 = ?",
            (zlib.compress(b"not the payload"), digest),
        )
        conn.commit()
    finally:
        conn.close()
    assert store.read(NS, None, digest, db_path=db) is None


def test_read_twin_mismatch_is_none(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1"), [], 0, db_path=db)
    conn = connect_telemetry_db(db)
    try:
        conn.execute("UPDATE graphiti_observations SET twin_uuid = 't1'")
        conn.commit()
    finally:
        conn.close()
    assert store.read(NS, "t1", digest, db_path=db) is not None
    assert store.read(NS, "t2", digest, db_path=db) is None


def test_sweep_removes_orphans_purged_and_keeps_named_or_fresh(db: Path) -> None:
    old = store.stage(_obs("old"), _subjects("a"), [_vec("a")], 0, db_path=db)
    named = store.stage(_obs("named"), _subjects("b"), [], 0, db_path=db)
    fresh = store.stage(_obs("fresh"), _subjects("c"), [], 0, db_path=db)
    purged = store.stage(_obs("purged"), _subjects("d"), [], 0, db_path=db)
    stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    conn = connect_telemetry_db(db)
    try:
        conn.execute(
            "UPDATE graphiti_observations SET created_at = ? WHERE observation_sha256 IN (?, ?)",
            (stale, old, named),
        )
        conn.execute("UPDATE graphiti_observations SET payload = NULL WHERE observation_sha256 = ?", (purged,))
        conn.commit()
    finally:
        conn.close()
    removed = store.sweep(datetime.now(timezone.utc), lambda ds: [d for d in ds if d == named], db_path=db)
    assert removed == 2
    left = {r for r in _digests(db)}
    assert left == {named, fresh}
    assert _count(db, "graphiti_replay_vectors") == 0


def _digests(db: Path) -> list[str]:
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute("SELECT observation_sha256 FROM graphiti_observations")]
    finally:
        conn.close()


def test_observation_counts(db: Path) -> None:
    assert store.observation_counts([NS], db_path=db) is None  # no file: unknown
    store.stage(_obs(), _subjects("ep-1"), [_vec()], 0, db_path=db)
    assert store.observation_counts([NS, "empty"], db_path=db) == {NS: (1, 1), "empty": (0, 0)}


def test_export_counts_come_only_from_an_explicit_sidecar(db: Path) -> None:
    """The process's own telemetry DB belongs to another store; only --sidecar is counted."""
    from menhir.cli.ingest_plan import _with_observation_counts
    from menhir.domain.ingest_manifest import NamespaceReceiptCounts, ReceiptInventory

    store.stage(_obs(), _subjects("ep-1"), [_vec()], 0, db_path=db)
    zero = dict(queue_episodes=1, ready_episodes=1, failed_episodes=0, queue_source_receipts=1,
                source_memory_vectors=0, source_memory_vector_receipts=0)
    inventory = ReceiptInventory(
        source_capture_version=1, embedding_input_version=1,
        by_namespace={NS: NamespaceReceiptCounts(**zero), "sealed": None},
    )
    unknown = _with_observation_counts(inventory, None).by_namespace[NS]
    assert (unknown.graphiti_observations, unknown.graphiti_replay_vectors) == (None, None)
    counted = _with_observation_counts(inventory, db).by_namespace
    assert (counted[NS].graphiti_observations, counted[NS].graphiti_replay_vectors) == (1, 1)
    assert counted["sealed"] is None


# --- retention and the builder -------------------------------------------------------------------


def _slot(tag: str) -> SentRequest:
    slot = SentRequest()
    slot.request = {"model": "m", "messages": [{"role": "user", "content": tag}]}
    slot.base_url = "http://x"
    return slot


def test_retention_off_keeps_nothing_and_on_keeps_ordinals() -> None:
    off = GraphitiRequestLog()
    off.record(prompt_name="p", model="m", digest="d", response={"a": 1})
    off.record_embeds(model="m", dimensions=2, base_url="u", inputs=["t"], vectors=[[1.0, 2.0]], source="s")
    assert off.retained_attempts() == [
        {"request_sha256": "d", "ordinal": 0, "outcome": "ok", "prompt_name": "p", "response": None}
    ]
    assert off.retained_embeds()[0]["vector"] is None

    on = GraphitiRequestLog(retain_bodies=True)
    on.record(prompt_name="p", model="m", digest="d", response={"a": 1})
    on.record(prompt_name="p", model="m", digest="d", response={"a": 2})
    on.record_embeds(model="m", dimensions=2, base_url="u", inputs=["t"], vectors=[[1.0, 2.0]], source="s")
    attempts = on.retained_attempts()
    assert [(a["ordinal"], a["response"]) for a in attempts] == [(0, {"a": 1}), (1, {"a": 2})]
    assert on.retained_embeds()[0]["vector"] == b"\x00\x00\x80?\x00\x00\x00@"
    assert off.summary() == GraphitiRequestLog.summary(off)


def test_build_observation_is_deterministic_and_collects_subjects() -> None:
    def make(order: list[str]) -> tuple:
        log = GraphitiRequestLog(retain_bodies=True)
        for d in order:
            log.record(prompt_name="p", model="m", digest=d, response={"d": d})
        log.record_embeds(model="m", dimensions=1, base_url="u", inputs=["t"], vectors=[[0.5]], source="s")
        cap = CandidateCapture()
        cap.record_context_episodes([_Item("ctx-1")])
        cap.record_node_candidates("n0", [_Item("cand-1")])
        return store.build_observation(
            log, cap, namespace=NS, source_episode_uuid="ep-1", capture_id="c1", repair_turn_ids=["rt-1"]
        )

    obs_a, vecs_a, subj_a = make(["b", "a"])
    obs_b, _, subj_b = make(["a", "b"])
    assert obs_a.digest() == obs_b.digest()
    assert subj_a == subj_b
    roles = {s.subject_uuid: s.role for s in subj_a}
    assert roles == {
        "ep-1": "source", "rt-1": "repair_turn", "ctx-1": "context_episode",
        "cand-1": "candidate", "n0": "lookup",
    }
    assert len(vecs_a) == 1 and vecs_a[0].vector == b"\x00\x00\x00?"
    assert obs_a.digest() != make(["a"])[0].digest()


class _Completion:
    """A raw SDK completion: what the provider returned, before any caller parses it."""

    def __init__(self, content: str) -> None:
        self.content = content

    def model_dump(self, mode: str = "python") -> dict:
        return {"choices": [{"message": {"content": self.content}}]}


async def test_the_raw_completion_is_retained_for_ok_and_invalid_attempts() -> None:
    """Replay serves at openai_calls, so the body kept is the raw completion, valid or not."""
    from menhir.infrastructure.graphiti_request_log import (
        capture_sent_request,
        record_failed_attempt,
    )
    from menhir.infrastructure.openai_calls import acreate_chat_completion

    replies = iter([_Completion("not json"), _Completion('{"ok": true}')])

    async def create(**kwargs):
        return next(replies)

    request = {"model": "m", "messages": [{"role": "user", "content": "x"}]}
    log = GraphitiRequestLog(retain_bodies=True)
    with capture_graphiti_requests(log):
        with capture_sent_request() as sent:
            await acreate_chat_completion(create, request, base_url="http://x", label="t", shape=False)
        record_failed_attempt(prompt_name="p", slot=sent, got_response=True)  # failed parsing
        with capture_sent_request() as sent:
            await acreate_chat_completion(create, request, base_url="http://x", label="t", shape=False)
        record_sent_request(prompt_name="p", slot=sent)
    first, second = log.retained_attempts()
    assert (first["ordinal"], first["outcome"]) == (0, "invalid_response")
    assert first["response"] == {"choices": [{"message": {"content": "not json"}}]}
    assert (second["ordinal"], second["outcome"]) == (1, "ok")
    assert second["response"] == {"choices": [{"message": {"content": '{"ok": true}'}}]}


def test_an_attempt_without_a_retained_body_cannot_become_an_observation() -> None:
    log = GraphitiRequestLog(retain_bodies=True)
    log.record(prompt_name="p", model="m", digest="d", response=None)
    with pytest.raises(store.ObservationIncomplete):
        store.build_observation(log, None, namespace=NS, source_episode_uuid="ep-1", capture_id="c")
    unretained = GraphitiRequestLog()
    unretained.record_embeds(
        model="m", dimensions=1, base_url="u", inputs=["t"], vectors=[[0.5]], source="s"
    )
    with pytest.raises(store.ObservationIncomplete):
        store.build_observation(
            unretained, None, namespace=NS, source_episode_uuid="ep-1", capture_id="c"
        )


def test_stage_binds_the_twin_and_read_refuses_another(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1"), [], 0, twin_uuid="twin-1", db_path=db)
    assert store.read(NS, "twin-1", digest, db_path=db) is not None
    assert store.read(NS, "twin-2", digest, db_path=db) is None


def test_stage_clock_is_aware_iso(db: Path) -> None:
    digest = store.stage(_obs(), _subjects("ep-1"), [], 0, db_path=db)
    conn = sqlite3.connect(db)
    try:
        created = conn.execute(
            "SELECT created_at FROM graphiti_observations WHERE observation_sha256 = ?", (digest,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert datetime.fromisoformat(created).tzinfo is not None
    assert datetime.fromisoformat(utc_now_iso()).tzinfo is not None
