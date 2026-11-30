"""P2 deterministic notice-to-memory promotion and back-to-normal dated facts.

Promotes only high-signal notices from an explicit P0-approved allowlist into
Menhir's normal ingest path using deterministic templates (no LLM prose
generation), ``store_only=True`` by default, and
``idempotency_key="notice:<notice_id>"``.

State machine (every transition is a compare-and-set on the current state)::

    OPEN       -> PROMOTING  (CAS ``state='OPEN' AND fold_version=?``; stores promotion_namespace)
    PROMOTING  -> PROMOTED   (CAS ``state='PROMOTING'``; ingest accepted with an episode uuid)
    OPEN/PROMOTING -> SKIPPED (kind is not promotable, or a follow-up whose alarm never promoted)
    OPEN/PROMOTING -> FAILED  (terminal; ``promotion_error_code`` holds an identifier-shaped code)

A PROMOTING retry reuses the stored ``promotion_namespace`` so the namespace-scoped
ingest key can never produce a second episode. A PROMOTED notice is never moved.
Ingest results of ``queued``/``accepted``/``pending`` with an episode uuid count as
PROMOTED because the idempotency key guarantees a single episode; a later
processing failure is visible on the episode itself and is not re-checked here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.ingest import IdempotencyKeyConflict
from menhir.domain.noticing import ensure_utc, parse_timestamp
from menhir.domain.secret_scrub import SecretRefused
from menhir.infrastructure.neo4j import SagaOwnershipRevoked
from menhir.infrastructure.telemetry.helpers import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.noticing_store import (
    CURRENT_FOLD_VERSION,
    initialize_noticing_schema,
    validate_episode_uuid,
    validate_notice_state,
    validate_promoted_at,
    validate_promotion_error_code,
    validate_promotion_namespace,
)

logger = logging.getLogger(__name__)

#: Default namespace for deployment-wide notices (owner decision 2026-11-22 #6).
DEPLOYMENT_EXPERIENCE_NAMESPACE = "agent-experience"

#: Ingest attempts (unacknowledged, failed or transient-error) before a notice becomes FAILED.
MAX_PROMOTION_ATTEMPTS = 5
#: ...and only once the notice is at least this old, so an outage cannot exhaust it.
MIN_PROMOTION_RETRY_AGE = timedelta(hours=24)

#: Constant ``source`` passed to ingest by both variants so the request digest is stable.
PROMOTION_INGEST_SOURCE = "noticing"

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
_NESTED_STATE_KEYS: tuple[str, ...] = (
    "processing_state",
    "episode_status",
    "task_status",
    "ingest_status",
    "replay_status",
    "state",
)

#: Subject prefix (as written by the adapters) -> documented source name.
_SOURCE_BY_PREFIX: dict[str, str] = {
    "llm": "llm",
    "ingest": "failures",
    "revision": "revisions",
    "tool": "mcp",
    "ci": "ci",
    "test": "tests",
}
#: Natural aliases accepted in an allowlist, mapped both directions.
_SOURCE_ALIASES: dict[str, frozenset[str]] = {
    "ingest": frozenset({"failures"}),
    "failures": frozenset({"ingest"}),
    "revision": frozenset({"revisions"}),
    "revisions": frozenset({"revision"}),
    "tool": frozenset({"mcp"}),
    "mcp": frozenset({"tool"}),
    "test": frozenset({"tests"}),
    "tests": frozenset({"test"}),
}


def _source_from_subject(subject: str) -> str:
    prefix = subject.split("/", 1)[0]
    return _SOURCE_BY_PREFIX.get(prefix, prefix)


def _expand_source_allowlist(allowed_sources: Iterable[str]) -> set[str]:
    expanded: set[str] = set()
    for raw in allowed_sources:
        name = str(raw).strip().lower()
        if not name:
            continue
        expanded.add(name)
        expanded.update(_SOURCE_ALIASES.get(name, ()))
    return expanded


def _source_allowed(subject: str, src_allow: set[str]) -> bool:
    prefix = subject.split("/", 1)[0].lower()
    return prefix in src_allow or _source_from_subject(subject).lower() in src_allow


def _format_kv(data: dict[str, Any]) -> str:
    return ", ".join(f"{k}={data[k]}" for k in sorted(data))


def _extract_accepted_episode_id(result: Any) -> str | None:
    """Validate an ingest acknowledgment and extract its episode identifier.

    Returns ``None`` on failed/rejected statuses or missing episode IDs.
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
    for nested_key in _NESTED_STATE_KEYS:
        nested_val = result.get(nested_key)
        if nested_val is not None and str(nested_val).strip().lower() in _FAILED_INGEST_STATUSES:
            return None
    for key in ("episode_id", "episode_uuid", "uuid"):
        val = result.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _replayed_episode_failed(result: Any) -> bool:
    """True when an idempotent replay reports the original episode as failed."""
    if not isinstance(result, dict):
        return False
    for nested_key in _NESTED_STATE_KEYS:
        nested_val = result.get(nested_key)
        if nested_val is not None and str(nested_val).strip().lower() in _FAILED_INGEST_STATUSES:
            return True
    return False


def _outcome_from_result(result: Any) -> tuple[str, str | None]:
    """Classify an ingest result as ``("promoted", uuid)``, ``("failed", code)`` or ``("retry", None)``."""
    if _replayed_episode_failed(result):
        return ("failed", "replay_failed")
    ep_id = _extract_accepted_episode_id(result)
    if ep_id is None:
        return ("retry", None)
    return ("promoted", ep_id)


def _outcome_from_exception(exc: BaseException) -> tuple[str, str | None]:
    if isinstance(exc, IdempotencyKeyConflict):
        return ("failed", "idempotency_conflict")
    if isinstance(exc, SecretRefused):
        return ("failed", "secret_refused")
    if isinstance(exc, (ValueError, TypeError)):
        # Validation errors are deterministic for this payload; a retry cannot succeed.
        return ("failed", "ingest_invalid")
    # Transient ingest errors stay PROMOTING: the stored namespace and idempotency key
    # make the retry land on the same single episode.
    return ("retry", None)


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

    The notice's raw stored namespace is used verbatim (no normalization). A ``_deployment``
    notice goes to ``agent-experience`` unless every evidence row resolves to the same single
    namespace through ``episode_namespace_lookup`` (plan P2 namespace rule).
    """
    ns = str(notice_row.get("namespace") or "_deployment").strip()
    if ns and ns != "_deployment":
        return ns
    if episode_namespace_lookup is not None:
        raw_ev = notice_row.get("evidence_json")
        evidence = json.loads(raw_ev) if isinstance(raw_ev, str) else list(notice_row.get("evidence") or [])
        resolved: set[str] = set()
        for ref in evidence:
            found = episode_namespace_lookup(str(ref[0]), str(ref[1])) if len(ref) >= 2 else None
            if not found:
                resolved = set()
                break
            resolved.add(found)
        if len(resolved) == 1:
            return next(iter(resolved))
    return DEPLOYMENT_EXPERIENCE_NAMESPACE


def _load_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM noticing_notices
        WHERE state IN ('OPEN', 'PROMOTING') AND fold_version = ?
        ORDER BY noticed_at ASC, notice_id ASC
        """,
        (CURRENT_FOLD_VERSION,),
    ).fetchall()
    return [dict(row) for row in rows]


def _find_parent_alarm(conn: sqlite3.Connection, notice_row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return ``(status, parent)`` where status is promoted/failed/pending/none."""
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT notice_id, state, promotion_namespace
        FROM noticing_notices
        WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
          AND onset_at = ? AND fold_version = ? AND kind NOT IN ('cleared', 'adapted')
        ORDER BY noticed_at ASC, notice_id ASC
        """,
        (
            notice_row["namespace"],
            notice_row["subject"],
            notice_row["signal"],
            notice_row["detector"],
            notice_row["onset_at"],
            CURRENT_FOLD_VERSION,
        ),
    ).fetchall()
    parents = [dict(r) for r in rows]
    for parent in parents:
        if parent["state"] == "PROMOTED":
            return ("promoted", parent)
    for parent in parents:
        if parent["state"] in ("OPEN", "PROMOTING"):
            return ("pending", parent)
    for parent in parents:
        if parent["state"] == "FAILED":
            return ("failed", parent)
    return ("none", None)


def _set_terminal(conn: sqlite3.Connection, notice_id: str, state: str, code: str | None = None) -> bool:
    """Move an OPEN/PROMOTING notice to SKIPPED or FAILED; never touches PROMOTED."""
    # NON_CONTENT columns (erasure inventory): only identifier-shaped values may land here.
    validate_notice_state(state)
    validate_promotion_error_code(code)
    cur = conn.execute(
        """
        UPDATE noticing_notices
        SET state = ?, promotion_error_code = ?
        WHERE notice_id = ? AND state IN ('OPEN', 'PROMOTING')
        """,
        (state, code, notice_id),
    )
    conn.commit()
    return cur.rowcount == 1


def _prepare_notice(
    conn: sqlite3.Connection,
    item: dict[str, Any],
    *,
    src_allow: set[str],
    det_allow: set[str],
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
) -> dict[str, Any]:
    """Decide what to do with one candidate. Returns ``{"action": ..., ...}``.

    Actions: ``ingest`` (with ``text`` and ``namespace``), ``skipped``, ``failed``,
    ``deferred`` (left unchanged), ``noop`` (lost a compare-and-set race).
    """
    notice_id = str(item["notice_id"])
    kind = str(item["kind"])
    detector = str(item["detector"]).lower()

    # Allowlist misses stay in place so a later allowlist change can still promote them.
    if not _source_allowed(str(item["subject"]), src_allow) or detector not in det_allow:
        return {"action": "skipped_allowlist"}

    if kind not in FOLLOWUP_KINDS and kind not in PROMOTABLE_KINDS:
        _set_terminal(conn, notice_id, "SKIPPED")
        return {"action": "skipped"}

    parent_notice_id: str | None = None
    parent_namespace: str | None = None
    if kind in FOLLOWUP_KINDS:
        status, parent = _find_parent_alarm(conn, item)
        if status == "pending":
            return {"action": "deferred"}
        if status == "none":
            _set_terminal(conn, notice_id, "SKIPPED")
            return {"action": "skipped"}
        if status == "failed":
            _set_terminal(conn, notice_id, "FAILED", "parent_failed")
            return {"action": "failed"}
        assert parent is not None
        parent_notice_id = str(parent["notice_id"])
        parent_namespace = parent.get("promotion_namespace")
        if not parent_namespace:
            _set_terminal(conn, notice_id, "FAILED", "parent_namespace_missing")
            return {"action": "failed"}

    try:
        stored_ns = item.get("promotion_namespace")
        if item["state"] == "PROMOTING" and stored_ns:
            target_ns = str(stored_ns)
        elif parent_namespace:
            target_ns = str(parent_namespace)
        else:
            target_ns = resolve_promotion_namespace(
                item, episode_namespace_lookup=episode_namespace_lookup
            )
        text = render_notice_memory_text(item, parent_notice_id=parent_notice_id)
    except SagaOwnershipRevoked:
        raise
    except Exception:
        logger.warning("noticing promotion render failed for notice_id=%s", notice_id, exc_info=True)
        _set_terminal(conn, notice_id, "FAILED", "render_failed")
        return {"action": "failed"}

    try:
        validate_promotion_namespace(target_ns)
    except ValueError:
        _set_terminal(conn, notice_id, "FAILED", "namespace_invalid")
        return {"action": "failed"}

    if item["state"] == "OPEN":
        cur = conn.execute(
            """
            UPDATE noticing_notices
            SET state = 'PROMOTING', promotion_namespace = ?
            WHERE notice_id = ? AND state = 'OPEN' AND fold_version = ?
            """,
            (target_ns, notice_id, CURRENT_FOLD_VERSION),
        )
        conn.commit()
        if cur.rowcount != 1:
            return {"action": "noop"}
    elif not stored_ns:
        # Legacy PROMOTING row without a stored namespace: persist it before ingesting.
        cur = conn.execute(
            """
            UPDATE noticing_notices
            SET promotion_namespace = ?
            WHERE notice_id = ? AND state = 'PROMOTING' AND promotion_namespace IS NULL
            """,
            (target_ns, notice_id),
        )
        conn.commit()
        if cur.rowcount != 1:
            return {"action": "noop"}

    return {"action": "ingest", "text": text, "namespace": target_ns}


def _finish_notice(
    conn: sqlite3.Connection,
    notice_id: str,
    outcome: tuple[str, str | None],
    ref_now: datetime,
) -> str:
    """Apply an ingest outcome with compare-and-set guards. Returns a counter key."""
    kind, value = outcome
    if kind == "promoted":
        promoted_at = ensure_utc(ref_now).isoformat()
        try:
            validate_episode_uuid(value)
            validate_promoted_at(promoted_at)
        except ValueError:
            # The ack is not identifier-shaped; never store it. FAILED (not retry) because the
            # same ack would come back on every idempotent replay.
            _set_terminal(conn, notice_id, "FAILED", "ack_invalid")
            return "failed"
        cur = conn.execute(
            """
            UPDATE noticing_notices
            SET state = 'PROMOTED', promoted_episode_uuid = ?, promoted_at = ?
            WHERE notice_id = ? AND state = 'PROMOTING'
            """,
            (value, promoted_at, notice_id),
        )
        conn.commit()
        return "promoted" if cur.rowcount == 1 else "noop"
    if kind == "failed":
        _set_terminal(conn, notice_id, "FAILED", value)
        return "failed"
    # Unacknowledged or failed ingest: the in-process intake returns status=failed for transient
    # errors too, so retry, but only MAX_PROMOTION_ATTEMPTS times; an endless PROMOTING row
    # would also defer its follow-ups forever (N3, round-2 R2).
    cur = conn.execute(
        """
        UPDATE noticing_notices
        SET promotion_attempts = promotion_attempts + 1
        WHERE notice_id = ? AND state = 'PROMOTING'
        """,
        (notice_id,),
    )
    conn.commit()
    if cur.rowcount != 1:
        return "noop"
    row = conn.execute(
        "SELECT promotion_attempts, noticed_at FROM noticing_notices WHERE notice_id = ?", (notice_id,)
    ).fetchone()
    # Count AND age: passes run every 15 minutes, so a count alone turns a ~1h outage into
    # permanent loss (round-3 R3-2).
    if (
        row is not None
        and int(row[0]) >= MAX_PROMOTION_ATTEMPTS
        and ensure_utc(ref_now) - ensure_utc(parse_timestamp(str(row[1]))) >= MIN_PROMOTION_RETRY_AGE
    ):
        _set_terminal(conn, notice_id, "FAILED", "retry_exhausted")
    return "failed"


def _tally(counts: dict[str, int], key: str) -> None:
    if key in counts:
        counts[key] += 1
    elif key in ("skipped_allowlist", "skipped"):
        counts["skipped"] += 1


def promote_open_notices(
    conn: sqlite3.Connection,
    *,
    ingest_fn: Callable[..., dict[str, Any] | str],
    allowed_sources: Iterable[str],
    allowed_detectors: Iterable[str],
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
    store_only: bool = True,
    now: datetime | None = None,
    require_lease: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Promote eligible ``OPEN`` / ``PROMOTING`` notices into Menhir memories.

    Fails closed when either ``allowed_sources`` or ``allowed_detectors`` is
    empty (no notice promotes without an explicit P0-approved allowlist).
    Unacknowledged ingests remain ``PROMOTING`` for safe retry; terminal
    failures become ``FAILED`` with an identifier-shaped ``promotion_error_code``.
    """
    src_allow = _expand_source_allowlist(allowed_sources)
    det_allow = {d.strip().lower() for d in allowed_detectors if str(d).strip()}
    if not src_allow or not det_allow:
        return {"promoted": 0, "skipped": 0, "failed": 0}

    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
    counts = {"promoted": 0, "skipped": 0, "failed": 0}

    for item in _load_candidates(conn):
        # Lease loss must abort the pass, never be counted as a per-notice failure (N5).
        if require_lease is not None:
            require_lease()
        notice_id = str(item["notice_id"])
        try:
            plan = _prepare_notice(
                conn,
                item,
                src_allow=src_allow,
                det_allow=det_allow,
                episode_namespace_lookup=episode_namespace_lookup,
            )
            if plan["action"] != "ingest":
                _tally(counts, plan["action"])
                continue
            try:
                result = ingest_fn(
                    text=plan["text"],
                    namespace=plan["namespace"],
                    occurred_at=str(item["onset_at"]),
                    role="system",
                    source=PROMOTION_INGEST_SOURCE,
                    store_only=store_only,
                    idempotency_key=f"notice:{notice_id}",
                )
                outcome = _outcome_from_result(result)
            except SagaOwnershipRevoked:
                raise
            except Exception as exc:
                logger.warning("noticing promotion failed for notice_id=%s", notice_id, exc_info=True)
                outcome = _outcome_from_exception(exc)
            _tally(counts, _finish_notice(conn, notice_id, outcome, ref_now))
        except SagaOwnershipRevoked:
            raise
        except Exception:
            logger.warning("noticing promotion errored for notice_id=%s", notice_id, exc_info=True)
            counts["failed"] += 1

    return counts


def _in_db(target_db: Path, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Open a short-lived telemetry connection, run ``fn(conn, ...)``, close it (worker thread)."""
    with contextlib.closing(connect_telemetry_db(target_db)) as conn:
        initialize_noticing_schema(conn)
        return fn(conn, *args, **kwargs)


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
    require_lease: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Async runtime entry point wired to ``backend.queue_episode`` with caller identity.

    All SQLite work runs via ``asyncio.to_thread``; only ``queue_episode`` is awaited on the loop.
    """
    src_allow = _expand_source_allowlist(allowed_sources)
    det_allow = {d.strip().lower() for d in allowed_detectors if str(d).strip()}
    if not src_allow or not det_allow:
        return {"promoted": 0, "skipped": 0, "failed": 0}

    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
    counts = {"promoted": 0, "skipped": 0, "failed": 0}

    candidates = await asyncio.to_thread(_in_db, target_db, _load_candidates)
    for item in candidates:
        # Lease loss must abort the pass, never be counted as a per-notice failure (N5).
        if require_lease is not None:
            require_lease()
        notice_id = str(item["notice_id"])
        try:
            plan = await asyncio.to_thread(
                _in_db,
                target_db,
                _prepare_notice,
                item,
                src_allow=src_allow,
                det_allow=det_allow,
                episode_namespace_lookup=episode_namespace_lookup,
            )
            if plan["action"] != "ingest":
                _tally(counts, plan["action"])
                continue
            try:
                result = await queue_episode(
                    plan["text"],
                    user_id=user_id,
                    session_id=session_id,
                    source=PROMOTION_INGEST_SOURCE,
                    namespace=plan["namespace"],
                    occurred_at=str(item["onset_at"]),
                    role="system",
                    idempotency_key=f"notice:{notice_id}",
                    store_only=store_only,
                )
                outcome = _outcome_from_result(result)
            except SagaOwnershipRevoked:
                raise
            except Exception as exc:
                logger.warning("noticing async promotion failed for notice_id=%s", notice_id, exc_info=True)
                outcome = _outcome_from_exception(exc)
            key = await asyncio.to_thread(_in_db, target_db, _finish_notice, notice_id, outcome, ref_now)
            _tally(counts, key)
        except SagaOwnershipRevoked:
            raise
        except Exception:
            logger.warning("noticing async promotion errored for notice_id=%s", notice_id, exc_info=True)
            counts["failed"] += 1

    return counts
