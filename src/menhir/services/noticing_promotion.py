"""P2 deterministic notice-to-memory promotion and back-to-normal dated facts.

Promotes only high-signal notices from an explicit P0-approved allowlist into
Menhir's normal ingest path using deterministic templates (no LLM prose
generation), ``store_only=True`` by default, and
``idempotency_key="notice:<notice_id>"`` with a two-step
``PROMOTING -> PROMOTED`` transition so crashes and failed ingests remain
retryable without duplicating episodes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from menhir.domain.noticing import ensure_utc
from menhir.infrastructure.telemetry.helpers import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.noticing_store import initialize_noticing_schema

logger = logging.getLogger(__name__)

#: Default namespace for deployment-wide notices (owner decision 2026-11-22 #6).
DEPLOYMENT_EXPERIENCE_NAMESPACE = "agent-experience"

#: Primary notice kinds eligible for direct promotion.
PROMOTABLE_KINDS: frozenset[str] = frozenset(
    {"novel", "shift_up", "shift_down", "rate_up", "stopped", "repeat"}
)

#: Follow-up kinds promoted only when their parent alarm was already promoted.
FOLLOWUP_KINDS: frozenset[str] = frozenset({"cleared", "adapted"})

#: Ingest statuses that represent an accepted (or idempotently replayed) write.
_ACCEPTED_INGEST_STATUSES: frozenset[str] = frozenset(
    {"queued", "ok", "accepted", "idempotent_replay", "stored", "completed", "pending"}
)
#: Failure/rejection states on replayed or nested ingest payloads.
_FAILED_INGEST_STATUSES: frozenset[str] = frozenset(
    {"failed", "error", "rejected", "dead", "cancelled", "canceled", "dropped"}
)


def _source_from_subject(subject: str) -> str:
    prefix = subject.split("/", 1)[0]
    mapping = {
        "llm": "llm",
        "ingest": "failures",
        "revision": "revisions",
        "tool": "mcp",
        "ci": "ci",
        "test": "tests",
    }
    return mapping.get(prefix, prefix)


def _format_kv(data: dict[str, Any]) -> str:
    return ", ".join(f"{k}={data[k]}" for k in sorted(data))


def _extract_accepted_episode_id(result: Any) -> str | None:
    """Validate an ingest acknowledgment and extract its episode identifier.

    Returns ``None`` on failed/rejected statuses or missing episode IDs so the
    notice stays in ``PROMOTING`` and can be safely retried.
    """
    if isinstance(result, str):
        cleaned = result.strip()
        return cleaned or None
    if not isinstance(result, dict):
        return None
    raw_status = result.get("status")
    if raw_status is not None:
        status_str = str(raw_status).strip().lower()
        if status_str not in _ACCEPTED_INGEST_STATUSES:
            return None
    # Reject idempotent replays of previously failed episodes or payloads carrying an error.
    if bool(result.get("failed")) or bool(result.get("error")):
        return None
    for nested_key in ("processing_state", "episode_status", "task_status", "ingest_status", "replay_status", "state"):
        nested_val = result.get(nested_key)
        if nested_val is not None and str(nested_val).strip().lower() in _FAILED_INGEST_STATUSES:
            return None
    for key in ("episode_id", "episode_uuid", "uuid"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def render_notice_memory_text(
    notice_row: dict[str, Any],
    *,
    parent_notice_id: str | None = None,
) -> str:
    """Render a deterministic, self-contained memory fact for a promoted notice."""
    notice_id = str(notice_row["notice_id"])
    kind = str(notice_row["kind"])
    subject = str(notice_row["subject"])
    signal = str(notice_row["signal"])
    detector = str(notice_row["detector"])
    onset_at = str(notice_row["onset_at"])
    noticed_at = str(notice_row["noticed_at"])
    after_event = notice_row.get("after_event")

    observed = (
        json.loads(notice_row["observed_json"])
        if isinstance(notice_row.get("observed_json"), str)
        else dict(notice_row.get("observed") or {})
    )
    expected = (
        json.loads(notice_row["expected_json"])
        if isinstance(notice_row.get("expected_json"), str)
        else dict(notice_row.get("expected") or {})
    )
    evidence = (
        json.loads(notice_row["evidence_json"])
        if isinstance(notice_row.get("evidence_json"), str)
        else list(notice_row.get("evidence") or [])
    )

    obs_str = _format_kv(observed)
    exp_str = _format_kv(expected)
    tables = sorted({str(ref[0]) for ref in evidence if len(ref) >= 1})
    ev_summary = f"{', '.join(tables)} ({len(evidence)} rows)" if evidence else "none"
    parent_ref = f"alarm notice_id={parent_notice_id}, onset {onset_at}" if parent_notice_id else f"alarm onset {onset_at}"

    if kind == "cleared":
        return (
            f"On {noticed_at}, {subject} {signal} ({detector}) returned to normal "
            f"({parent_ref}): observed {obs_str} vs expected {exp_str}. "
            f"Evidence: {ev_summary}. [notice_id={notice_id}]"
        )
    if kind == "adapted":
        return (
            f"On {noticed_at}, {subject} {signal} ({detector}) has stayed shifted and adapted to a new normal "
            f"({parent_ref}): observed {obs_str}, prior expected {exp_str}. "
            f"Evidence: {ev_summary}. [notice_id={notice_id}]"
        )

    parts = [
        (
            f"On {onset_at}, noticing ({detector}/{kind}) observed {subject} {signal}: "
            f"{obs_str} vs expected {exp_str}."
        )
    ]
    if after_event:
        parts.append(f"Occurred after {after_event}.")
    parts.append(f"Evidence: {ev_summary}. [notice_id={notice_id}]")
    return " ".join(parts)


def resolve_promotion_namespace(
    notice_row: dict[str, Any],
    *,
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
) -> str:
    """Determine the target memory namespace without ever crossing tenant boundaries.

    - A real row namespace (anything other than ``_deployment``) stays in that namespace.
    - ``_deployment`` notices go to ``agent-experience`` unless every evidence row resolves
      to the exact same single namespace via ``episode_namespace_lookup``.
    """
    ns = str(notice_row.get("namespace") or "_deployment").strip()
    if ns and ns != "_deployment":
        return ns

    if episode_namespace_lookup is not None:
        evidence = (
            json.loads(notice_row["evidence_json"])
            if isinstance(notice_row.get("evidence_json"), str)
            else list(notice_row.get("evidence") or [])
        )
        if evidence:
            resolved: set[str] = set()
            all_resolved = True
            for ref in evidence:
                if len(ref) < 2:
                    all_resolved = False
                    break
                found = episode_namespace_lookup(str(ref[0]), str(ref[1]))
                if not found:
                    all_resolved = False
                    break
                resolved.add(found)
            if all_resolved and len(resolved) == 1:
                return next(iter(resolved))

    return DEPLOYMENT_EXPERIENCE_NAMESPACE


def _find_promoted_parent_alarm(
    conn: sqlite3.Connection, notice_row: dict[str, Any]
) -> dict[str, Any] | None:
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        """
        SELECT notice_id, onset_at, promoted_episode_uuid
        FROM noticing_notices
        WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
          AND onset_at = ? AND state = 'PROMOTED' AND kind NOT IN ('cleared', 'adapted')
        ORDER BY noticed_at ASC
        LIMIT 1
        """,
        (
            notice_row["namespace"],
            notice_row["subject"],
            notice_row["signal"],
            notice_row["detector"],
            notice_row["onset_at"],
        ),
    ).fetchone()
    return dict(row) if row is not None else None


def _has_pending_parent_alarm(
    conn: sqlite3.Connection, notice_row: dict[str, Any]
) -> bool:
    """Return True if a parent alarm for this follow-up is still OPEN or PROMOTING."""
    row = conn.execute(
        """
        SELECT 1
        FROM noticing_notices
        WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
          AND onset_at = ? AND state IN ('OPEN', 'PROMOTING')
          AND kind NOT IN ('cleared', 'adapted')
        LIMIT 1
        """,
        (
            notice_row["namespace"],
            notice_row["subject"],
            notice_row["signal"],
            notice_row["detector"],
            notice_row["onset_at"],
        ),
    ).fetchone()
    return row is not None


def promote_open_notices(
    conn: sqlite3.Connection,
    *,
    ingest_fn: Callable[..., dict[str, Any] | str],
    allowed_sources: Iterable[str],
    allowed_detectors: Iterable[str],
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
    store_only: bool = True,
    now: datetime | None = None,
) -> dict[str, int]:
    """Promote eligible ``OPEN`` / ``PROMOTING`` notices into Menhir memories.

    Fails closed when either ``allowed_sources`` or ``allowed_detectors`` is
    empty (no notice promotes without an explicit P0-approved allowlist).
    Failed or unacknowledged ingests remain ``PROMOTING`` for safe retry.
    """
    src_allow = {s.strip().lower() for s in allowed_sources if str(s).strip()}
    det_allow = {d.strip().lower() for d in allowed_detectors if str(d).strip()}
    if not src_allow or not det_allow:
        return {"promoted": 0, "skipped": 0, "failed": 0}

    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)

    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM noticing_notices
        WHERE state IN ('OPEN', 'PROMOTING')
        ORDER BY noticed_at ASC, notice_id ASC
        """
    ).fetchall()

    promoted = 0
    skipped = 0
    failed = 0
    for row in rows:
        item = dict(row)
        notice_id = str(item["notice_id"])
        kind = str(item["kind"])
        detector = str(item["detector"]).lower()
        source = _source_from_subject(str(item["subject"]))

        if source not in src_allow or detector not in det_allow:
            conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
            conn.commit()
            skipped += 1
            continue

        parent_notice_id: str | None = None
        if kind in FOLLOWUP_KINDS:
            parent = _find_promoted_parent_alarm(conn, item)
            if parent is None:
                if _has_pending_parent_alarm(conn, item):
                    # Parent alarm is still OPEN/PROMOTING (e.g. awaiting retry): keep follow-up
                    # OPEN instead of permanently skipping it.
                    continue
                conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
                conn.commit()
                skipped += 1
                continue
            parent_notice_id = str(parent["notice_id"])
        elif kind not in PROMOTABLE_KINDS:
            conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
            conn.commit()
            skipped += 1
            continue

        # Two-step crash-safe promotion: mark PROMOTING before invoking ingest.
        conn.execute("UPDATE noticing_notices SET state = 'PROMOTING' WHERE notice_id = ?", (notice_id,))
        conn.commit()

        target_ns = resolve_promotion_namespace(item, episode_namespace_lookup=episode_namespace_lookup)
        text = render_notice_memory_text(item, parent_notice_id=parent_notice_id)
        try:
            result = ingest_fn(
                text=text,
                namespace=target_ns,
                occurred_at=str(item["onset_at"]),
                role="system",
                store_only=store_only,
                idempotency_key=f"notice:{notice_id}",
            )
        except Exception:
            logger.warning("noticing promotion failed for notice_id=%s", notice_id, exc_info=True)
            failed += 1
            continue

        ep_id = _extract_accepted_episode_id(result)
        if ep_id is None:
            # Leave state='PROMOTING' so the notice is safely retried on the next pass.
            failed += 1
            continue

        conn.execute(
            """
            UPDATE noticing_notices
            SET state = 'PROMOTED', promoted_episode_uuid = ?, promoted_at = ?
            WHERE notice_id = ?
            """,
            (ep_id, ref_now.isoformat(), notice_id),
        )
        conn.commit()
        promoted += 1

    return {"promoted": promoted, "skipped": skipped, "failed": failed}


async def promote_open_notices_async(
    db_path: Path | None = None,
    *,
    queue_episode: Callable[..., Awaitable[dict[str, Any]]],
    allowed_sources: Iterable[str],
    allowed_detectors: Iterable[str],
    user_id: str = "menhir-noticing",
    session_id: str = "noticing-promotion",
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
    store_only: bool = True,
    now: datetime | None = None,
) -> dict[str, int]:
    """Async runtime entry point wired to ``backend.queue_episode`` with caller identity."""
    src_allow = {s.strip().lower() for s in allowed_sources if str(s).strip()}
    det_allow = {d.strip().lower() for d in allowed_detectors if str(d).strip()}
    if not src_allow or not det_allow:
        return {"promoted": 0, "skipped": 0, "failed": 0}

    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)

    promoted = 0
    skipped = 0
    failed = 0
    with contextlib.closing(connect_telemetry_db(target_db)) as conn:
        initialize_noticing_schema(conn)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM noticing_notices
            WHERE state IN ('OPEN', 'PROMOTING')
            ORDER BY noticed_at ASC, notice_id ASC
            """
        ).fetchall()

        for row in rows:
            item = dict(row)
            notice_id = str(item["notice_id"])
            kind = str(item["kind"])
            detector = str(item["detector"]).lower()
            source = _source_from_subject(str(item["subject"]))

            if source not in src_allow or detector not in det_allow:
                conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
                conn.commit()
                skipped += 1
                continue

            parent_notice_id: str | None = None
            if kind in FOLLOWUP_KINDS:
                parent = _find_promoted_parent_alarm(conn, item)
                if parent is None:
                    if _has_pending_parent_alarm(conn, item):
                        continue
                    conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
                    conn.commit()
                    skipped += 1
                    continue
                parent_notice_id = str(parent["notice_id"])
            elif kind not in PROMOTABLE_KINDS:
                conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
                conn.commit()
                skipped += 1
                continue

            conn.execute("UPDATE noticing_notices SET state = 'PROMOTING' WHERE notice_id = ?", (notice_id,))
            conn.commit()

            target_ns = resolve_promotion_namespace(item, episode_namespace_lookup=episode_namespace_lookup)
            text = render_notice_memory_text(item, parent_notice_id=parent_notice_id)
            try:
                result = await queue_episode(
                    text,
                    user_id=user_id,
                    session_id=session_id,
                    source="noticing",
                    namespace=target_ns,
                    occurred_at=str(item["onset_at"]),
                    role="system",
                    idempotency_key=f"notice:{notice_id}",
                    store_only=store_only,
                )
            except Exception:
                logger.warning("noticing async promotion failed for notice_id=%s", notice_id, exc_info=True)
                failed += 1
                continue

            ep_id = _extract_accepted_episode_id(result)
            if ep_id is None:
                failed += 1
                continue

            conn.execute(
                """
                UPDATE noticing_notices
                SET state = 'PROMOTED', promoted_episode_uuid = ?, promoted_at = ?
                WHERE notice_id = ?
                """,
                (ep_id, ref_now.isoformat(), notice_id),
            )
            conn.commit()
            promoted += 1

    return {"promoted": promoted, "skipped": skipped, "failed": failed}
