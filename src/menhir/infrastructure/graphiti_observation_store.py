"""Retained Graphiti observations in the telemetry sidecar (#469, Phase 3).

``stage`` writes one observation (payload, vectors, subject index rows) in one sqlite
transaction and reads it back; any row the denylist or floor triggers ignored makes it roll
back and raise ``StageRefused``. ``read`` serves canonical bytes only. ``sweep`` and
``drop_purged`` keep the store bounded and free of erased rows.

Every function is sync and calls ``warn_if_on_event_loop``: callers run it with
``asyncio.to_thread``. The store holds no twin knowledge: whether a committed twin names a
digest is the caller's lookup (``sweep``) or its own check (``read``).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from menhir.clock import utc_now_iso
from menhir.domain.graphiti_observation import (
    OBSERVATION_SCHEMA_ID,
    GraphitiObservation,
    ObservationCapture,
    ObservationCaptureItem,
    ObservationChatAttempt,
    ObservationFulltextRanking,
    ObservationVectorRef,
)
from menhir.infrastructure.erasure_fence import warn_if_on_event_loop
from menhir.infrastructure.graphiti_candidate_capture import CandidateCapture
from menhir.infrastructure.graphiti_prompt_fingerprints import prompt_fingerprints
from menhir.infrastructure.graphiti_replay_serving import active_replay_context
from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog
from menhir.infrastructure.publish_fence import PublishFenced
from menhir.infrastructure.telemetry import connect_telemetry_db, default_telemetry_db_path

logger = logging.getLogger(__name__)

#: Largest decompressed payload ``read`` will return.
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024
#: Default claim lease: an unnamed observation older than this is an orphan.
DEFAULT_CLAIM_LEASE_S = 900.0
STAGE_REFUSED = "stage_refused"

_SUBJECT_ROLE_ORDER = ("source", "repair_turn", "context_episode", "candidate", "lookup")


class StageRefused(PublishFenced):
    """A staged row was ignored by a trigger, so the episode must not publish a receipt."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(STAGE_REFUSED)
        self.detail = detail


class ObservationIncomplete(Exception):
    """The log kept no body for an attempt or no vector for an input: nothing could be served."""


class ObservationTooOld(ObservationIncomplete):
    """Only a released subject's epoch refused the row, so the episode goes on without it.

    The READY write still checks its own epoch. ``StageRefused`` here would park every new memory
    that reads the subject while the fence epoch is behind, as after a graph reset.
    """


@dataclass(frozen=True)
class ObservationVector:
    input_sha256: str
    model: str
    dimensions: int
    vector: bytes


@dataclass(frozen=True)
class ObservationSubject:
    subject_uuid: str
    role: str


# --------------------------------------------------------------------------- builder


def build_observation(
    request_log: GraphitiRequestLog,
    capture: CandidateCapture | None,
    *,
    namespace: str,
    source_episode_uuid: str,
    capture_id: str,
    repair_turn_ids: Sequence[str] = (),
    settings_sha256: str = "",
) -> tuple[GraphitiObservation, list[ObservationVector], list[ObservationSubject]]:
    """Assemble the payload, the vector rows and the subject index rows. No graph or store I/O;
    the prompt fingerprints read the (cached) prompt module sources.

    Raises ``ObservationIncomplete`` when an attempt has no retained response or an input no
    retained vector (retention off, or a body that could not be serialized).
    """
    retained = request_log.retained_attempts()
    embeds = request_log.retained_embeds()
    missing = sum(a["response"] is None for a in retained) + sum(e["vector"] is None for e in embeds)
    if missing:
        raise ObservationIncomplete(f"{missing} attempt bodies or vectors were not retained")
    attempts = [ObservationChatAttempt(**a) for a in retained]
    refs = [
        ObservationVectorRef(
            input_sha256=e["input_sha256"], model=e["model"], dimensions=e["dimensions"],
            vector_sha256=e["vector_sha256"],
        )
        for e in embeds
    ]
    vectors = [
        ObservationVector(e["input_sha256"], e["model"], e["dimensions"], e["vector"])
        for e in embeds
    ]
    sections = ObservationCapture()
    rankings: list[ObservationFulltextRanking] = []
    roles: dict[str, str] = {str(source_episode_uuid): "source"}
    if capture is not None:
        rankings = [ObservationFulltextRanking(**r) for r in capture.ranking_items()]
        sections = ObservationCapture(
            add_episode=[ObservationCaptureItem(**i) for i in capture.keyed_items("add_episode")],
            finalize=[ObservationCaptureItem(**i) for i in capture.keyed_items("finalize")],
        )
        for role, uuid in capture.read_uuids():
            _keep_role(roles, uuid, role)
    for turn_id in repair_turn_ids:
        _keep_role(roles, str(turn_id), "repair_turn")
    observation = GraphitiObservation(
        namespace=namespace,
        source_episode_uuid=str(source_episode_uuid),
        capture_id=capture_id,
        chat_attempts=attempts,
        vectors=refs,
        fulltext_rankings=rankings,
        capture=sections,
        prompt_fingerprints=prompt_fingerprints(a.prompt_name for a in attempts),
        settings_sha256=settings_sha256,
    )
    subjects = [ObservationSubject(u, r) for u, r in sorted(roles.items())]
    return observation, vectors, subjects


def _keep_role(roles: dict[str, str], uuid: str, role: str) -> None:
    """One row per uuid per observation: the strongest role wins."""
    if not uuid:
        return
    have = roles.get(uuid)
    if have is None or _SUBJECT_ROLE_ORDER.index(role) < _SUBJECT_ROLE_ORDER.index(have):
        roles[uuid] = role


# --------------------------------------------------------------------------- connection

_READY: set[str] = set()
_READY_LOCK = threading.Lock()


def _resolve(db_path: Path | str | None) -> Path:
    return Path(db_path) if db_path is not None else default_telemetry_db_path()


def _connect(db_path: Path | str | None) -> sqlite3.Connection:
    path = _resolve(db_path)
    key = str(path)
    if key not in _READY:
        with _READY_LOCK:
            if key not in _READY:
                from menhir.infrastructure.telemetry.store import McpTelemetryStore

                McpTelemetryStore(db_path=path)._ensure_ready()
                _READY.add(key)
    return connect_telemetry_db(path)


# --------------------------------------------------------------------------- stage / read


def _only_release_epoch_refused(
    conn: sqlite3.Connection, namespace: str, digest: str, gate_epoch: int
) -> bool:
    """Whether the release-epoch trigger, and neither the denylist nor the floor, refused."""
    denied, floored, too_old = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM graphiti_replay_subjects s "
        "JOIN erased_subject_denylist d ON d.subject_value = s.subject_uuid "
        "WHERE s.observation_sha256 = ?1), "
        "EXISTS (SELECT 1 FROM erasure_namespace_floor WHERE namespace = ?2 AND epoch > ?3), "
        "EXISTS (SELECT 1 FROM graphiti_replay_subjects s "
        "JOIN erased_subject_release r ON r.subject_value = s.subject_uuid "
        "WHERE s.observation_sha256 = ?1 AND s.namespace = ?2 AND r.epoch > ?3)",
        (digest, namespace, gate_epoch),
    ).fetchone()
    return bool(too_old) and not denied and not floored


def stage(
    observation: GraphitiObservation,
    subjects: Sequence[ObservationSubject],
    vectors: Sequence[ObservationVector],
    gate_epoch: int,
    *,
    twin_uuid: str | None = None,
    queue_uuid: str | None = None,
    db_path: Path | str | None = None,
) -> str:
    """Write one observation and return its digest, or raise ``StageRefused``.

    Raises ``ObservationTooOld`` instead when only a released subject's epoch refused the row.

    ``observation.namespace`` must be the claim's fence namespace key (``"default"`` for the
    empty namespace): the erasure floor and the namespace purge are keyed by it.

    Index rows first, then the payload (with ``gate_epoch``), then the vectors, all
    ``INSERT OR IGNORE``; the payload and every vector are then read back and must exist with a
    non-NULL blob. Otherwise everything, index rows included, is rolled back.
    """
    warn_if_on_event_loop("graphiti_observation_store.stage")
    ctx = active_replay_context()
    if ctx is not None and not ctx.migrate:  # a replay writes no observation rows anywhere
        raise ctx.miss("stage")
    digest = observation.digest()
    namespace = observation.namespace
    blob = observation.compressed_bytes()
    conn = _connect(db_path)
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO graphiti_replay_subjects "
            "(namespace, subject_uuid, observation_sha256, role) VALUES (?, ?, ?, ?)",
            [(namespace, s.subject_uuid, digest, s.role) for s in subjects],
        )
        conn.execute(
            "INSERT OR IGNORE INTO graphiti_observations "
            "(observation_sha256, namespace, queue_uuid, twin_uuid, schema_id, gate_epoch, "
            "payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (digest, namespace, queue_uuid, twin_uuid, OBSERVATION_SCHEMA_ID, int(gate_epoch),
             blob, utc_now_iso()),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO graphiti_replay_vectors "
            "(observation_sha256, input_sha256, namespace, model, dimensions, vector) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (digest, v.input_sha256, namespace, v.model, int(v.dimensions), v.vector)
                for v in vectors
            ],
        )
        row = conn.execute(
            "SELECT payload FROM graphiti_observations WHERE observation_sha256 = ?", (digest,)
        ).fetchone()
        if row is None and _only_release_epoch_refused(
            conn, namespace, digest, int(gate_epoch)
        ):
            raise ObservationTooOld("a released subject has a later erase epoch")
        if row is None or row[0] is None:
            raise StageRefused("payload_missing")
        for v in vectors:
            got = conn.execute(
                "SELECT vector FROM graphiti_replay_vectors "
                "WHERE observation_sha256 = ? AND input_sha256 = ?",
                (digest, v.input_sha256),
            ).fetchone()
            if got is None or got[0] is None:
                raise StageRefused("vector_missing")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return digest


def add_subjects(
    namespace: str,
    digest: str,
    subject_uuids: Iterable[str],
    *,
    role: str = "written",
    db_path: Path | str | None = None,
) -> int:
    """Index uuids the committed job wrote against its observation. ``INSERT OR IGNORE``.

    Not needed for privacy (the source subject already covers the episode's text); it lets an
    erase of a written node reach the observation. Returns the rows asked for.
    """
    warn_if_on_event_loop("graphiti_observation_store.add_subjects")
    rows = [(namespace, str(u), digest, role) for u in dict.fromkeys(subject_uuids) if u]
    if not rows:
        return 0
    conn = _connect(db_path)
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO graphiti_replay_subjects "
            "(namespace, subject_uuid, observation_sha256, role) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        return len(rows)
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def read(
    namespace: str,
    twin_uuid: str | None,
    digest: str,
    *,
    db_path: Path | str | None = None,
) -> bytes | None:
    """The canonical JSON bytes of an observation, or None.

    None when the row is missing, its payload is NULL (purged), it belongs to another namespace
    or another twin, it exceeds the decompression cap, or its bytes do not hash to ``digest``.
    """
    warn_if_on_event_loop("graphiti_observation_store.read")
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT payload, twin_uuid FROM graphiti_observations "
            "WHERE observation_sha256 = ? AND namespace = ?",
            (digest, namespace),
        ).fetchone()
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    if row[1] is not None and twin_uuid is not None and str(row[1]) != str(twin_uuid):
        return None
    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(bytes(row[0]), MAX_DECOMPRESSED_BYTES + 1)
    except zlib.error:
        logger.warning("observation %s: payload is not valid zlib", digest)
        return None
    if len(data) > MAX_DECOMPRESSED_BYTES or decoder.unconsumed_tail:
        logger.warning("observation %s: payload exceeds the decompression cap", digest)
        return None
    import hashlib

    if hashlib.sha256(data).hexdigest() != digest:
        logger.warning("observation %s: payload does not hash to its digest", digest)
        return None
    return data


# --------------------------------------------------------------------------- delete / sweep


def _delete_rows(conn: sqlite3.Connection, digests: Sequence[str]) -> int:
    removed = 0
    for digest in digests:
        conn.execute("DELETE FROM graphiti_replay_vectors WHERE observation_sha256 = ?", (digest,))
        conn.execute("DELETE FROM graphiti_replay_subjects WHERE observation_sha256 = ?", (digest,))
        removed += conn.execute(
            "DELETE FROM graphiti_observations WHERE observation_sha256 = ?", (digest,)
        ).rowcount
    return removed


def delete(digest: str, *, db_path: Path | str | None = None) -> int:
    """Remove the payload, vector and index rows of one observation."""
    warn_if_on_event_loop("graphiti_observation_store.delete")
    conn = _connect(db_path)
    try:
        removed = _delete_rows(conn, [digest])
        conn.commit()
        return removed
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def drop_purged(
    digests: Iterable[str], *, db_path: Path | str | None = None, conn: sqlite3.Connection | None = None
) -> int:
    """``delete`` for those of ``digests`` whose payload is NULL (purged). Returns rows removed.

    With ``conn`` the caller owns the transaction.
    """
    warn_if_on_event_loop("graphiti_observation_store.drop_purged")
    wanted = [str(d) for d in digests]
    if not wanted:
        return 0
    owns = conn is None
    connection = _connect(db_path) if owns else conn
    try:
        purged = [
            d
            for d in wanted
            if connection.execute(
                "SELECT 1 FROM graphiti_observations "
                "WHERE observation_sha256 = ? AND payload IS NULL",
                (d,),
            ).fetchone()
        ]
        removed = _delete_rows(connection, purged)
        if owns:
            connection.commit()
        return removed
    except BaseException:
        if owns:
            connection.rollback()
        raise
    finally:
        if owns:
            connection.close()


def sweep(
    now: datetime,
    twin_lookup: Callable[[list[str]], Iterable[str]],
    *,
    claim_lease_s: float = DEFAULT_CLAIM_LEASE_S,
    db_path: Path | str | None = None,
) -> int:
    """Delete observations no committed twin names, older than the claim lease, and NULL payloads.

    ``twin_lookup(digests)`` returns the subset of ``digests`` a committed twin names. Rows
    younger than the lease may still be on their way to a commit and are kept.
    """
    warn_if_on_event_loop("graphiti_observation_store.sweep")
    cutoff = now.astimezone(timezone.utc) - timedelta(seconds=claim_lease_s)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT observation_sha256, created_at, payload IS NULL FROM graphiti_observations"
        ).fetchall()
        purged = [str(r[0]) for r in rows if r[2]]
        aged: list[str] = []
        for digest, created_at, _ in rows:
            try:
                created = datetime.fromisoformat(str(created_at))
            except ValueError:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < cutoff:
                aged.append(str(digest))
        named = {str(d) for d in twin_lookup(aged)} if aged else set()
        doomed = sorted(set(purged) | (set(aged) - named))
        removed = _delete_rows(conn, doomed)
        conn.commit()
        return removed
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


# --------------------------------------------------------------------------- erasure support


def purged_digests(conn: sqlite3.Connection, subjects: "object") -> list[str]:
    """Digests of observations the erasure ``subjects`` reach whose payload is already NULL."""
    from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
    from menhir.infrastructure.telemetry.erasure_purge import _present_types, _where_clause_for

    entry = next(
        e for e in CONTENT_COLUMNS if (e.table, e.column) == ("graphiti_observations", "payload")
    )
    clause = _where_clause_for(
        entry.shape, entry.key_columns, subjects, entry, _present_types(conn, subjects)  # type: ignore[arg-type]
    )
    if clause is None:
        return []
    where, params = clause
    return [
        str(r[0])
        for r in conn.execute(
            f"SELECT observation_sha256 FROM graphiti_observations WHERE ({where}) "
            "AND payload IS NULL",
            params,
        )
    ]


def upsert_namespace_floor(conn: sqlite3.Connection, namespace: str, epoch: int) -> None:
    """Raise the namespace's erasure floor to at least ``epoch``. The caller commits."""
    conn.execute(
        "INSERT INTO erasure_namespace_floor (namespace, epoch) VALUES (?, ?) "
        "ON CONFLICT(namespace) DO UPDATE SET epoch = MAX(epoch, excluded.epoch)",
        (namespace, int(epoch)),
    )


def read_readonly(
    namespace: str, twin_uuid: str | None, digest: str, *, db_path: Path | str
) -> tuple[bytes, dict[str, bytes]] | None:
    """``read`` plus the observation's vectors, on a ``mode=ro`` connection that never migrates.

    None when the file, row, payload or any digest check is unavailable.
    """
    path = Path(db_path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT payload, twin_uuid FROM graphiti_observations "
            "WHERE observation_sha256 = ? AND namespace = ?",
            (digest, namespace),
        ).fetchone()
        vec_rows = conn.execute(
            "SELECT input_sha256, vector FROM graphiti_replay_vectors "
            "WHERE observation_sha256 = ? AND vector IS NOT NULL",
            (digest,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None or row[0] is None:
        return None
    if row[1] is not None and twin_uuid is not None and str(row[1]) != str(twin_uuid):
        return None
    import hashlib

    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(bytes(row[0]), MAX_DECOMPRESSED_BYTES + 1)
    except zlib.error:
        return None
    if len(data) > MAX_DECOMPRESSED_BYTES or decoder.unconsumed_tail:
        return None
    if hashlib.sha256(data).hexdigest() != digest:
        return None
    return data, {str(r[0]): bytes(r[1]) for r in vec_rows}


def observation_counts(
    namespaces: Iterable[str], *, db_path: Path | str | None = None
) -> dict[str, tuple[int, int]] | None:
    """``namespace -> (observations, vectors)`` holding a payload or vector. None when unreadable.

    Read-only and never creates the sidecar: a missing file or table reads as None (unknown).
    """
    path = _resolve(db_path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        out: dict[str, tuple[int, int]] = {}
        for ns in namespaces:
            obs = conn.execute(
                "SELECT COUNT(*) FROM graphiti_observations WHERE namespace = ? "
                "AND payload IS NOT NULL",
                (ns,),
            ).fetchone()[0]
            vec = conn.execute(
                "SELECT COUNT(*) FROM graphiti_replay_vectors WHERE namespace = ? "
                "AND vector IS NOT NULL",
                (ns,),
            ).fetchone()[0]
            out[ns] = (int(obs), int(vec))
        return out
    except sqlite3.Error:
        return None
    finally:
        conn.close()


__all__ = [
    "DEFAULT_CLAIM_LEASE_S",
    "MAX_DECOMPRESSED_BYTES",
    "ObservationIncomplete",
    "ObservationTooOld",
    "ObservationSubject",
    "ObservationVector",
    "STAGE_REFUSED",
    "StageRefused",
    "add_subjects",
    "build_observation",
    "delete",
    "drop_purged",
    "observation_counts",
    "purged_digests",
    "read",
    "read_readonly",
    "stage",
    "sweep",
    "upsert_namespace_floor",
]
