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
from menhir.infrastructure.telemetry.noticing_store import CURRENT_FOLD_VERSION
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


_MAX_SUBJECT_PREFIX = 256
_DEPLOYMENT_NS = "_deployment"


def _load_json(raw: Any) -> tuple[bool, Any]:
    try:
        return True, json.loads(raw)
    except (TypeError, ValueError):
        return False, None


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
    include_deployment: bool = False,
    ci_log: Path | None = None,
    test_log: Path | None = None,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Query the last 1 hour of source observations and summarize per (namespace, subject, signal)."""
    since = now - timedelta(hours=1)
    streams: list[list[Observation]] = [
        list(iter_mcp_events(conn, since, now, namespace=effective_ns)),
    ]
    # Only include deployment-wide sources when the caller is unpinned and not filtered to a tenant namespace.
    if include_deployment:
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
    limit = max(1, min(int(limit), 500))
    # Namespaces are compared by exact string equality; a pin is never normalized.
    pinned = caller_pinned_namespace if caller_pinned_namespace and caller_pinned_namespace.strip() else None
    requested_ns = namespace.strip() or None
    effective_ns = pinned if pinned is not None else requested_ns
    scope_label = effective_ns or "all"
    include_deployment = pinned is None and (requested_ns is None or requested_ns == _DEPLOYMENT_NS)

    if not noticing_enabled:
        return {
            "enabled": False,
            "scope": scope_label,
            "baselines": [],
            "open_alarms": [],
            "recently_cleared": [],
        }

    # A pinned caller never sees deployment-wide rows, even when pinned to the literal pseudo-namespace;
    # an over-long prefix cannot match any stored subject.
    if pinned == _DEPLOYMENT_NS or len(subject_prefix) > _MAX_SUBJECT_PREFIX:
        return {
            "enabled": True,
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
        # One read transaction so baselines, state and notices come from a single snapshot.
        conn.execute("BEGIN")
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
            include_deployment=include_deployment,
            ci_log=resolved_ci_log,
            test_log=resolved_test_log,
        )
        skipped = 0

        # Baselines (current fold version only; exact namespace equality; case-sensitive literal prefix)
        b_clauses: list[str] = ["fold_version = ?"]
        b_params: list[Any] = [CURRENT_FOLD_VERSION]
        if effective_ns is not None:
            b_clauses.append("namespace = ?")
            b_params.append(effective_ns)
        if pinned is not None:
            b_clauses.append("namespace != ?")
            b_params.append(_DEPLOYMENT_NS)
        if subject_prefix:
            b_clauses.append("substr(subject, 1, ?) = ?")
            b_params.extend([len(subject_prefix), subject_prefix])
        b_where = f"WHERE {' AND '.join(b_clauses)}"
        b_rows = conn.execute(
            f"SELECT * FROM noticing_baselines {b_where} ORDER BY namespace, subject, signal LIMIT ?",
            [*b_params, limit],
        ).fetchall()
        baselines = []
        for r in b_rows:
            ok, normal = _load_json(r["normal_json"])
            if not ok:
                skipped += 1
                continue
            baselines.append(
                {
                    "namespace": r["namespace"],
                    "subject": r["subject"],
                    "signal": r["signal"],
                    "kind": r["kind"],
                    "normal": normal,
                    "recent": recent_map.get((r["namespace"], r["subject"], r["signal"])),
                    "n_eff": r["n_eff"],
                    "first_seen_at": r["first_seen_at"],
                    "last_seen_at": r["last_seen_at"],
                    "built_at": r["built_at"],
                }
            )

        notice_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(noticing_notices)").fetchall()}
        notices_versioned = "fold_version" in notice_cols

        # Open alarms from noticing_state (state IN ('ALERTED', 'ADAPTED')), joined with evidence counts
        join_version = " AND n.fold_version = s.fold_version" if notices_versioned else ""
        s_rows = conn.execute(
            f"""
            SELECT s.*, n.evidence_json AS notice_evidence_json
            FROM noticing_state s
            LEFT JOIN noticing_notices n ON n.notice_id = s.last_notice_id{join_version}
            WHERE s.state IN ('ALERTED', 'ADAPTED') AND s.fold_version = ?
            ORDER BY s.onset_at DESC
            """,
            (CURRENT_FOLD_VERSION,),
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
            if row_ns == _DEPLOYMENT_NS and pinned is not None:
                continue
            ev_raw = r["notice_evidence_json"]
            ev_count = 0
            if ev_raw:
                ok, ev = _load_json(ev_raw)
                if not ok:
                    skipped += 1
                    continue
                ev_count = len(ev)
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
        recently_cleared: list[dict[str, Any]] = []
        if notices_versioned:
            c_clauses = ["kind = 'cleared'", "fold_version = ?"]
            c_params: list[Any] = [CURRENT_FOLD_VERSION]
            if effective_ns is not None:
                c_clauses.append("namespace = ?")
                c_params.append(effective_ns)
            if pinned is not None:
                c_clauses.append("namespace != ?")
                c_params.append(_DEPLOYMENT_NS)
            if subject_prefix:
                c_clauses.append("substr(subject, 1, ?) = ?")
                c_params.extend([len(subject_prefix), subject_prefix])
            c_rows = conn.execute(
                f"SELECT * FROM noticing_notices WHERE {' AND '.join(c_clauses)} "
                "ORDER BY noticed_at DESC, notice_id ASC LIMIT ?",
                [*c_params, limit],
            ).fetchall()
            for r in c_rows:
                ok_o, observed = _load_json(r["observed_json"])
                ok_x, expected = _load_json(r["expected_json"])
                ok_e, evidence = _load_json(r["evidence_json"])
                if not (ok_o and ok_x and ok_e):
                    skipped += 1
                    continue
                recently_cleared.append(
                    {
                        "notice_id": r["notice_id"],
                        "namespace": r["namespace"],
                        "subject": r["subject"],
                        "signal": r["signal"],
                        "detector": r["detector"],
                        "onset_at": r["onset_at"],
                        "cleared_at": r["noticed_at"],
                        "observed": observed,
                        "expected": expected,
                        "evidence_count": len(evidence),
                    }
                )

    result: dict[str, Any] = {
        "enabled": True,
        "scope": scope_label,
        "baselines": baselines,
        "open_alarms": open_alarms,
        "recently_cleared": recently_cleared,
    }
    if skipped:
        result["skipped_malformed"] = skipped
    return result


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
