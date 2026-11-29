"""P1 noticing rebuild service: rebuild baselines, state, notices, and weekly digests from logs.

Uses the exact same adapters, folds, and ``NoticingEngine`` as P0 replay so
P0 and P1 stay equivalent by construction. Makes zero Neo4j or LLM calls.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import Notice, Observation, Outcome, ValueKind, ensure_utc
from menhir.infrastructure.telemetry.helpers import (
    connect_telemetry_db,
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.noticing_store import (
    CURRENT_FOLD_VERSION,
    BaselineRecord,
    DigestRecord,
    StateRecord,
    initialize_noticing_schema,
    persist_noticing_rebuild,
    week_start_utc,
)
from menhir.services.noticing_adapters import (
    iter_ci_runs,
    iter_failures,
    iter_llm_usage,
    iter_mcp_events,
    iter_restart_markers,
    iter_revisions,
    iter_test_runs,
    merge_streams,
)
from menhir.services.noticing_baseline import (
    DEFAULT_HALF_LIFE_DAYS,
    MAX_AGE_HALF_LIVES,
    abs_floor_for_signal,
    fold_category,
    fold_number,
    fold_occurrence,
    fold_outcome,
    hour_bucket,
)
from menhir.services.noticing_detectors import DetectorMode, NoticingEngine


def _capture_source_cutoffs(conn: sqlite3.Connection) -> dict[str, str]:
    """Capture per-source max row keys/timestamps at the start of a rebuild."""
    existing = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    cutoffs: dict[str, str] = {}
    queries = (
        ("llm_usage_events", "SELECT MAX(recorded_at) FROM llm_usage_events"),
        ("failure_events", "SELECT CAST(MAX(id) AS TEXT) FROM failure_events"),
        ("memory_revisions", "SELECT CAST(MAX(id) AS TEXT) FROM memory_revisions"),
        ("mcp_events", "SELECT CAST(MAX(id) AS TEXT) FROM mcp_events"),
    )
    for table, sql in queries:
        if table not in existing:
            continue
        row = conn.execute(sql).fetchone()
        if row and row[0] is not None:
            cutoffs[table] = str(row[0])
    return cutoffs


def _fold_observations_to_normal(
    kind: ValueKind,
    signal: str,
    obs_list: list[Observation],
    ref_at: datetime,
    *,
    domain_hours: set[datetime],
    half_life_days: float,
) -> tuple[dict[str, Any], float]:
    if kind == ValueKind.NUMBER:
        pairs = [(o.at, float(o.value)) for o in obs_list if isinstance(o.value, (int, float))]
        n = fold_number(pairs, ref_at, half_life_days, abs_floor=abs_floor_for_signal(signal))
        return (
            {
                "median": round(n.median, 3),
                "spread": round(n.spread, 3),
                "span_days": round(n.span_days, 3),
            },
            n.n_eff,
        )
    if kind == ValueKind.OUTCOME:
        pairs = [(o.at, o.value) for o in obs_list if isinstance(o.value, Outcome)]
        n = fold_outcome(pairs, ref_at, half_life_days)
        return (
            {"p_fail": round(n.p_fail, 5), "p_retry": round(n.p_retry, 5)},
            n.n_eff,
        )
    if kind == ValueKind.CATEGORY:
        pairs = [(o.at, o.value) for o in obs_list if isinstance(o.value, str)]
        n = fold_category(pairs, ref_at, half_life_days)
        return (
            {
                "freq": {k: round(v, 5) for k, v in n.freq.items()},
                "seen_count": len(n.seen),
            },
            float(len(pairs)),
        )
    times = [o.at for o in obs_list]
    n = fold_occurrence(times, ref_at, domain_hours, half_life_days)
    return (
        {"rate_per_hour": round(n.rate_per_hour, 5), "active_hours": n.active_hours},
        n.n_eff,
    )


def rebuild_noticing_sync(
    db_path: Path | None = None,
    *,
    ci_log: Path | None = None,
    test_log: Path | None = None,
    now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    detector_mode: DetectorMode = "shift",
    include_bench: bool = False,
    fold_version: int = CURRENT_FOLD_VERSION,
) -> dict[str, Any]:
    """Run one deterministic noticing rebuild against ``db_path`` and persist P1 tables."""
    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
    since = ref_now - timedelta(days=MAX_AGE_HALF_LIVES * half_life_days)

    with contextlib.closing(connect_telemetry_db(target_db)) as conn:
        initialize_noticing_schema(conn)
        # Capture cutoffs and read all SQLite source tables inside one consistent read snapshot
        # so concurrently committed rows cannot enter the fold after the recorded cutoff.
        old_iso = conn.isolation_level
        conn.isolation_level = None
        try:
            conn.execute("BEGIN")
            cutoffs = _capture_source_cutoffs(conn)
            restart_markers = iter_restart_markers(conn, since, ref_now)
            streams: list[list[Observation]] = [
                list(iter_llm_usage(conn, since, ref_now, include_bench=include_bench)),
                list(iter_failures(conn, since, ref_now)),
                list(iter_revisions(conn, since, ref_now)),
                list(iter_mcp_events(conn, since, ref_now, include_bench=include_bench)),
            ]
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = old_iso

        resolved_ci_log = ci_log
        if resolved_ci_log is None:
            raw_ci = (os.environ.get("MENHIR_NOTICING_CI_LOG") or "").strip()
            resolved_ci_log = Path(raw_ci) if raw_ci else None
        resolved_test_log = test_log
        if resolved_test_log is None:
            raw_test = (os.environ.get("MENHIR_NOTICING_TEST_LOG") or "").strip()
            resolved_test_log = Path(raw_test) if raw_test else None

        if resolved_ci_log is not None and resolved_ci_log.exists():
            streams.append(list(iter_ci_runs(resolved_ci_log, since, ref_now)))
        if resolved_test_log is not None and resolved_test_log.exists():
            streams.append(list(iter_test_runs(resolved_test_log, since, ref_now)))

        all_obs = list(merge_streams(*streams))
        engine = NoticingEngine(
            detector_mode=detector_mode,
            half_life_days=half_life_days,
            restart_markers=restart_markers,
        )
        notices: list[Notice] = []
        grouped: dict[tuple[str, str, str, ValueKind], list[Observation]] = defaultdict(list)
        domain_hours: dict[tuple[str, str], set[datetime]] = defaultdict(set)

        for obs in all_obs:
            notices.extend(engine.step(obs))
            domain = NoticingEngine._activity_domain(obs.subject)
            domain_hours[(domain, obs.namespace)].add(hour_bucket(obs.at))
            # Never persist read-time per-node repetition streams (no node_uuid in P1 tables).
            if obs.context.get("repeat_only") == "1":
                continue
            grouped[(obs.namespace, obs.subject, obs.signal, obs.kind)].append(obs)
        notices.extend(engine.finish(ref_now))

        # Filter out notices emitted solely for read-time repeat_only streams.
        persisted_notices = [n for n in notices if not n.subject.startswith("revision/") or n.subject.count("/") <= 1]

        built_iso = ref_now.isoformat()
        baselines: list[BaselineRecord] = []
        for (ns, subj, sig, kind), obs_list in sorted(grouped.items()):
            domain = NoticingEngine._activity_domain(subj)
            normal_dict, n_eff = _fold_observations_to_normal(
                kind,
                sig,
                obs_list,
                ref_now,
                domain_hours=domain_hours[(domain, ns)],
                half_life_days=half_life_days,
            )
            baselines.append(
                BaselineRecord(
                    namespace=ns,
                    subject=subj,
                    signal=sig,
                    kind=kind.value,
                    normal=normal_dict,
                    n_eff=n_eff,
                    first_seen_at=ensure_utc(obs_list[0].at).isoformat(),
                    last_seen_at=ensure_utc(obs_list[-1].at).isoformat(),
                    built_at=built_iso,
                    source_cutoff=cutoffs,
                    fold_version=fold_version,
                )
            )

        states: list[StateRecord] = []
        for key, ent in sorted(engine.habituation.entries.items()):
            parts = key.split("|")
            alert_key = parts[-1] if parts else "unknown"
            states.append(
                StateRecord(
                    key=key,
                    state=ent.state,
                    alert_key=alert_key,
                    onset_at=ensure_utc(ent.onset_at).isoformat() if ent.onset_at is not None else None,
                    last_notice_id=ent.last_notice_id,
                    last_notice_at=(
                        ensure_utc(ent.last_notice_at).isoformat()
                        if ent.last_notice_at is not None
                        else None
                    ),
                    magnitude=ent.magnitude,
                    fold_version=fold_version,
                )
            )

        # Weekly digests: compact per-(namespace, subject, signal, week_start) snapshots.
        notice_counts_by_week: dict[tuple[str, str, str, datetime], dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )
        for n in persisted_notices:
            wk = week_start_utc(n.noticed_at)
            notice_counts_by_week[(n.namespace, n.subject, n.signal, wk)][n.detector] += 1

        digests: list[DigestRecord] = []
        for (ns, subj, sig, kind), obs_list in sorted(grouped.items()):
            by_week: dict[datetime, list[Observation]] = defaultdict(list)
            for o in obs_list:
                by_week[week_start_utc(o.at)].append(o)
            domain = NoticingEngine._activity_domain(subj)
            for wk, wk_obs in sorted(by_week.items()):
                wk_end = min(ref_now, wk + timedelta(days=7))
                wk_hours = {h for h in domain_hours[(domain, ns)] if wk <= h < wk + timedelta(days=7)}
                normal_dict, n_eff = _fold_observations_to_normal(
                    kind,
                    sig,
                    wk_obs,
                    wk_end,
                    domain_hours=wk_hours,
                    half_life_days=half_life_days,
                )
                counts = dict(notice_counts_by_week.get((ns, subj, sig, wk), {}))
                digests.append(
                    DigestRecord(
                        namespace=ns,
                        subject=subj,
                        signal=sig,
                        week_start=wk.isoformat(),
                        kind=kind.value,
                        normal=normal_dict,
                        n_eff=n_eff,
                        notice_counts=counts,
                        built_at=built_iso,
                        fold_version=fold_version,
                        complete_window=(wk >= since),
                    )
                )

        counts = persist_noticing_rebuild(
            conn,
            baselines=baselines,
            states=states,
            notices=persisted_notices,
            digests=digests,
            fold_version=fold_version,
        )

    return {
        "observations": len(all_obs),
        "notices_total": len(persisted_notices),
        "fold_version": fold_version,
        **counts,
    }
