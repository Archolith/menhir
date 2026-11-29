"""P3 read-only status query ("how is it right now") over persisted P1 noticing state."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from menhir.infrastructure.telemetry.helpers import default_telemetry_db_path
from menhir.infrastructure.telemetry.tool_usage_query import _readonly_uri


def get_noticing_status_sync(
    db_path: Path | None = None,
    *,
    subject_prefix: str = "",
    namespace: str = "",
    caller_pinned_namespace: str | None = None,
    noticing_enabled: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """Return current baselines, open alarms, and recently cleared notices.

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
                "n_eff": r["n_eff"],
                "first_seen_at": r["first_seen_at"],
                "last_seen_at": r["last_seen_at"],
                "built_at": r["built_at"],
            }
            for r in b_rows
        ]

        # Open alarms from noticing_state (state IN ('ALERTED', 'ADAPTED'))
        s_rows = conn.execute(
            "SELECT * FROM noticing_state WHERE state IN ('ALERTED', 'ADAPTED') ORDER BY onset_at DESC"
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
                f"since `{a['onset_at']}` (mag={a['magnitude']:.2f})"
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
            lines.append(f"- `{b['subject']}` `{b['signal']}` ({b['kind']}): {norm} (n_eff={b['n_eff']:.1f})")
    else:
        lines.append("_None._")
    return "\n".join(lines)
