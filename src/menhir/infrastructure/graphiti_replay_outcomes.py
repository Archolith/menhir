"""Structural replay outcomes in the telemetry sidecar (#469 4b): ids, a label and a reason code."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from menhir.clock import utc_now_iso
from menhir.infrastructure.telemetry import connect_telemetry_db, default_telemetry_db_path


def _ready(path: Path) -> None:
    from menhir.infrastructure.telemetry.store import McpTelemetryStore

    McpTelemetryStore(db_path=path)._ensure_ready()


def record_outcome(
    *,
    run_id: str,
    namespace: str,
    queue_uuid: str,
    twin_uuid: str | None,
    seq: int | None,
    outcome: str,
    reason: str | None,
    db_path: Path | str | None = None,
) -> None:
    """Upsert one episode's outcome (a resumed run rewrites the same row)."""
    path = Path(db_path) if db_path is not None else default_telemetry_db_path()
    _ready(path)
    now = utc_now_iso()
    conn = connect_telemetry_db(path)
    try:
        conn.execute(
            "INSERT INTO graphiti_replay_outcomes (run_id, namespace, queue_uuid, twin_uuid, seq, "
            "outcome, reason, started_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, queue_uuid) DO UPDATE SET twin_uuid = excluded.twin_uuid, "
            "seq = excluded.seq, outcome = excluded.outcome, reason = excluded.reason, "
            "completed_at = excluded.completed_at",
            (run_id, namespace, queue_uuid, twin_uuid, seq, outcome, reason, now, now),
        )
        conn.commit()
    finally:
        conn.close()


def outcomes(run_id: str, *, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path is not None else default_telemetry_db_path()
    _ready(path)
    conn = connect_telemetry_db(path)
    try:
        cur = conn.execute(
            "SELECT namespace, queue_uuid, twin_uuid, seq, outcome, reason "
            "FROM graphiti_replay_outcomes WHERE run_id = ? ORDER BY namespace, seq, queue_uuid",
            (run_id,),
        )
        names = [c[0] for c in cur.description]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
    finally:
        conn.close()
