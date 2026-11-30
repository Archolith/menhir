"""Shared P3 contextual alert delivery policy for Menhir commands and prompt hooks.

One relevance, caller-scoping, and per-session deduplication engine serves both:
  1. Menhir command responses (``build_context``, ``recall_context_memories``)
  2. Related-work prompt hooks (``scripts/hooks/menhir_turn_evidence_common.py``)

Invariants:
  - A shared workspace alone is too broad for a subject-specific alert; unrelated
    or unscoped work stays quiet.
  - Deployment-wide (``_deployment``) and other-silo rows are hidden from pinned
    callers.
  - Each active incident is claimed atomically (``BEGIN IMMEDIATE``) at most once
    per ``session_id`` across BOTH surfaces, resurfacing only on material
    escalation (>= 2x magnitude) or one recovery update (``cleared``) matching
    the exact ``onset_at`` of the incident the session saw.
  - Always fail-open with a short lock/HTTP budget (default 0.25s SQLite / 0.4s HTTP).
  - Known accepted loss: a claim committed after the client already timed out is never shown.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import sqlite3
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import ensure_utc
from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path
from menhir.infrastructure.telemetry.noticing_store import (
    CURRENT_FOLD_VERSION,
    initialize_noticing_schema,
    validate_state_key,
)

logger = logging.getLogger(__name__)

#: Escalation factor required to resurface an already-delivered alert in the same session.
ESCALATION_RATIO = 2.0
#: Short SQLite lock budget so a busy DB fails open promptly instead of stalling hooks.
DEFAULT_LOCK_TIMEOUT_S = 0.25
#: Short HTTP timeout when forwarding contextual alert delivery to a remote backend.
DEFAULT_HTTP_TIMEOUT_S = 0.4
#: Hard ceiling on the SQLite busy budget (fail-open: never stall a command or hook).
MAX_LOCK_TIMEOUT_S = 0.25
#: Maximum alerts delivered per call, highest magnitude first.
MAX_ALERTS_PER_CALL = 3
#: An ALERTED/ADAPTED state whose latest supporting evidence is older than this is not active.
STALENESS_BOUND = timedelta(hours=24)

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


def resolve_delivery_session_id(
    explicit_session_id: str | None = None,
    *,
    fallback_session_id: str | None = None,
) -> str:
    """Resolve the per-conversation delivery session ID without global cross-session state.

    Priority:
      1. Explicit caller-supplied ``session_id`` (shared with the prompt hook)
      2. The MCP session id of the current caller
      3. Per-caller fallback (if explicitly provided)

    Never the process-wide ``MENHIR_SESSION_ID``. Returns ``""`` when no reliable conversation
    ID is available (alerts are then returned without claims).
    """
    explicit = (explicit_session_id or "").strip()
    if explicit:
        return explicit
    try:
        from menhir.mcp.service_access import get_mcp_session

        mcp_sid = (get_mcp_session().session_id or "").strip()
    except Exception:
        mcp_sid = ""
    if mcp_sid:
        return mcp_sid
    return (fallback_session_id or "").strip()


def _tokenize(text: str) -> set[str]:
    return set(_WORD_RE.findall((text or "").lower()))


def _context_terms(ctx: DeliveryContext) -> tuple[set[str], set[str], set[str]]:
    """Return ``(repo_terms, work_terms, path_strings)``.

    ``repo_terms`` holds only whole repository/project identifiers and path segments; query and
    operation tokens live in ``work_terms`` and match a repository only by exact equality.
    """
    repo_terms: set[str] = set()
    ns_hint = ctx.namespace.strip().lower()
    if ns_hint and ns_hint not in {"default", "_deployment"}:
        repo_terms.add(ns_hint.replace("/", "_").replace("-", "_"))
    for raw in (ctx.project, ctx.repository):
        if not raw:
            continue
        repo_terms.add(raw.strip().lower().replace("/", "_").replace("-", "_"))

    work_terms: set[str] = set()
    for raw in (ctx.query, ctx.operation, ctx.subject):
        work_terms.update(_tokenize(raw))
    path_strings: set[str] = set()
    for fp in ctx.file_paths:
        norm_fp = fp.replace("\\", "/").lower()
        path_strings.add(norm_fp)
        work_terms.update(p for p in re.split(r"[/._\-\s]+", norm_fp) if len(p) >= 2)
        repo_terms.update(p for p in re.split(r"[/._\-\s]+", norm_fp) if len(p) >= 3)

    return repo_terms, work_terms, path_strings


def _slug_matches(repo_slug: str, terms: set[str]) -> bool:
    """``owner_repo`` slug matches a whole term, or its repo-name suffix (``_<term>``)."""
    if repo_slug in terms:
        return True
    return any(len(t) >= 3 and repo_slug.endswith("_" + t) for t in terms)


def _subject_filter_matches(subject: str, subj_lower: str) -> bool:
    """Whole-path-segment prefix match; filters shorter than 3 chars never match."""
    wanted = subject.strip().lower().strip("/")
    if len(wanted) < 3:
        return False
    want_parts = wanted.split("/")
    have_parts = subj_lower.split("/")
    return have_parts[: len(want_parts)] == want_parts


def is_alarm_relevant(subject: str, signal: str, ctx: DeliveryContext) -> bool:
    """Determine whether an alarm on ``(subject, signal)`` is relevant to ``ctx``.

    Unscoped work or a shared workspace alone returns ``False``. Generic CI/test cue words
    alone never complete a match.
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
    if ctx.subject.strip() and _subject_filter_matches(ctx.subject, subj_lower):
        return True

    repo_terms, work_terms, path_strings = _context_terms(ctx)
    parts = subj_lower.split("/")
    prefix = parts[0]

    if prefix == "ci" and len(parts) >= 4:
        repo_slug, wf, job = parts[1], parts[2], parts[3]
        strong = _slug_matches(repo_slug, repo_terms)
        if not strong and not _slug_matches(repo_slug, work_terms):
            return False
        if any(".github/workflows" in p for p in path_strings):
            return True
        # Cue words complete a match only when the repo came from real context, not query text.
        specific = work_terms if strong else work_terms - _CI_CUES
        if wf in specific or job in specific:
            return True
        job_parts = {p for p in job.split("_") if len(p) >= 3}
        return bool(job_parts & specific)

    if prefix == "test" and len(parts) >= 3:
        repo_slug, suite = parts[1], parts[2]
        strong = _slug_matches(repo_slug, repo_terms)
        if not strong and not _slug_matches(repo_slug, work_terms):
            return False
        if any("tests/" in p or "/tests/" in p or p.startswith("tests/") for p in path_strings):
            return True
        specific = work_terms if strong else work_terms - _TEST_CUES - _CI_CUES
        return suite in specific

    if prefix == "tool" and len(parts) >= 2:
        op = parts[1]
        if ctx.operation.strip().lower() == op:
            return True
        return op in work_terms

    if prefix in {"llm", "ingest", "revision", "runtime"} and len(parts) >= 2:
        op = parts[2] if (prefix == "llm" and len(parts) >= 3) else parts[1]
        if ctx.operation.strip().lower() == op:
            return True
        return op in work_terms

    return False


def _noticing_enabled_from_env() -> bool:
    raw = os.environ.get("MENHIR_NOTICING_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _lock_timeout_from_env(explicit: float | None) -> float:
    if explicit is not None:
        return min(MAX_LOCK_TIMEOUT_S, max(0.01, float(explicit)))
    raw = (os.environ.get("MENHIR_NOTICING_LOCK_TIMEOUT_S") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            return min(MAX_LOCK_TIMEOUT_S, max(0.01, float(raw)))
    return DEFAULT_LOCK_TIMEOUT_S


def _namespace_allowed(
    row_ns: str,
    *,
    pinned: str | None,
    requested_ns: str | None,
) -> bool:
    """Caller-scoping by exact raw equality (same rule as the status service).

    A pinned caller sees only its own silo and never ``_deployment`` rows, even when pinned
    literally to ``_deployment``. An unpinned caller sees its requested namespace plus
    deployment-wide rows (relevance then decides); empty means all.
    """
    if pinned is not None:
        return row_ns == pinned and row_ns != "_deployment"
    if requested_ns is not None:
        return row_ns == requested_ns or row_ns == "_deployment"
    return True


def _parse_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
    except ValueError:
        return None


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


def _connect_delivery_db(target_db: Path, *, lock_timeout_s: float) -> sqlite3.Connection:
    """Open SQLite with a short lock budget so a busy DB never stalls hooks or commands."""
    budget_s = min(MAX_LOCK_TIMEOUT_S, lock_timeout_s)
    conn = sqlite3.connect(target_db, timeout=budget_s, isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {min(250, max(10, int(budget_s * 1000)))}")
    return conn


def deliver_contextual_alerts_sync(
    ctx: DeliveryContext,
    *,
    db_path: Path | None = None,
    noticing_enabled: bool | None = None,
    now: datetime | None = None,
    lock_timeout_s: float | None = None,
) -> list[dict[str, Any]]:
    """Evaluate and atomically claim relevant noticing alerts for ``ctx``.

    Strictly fail-open with a short SQLite lock budget: returns ``[]`` when noticing is
    disabled, DB is missing/locked/corrupt, or any unexpected error occurs.
    """
    enabled = _noticing_enabled_from_env() if noticing_enabled is None else bool(noticing_enabled)
    if not enabled:
        return []
    session_id = (ctx.session_id or "").strip()
    # No session id: alerts are returned without claims (nothing is deduplicated or written).
    claim_key = hashlib.sha256(session_id.encode()).hexdigest()[:32] if session_id else ""

    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    if not target_db.exists():
        return []

    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
    pinned = ctx.caller_pinned_namespace or None
    requested_ns = ctx.namespace or None
    timeout_s = _lock_timeout_from_env(lock_timeout_s)

    try:
        with contextlib.closing(_connect_delivery_db(target_db, lock_timeout_s=timeout_s)) as conn:
            conn.row_factory = sqlite3.Row
            # Ensure schema exists before acquiring the immediate write transaction; if another
            # writer holds the DB lock, BEGIN IMMEDIATE fails fast within `timeout_s`.
            conn.execute("BEGIN IMMEDIATE")
            try:
                initialize_noticing_schema(conn)

                # 1. Load active alarms joined with their latest notice (current fold only).
                active_rows = conn.execute(
                    """
                    SELECT s.key, s.state, s.alert_key, s.onset_at, s.last_notice_id,
                           s.last_notice_at, s.magnitude,
                           n.observed_json, n.expected_json, n.evidence_json
                    FROM noticing_state s
                    LEFT JOIN noticing_notices n
                      ON n.notice_id = s.last_notice_id AND n.fold_version = s.fold_version
                    WHERE s.state IN ('ALERTED', 'ADAPTED') AND s.fold_version = ?
                    ORDER BY s.onset_at DESC, s.key ASC
                    """,
                    (CURRENT_FOLD_VERSION,),
                ).fetchall()

                active_by_key: dict[str, dict[str, Any]] = {str(r["key"]): dict(r) for r in active_rows}

                baseline_seen: dict[tuple[str, str, str], str] = {
                    (str(r[0]), str(r[1]), str(r[2])): str(r[3])
                    for r in conn.execute(
                        "SELECT namespace, subject, signal, last_seen_at FROM noticing_baselines "
                        "WHERE fold_version = ?",
                        (CURRENT_FOLD_VERSION,),
                    ).fetchall()
                }

                prev_by_key: dict[str, dict[str, Any]] = {}
                if claim_key:
                    prev_rows = conn.execute(
                        "SELECT * FROM noticing_deliveries WHERE session_id = ?",
                        (claim_key,),
                    ).fetchall()
                    prev_by_key = {str(r["state_key"]): dict(r) for r in prev_rows}

                # (magnitude, alert, claim update) candidates; silent updates are always applied.
                candidates: list[tuple[float, dict[str, Any], tuple[str, str, str, str, float, str | None, str]]] = []
                silent_updates: list[tuple[str, str, str, str, float, str | None, str]] = []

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

                    # Staleness bound: the latest supporting evidence must be recent.
                    seen = [
                        t
                        for t in (
                            _parse_ts(row.get("last_notice_at")),
                            _parse_ts(baseline_seen.get((row_ns, row_subj, row_sig))),
                        )
                        if t is not None
                    ]
                    if not seen or ref_now - max(seen) > STALENESS_BOUND:
                        continue

                    mag = float(row["magnitude"] or 0.0)
                    onset_at = str(row["onset_at"] or "")
                    notice_id = str(row["last_notice_id"] or "unknown")
                    prev = prev_by_key.get(state_key)
                    alert_type: str | None = None
                    prev_onset_seen = str(prev.get("onset_at") or "") if prev is not None else ""
                    if prev is None:
                        alert_type = "active"
                    elif onset_at and prev_onset_seen not in {"", onset_at}:
                        alert_type = "active"
                    elif onset_at and prev_onset_seen == onset_at:
                        # Already seen this incident (even if it flapped): quiet unless it escalates.
                        prev_mag = float(prev["magnitude"] or 0.0)
                        if prev_mag > 0.0 and mag >= ESCALATION_RATIO * prev_mag:
                            alert_type = "escalated"
                    elif prev["delivered_state"] in {"CLEARED", "EXPIRED"}:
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
                        "onset_at": onset_at or None,
                        "notice_id": notice_id,
                        "magnitude": mag,
                        "observed": observed,
                        "expected": expected,
                        "evidence_count": len(ev),
                    }
                    alert["text"] = format_contextual_alert(alert)
                    validate_state_key(state_key)
                    candidates.append(
                        (
                            mag,
                            alert,
                            (
                                claim_key,
                                state_key,
                                str(row["state"]),
                                onset_at,
                                mag,
                                notice_id if notice_id != "unknown" else None,
                                ref_now.isoformat(),
                            ),
                        )
                    )

                # 3. Previously delivered alarms no longer active -> recovery ONLY for exact onset_at.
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

                    prev_onset = str(prev.get("onset_at") or "").strip()
                    prev_mag = float(prev["magnitude"] or 0.0)
                    cleared_row = None
                    if prev_onset:
                        cleared_row = conn.execute(
                            """
                            SELECT notice_id, onset_at, noticed_at, observed_json, expected_json, evidence_json
                            FROM noticing_notices
                            WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
                              AND kind = 'cleared' AND onset_at = ? AND fold_version = ?
                            ORDER BY noticed_at DESC
                            LIMIT 1
                            """,
                            (row_ns, row_subj, row_sig, row_det, prev_onset, CURRENT_FOLD_VERSION),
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
                        # The last seen magnitude is kept so a same-onset re-alert needs a real escalation.
                        candidates.append(
                            (
                                0.0,
                                alert,
                                (
                                    claim_key,
                                    state_key,
                                    "CLEARED",
                                    prev_onset,
                                    prev_mag,
                                    str(c_dict["notice_id"]),
                                    ref_now.isoformat(),
                                ),
                            )
                        )
                    else:
                        # Expired without matching recovery for this incident -> silence cleanly.
                        silent_updates.append(
                            (
                                claim_key,
                                state_key,
                                "EXPIRED",
                                prev_onset,
                                prev_mag,
                                prev.get("last_notice_id"),
                                ref_now.isoformat(),
                            )
                        )

                # 4. At most MAX_ALERTS_PER_CALL alerts, highest magnitude first; only those are claimed.
                candidates.sort(key=lambda c: -c[0])
                chosen = candidates[:MAX_ALERTS_PER_CALL]
                delivered = [c[1] for c in chosen]
                updates = silent_updates + [c[2] for c in chosen]

                if updates and claim_key:
                    conn.executemany(
                        """
                        INSERT INTO noticing_deliveries (
                            session_id, state_key, delivered_state, onset_at, magnitude,
                            last_notice_id, delivered_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id, state_key) DO UPDATE SET
                            delivered_state = excluded.delivered_state,
                            onset_at = excluded.onset_at,
                            magnitude = excluded.magnitude,
                            last_notice_id = excluded.last_notice_id,
                            delivered_at = excluded.delivered_at
                        """,
                        updates,
                    )
                conn.execute("COMMIT")
                return delivered
            except Exception:
                if conn.in_transaction:
                    with contextlib.suppress(Exception):
                        conn.execute("ROLLBACK")
                raise
    except Exception:
        logger.debug("contextual noticing delivery failed open", exc_info=True)
        return []


def _deliver_via_remote_api_sync(
    ctx: DeliveryContext,
    *,
    backend_url: str,
    auth_key: str = "",
    timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """POST ``ctx`` to a remote Menhir backend's ``/api/noticing/deliver`` endpoint, fail-open."""
    url = f"{backend_url.rstrip('/')}/api/noticing/deliver"
    payload = json.dumps(
        {
            "session_id": ctx.session_id,
            "surface": ctx.surface,
            "namespace": ctx.namespace,
            "workspace": ctx.workspace,
            "project": ctx.project,
            "repository": ctx.repository,
            "subject": ctx.subject,
            "operation": ctx.operation,
            "query": ctx.query,
            "file_paths": list(ctx.file_paths),
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    try:
        # Same identity headers (User-Agent, bearer, client id/name, session) as backend_client.
        from menhir.core.backend_client import BackendClient
        from menhir.mcp.service_access import get_request_session

        headers.update(
            BackendClient(backend_url, caller_session=get_request_session())._default_headers()
        )
    except Exception:
        logger.debug("noticing delivery identity headers unavailable", exc_info=True)
    if auth_key and "Authorization" not in headers:
        headers["Authorization"] = f"Bearer {auth_key}"
    if ctx.namespace:
        headers["X-Menhir-Namespace"] = ctx.namespace
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        alerts = body.get("alerts") if isinstance(body, dict) else None
        return list(alerts) if isinstance(alerts, list) else []
    except Exception:
        logger.debug("remote contextual noticing delivery failed open", exc_info=True)
        return []


async def deliver_contextual_alert_lines_async(
    ctx: DeliveryContext,
    *,
    db_path: Path | None = None,
    noticing_enabled: bool | None = None,
    now: datetime | None = None,
    lock_timeout_s: float | None = None,
) -> list[str]:
    """Fail-open async wrapper returning formatted contextual alert lines for MCP tools.

    When running in backend-client mode (``MENHIR_BACKEND_URL`` set) and no explicit
    ``db_path`` is supplied, forwards delivery to the remote backend's
    ``POST /api/noticing/deliver`` so commands and prompt hooks share the server's
    alarms and delivery table.
    """
    try:
        if db_path is None:
            from menhir.mcp.service_access import (
                _normalized_backend_url,
                _require_secure_backend_url,
                backend_client_mode_enabled,
                resolve_mcp_backend_auth_key,
            )

            if backend_client_mode_enabled():
                alerts = await asyncio.to_thread(
                    _deliver_via_remote_api_sync,
                    ctx,
                    backend_url=_require_secure_backend_url(_normalized_backend_url()),
                    auth_key=resolve_mcp_backend_auth_key(),
                )
                return [str(a["text"]) for a in alerts if a.get("text")][:MAX_ALERTS_PER_CALL]

        alerts = await asyncio.to_thread(
            deliver_contextual_alerts_sync,
            ctx,
            db_path=db_path,
            noticing_enabled=noticing_enabled,
            now=now,
            lock_timeout_s=lock_timeout_s,
        )
        return [str(a["text"]) for a in alerts if a.get("text")][:MAX_ALERTS_PER_CALL]
    except Exception:
        logger.debug("async contextual noticing delivery failed open", exc_info=True)
        return []
