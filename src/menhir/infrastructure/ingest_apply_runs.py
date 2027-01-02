"""Journal for ``menhir ingest-apply`` runs (ADR 0011 phase 4).

One row per approved manifest. The row holds the approved target uuids, so a resumed run works
from exactly what was approved, never from a fresh listing. A run is owned through a token
lease: every update is conditioned on the token and an unexpired lease, so an owner whose lease
lapsed cannot advance the run after another owner took it. Embed calls are counted BEFORE each
call, so a crash can never let the recorded total understate what was spent.

States: APPLYING -> APPLIED (a recount proved no target still needs work) or INCOMPLETE
(resumable). Structural columns only: ids, digests, a model name, counts and timestamps.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from menhir.infrastructure.telemetry import connect_telemetry_db, default_telemetry_db_path

RUN_STATES = frozenset({"APPLYING", "APPLIED", "INCOMPLETE"})
_COUNTERS = frozenset({"written", "refused", "empty", "failed"})


class IngestApplyRunError(RuntimeError):
    """A resume that does not match the approved run, or a run held by another owner."""


class LeaseLost(IngestApplyRunError):
    """This owner no longer holds the run; stop before doing anything else."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    # Fixed width, so stored timestamps compare correctly as strings.
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass
class IngestApplyRunStore:
    db_path: Path = field(default_factory=default_telemetry_db_path)
    lease_ttl_s: float = 300.0
    _initialized: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _ensure_ready(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with connect_telemetry_db(self.db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ingest_apply_runs (
                        manifest_sha256   TEXT PRIMARY KEY,
                        snapshot_sha256   TEXT NOT NULL,
                        stage             TEXT NOT NULL,
                        model             TEXT NOT NULL,
                        targets_json      TEXT NOT NULL,
                        state             TEXT NOT NULL,
                        owner_token       TEXT,
                        lease_expires_at  TEXT,
                        embed_calls       INTEGER NOT NULL DEFAULT 0,
                        written           INTEGER NOT NULL DEFAULT 0,
                        refused           INTEGER NOT NULL DEFAULT 0,
                        empty             INTEGER NOT NULL DEFAULT 0,
                        failed            INTEGER NOT NULL DEFAULT 0,
                        created_at        TEXT NOT NULL,
                        updated_at        TEXT NOT NULL,
                        completed_at      TEXT,
                        receipts_produced INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(ingest_apply_runs)")
                }
                if "receipts_produced" not in columns:  # journals created before the column
                    conn.execute(
                        "ALTER TABLE ingest_apply_runs "
                        "ADD COLUMN receipts_produced INTEGER NOT NULL DEFAULT 0"
                    )
                conn.commit()
            self._initialized = True

    def get(self, manifest_sha256: str) -> dict[str, Any] | None:
        self._ensure_ready()
        with connect_telemetry_db(self.db_path) as conn:
            conn.row_factory = _dict_row
            row = conn.execute(
                "SELECT * FROM ingest_apply_runs WHERE manifest_sha256 = ?", (manifest_sha256,)
            ).fetchone()
        if row is not None:
            row["targets"] = json.loads(row.pop("targets_json"))
        return row

    def begin(
        self,
        *,
        manifest_sha256: str,
        snapshot_sha256: str,
        stage: str,
        model: str,
        targets: list[str],
        owner_token: str,
        resume_only: bool = False,
    ) -> dict[str, Any]:
        """Claim a matching run, or create one when the caller permits a fresh apply."""
        self._ensure_ready()
        now = _now()
        expires = _iso(now + timedelta(seconds=self.lease_ttl_s))
        with connect_telemetry_db(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.row_factory = _dict_row
            existing = conn.execute(
                "SELECT * FROM ingest_apply_runs WHERE manifest_sha256 = ?", (manifest_sha256,)
            ).fetchone()
            if existing is None:
                if resume_only:
                    raise IngestApplyRunError(
                        "the target is not empty and the journal has no matching run to resume"
                    )
                conn.execute(
                    """
                    INSERT INTO ingest_apply_runs (
                        manifest_sha256, snapshot_sha256, stage, model, targets_json, state,
                        owner_token, lease_expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'APPLYING', ?, ?, ?, ?)
                    """,
                    (
                        manifest_sha256, snapshot_sha256, stage, model,
                        json.dumps(sorted(targets)), owner_token, expires, _iso(now), _iso(now),
                    ),
                )
                conn.commit()
                return self.get(manifest_sha256) or {}
            mismatch = [
                label
                for label, column, value in (
                    ("snapshot identity or scope", "snapshot_sha256", snapshot_sha256),
                    ("stage", "stage", stage),
                    ("embedder model", "model", model),
                )
                if existing[column] != value
            ]
            if mismatch:
                conn.rollback()
                raise IngestApplyRunError(
                    f"run {manifest_sha256[:12]} was approved with a different "
                    f"{', '.join(mismatch)}; resume refused"
                )
            if existing["state"] == "APPLIED":
                conn.rollback()
                return self.get(manifest_sha256) or {}
            held = (
                existing["owner_token"] not in (None, owner_token)
                and existing["lease_expires_at"] is not None
                and existing["lease_expires_at"] > _iso(now)
            )
            if held:
                conn.rollback()
                raise IngestApplyRunError(
                    f"run {manifest_sha256[:12]} is held by another owner until "
                    f"{existing['lease_expires_at']}"
                )
            conn.execute(
                """
                UPDATE ingest_apply_runs
                SET owner_token = ?, lease_expires_at = ?, state = 'APPLYING', updated_at = ?
                WHERE manifest_sha256 = ?
                """,
                (owner_token, expires, _iso(now), manifest_sha256),
            )
            conn.commit()
        return self.get(manifest_sha256) or {}

    def heartbeat(self, manifest_sha256: str, owner_token: str) -> None:
        """Renew the lease during work that counts nothing (listing, recounts); LeaseLost if lost."""
        self._update(manifest_sha256, owner_token, "embed_calls = embed_calls")

    def mark_receipts_produced(self, manifest_sha256: str, owner_token: str) -> None:
        """Record that the run's work receipts exist, so a resume can tell if they vanished."""
        self._update(manifest_sha256, owner_token, "receipts_produced = 1")

    def record_call(self, manifest_sha256: str, owner_token: str) -> None:
        """Count one embed call before it is made, renewing the lease; LeaseLost otherwise."""
        self.record_calls(manifest_sha256, owner_token, 1)

    def record_calls(self, manifest_sha256: str, owner_token: str, count: int) -> None:
        """Count ``count`` embed inputs before the request that sends them; LeaseLost otherwise."""
        if count < 1:
            raise ValueError("count must be positive")
        self._update(
            manifest_sha256, owner_token, "embed_calls = embed_calls + ?", (int(count),)
        )

    def refund_calls(self, manifest_sha256: str, owner_token: str, count: int) -> None:
        """Take back ``count`` embed inputs whose request an erase refused."""
        if count < 1:
            raise ValueError("count must be positive")
        self._update(
            manifest_sha256, owner_token, "embed_calls = embed_calls - ?", (int(count),)
        )

    def record_outcome(self, manifest_sha256: str, owner_token: str, outcome: str) -> None:
        if outcome not in _COUNTERS:
            raise ValueError(f"unknown outcome {outcome!r}")
        self._update(manifest_sha256, owner_token, f"{outcome} = {outcome} + 1")

    def record_batch(
        self, manifest_sha256: str, owner_token: str, *, calls: int, **outcomes: int
    ) -> None:
        """Add one pass's counts at once, renewing the lease; LeaseLost otherwise.

        The projections stage records after each pass: a rebuild calls no model, so there is
        no spend to count ahead of the call.
        """
        unknown = set(outcomes) - _COUNTERS
        if unknown:
            raise ValueError(f"unknown outcome {sorted(unknown)!r}")
        names = ["embed_calls", *sorted(outcomes)]
        values = (int(calls), *(int(outcomes[n]) for n in sorted(outcomes)))
        self._update(
            manifest_sha256,
            owner_token,
            ", ".join(f"{n} = {n} + ?" for n in names),
            values,
        )

    def finish(self, manifest_sha256: str, owner_token: str, *, complete: bool) -> None:
        state = "APPLIED" if complete else "INCOMPLETE"
        now = _iso(_now())
        self._update(
            manifest_sha256,
            owner_token,
            "state = ?, owner_token = NULL, lease_expires_at = NULL, completed_at = ?",
            (state, now if complete else None),
            renew=False,
        )

    def _update(
        self,
        manifest_sha256: str,
        owner_token: str,
        assignments: str,
        values: tuple[Any, ...] = (),
        *,
        renew: bool = True,
    ) -> None:
        self._ensure_ready()
        now = _now()
        lease = ", lease_expires_at = ?" if renew else ""
        lease_value = (_iso(now + timedelta(seconds=self.lease_ttl_s)),) if renew else ()
        with connect_telemetry_db(self.db_path) as conn:
            cursor = conn.execute(
                f"""
                UPDATE ingest_apply_runs
                SET {assignments}{lease}, updated_at = ?
                WHERE manifest_sha256 = ? AND owner_token = ? AND lease_expires_at > ?
                  AND state = 'APPLYING'
                """,
                (*values, *lease_value, _iso(now), manifest_sha256, owner_token, _iso(now)),
            )
            conn.commit()
        if cursor.rowcount != 1:
            raise LeaseLost(f"run {manifest_sha256[:12]} is no longer held by this owner")


def _dict_row(cursor: Any, row: tuple[Any, ...]) -> dict[str, Any]:
    return {column[0]: value for column, value in zip(cursor.description, row)}
