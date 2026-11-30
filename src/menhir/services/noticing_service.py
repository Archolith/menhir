"""P1 noticing rebuild service: rebuild baselines, state, notices, and weekly digests from logs.

Uses the exact same adapters, folds, and ``NoticingEngine`` as P0 replay so
P0 and P1 stay equivalent by construction. Makes zero Neo4j or LLM calls.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import (
    Notice,
    Observation,
    Outcome,
    ValueKind,
    ensure_utc,
    parse_timestamp,
)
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
    validate_state_key,
    week_start_utc,
)
from menhir.services.noticing_adapters import (
    iter_ci_runs,
    iter_failures,
    iter_lifecycle_events,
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
from menhir.services.noticing_detectors import DetectorMode, NoticingEngine, collapse_shared_ci_evidence


#: Sentinel default meaning "read the log path from the environment"; an explicit ``None`` disables
#: that source.
logger = logging.getLogger(__name__)

_READ_ENV: Any = object()

#: Overlap behind the previous successful rebuild so late-arriving rows are still scored.
_SCORE_OVERLAP = timedelta(hours=2)
#: Warm-up at the start of the window during which observations only evolve state.
_WARMUP = timedelta(days=4)
#: A stored built_at further ahead of the wall clock than this is a clock anomaly (N8).
_FUTURE_SKEW = timedelta(minutes=5)


def _source_cutoffs_from_observations(observations: list[Observation]) -> dict[str, Any]:
    """Per-table cutoffs derived from the rows actually read (what was folded)."""
    id_tables = {"failure_events", "memory_revisions", "mcp_events"}
    max_ids: dict[str, int] = {}
    max_at: dict[str, datetime] = {}
    for obs in observations:
        table, key = obs.evidence_ref
        if table in id_tables:
            if str(key).isdigit():
                max_ids[table] = max(max_ids.get(table, 0), int(key))
        elif table == "llm_usage_events":
            at = ensure_utc(obs.at)
            if table not in max_at or at > max_at[table]:
                max_at[table] = at
    cutoffs: dict[str, Any] = {t: str(v) for t, v in max_ids.items()}
    cutoffs.update({t: v.isoformat() for t, v in max_at.items()})
    return cutoffs


def _log_cutoff(prefix: str, path: Path) -> dict[str, Any]:
    """File size and mtime of a JSONL log, read at fold time."""
    try:
        st = path.stat()
    except OSError:
        return {}
    return {f"{prefix}_size": int(st.st_size), f"{prefix}_mtime_ns": int(st.st_mtime_ns)}


def _resolve_log(value: Any, env_raw: str | None) -> Path | None:
    if value is _READ_ENV:
        raw = (env_raw or "").strip()
        return Path(raw) if raw else None
    return Path(value) if value is not None else None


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
    ci_log: Path | None = _READ_ENV,
    test_log: Path | None = _READ_ENV,
    now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    detector_mode: DetectorMode = "shift",
    include_bench: bool = False,
    fold_version: int = CURRENT_FOLD_VERSION,
    require_lease: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run one deterministic noticing rebuild against ``db_path`` and persist P1 tables.

    ``ci_log`` / ``test_log`` default to the environment; passing ``None`` disables that source.
    ``require_lease`` is re-checked inside the worker thread right before COMMIT.
    """
    target_db = Path(db_path) if db_path is not None else default_telemetry_db_path()
    resolved_ci_log = _resolve_log(ci_log, os.environ.get("MENHIR_NOTICING_CI_LOG"))
    resolved_test_log = _resolve_log(test_log, os.environ.get("MENHIR_NOTICING_TEST_LOG"))

    with contextlib.closing(connect_telemetry_db(target_db)) as conn:
        initialize_noticing_schema(conn)
        # Read all SQLite source tables inside one consistent read snapshot, and take ref_now
        # inside it, so the recorded cutoffs describe exactly what was folded.
        old_iso = conn.isolation_level
        conn.isolation_level = None
        try:
            conn.execute("BEGIN")
            ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)
            since = ref_now - timedelta(days=MAX_AGE_HALF_LIVES * half_life_days)
            prev_row = conn.execute(
                "SELECT MAX(built_at) FROM noticing_baselines WHERE fold_version = ?",
                (int(fold_version),),
            ).fetchone()
            previous_built = parse_timestamp(prev_row[0]) if prev_row and prev_row[0] else None
            future_dated = previous_built is not None and ensure_utc(previous_built) > (
                datetime.now(UTC) + _FUTURE_SKEW
            )
            if future_dated:
                # A rebuild under a fast clock stamped built_at ahead of real time. Trusting it would
                # block every later rebuild (stale_snapshot) and drop their notices (N8).
                logger.warning(
                    "noticing rebuild: stored built_at %s is ahead of the wall clock; replacing it",
                    ensure_utc(previous_built).isoformat(),
                )
                previous_built = None
            restart_markers = iter_restart_markers(conn, since, ref_now)
            streams: list[list[Observation]] = [
                list(iter_llm_usage(conn, since, ref_now, include_bench=include_bench)),
                list(iter_failures(conn, since, ref_now)),
                list(iter_revisions(conn, since, ref_now)),
                list(iter_mcp_events(conn, since, ref_now, include_bench=include_bench)),
                list(iter_lifecycle_events(conn, since, ref_now)),
            ]
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            raise
        finally:
            conn.isolation_level = old_iso

        cutoffs = _source_cutoffs_from_observations([o for s in streams for o in s])
        if resolved_ci_log is not None and resolved_ci_log.is_file():
            cutoffs.update(_log_cutoff("ci_log", resolved_ci_log))
            streams.append(list(iter_ci_runs(resolved_ci_log, since, ref_now)))
        if resolved_test_log is not None and resolved_test_log.is_file():
            cutoffs.update(_log_cutoff("test_log", resolved_test_log))
            streams.append(list(iter_test_runs(resolved_test_log, since, ref_now)))

        # Score the whole post-warm-up window so habituation state is complete (and equal to a P0
        # replay); the engine skips habituation for unscored observations. Notice *persistence* is
        # limited below to detections after the previous rebuild, so a sliding window cannot re-emit.
        score_since = since + _WARMUP
        persist_since = previous_built - _SCORE_OVERLAP if previous_built is not None else None

        all_obs = list(merge_streams(*streams))
        engine = NoticingEngine(
            detector_mode=detector_mode,
            half_life_days=half_life_days,
            restart_markers=restart_markers,
            score_since=score_since,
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
        notices = collapse_shared_ci_evidence(notices)

        # Filter out notices emitted solely for read-time repeat_only streams.
        persisted_notices = [n for n in notices if not n.subject.startswith("revision/") or n.subject.count("/") <= 1]
        # Digests count every notice in the replayed window (ids are data-deterministic), not just
        # this run's new rows: the digest upsert replaces the week's counts (N11).
        window_notices = list({n.notice_id: n for n in persisted_notices}.values())
        if persist_since is not None:
            # Late-arriving rows older than the previous rebuild are not re-noticed (accepted).
            persisted_notices = [n for n in persisted_notices if ensure_utc(n.noticed_at) >= persist_since]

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
        skipped_states = 0
        for key, ent in sorted(engine.habituation.entries.items()):
            try:
                validate_state_key(key)
            except ValueError:
                # One over-long key (e.g. a 128-char namespace) must not abort the rebuild (N9).
                logger.warning("noticing rebuild: skipping habituation state with an invalid key")
                skipped_states += 1
                continue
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
        for n in window_notices:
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
                        # Notices exist only from score_since: an earlier week's counts are partial (R3).
                        complete_window=(wk >= score_since),
                    )
                )

        counts = persist_noticing_rebuild(
            conn,
            baselines=baselines,
            states=states,
            notices=persisted_notices,
            digests=digests,
            fold_version=fold_version,
            require_lease=require_lease,
            snapshot_built_at=None if future_dated else ref_now,
        )
        if counts.get("stale_snapshot"):
            logger.warning("noticing rebuild skipped: a newer snapshot is already stored (built_at > %s)", built_iso)

    return {
        "observations": len(all_obs),
        "notices_total": len(persisted_notices),
        "fold_version": fold_version,
        "states_skipped": skipped_states,
        **counts,
    }
