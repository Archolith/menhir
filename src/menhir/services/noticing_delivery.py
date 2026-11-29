"""Shared P3 contextual alert delivery policy for Menhir commands and prompt hooks.

One relevance, caller-scoping, and per-session deduplication engine serves both:
  1. Menhir command responses (``build_context``, ``recall_context_memories``)
  2. Related-work prompt hooks (``scripts/hooks/menhir_turn_evidence_common.py``)

Invariants:
  - A shared workspace alone is too broad for a subject-specific alert; unrelated
    or unscoped work stays quiet.
  - Deployment-wide (``_deployment``) and other-silo rows are hidden from pinned
    callers.
  - Each active incident is delivered at most once per ``session_id`` across BOTH
    surfaces, resurfacing only on material escalation (>= 2x magnitude) or one
    recovery update (``cleared``) if that session previously saw the alert.
  - Always fail-open: any DB error, lock, or missing table returns ``[]``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from menhir.domain.noticing import ensure_utc
from menhir.infrastructure.telemetry.helpers import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.noticing_store import (
    initialize_noticing_schema,
    validate_ident,
    validate_state_key,
)

logger = logging.getLogger(__name__)

#: Escalation factor required to resurface an already-delivered alert in the same session.
ESCALATION_RATIO = 2.0

_WORD_RE = re.compile(r"[a-z0-9_.#]+")
_CI_CUES = frozenset({"ci", "workflow", "workflows", "actions", "github", "lint", "tests", "test", "pytest"})
_TEST_CUES = frozenset({"test", "tests", "pytest", "suite", "suites", "unit", "offline", "online"})


@dataclass(frozen=True)
class DeliveryContext:
    """Context available at delivery time for relevance matching and scoping."""

    session_id: str
    surface: str  # build_context | recall_context_memories | prompt_hook
    namespace: str = ""
    caller_pinned_namespace: str | None = None
    workspace: str = ""  # Deliberately NOT sufficient alone for subject-specific alerts.
    project: str = ""
    repository: str = ""
    subject: str = ""
    operation: str = ""
    query: str = ""
    file_paths: tuple[str, ...] = ()


def _tokenize(text: str) -> set[str]:
    return set(_WORD_RE.findall((text or "").lower()))


def _context_terms(ctx: DeliveryContext) -> tuple[set[str], set[str], set[str]]:
    """Return ``(repo_terms, work_terms, path_strings)`` excluding broad workspace-only hints."""
    repo_terms: set[str] = set()
    ns_hint = ctx.namespace.strip().lower()
    if ns_hint and ns_hint not in {"default", "_deployment"}:
        repo_terms.add(ns_hint.replace("/", "_").replace("-", "_"))
        repo_terms.update(p for p in re.split(r"[/\\._\-\s]+", ns_hint) if len(p) >= 3)
    for raw in (ctx.project, ctx.repository):
        if not raw:
            continue
        norm = raw.strip().lower().replace("/", "_").replace("-", "_")
        repo_terms.add(norm)
        repo_terms.update(p for p in re.split(r"[/\\._\-\s]+", raw.strip().lower()) if len(p) >= 3)

    work_terms: set[str] = set()
    for raw in (ctx.query, ctx.operation, ctx.subject):
        work_terms.update(_tokenize(raw))
    path_strings: set[str] = set()
    for fp in ctx.file_paths:
        norm_fp = fp.replace("\\", "/").lower()
        path_strings.add(norm_fp)
        work_terms.update(p for p in re.split(r"[/._\-\s]+", norm_fp) if len(p) >= 2)
        repo_terms.update(p for p in re.split(r"[/._\-\s]+", norm_fp) if len(p) >= 3)

    # Also allow explicit repo/project tokens mentioned in the query itself.
    work_terms_all = set(work_terms)
    return repo_terms | work_terms_all, work_terms_all, path_strings


def is_alarm_relevant(subject: str, signal: str, ctx: DeliveryContext) -> bool:
    """Determine whether an alarm on ``(subject, signal)`` is relevant to ``ctx``.

    Unscoped work or a shared workspace alone returns ``False``.
    """
    has_specific_context = any(
        (
            ctx.project.strip(),
            ctx.repository.strip(),
            ctx.subject.strip(),
            ctx.operation.strip(),
            ctx.query.strip(),
            ctx.file_paths,
        )
    )
    if not has_specific_context:
        return False

    subj_lower = subject.lower()
    if ctx.subject.strip() and subj_lower.startswith(ctx.subject.strip().lower()):
        return True

    repo_terms, work_terms, path_strings = _context_terms(ctx)
    parts = subj_lower.split("/")
    prefix = parts[0]

    if prefix == "ci" and len(parts) >= 4:
        repo_slug, wf, job = parts[1], parts[2], parts[3]
        repo_parts = {p for p in repo_slug.split("_") if len(p) >= 3}
        repo_match = repo_slug in repo_terms or bool(repo_parts & repo_terms)
        if not repo_match:
            return False
        if any(".github/workflows" in p for p in path_strings):
            return True
        if wf in work_terms or job in work_terms:
            return True
        job_parts = {p for p in job.split("_") if len(p) >= 3}
        if bool(job_parts & work_terms):
            return True
        return bool(_CI_CUES & work_terms)

    if prefix == "test" and len(parts) >= 3:
        repo_slug, suite = parts[1], parts[2]
        repo_parts = {p for p in repo_slug.split("_") if len(p) >= 3}
        repo_match = repo_slug in repo_terms or bool(repo_parts & repo_terms)
        if not repo_match:
            return False
        if any("tests/" in p or "/tests/" in p or p.startswith("tests/") for p in path_strings):
            return True
        if suite in work_terms:
            return True
        return bool(_TEST_CUES & work_terms)

    if prefix == "tool" and len(parts) >= 2:
        op = parts[1]
        if ctx.operation.strip().lower() == op:
            return True
        return op in work_terms

    if prefix in {"llm", "ingest", "revision"} and len(parts) >= 2:
        op = parts[2] if (prefix == "llm" and len(parts) >= 3) else parts[1]
        if ctx.operation.strip().lower() == op:
            return True
        return op in work_terms

    return False


def _noticing_enabled_from_env() -> bool:
    raw = os.environ.get("MENHIR_NOTICING_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _namespace_allowed(
    row_ns: str,
    *,
    pinned: str | None,
    requested_ns: str | None,
) -> bool:
    """Enforce caller-scoping: pinned callers only see their pinned silo; unpinned callers
    scoping to a namespace see that namespace plus deployment-wide (``_deployment``) rows.
    """
    if pinned is not None:
        return row_ns == pinned
    if requested_ns is not None:
        return row_ns in {requested_ns, "_deployment"}
    return True


def format_contextual_alert(alert: dict[str, Any]) -> str:
    """Render a short, actionable contextual alert line."""
    alert_type = alert["alert_type"]
    subject = alert["subject"]
    signal = alert["signal"]
    state = alert["state"]
    notice_id = alert["notice_id"]
    observed = json.dumps(alert.get("observed") or {}, sort_keys=True)
    expected = json.dumps(alert.get("expected") or {}, sort_keys=True)

    if alert_type == "recovered":
        return (
            f"NOTICING RECOVERY [{notice_id}]: `{subject}` `{signal}` returned to normal "
            f"(state=CLEARED, observed={observed}, usual={expected}). "
            "Use get_noticing_status for details and evidence."
        )
    prefix = "NOTICING ESCALATION" if alert_type == "escalated" else "NOTICING ALERT"
    return (
        f"{prefix} [{notice_id}]: `{subject}` `{signal}` is {state} "
        f"(observed={observed} vs usual={expected}). "
        "Use get_noticing_status for details and evidence."
    )


def deliver_contextual_alerts_sync(
    ctx: DeliveryContext,
    *,
    db_path: Path | None = None,
    noticing_enabled: bool | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Evaluate relevant noticing alerts for ``ctx`` with cross-surface session dedup.

    Strictly fail-open: returns ``[]`` when noticing is disabled, DB is missing or
    locked, or any unexpected error occurs.
    """
    enabled = _noticing_enabled_from_env() if noticing_enabled is None else bool(noticing_enabled)
    if not enabled:
        return []
    session_id = (ctx.session_id or "").strip()
    if not session_id:
        return []

    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    if not target_db.exists():
        return []

    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
    pinned = (ctx.caller_pinned_namespace or "").strip() or None
    requested_ns = (ctx.namespace or "").strip() or None

    try:
        validate_ident(session_id[:64], field_name="session_id")
    except ValueError:
        return []
    safe_session_id = session_id[:64]

    try:
        with contextlib.closing(connect_telemetry_db(target_db)) as conn:
            initialize_noticing_schema(conn)
            conn.row_factory = sqlite3.Row

            # 1. Load active alarms joined with their latest notice and baseline.
            active_rows = conn.execute(
                """
                SELECT s.key, s.state, s.alert_key, s.onset_at, s.last_notice_id,
                       s.last_notice_at, s.magnitude,
                       n.observed_json, n.expected_json, n.evidence_json
                FROM noticing_state s
                LEFT JOIN noticing_notices n ON n.notice_id = s.last_notice_id
                WHERE s.state IN ('ALERTED', 'ADAPTED')
                ORDER BY s.onset_at DESC, s.key ASC
                """
            ).fetchall()

            active_by_key: dict[str, dict[str, Any]] = {}
            for r in active_rows:
                active_by_key[str(r["key"])] = dict(r)

            prev_rows = conn.execute(
                "SELECT * FROM noticing_deliveries WHERE session_id = ?",
                (safe_session_id,),
            ).fetchall()
            prev_by_key: dict[str, dict[str, Any]] = {str(r["state_key"]): dict(r) for r in prev_rows}

            delivered: list[dict[str, Any]] = []
            updates: list[tuple[str, str, str, float, str | None, str]] = []

            # 2. Active alarms -> deliver once per session, or resurface on >= 2x escalation.
            for state_key, row in active_by_key.items():
                parts = state_key.split("|")
                if len(parts) < 5:
                    continue
                row_ns, row_subj, row_sig, row_det = parts[0], parts[1], parts[2], parts[3]
                if not _namespace_allowed(row_ns, pinned=pinned, requested_ns=requested_ns):
                    continue
                if not is_alarm_relevant(row_subj, row_sig, ctx):
                    continue

                mag = float(row["magnitude"] or 0.0)
                notice_id = str(row["last_notice_id"] or "unknown")
                prev = prev_by_key.get(state_key)
                alert_type: str | None = None
                if prev is None or prev["delivered_state"] in {"CLEARED", "EXPIRED"}:
                    alert_type = "active"
                else:
                    prev_mag = float(prev["magnitude"] or 0.0)
                    if prev_mag > 0.0 and mag >= ESCALATION_RATIO * prev_mag:
                        alert_type = "escalated"

                if alert_type is None:
                    continue

                observed = json.loads(row["observed_json"]) if row.get("observed_json") else {}
                expected = json.loads(row["expected_json"]) if row.get("expected_json") else {}
                ev = json.loads(row["evidence_json"]) if row.get("evidence_json") else []
                alert = {
                    "alert_type": alert_type,
                    "state_key": state_key,
                    "namespace": row_ns,
                    "subject": row_subj,
                    "signal": row_sig,
                    "detector": row_det,
                    "state": str(row["state"]),
                    "onset_at": row["onset_at"],
                    "notice_id": notice_id,
                    "magnitude": mag,
                    "observed": observed,
                    "expected": expected,
                    "evidence_count": len(ev),
                }
                alert["text"] = format_contextual_alert(alert)
                delivered.append(alert)
                validate_state_key(state_key)
                updates.append(
                    (
                        safe_session_id,
                        state_key,
                        str(row["state"]),
                        mag,
                        notice_id if notice_id != "unknown" else None,
                        ref_now.isoformat(),
                    )
                )

            # 3. Previously delivered alarms that are no longer active -> one recovery update if cleared.
            for state_key, prev in prev_by_key.items():
                if prev["delivered_state"] not in {"ALERTED", "ADAPTED"}:
                    continue
                if state_key in active_by_key:
                    continue
                parts = state_key.split("|")
                if len(parts) < 5:
                    continue
                row_ns, row_subj, row_sig, row_det = parts[0], parts[1], parts[2], parts[3]
                if not _namespace_allowed(row_ns, pinned=pinned, requested_ns=requested_ns):
                    continue

                cleared_row = conn.execute(
                    """
                    SELECT notice_id, onset_at, noticed_at, observed_json, expected_json, evidence_json
                    FROM noticing_notices
                    WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
                      AND kind = 'cleared'
                    ORDER BY noticed_at DESC
                    LIMIT 1
                    """,
                    (row_ns, row_subj, row_sig, row_det),
                ).fetchone()

                if cleared_row is not None:
                    if not is_alarm_relevant(row_subj, row_sig, ctx):
                        continue
                    c_dict = dict(cleared_row)
                    ev = json.loads(c_dict["evidence_json"]) if c_dict.get("evidence_json") else []
                    alert = {
                        "alert_type": "recovered",
                        "state_key": state_key,
                        "namespace": row_ns,
                        "subject": row_subj,
                        "signal": row_sig,
                        "detector": row_det,
                        "state": "CLEARED",
                        "onset_at": c_dict["onset_at"],
                        "notice_id": str(c_dict["notice_id"]),
                        "magnitude": 0.0,
                        "observed": json.loads(c_dict["observed_json"]),
                        "expected": json.loads(c_dict["expected_json"]),
                        "evidence_count": len(ev),
                    }
                    alert["text"] = format_contextual_alert(alert)
                    delivered.append(alert)
                    updates.append(
                        (
                            safe_session_id,
                            state_key,
                            "CLEARED",
                            0.0,
                            str(c_dict["notice_id"]),
                            ref_now.isoformat(),
                        )
                    )
                else:
                    # Expired without recovery notice -> silence cleanly.
                    updates.append(
                        (
                            safe_session_id,
                            state_key,
                            "EXPIRED",
                            0.0,
                            prev.get("last_notice_id"),
                            ref_now.isoformat(),
                        )
                    )

            if updates:
                conn.executemany(
                    """
                    INSERT INTO noticing_deliveries (
                        session_id, state_key, delivered_state, magnitude, last_notice_id, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, state_key) DO UPDATE SET
                        delivered_state = excluded.delivered_state,
                        magnitude = excluded.magnitude,
                        last_notice_id = excluded.last_notice_id,
                        delivered_at = excluded.delivered_at
                    """,
                    updates,
                )
                conn.commit()
            return delivered
    except Exception:
        logger.debug("contextual noticing delivery failed open", exc_info=True)
        return []


async def deliver_contextual_alert_lines_async(
    ctx: DeliveryContext,
    *,
    db_path: Path | None = None,
    noticing_enabled: bool | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Fail-open async wrapper returning formatted contextual alert lines for MCP tools."""
    try:
        alerts = await asyncio.to_thread(
            deliver_contextual_alerts_sync,
            ctx,
            db_path=db_path,
            noticing_enabled=noticing_enabled,
            now=now,
        )
        return [str(a["text"]) for a in alerts if a.get("text")]
    except Exception:
        logger.debug("async contextual noticing delivery failed open", exc_info=True)
        return []
