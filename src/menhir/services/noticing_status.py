"""P3 read-only status query ("how is it right now") over persisted P1 noticing state."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import Observation, Outcome, ValueKind, ensure_utc
from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path
from menhir.infrastructure.telemetry.tool_usage_query import _readonly_uri
from menhir.services.noticing_adapters import (
    iter_ci_runs,
    iter_failures,
    iter_llm_usage,
    iter_mcp_events,
    iter_revisions,
    iter_test_runs,
)
from menhir.services.noticing_baseline import weighted_median


def _resolve_ci_log_path(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    raw = (os.environ.get("MENHIR_NOTICING_CI_LOG") or "").strip()
    return Path(raw) if raw else None


def _resolve_test_log_path(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    raw = (os.environ.get("MENHIR_NOTICING_TEST_LOG") or "").strip()
    return Path(raw) if raw else None


def _summarize_recent_observations(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    effective_ns: str | None,
    subject_prefix: str,
    ci_log: Path | None = None,
    test_log: Path | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Query the last 1 hour of source observations and summarize per (namespace, subject, signal)."""
    since = now - timedelta(hours=1)
    streams: list[list[Observation]] = [
        list(iter_mcp_events(conn, since, now, namespace=effective_ns)),
    ]
    # Only include deployment-wide sources when caller is not restricted to a specific tenant namespace.
    if effective_ns is None or effective_ns == "_deployment":
        streams.extend(
            [
                list(iter_llm_usage(conn, since, now)),
                list(iter_failures(conn, since, now)),
                list(iter_revisions(conn, since, now)),
            ]
        )
        if ci_log is not None and ci_log.exists():
            streams.append(list(iter_ci_runs(ci_log, since, now)))
        if test_log is not None and test_log.exists():
            streams.append(list(iter_test_runs(test_log, since, now)))

    grouped: dict[tuple[str, str, str], list[Observation]] = defaultdict(list)
    for stream in streams:
        for obs in stream:
            if obs.context.get("repeat_only") == "1":
                continue
            if effective_ns is not None and obs.namespace != effective_ns:
                continue
            if subject_prefix and not obs.subject.startswith(subject_prefix):
                continue
            grouped[(obs.namespace, obs.subject, obs.signal)].append(obs)

    summary: dict[tuple[str, str, str], dict[str, Any]] = {}
    for key, obs_list in grouped.items():
        kind = obs_list[-1].kind
        if kind == ValueKind.NUMBER:
            vals = [float(o.value) for o in obs_list if isinstance(o.value, (int, float))]
            if vals:
                summary[key] = {
                    "n_1h": len(vals),
                    "median": round(weighted_median([(v, 1.0) for v in vals]), 3),
                    "latest": round(vals[-1], 3),
                }
        elif kind == ValueKind.OUTCOME:
            fails = sum(1 for o in obs_list if o.value == Outcome.FAIL)
            retries = sum(1 for o in obs_list if o.value == Outcome.RETRY)
            summary[key] = {
                "n_1h": len(obs_list),
                "fail_1h": fails,
                "retry_1h": retries,
            }
        elif kind == ValueKind.CATEGORY:
            summary[key] = {
                "n_1h": len(obs_list),
                "latest": str(obs_list[-1].value),
            }
        else:
            summary[key] = {"count_1h": len(obs_list)}
    return summary


def get_noticing_status_sync(
    db_path: Path | None = None,
    *,
    subject_prefix: str = "",
    namespace: str = "",
    caller_pinned_namespace: str | None = None,
    noticing_enabled: bool = True,
    now: datetime | None = None,
    limit: int = 50,
    ci_log: Path | None = None,
    test_log: Path | None = None,
) -> dict[str, Any]:
    """Return current baselines (with last-1h recent values), open alarms (with evidence counts),
    and recently cleared notices.

    Security invariant: when ``caller_pinned_namespace`` is set, deployment-wide
    (``_deployment``) and other-namespace rows are strictly hidden.
    """
    pinned = (caller_pinned_namespace or "").strip() or None
    requested_ns = namespace.strip() or None
    effective_ns = pinned if pinned is not None else requested_ns
    scope_label = effective_ns or "all"

    if not noticing_enabled:
        return {
            "enabled": False,
            "scope": scope_label,
            "baselines": [],
            "open_alarms": [],
            "recently_cleared": [],
        }

    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    if not target_db.exists():
        return {
            "enabled": True,
            "scope": scope_label,
            "baselines": [],
            "open_alarms": [],
            "recently_cleared": [],
        }

    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)

    with contextlib.closing(sqlite3.connect(_readonly_uri(target_db), uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        existing = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not {"noticing_baselines", "noticing_state", "noticing_notices"}.issubset(existing):
            return {
                "enabled": True,
                "scope": scope_label,
                "baselines": [],
                "open_alarms": [],
                "recently_cleared": [],
            }

        resolved_ci_log = _resolve_ci_log_path(ci_log)
        resolved_test_log = _resolve_test_log_path(test_log)
        recent_map = _summarize_recent_observations(
            conn,
            now=ref_now,
            effective_ns=effective_ns,
            subject_prefix=subject_prefix,
            ci_log=resolved_ci_log,
            test_log=resolved_test_log,
        )

        # Baselines
        b_clauses: list[str] = []
        b_params: list[Any] = []
        if effective_ns is not None:
            b_clauses.append("namespace = ?")
            b_params.append(effective_ns)
        if subject_prefix:
            b_clauses.append("subject LIKE ?")
            b_params.append(f"{subject_prefix}%")
        b_where = f"WHERE {' AND '.join(b_clauses)}" if b_clauses else ""
        b_rows = conn.execute(
            f"SELECT * FROM noticing_baselines {b_where} ORDER BY namespace, subject, signal LIMIT ?",
            [*b_params, int(limit)],
        ).fetchall()
        baselines = [
            {
                "namespace": r["namespace"],
                "subject": r["subject"],
                "signal": r["signal"],
                "kind": r["kind"],
                "normal": json.loads(r["normal_json"]),
                "recent": recent_map.get((r["namespace"], r["subject"], r["signal"])),
                "n_eff": r["n_eff"],
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "built_at": r["built_at"],
            }
            for r in b_rows
        ]

        # Open alarms from noticing_state (state IN ('ALERTED', 'ADAPTED')), joined with evidence counts
        s_rows = conn.execute(
            """
            SELECT s.*, n.evidence_json AS notice_evidence_json
            FROM noticing_state s
            LEFT JOIN noticing_notices n ON n.notice_id = s.last_notice_id
            WHERE s.state IN ('ALERTED', 'ADAPTED')
            ORDER BY s.onset_at DESC
            """
        ).fetchall()
        open_alarms: list[dict[str, Any]] = []
        for r in s_rows:
            parts = str(r["key"]).split("|")
            if len(parts) < 5:
                continue
            row_ns, row_subj, row_sig, row_det, row_alert = parts[0], parts[1], parts[2], parts[3], parts[4]
            if effective_ns is not None and row_ns != effective_ns:
                continue
            if subject_prefix and not row_subj.startswith(subject_prefix):
                continue
            ev_raw = r["notice_evidence_json"]
            ev_count = len(json.loads(ev_raw)) if ev_raw else 0
            open_alarms.append(
                {
                    "namespace": row_ns,
                    "subject": row_subj,
                    "signal": row_sig,
                    "detector": row_det,
                    "alert_key": row_alert,
                    "state": r["state"],
                    "onset_at": r["onset_at"],
                    "last_notice_id": r["last_notice_id"],
                    "last_notice_at": r["last_notice_at"],
                    "magnitude": r["magnitude"],
                    "evidence_count": ev_count,
                }
            )
            if len(open_alarms) >= limit:
                break

        # Recently cleared notices
        c_clauses = ["kind = 'cleared'"]
        c_params: list[Any] = []
        if effective_ns is not None:
            c_clauses.append("namespace = ?")
            c_params.append(effective_ns)
        if subject_prefix:
            c_clauses.append("subject LIKE ?")
            c_params.append(f"{subject_prefix}%")
        c_rows = conn.execute(
            f"SELECT * FROM noticing_notices WHERE {' AND '.join(c_clauses)} "
            "ORDER BY noticed_at DESC, notice_id ASC LIMIT ?",
            [*c_params, int(limit)],
        ).fetchall()
        recently_cleared = [
            {
                "notice_id": r["notice_id"],
                "namespace": r["namespace"],
                "subject": r["subject"],
                "signal": r["signal"],
                "detector": r["detector"],
                "onset_at": r["onset_at"],
                "cleared_at": r["noticed_at"],
                "observed": json.loads(r["observed_json"]),
                "expected": json.loads(r["expected_json"]),
                "evidence_count": len(json.loads(r["evidence_json"])),
            }
            for r in c_rows
        ]

    return {
        "enabled": True,
        "scope": scope_label,
        "baselines": baselines,
        "open_alarms": open_alarms,
        "recently_cleared": recently_cleared,
    }


def format_noticing_status(status: dict[str, Any]) -> str:
    """Format a P3 status payload as concise markdown text for MCP callers."""
    if not status.get("enabled"):
        return "Noticing is disabled (`MENHIR_NOTICING_ENABLED=false`)."

    lines = [f"## Noticing status (scope: {status.get('scope', 'all')})", ""]
    alarms = status.get("open_alarms") or []
    lines.append(f"### Open alarms ({len(alarms)})")
    if alarms:
        for a in alarms:
            lines.append(
                f"- `{a['state']}` `{a['subject']}` `{a['signal']}` ({a['detector']}/{a['alert_key']}) "
                f"since `{a['onset_at']}` (mag={a['magnitude']:.2f}, evidence={a.get('evidence_count', 0)})"
            )
    else:
        lines.append("_None._")
    lines.append("")

    cleared = status.get("recently_cleared") or []
    lines.append(f"### Recently cleared ({len(cleared)})")
    if cleared:
        for c in cleared[:10]:
            lines.append(
                f"- `{c['subject']}` `{c['signal']}` ({c['detector']}) cleared at `{c['cleared_at']}`"
            )
    else:
        lines.append("_None._")
    lines.append("")

    baselines = status.get("baselines") or []
    lines.append(f"### Baselines ({len(baselines)})")
    if baselines:
        for b in baselines[:25]:
            norm = json.dumps(b["normal"], sort_keys=True)
            rec = f" | recent_1h={json.dumps(b['recent'], sort_keys=True)}" if b.get("recent") else ""
            lines.append(f"- `{b['subject']}` `{b['signal']}` ({b['kind']}): {norm}{rec} (n_eff={b['n_eff']:.1f})")
    else:
        lines.append("_None._")
    return "\n".join(lines)
