"""P0 read-only noticing replay CLI over Menhir sidecar, CI, and local test logs.

Opens the SQLite sidecar strictly read-only (``mode=ro``), never imports the
Menhir runtime, makes zero network or LLM calls, and produces deterministic
``notices.jsonl``, ``notices.md``, and ``coverage.md`` reports.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

# Allow running directly as ``python scripts/replay_noticing.py`` from repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from menhir.domain.noticing import Notice, Observation, ensure_utc
from menhir.infrastructure.telemetry.helpers import (
    default_telemetry_db_path,
)
from menhir.infrastructure.telemetry.tool_usage_query import _readonly_uri
from menhir.services.noticing_adapters import (
    AdapterStats,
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
from menhir.services.noticing_detectors import (
    DetectorMode,
    NoticingEngine,
    collapse_shared_ci_evidence,
)

ALL_SOURCES = ("llm", "failures", "revisions", "mcp", "lifecycle", "ci", "tests")

#: Follow-up notice kinds that are excluded from precision scoring.
_UNSCORED_KINDS = frozenset({"adapted", "cleared"})

_NOTICE_HEADER_RE = re.compile(
    r"^-\s+\*\*\[(?P<id>[0-9a-f]{16})\]\*\*\s+`(?P<kind>[^`]+)`\s+\|\s+`(?P<subject>[^`]+)`\s+\|\s+`(?P<signal>[^`]+)`\s+\|\s+detector=`(?P<detector>[^`]+)`"
)
_RATING_RE = re.compile(r"^\s*-\s+rating:\s*(?P<rating>\S*)\s*$", re.IGNORECASE)


def _source_from_subject(subject: str) -> str:
    prefix = subject.split("/", 1)[0]
    mapping = {
        "llm": "llm",
        "ingest": "failures",
        "revision": "revisions",
        "tool": "mcp",
        "runtime": "lifecycle",
        "ci": "ci",
        "test": "tests",
    }
    return mapping.get(prefix, prefix)


def run_replay(
    *,
    db_path: Path | None,
    ci_log: Path | None = None,
    test_log: Path | None = None,
    sources: Sequence[str] = ALL_SOURCES,
    days: int = 10,
    warmup_days: int = 4,
    detector: DetectorMode = "shift",
    namespace: str | None = None,
    include_bench: bool = False,
    until: datetime | None = None,
) -> tuple[list[Notice], AdapterStats, NoticingEngine, datetime, datetime]:
    """Execute a deterministic read-only replay and return notices + diagnostics."""
    selected = {s.strip().lower() for s in sources if s.strip()}
    stats = AdapterStats()
    restart_markers: list[datetime] = []

    ref_until = ensure_utc(until) if until is not None else None
    # Load observations first; if `until` is not pinned, derive it from the max timestamp in the data.
    buffered_streams: list[list[Observation]] = []

    if db_path is not None and db_path.exists() and (selected & {"llm", "failures", "revisions", "mcp", "lifecycle"}):
        with contextlib.closing(sqlite3.connect(_readonly_uri(db_path), uri=True)) as conn:
            restart_markers = iter_restart_markers(conn, None, ref_until)
            if "llm" in selected:
                buffered_streams.append(
                    list(iter_llm_usage(conn, None, ref_until, include_bench=include_bench, stats=stats))
                )
            if "failures" in selected:
                buffered_streams.append(list(iter_failures(conn, None, ref_until, stats=stats)))
            if "revisions" in selected:
                buffered_streams.append(list(iter_revisions(conn, None, ref_until, stats=stats)))
            if "mcp" in selected:
                buffered_streams.append(
                    list(
                        iter_mcp_events(
                            conn,
                            None,
                            ref_until,
                            namespace=namespace,
                            include_bench=include_bench,
                            stats=stats,
                        )
                    )
                )

    if "lifecycle" in selected and db_path is not None and db_path.exists():
        with contextlib.closing(sqlite3.connect(_readonly_uri(db_path), uri=True)) as conn:
            buffered_streams.append(list(iter_lifecycle_events(conn, None, ref_until, stats=stats)))

    if ci_log is not None and ci_log.exists() and "ci" in selected:
        buffered_streams.append(list(iter_ci_runs(ci_log, None, ref_until, stats=stats)))

    if test_log is not None and test_log.exists() and "tests" in selected:
        buffered_streams.append(list(iter_test_runs(test_log, None, ref_until, stats=stats)))

    all_obs = list(merge_streams(*buffered_streams))
    if ref_until is None:
        if all_obs:
            ref_until = max(ensure_utc(o.at) for o in all_obs)
        else:
            ref_until = datetime.now(UTC)

    score_since = ref_until - timedelta(days=days)
    # Only the warm-up window before the scored window feeds the baselines.
    warmup_start = score_since - timedelta(days=max(0, warmup_days))
    all_obs = [o for o in all_obs if ensure_utc(o.at) >= warmup_start]

    engine = NoticingEngine(
        detector_mode=detector,
        restart_markers=restart_markers,
        score_since=score_since,
    )
    notices: list[Notice] = []
    for obs in all_obs:
        notices.extend(engine.step(obs))
    notices.extend(engine.finish(ref_until))
    notices = collapse_shared_ci_evidence(notices)
    return notices, stats, engine, score_since, ref_until


def render_notices_markdown(notices: Sequence[Notice], *, score_since: datetime, until: datetime) -> str:
    lines: list[str] = [
        "# Menhir Noticing Replay Report",
        "",
        f"- **Scored window:** `{ensure_utc(score_since).isoformat()}` to `{ensure_utc(until).isoformat()}`",
        f"- **Total notices:** {len(notices)}",
        "- **Rating instructions:** fill in `rating: yes`, `rating: meh`, or `rating: no` on each item, then run `--score notices.md`.",
        "",
    ]
    if not notices:
        lines.append("_No notices raised in the scored window._")
        lines.append("")
        return "\n".join(lines)

    by_day: dict[str, list[Notice]] = defaultdict(list)
    for n in notices:
        day = ensure_utc(n.noticed_at).strftime("%Y-%m-%d")
        by_day[day].append(n)

    for day in sorted(by_day.keys()):
        lines.append(f"## {day}")
        lines.append("")
        for n in by_day[day]:
            lines.append(
                f"- **[{n.notice_id}]** `{n.kind}` | `{n.subject}` | `{n.signal}` | detector=`{n.detector}` | ns=`{n.namespace}`"
            )
            lines.append(f"  - onset: `{ensure_utc(n.onset_at).isoformat()}` | noticed: `{ensure_utc(n.noticed_at).isoformat()}`")
            lines.append(f"  - observed: `{json.dumps(n.observed, sort_keys=True)}` | expected: `{json.dumps(n.expected, sort_keys=True)}`")
            if n.after_event:
                lines.append(f"  - after_event: `{n.after_event}`")
            if n.evidence:
                ev_str = ", ".join(f"{tbl}:{key}" for tbl, key in n.evidence[:10])
                extra = f" (+{len(n.evidence) - 10} more)" if len(n.evidence) > 10 else ""
                lines.append(f"  - evidence ({len(n.evidence)}): `{ev_str}`{extra}")
            lines.append("  - rating: ")
        lines.append("")
    return "\n".join(lines)


def render_coverage_markdown(
    notices: Sequence[Notice],
    stats: AdapterStats,
    engine: NoticingEngine,
    *,
    score_since: datetime,
    until: datetime,
) -> str:
    days = max((ensure_utc(until) - ensure_utc(score_since)).total_seconds() / 86400.0, 1e-6)
    lines: list[str] = [
        "# Menhir Noticing Replay Coverage",
        "",
        f"- **Scored window:** `{ensure_utc(score_since).isoformat()}` to `{ensure_utc(until).isoformat()}` ({days:.1f} days)",
        f"- **Bench rows skipped:** {stats.skipped_bench}",
        f"- **Missing tables:** {', '.join(sorted(set(stats.missing_tables))) or 'none'}",
        "- **Skipped rows:** "
        + (", ".join(f"{k}={v}" for k, v in sorted(stats.skipped_rows.items())) or "none"),
        "",
        "## Source rows and observations",
        "",
        "| Source | Rows read | Observations emitted | Dropped (normalization) |",
        "|---|---:|---:|---:|",
    ]
    all_keys = sorted(
        set(stats.rows_read) | set(stats.observations_emitted) | set(stats.dropped_normalization)
    )
    for src in all_keys:
        lines.append(
            f"| `{src}` | {stats.rows_read.get(src, 0)} | "
            f"{stats.observations_emitted.get(src, 0)} | "
            f"{stats.dropped_normalization.get(src, 0)} |"
        )
    if not all_keys:
        lines.append("| _(none)_ | 0 | 0 | 0 |")

    lines.extend(["", "## Notices per detector", "", "| Detector | Total | Per day |", "|---|---:|---:|"])
    det_counts: dict[str, int] = defaultdict(int)
    for n in notices:
        det_counts[n.detector] += 1
    for det in sorted(det_counts):
        c = det_counts[det]
        lines.append(f"| `{det}` | {c} | {c / days:.2f} |")
    if not det_counts:
        lines.append("| _(none)_ | 0 | 0.00 |")

    lines.extend(["", f"## Subjects suppressed below minimum history ({len(engine.suppressed_below_min_history)})", ""])
    if engine.suppressed_below_min_history:
        for (ns, subj, sig), cnt in sorted(engine.suppressed_below_min_history.items())[:50]:
            lines.append(f"- `{ns}` | `{subj}` | `{sig}` ({cnt} evals)")
    else:
        lines.append("_None._")
    lines.append("")
    return "\n".join(lines)


def write_report(
    out_dir: Path,
    notices: Sequence[Notice],
    stats: AdapterStats,
    engine: NoticingEngine,
    *,
    score_since: datetime,
    until: datetime,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "notices.jsonl"
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as fh:
        for n in notices:
            fh.write(json.dumps(n.to_dict(), sort_keys=True) + "\n")

    (out_dir / "notices.md").write_text(
        render_notices_markdown(notices, score_since=score_since, until=until),
        encoding="utf-8",
    )
    (out_dir / "coverage.md").write_text(
        render_coverage_markdown(notices, stats, engine, score_since=score_since, until=until),
        encoding="utf-8",
    )


def score_ratings(notices_md_path: Path) -> dict[str, dict[str, int]]:
    """Parse ``notices.md`` ratings and compute precision per source and detector."""
    text = notices_md_path.read_text(encoding="utf-8")
    current: dict[str, str] | None = None
    rated: list[tuple[str, str, str]] = []  # (source, detector, rating)
    malformed = 0
    excluded = 0

    for line in text.splitlines():
        hm = _NOTICE_HEADER_RE.match(line)
        if hm:
            current = {
                "source": _source_from_subject(hm.group("subject")),
                "detector": hm.group("detector"),
                "kind": hm.group("kind"),
            }
            continue
        rm = _RATING_RE.match(line)
        if rm and current is not None:
            rating = rm.group("rating").strip().lower()
            if current["kind"] in _UNSCORED_KINDS:
                # Follow-up notices (adapted/cleared) are not predictions; keep them out of precision.
                excluded += 1
            elif rating in {"yes", "meh", "no"}:
                rated.append((current["source"], current["detector"], rating))
            elif rating:
                malformed += 1
            current = None

    summary: dict[str, dict[str, int]] = defaultdict(lambda: {"yes": 0, "meh": 0, "no": 0, "total": 0})
    for src, det, r in rated:
        for bucket in ("overall", f"source:{src}", f"detector:{det}"):
            summary[bucket][r] += 1
            summary[bucket]["total"] += 1
    out = dict(summary)
    if malformed:
        out["_malformed"] = {"total": malformed}
    if excluded:
        out["_excluded"] = {"total": excluded}
    return out


def format_score_summary(summary: dict[str, dict[str, int]]) -> str:
    buckets = [k for k in summary if not k.startswith("_")]
    if not buckets:
        lines = ["No rated notices found (expected 'rating: yes|meh|no')."]
    else:
        lines = ["Bucket | yes | meh | no | total | precision (yes/total)", "---|---:|---:|---:|---:|---:"]
        for bucket in sorted(buckets, key=lambda k: (k != "overall", k)):
            c = summary[bucket]
            prec = c["yes"] / c["total"] if c["total"] else 0.0
            lines.append(f"{bucket} | {c['yes']} | {c['meh']} | {c['no']} | {c['total']} | {prec:.3f}")
    if "_excluded" in summary:
        lines.append(f"Excluded from precision (adapted/cleared follow-ups): {summary['_excluded']['total']}")
    if "_malformed" in summary:
        lines.append(f"Malformed ratings (expected yes|meh|no): {summary['_malformed']['total']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only P0 noticing replay over sidecar, CI, and test logs.")
    parser.add_argument("--db", type=Path, default=None, help="Path to telemetry SQLite DB (default: Menhir sidecar).")
    parser.add_argument("--no-db", action="store_true", help="Skip reading the SQLite sidecar.")
    parser.add_argument("--ci-log", type=Path, default=None, help="Path to GitHub CI runs JSONL snapshot.")
    parser.add_argument("--test-log", type=Path, default=None, help="Path to local pytest timing JSONL log.")
    parser.add_argument("--days", type=int, default=10, help="Scored evaluation window in days (default: 10).")
    parser.add_argument("--warmup-days", type=int, default=4, help="Warm-up window in days (default: 4).")
    parser.add_argument(
        "--sources",
        default=",".join(ALL_SOURCES),
        help="Comma-separated sources: llm,failures,revisions,mcp,ci,tests",
    )
    parser.add_argument("--detector", choices=("shift", "cusum", "both"), default="shift")
    parser.add_argument("--namespace", default=None, help="Optional namespace filter for mcp_events.")
    parser.add_argument("--include-bench", action="store_true", help="Include bench/eval LLM rows (run_id set).")
    parser.add_argument("--out", type=Path, default=Path("noticing-replay-out"), help="Output directory.")
    parser.add_argument("--score", type=Path, default=None, help="Score ratings in an existing notices.md file.")
    args = parser.parse_args(argv)

    if args.score is not None:
        if not args.score.is_file():
            print(f"error: --score file not found: {args.score}", file=sys.stderr)
            return 2
        summary = score_ratings(args.score)
        print(format_score_summary(summary))
        return 1 if "_malformed" in summary else 0

    for flag, path in (("--db", None if args.no_db else args.db), ("--ci-log", args.ci_log), ("--test-log", args.test_log)):
        if path is not None and not path.is_file():
            print(f"error: {flag} path does not exist or is not a file: {path}", file=sys.stderr)
            return 2

    db_path = None if args.no_db else (args.db or default_telemetry_db_path())
    notices, stats, engine, score_since, until = run_replay(
        db_path=db_path,
        ci_log=args.ci_log,
        test_log=args.test_log,
        sources=args.sources.split(","),
        days=args.days,
        warmup_days=args.warmup_days,
        detector=args.detector,
        namespace=args.namespace,
        include_bench=args.include_bench,
    )
    write_report(args.out, notices, stats, engine, score_since=score_since, until=until)
    print(f"Wrote {len(notices)} notice(s) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
