"""Read-only adapters turning Menhir sidecar tables and CI/test logs into Observations.

Privacy / erasure invariant:
    Adapters read ONLY identifier-shaped and numeric columns. They NEVER read
    free-text columns (``error``, ``details_json``, ``provider_usage_json``,
    ``old_value``, ``new_value``, ``payload_preview``, command lines, or test
    tracebacks). Every string token passes through :func:`normalize_token` or
    :func:`normalize_endpoint`.
"""

from __future__ import annotations

import heapq
import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from menhir.domain.noticing import (
    Observation,
    Outcome,
    ValueKind,
    ensure_utc,
    normalize_endpoint,
    normalize_token,
    parse_timestamp,
)

#: Revision fields excluded from noticing (mirrors LIFECYCLE_FIELDS).
_EXCLUDED_REVISION_FIELDS = frozenset({"scope"})

#: Namespace prefixes used by ephemeral eval/benchmark/sprint/e2e runs.
_EPHEMERAL_NAMESPACE_PREFIXES: tuple[str, ...] = (
    "sprint_",
    "lme_",
    "bench_",
    "eval_",
    "smoke_",
    "e2e_",
    "e2e-",
)


def _is_ephemeral_namespace(ns: str) -> bool:
    if ns.startswith(_EPHEMERAL_NAMESPACE_PREFIXES):
        return True
    # Match numbered e2e test namespaces such as e2e12_#, e2e13s_#.
    return len(ns) >= 4 and ns.startswith("e2e") and ns[3].isdigit()


def _normalize_ci_label(raw: str | None) -> str | None:
    """Normalize a GitHub Actions workflow or job display name into an identifier token.

    Preserves URL/path/control-char rejection while collapsing matrix punctuation
    (parentheses, commas, `` / `` separators, colons, apostrophes) into underscores.
    Unexpanded GitHub expression templates (``${{ ... }}``) are rejected.
    """
    if raw is None or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if "://" in stripped or "\\" in stripped or "${{" in stripped:
        return None
    cleaned = stripped
    for ch in (" / ", "/", "(", ")", ",", ":", "'", '"'):
        cleaned = cleaned.replace(ch, "_")
    return normalize_token(cleaned)


@dataclass
class AdapterStats:
    """Counters collected while reading sources for coverage reporting."""

    rows_read: dict[str, int] = field(default_factory=dict)
    observations_emitted: dict[str, int] = field(default_factory=dict)
    dropped_normalization: dict[str, int] = field(default_factory=dict)
    skipped_bench: int = 0
    missing_tables: list[str] = field(default_factory=list)

    def inc_row(self, source: str) -> None:
        self.rows_read[source] = self.rows_read.get(source, 0) + 1

    def inc_obs(self, source: str, count: int = 1) -> None:
        self.observations_emitted[source] = self.observations_emitted.get(source, 0) + count

    def inc_drop(self, source: str) -> None:
        self.dropped_normalization[source] = self.dropped_normalization.get(source, 0) + 1


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if row is None:
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _in_window(at: datetime | None, since: datetime | None, until: datetime | None) -> bool:
    if at is None:
        return False
    if since is not None and at < ensure_utc(since):
        return False
    return not (until is not None and at > ensure_utc(until))


def _normalize_repo_slug(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    parts = [p for p in raw.strip().split("/") if p]
    if not parts:
        return None
    normed = [normalize_token(p) for p in parts]
    if any(p is None for p in normed):
        return None
    return "_".join(p for p in normed if p is not None)[:64]


def _normalize_suite_label(raw: str | None) -> str | None:
    """Normalize a pytest suite identifier (e.g. ``tests/test_foo.py`` -> ``test_foo``)."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # Strip directory prefixes and .py suffix for file-based suites without leaking full paths.
    if "/" in text or "\\" in text:
        text = text.replace("\\", "/").split("/")[-1]
    text = text.removesuffix(".py")
    return normalize_token(text)


def iter_llm_usage(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    include_bench: bool = False,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``llm_usage_events`` (never reads ``error`` or usage JSON)."""
    source = "llm"
    cols = _table_columns(conn, "llm_usage_events")
    if not cols or not {"call_id", "recorded_at", "kind", "status"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("llm_usage_events")
        return

    select_cols = [
        "call_id",
        "recorded_at",
        "run_id" if "run_id" in cols else "NULL AS run_id",
        "operation" if "operation" in cols else "NULL AS operation",
        "kind",
        "model" if "model" in cols else "NULL AS model",
        "endpoint" if "endpoint" in cols else "NULL AS endpoint",
        "status",
        "duration_ms" if "duration_ms" in cols else "NULL AS duration_ms",
        "error_code" if "error_code" in cols else "NULL AS error_code",
        "service_tier" if "service_tier" in cols else "NULL AS service_tier",
    ]
    cursor = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM llm_usage_events ORDER BY recorded_at ASC, call_id ASC"
    )
    for row in cursor:
        (
            call_id,
            recorded_at,
            run_id,
            operation,
            kind,
            model,
            endpoint,
            status,
            duration_ms,
            error_code,
            service_tier,
        ) = row
        at = parse_timestamp(recorded_at)
        if not _in_window(at, since, until):
            continue
        assert at is not None
        if stats is not None:
            stats.inc_row(source)

        is_bench = bool(run_id)
        if is_bench and not include_bench:
            if stats is not None:
                stats.skipped_bench += 1
            continue

        kind_tok = normalize_token(kind or "unknown")
        op_tok = normalize_token(operation or "unknown")
        model_tok = normalize_token(model or "unknown")
        if not kind_tok or not op_tok or not model_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue

        ep_label = normalize_endpoint(endpoint)
        pop = "bench" if is_bench else "live"
        subject = f"llm/{kind_tok}/{op_tok}/{model_tok}/{ep_label}/run={pop}"
        ref = ("llm_usage_events", str(call_id))
        ctx: dict[str, str] = {"run": pop}
        tier_tok = normalize_token(service_tier)
        if tier_tok:
            ctx["service_tier"] = tier_tok

        emitted: list[Observation] = []
        status_lower = str(status or "").strip().lower()
        if status_lower == "completed":
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.OK,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )
            if duration_ms is not None and float(duration_ms) >= 0.0:
                emitted.append(
                    Observation(
                        subject=subject,
                        signal="duration_ms",
                        kind=ValueKind.NUMBER,
                        value=float(duration_ms),
                        at=at,
                        namespace="_deployment",
                        context=ctx,
                        evidence_ref=ref,
                    )
                )
        elif status_lower == "failed":
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.FAIL,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )
            if error_code:
                # Preserve colon-separated identifier segments while normalizing each segment.
                segs = [normalize_token(s) for s in str(error_code).split(":")]
                if segs and all(s is not None for s in segs):
                    emitted.append(
                        Observation(
                            subject=subject,
                            signal="error_code",
                            kind=ValueKind.CATEGORY,
                            value=":".join(s for s in segs if s is not None)[:64],
                            at=at,
                            namespace="_deployment",
                            context=ctx,
                            evidence_ref=ref,
                        )
                    )

        if tier_tok:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="service_tier",
                    kind=ValueKind.CATEGORY,
                    value=tier_tok,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )

        emitted.append(
            Observation(
                subject=subject,
                signal="calls",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace="_deployment",
                context=ctx,
                evidence_ref=ref,
            )
        )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def iter_failures(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``failure_events`` (never reads ``error`` or ``details_json``)."""
    source = "failures"
    cols = _table_columns(conn, "failure_events")
    if not cols or not {"id", "recorded_at", "operation"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("failure_events")
        return

    select_cols = [
        "id",
        "recorded_at",
        "operation",
        "classification" if "classification" in cols else "NULL AS classification",
        "error_type" if "error_type" in cols else "NULL AS error_type",
        "processing_attempt" if "processing_attempt" in cols else "NULL AS processing_attempt",
    ]
    cursor = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM failure_events ORDER BY recorded_at ASC, id ASC"
    )
    for row in cursor:
        row_id, recorded_at, operation, classification, error_type, processing_attempt = row
        at = parse_timestamp(recorded_at)
        if not _in_window(at, since, until):
            continue
        assert at is not None
        if stats is not None:
            stats.inc_row(source)

        op_tok = normalize_token(operation)
        if not op_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue

        subject = f"ingest/{op_tok}"
        ref = ("failure_events", str(row_id))
        emitted: list[Observation] = [
            Observation(
                subject=subject,
                signal="failures",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace="_deployment",
                evidence_ref=ref,
            )
        ]

        cls_tok = normalize_token(classification or "unknown")
        err_tok = normalize_token(error_type or "unknown")
        if cls_tok and err_tok:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="error_kind",
                    kind=ValueKind.CATEGORY,
                    value=f"{cls_tok}:{err_tok}"[:64],
                    at=at,
                    namespace="_deployment",
                    evidence_ref=ref,
                )
            )

        attempt_outcome = (
            Outcome.RETRY
            if processing_attempt is not None and int(processing_attempt) > 1
            else Outcome.FAIL
        )
        emitted.append(
            Observation(
                subject=subject,
                signal="attempt",
                kind=ValueKind.OUTCOME,
                value=attempt_outcome,
                at=at,
                namespace="_deployment",
                evidence_ref=ref,
            )
        )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def iter_revisions(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``memory_revisions`` (never reads ``old_value`` / ``new_value``)."""
    source = "revisions"
    cols = _table_columns(conn, "memory_revisions")
    if not cols or not {"id", "recorded_at", "node_uuid", "field", "changed_by"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("memory_revisions")
        return

    cursor = conn.execute(
        "SELECT id, recorded_at, node_uuid, field, changed_by "
        "FROM memory_revisions ORDER BY recorded_at ASC, id ASC"
    )
    for row in cursor:
        row_id, recorded_at, node_uuid, field_name, changed_by = row
        at = parse_timestamp(recorded_at)
        if not _in_window(at, since, until):
            continue
        assert at is not None
        if stats is not None:
            stats.inc_row(source)

        field_tok = normalize_token(field_name)
        if not field_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue
        if field_tok in _EXCLUDED_REVISION_FIELDS:
            continue

        subject = f"revision/{field_tok}"
        ref = ("memory_revisions", str(row_id))
        emitted: list[Observation] = [
            Observation(
                subject=subject,
                signal="revisions",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace="_deployment",
                evidence_ref=ref,
            )
        ]

        changer_tok = normalize_token(changed_by)
        if changer_tok:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="changed_by",
                    kind=ValueKind.CATEGORY,
                    value=changer_tok,
                    at=at,
                    namespace="_deployment",
                    evidence_ref=ref,
                )
            )

        # Read-time only per-node repetition signal (never persisted in P1).
        if node_uuid and isinstance(node_uuid, str) and node_uuid.strip():
            # Keep an opaque short hash rather than raw node_uuid in the subject.
            node_key = normalize_endpoint(f"node://{node_uuid.strip()}")
            emitted.append(
                Observation(
                    subject=f"revision/{field_tok}/{node_key}",
                    signal="revisions",
                    kind=ValueKind.CATEGORY,
                    value=field_tok,
                    at=at,
                    namespace="_deployment",
                    context={"repeat_only": "1"},
                    evidence_ref=ref,
                )
            )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def iter_mcp_events(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    namespace: str | None = None,
    include_bench: bool = False,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``mcp_events`` (never reads ``error`` or ``payload_preview``)."""
    source = "mcp"
    cols = _table_columns(conn, "mcp_events")
    if not cols or not {"id", "started_at", "duration_ms", "operation", "success"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("mcp_events")
        return

    select_cols = [
        "id",
        "started_at",
        "duration_ms",
        "operation",
        "success",
        "stage" if "stage" in cols else "NULL AS stage",
        "namespace" if "namespace" in cols else "NULL AS namespace",
        "client_name" if "client_name" in cols else "NULL AS client_name",
    ]
    cursor = conn.execute(
        f"SELECT {', '.join(select_cols)} FROM mcp_events ORDER BY started_at ASC, id ASC"
    )
    for row in cursor:
        row_id, started_at, duration_ms, operation, success, stage, row_ns, client_name = row
        at = parse_timestamp(started_at)
        if not _in_window(at, since, until):
            continue
        assert at is not None
        if stats is not None:
            stats.inc_row(source)

        ns_tok = normalize_token(row_ns) if row_ns else "default"
        if not ns_tok:
            ns_tok = "default"
        if not include_bench and namespace is None and _is_ephemeral_namespace(ns_tok):
            if stats is not None:
                stats.skipped_bench += 1
            continue
        if namespace is not None and ns_tok != namespace:
            continue

        op_tok = normalize_token(operation)
        if not op_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue

        subject = f"tool/{op_tok}"
        ref = ("mcp_events", str(row_id))
        ctx: dict[str, str] = {}
        client_tok = normalize_token(client_name)
        if client_tok:
            ctx["client"] = client_tok

        stage_tok = normalize_token(stage) if stage else None
        emitted: list[Observation] = []

        if int(success) == 1:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.OK,
                    at=at,
                    namespace=ns_tok,
                    context=ctx,
                    evidence_ref=ref,
                )
            )
            if duration_ms is not None and float(duration_ms) >= 0.0:
                emitted.append(
                    Observation(
                        subject=subject,
                        signal="duration_ms",
                        kind=ValueKind.NUMBER,
                        value=float(duration_ms),
                        at=at,
                        namespace=ns_tok,
                        context=ctx,
                        evidence_ref=ref,
                    )
                )
        else:
            # Denied calls are auth rejections, not failures of the tool's work.
            if stage_tok != "denied":
                emitted.append(
                    Observation(
                        subject=subject,
                        signal="outcome",
                        kind=ValueKind.OUTCOME,
                        value=Outcome.FAIL,
                        at=at,
                        namespace=ns_tok,
                        context=ctx,
                        evidence_ref=ref,
                    )
                )
                if stage_tok:
                    emitted.append(
                        Observation(
                            subject=subject,
                            signal="error_kind",
                            kind=ValueKind.CATEGORY,
                            value=stage_tok,
                            at=at,
                            namespace=ns_tok,
                            context=ctx,
                            evidence_ref=ref,
                        )
                    )

        emitted.append(
            Observation(
                subject=subject,
                signal="calls",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace=ns_tok,
                context=ctx,
                evidence_ref=ref,
            )
        )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def iter_restart_markers(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[datetime]:
    """Return sorted UTC timestamps of server restarts from ``lifecycle_events``."""
    cols = _table_columns(conn, "lifecycle_events")
    if not cols or not {"recorded_at", "phase"}.issubset(cols):
        return []

    cursor = conn.execute(
        "SELECT recorded_at FROM lifecycle_events "
        "WHERE phase = 'runtime_init' ORDER BY recorded_at ASC"
    )
    markers: list[datetime] = []
    for (recorded_at,) in cursor:
        at = parse_timestamp(recorded_at)
        if _in_window(at, since, until):
            assert at is not None
            markers.append(at)
    return markers


def _iter_jsonl_records(source: Path | Iterable[str]) -> Iterator[dict]:
    if isinstance(source, Path):
        if not source.exists():
            return
        with source.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    else:
        for line in source:
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def iter_ci_runs(
    source_path: Path | Iterable[str],
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from a local GitHub Actions CI-run JSONL snapshot.

    Expected fields (identifier/number-only):
        ``repo``, ``workflow``, ``job``, ``run_id``, ``job_id``,
        ``started_at`` / ``completed_at``, ``duration_ms``, ``conclusion``,
        optional ``event``, ``branch_kind``.
    """
    source = "ci"
    records = list(_iter_jsonl_records(source_path))
    parsed: list[tuple[datetime, dict]] = []
    for rec in records:
        at = parse_timestamp(rec.get("completed_at") or rec.get("started_at"))
        if _in_window(at, since, until):
            assert at is not None
            parsed.append((at, rec))
    parsed.sort(key=lambda item: (item[0], str(item[1].get("run_id", "")), str(item[1].get("job_id", ""))))

    for at, rec in parsed:
        if stats is not None:
            stats.inc_row(source)
        repo_tok = _normalize_repo_slug(rec.get("repo"))
        wf_tok = _normalize_ci_label(rec.get("workflow"))
        job_tok = _normalize_ci_label(rec.get("job"))
        if not repo_tok or not wf_tok or not job_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue

        subject = f"ci/{repo_tok}/{wf_tok}/{job_tok}"
        run_id = str(rec.get("run_id", "0"))
        job_id = str(rec.get("job_id", "0"))
        ref = ("ci_runs", f"{run_id}:{job_id}")
        ctx: dict[str, str] = {}
        ev_tok = normalize_token(rec.get("event"))
        if ev_tok:
            ctx["event"] = ev_tok
        bk_tok = normalize_token(rec.get("branch_kind"))
        if bk_tok:
            ctx["branch_kind"] = bk_tok

        conclusion = normalize_token(rec.get("conclusion") or "unknown") or "unknown"
        duration_ms = rec.get("duration_ms")
        emitted: list[Observation] = []

        if conclusion == "success":
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.OK,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )
            if duration_ms is not None and float(duration_ms) >= 0.0:
                emitted.append(
                    Observation(
                        subject=subject,
                        signal="duration_ms",
                        kind=ValueKind.NUMBER,
                        value=float(duration_ms),
                        at=at,
                        namespace="_deployment",
                        context=ctx,
                        evidence_ref=ref,
                    )
                )
        elif conclusion in {"failure", "timed_out", "startup_failure", "action_required"}:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.FAIL,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )
            emitted.append(
                Observation(
                    subject=subject,
                    signal="conclusion",
                    kind=ValueKind.CATEGORY,
                    value=conclusion,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )
        elif conclusion == "cancelled":
            emitted.append(
                Observation(
                    subject=subject,
                    signal="conclusion",
                    kind=ValueKind.CATEGORY,
                    value=conclusion,
                    at=at,
                    namespace="_deployment",
                    context=ctx,
                    evidence_ref=ref,
                )
            )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def iter_test_runs(
    source_path: Path | Iterable[str],
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from a local pytest timing JSONL log.

    Expected fields (identifier/number-only):
        ``run_id``, ``repo``, ``suite``, ``at``, ``duration_ms``, ``exit_code``,
        optional ``collected``, ``passed``, ``failed``, ``skipped``, ``errors``.
    """
    source = "tests"
    records = list(_iter_jsonl_records(source_path))
    parsed: list[tuple[datetime, dict]] = []
    for rec in records:
        at = parse_timestamp(rec.get("at"))
        if _in_window(at, since, until):
            assert at is not None
            parsed.append((at, rec))
    parsed.sort(key=lambda item: (item[0], str(item[1].get("run_id", ""))))

    for at, rec in parsed:
        if stats is not None:
            stats.inc_row(source)
        repo_tok = _normalize_repo_slug(rec.get("repo") or "menhir")
        suite_tok = _normalize_suite_label(rec.get("suite"))
        if not repo_tok or not suite_tok:
            if stats is not None:
                stats.inc_drop(source)
            continue

        subject = f"test/{repo_tok}/{suite_tok}"
        ref = ("test_runs", str(rec.get("run_id", "0")))
        exit_code = int(rec.get("exit_code", 0))
        duration_ms = rec.get("duration_ms")
        collected = rec.get("collected")
        skipped = rec.get("skipped")

        emitted: list[Observation] = [
            Observation(
                subject=subject,
                signal="outcome",
                kind=ValueKind.OUTCOME,
                value=Outcome.OK if exit_code == 0 else Outcome.FAIL,
                at=at,
                namespace="_deployment",
                evidence_ref=ref,
            ),
            Observation(
                subject=subject,
                signal="runs",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace="_deployment",
                evidence_ref=ref,
            ),
        ]

        if exit_code == 0 and duration_ms is not None and float(duration_ms) >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="duration_ms",
                    kind=ValueKind.NUMBER,
                    value=float(duration_ms),
                    at=at,
                    namespace="_deployment",
                    evidence_ref=ref,
                )
            )
        if collected is not None and float(collected) >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="test_count",
                    kind=ValueKind.NUMBER,
                    value=float(collected),
                    at=at,
                    namespace="_deployment",
                    evidence_ref=ref,
                )
            )
        if skipped is not None and float(skipped) >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="skipped_count",
                    kind=ValueKind.NUMBER,
                    value=float(skipped),
                    at=at,
                    namespace="_deployment",
                    evidence_ref=ref,
                )
            )

        if stats is not None:
            stats.inc_obs(source, len(emitted))
        yield from emitted


def merge_streams(*streams: Iterable[Observation]) -> Iterator[Observation]:
    """Deterministically heap-merge time-ordered Observation streams."""
    heap: list[tuple[datetime, str, str, tuple[str, str], int, Observation, Iterator[Observation]]] = []
    for idx, stream in enumerate(streams):
        it = iter(stream)
        first = next(it, None)
        if first is not None:
            heapq.heappush(
                heap,
                (ensure_utc(first.at), first.subject, first.signal, first.evidence_ref, idx, first, it),
            )

    while heap:
        _, _, _, _, idx, obs, it = heapq.heappop(heap)
        yield obs
        nxt = next(it, None)
        if nxt is not None:
            heapq.heappush(
                heap,
                (ensure_utc(nxt.at), nxt.subject, nxt.signal, nxt.evidence_ref, idx, nxt, it),
            )
