"""Read-only adapters turning Menhir sidecar tables and CI/test logs into Observations.

Privacy / erasure invariant:
    Adapters read ONLY identifier-shaped and numeric columns. They NEVER read
    free-text columns (``error``, ``details_json``, ``provider_usage_json``,
    ``old_value``, ``new_value``, ``payload_preview``, command lines, or test
    tracebacks). Every string token passes through :func:`normalize_token` or
    :func:`normalize_endpoint`.

Robustness invariant:
    A malformed row, record, or log never raises out of an adapter iterator. It is
    skipped and counted in :attr:`AdapterStats.skipped_rows`.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import re
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from menhir.domain.noticing import (
    MAX_TOKEN_LEN,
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
    "sprint-",
)

#: Raw namespace shape accepted from ``mcp_events`` (never normalized).
_RAW_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

#: Reserved pseudo-namespace for deployment-wide sources.
_DEPLOYMENT_NAMESPACE = "_deployment"

#: Identifier-shaped evidence-key part kept verbatim (otherwise replaced by a short hash).
_KEY_PART_RE = re.compile(r"^[a-z0-9_.-]+$")

#: Slack applied to SQL time-window bounds so mixed UTC offsets cannot hide in-window rows;
#: the exact Python filter remains the backstop.
_SQL_WINDOW_SLACK = timedelta(days=1)

#: pytest exit codes: 0 ok, 1 tests failed, 2/3/4 interrupted/internal/usage error, 5 no tests collected.
_PYTEST_ERROR_CODES = frozenset({2, 3, 4})
_PYTEST_NO_TESTS = 5


def _is_ephemeral_namespace(ns: str) -> bool:
    ns = ns.lower()
    if ns.startswith(_EPHEMERAL_NAMESPACE_PREFIXES):
        return True
    # Match numbered e2e test namespaces such as e2e12_#, e2e13s_#.
    return len(ns) >= 4 and ns.startswith("e2e") and ns[3].isdigit()


def _normalize_ci_label(raw: str | None) -> str | None:
    """Normalize a GitHub Actions workflow or job display name into an identifier token.

    Preserves URL/path/control-char rejection while collapsing matrix punctuation
    (parentheses, commas, `` / `` separators, colons, apostrophes, ``&``, ``+``, ``=``)
    into underscores. Unexpanded GitHub expression templates (``${{ ... }}``) are rejected.
    """
    if raw is None or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    if "://" in stripped or "\\" in stripped or "${{" in stripped:
        return None
    cleaned = stripped
    for ch in (" / ", "/", "(", ")", ",", ":", "'", '"', "&", "+", "="):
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
    skipped_rows: dict[str, int] = field(default_factory=dict)

    def inc_row(self, source: str) -> None:
        self.rows_read[source] = self.rows_read.get(source, 0) + 1

    def inc_obs(self, source: str, count: int = 1) -> None:
        self.observations_emitted[source] = self.observations_emitted.get(source, 0) + count

    def inc_drop(self, source: str) -> None:
        self.dropped_normalization[source] = self.dropped_normalization.get(source, 0) + 1

    def inc_skip(self, source: str, reason: str) -> None:
        key = f"{source}:{reason}"
        self.skipped_rows[key] = self.skipped_rows.get(key, 0) + 1


def _skip(stats: AdapterStats | None, source: str, reason: str) -> None:
    if stats is not None:
        stats.inc_skip(source, reason)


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


def _finite(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` for NULL / non-numeric / inf / nan."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def _as_int(value: Any) -> int | None:
    num = _finite(value)
    if num is None:
        return None
    try:
        return int(num)
    except (OverflowError, ValueError):
        return None


def _key_part(raw: Any, limit: int = MAX_TOKEN_LEN) -> str:
    """Return an identifier-shaped lowercase evidence-key part.

    Identifier-shaped values are kept verbatim (lowercased); anything else becomes a short sha256 hex.
    """
    text = str(raw).strip().lower()
    if text and len(text) <= limit and _KEY_PART_RE.fullmatch(text):
        return text
    return hashlib.sha256(str(raw).encode("utf-8", "replace")).hexdigest()[:16]


def _clip(value: str, limit: int = MAX_TOKEN_LEN) -> str:
    """Shorten ``value`` to ``limit`` chars, appending a hash suffix so distinct values stay distinct."""
    if len(value) <= limit:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return f"{value[: limit - 9].rstrip('_')}_{digest}"


def _ts_expr(column: str) -> str:
    """SQL expression that orders mixed ``T`` / space separated timestamps consistently."""
    return f"replace({column}, 'T', ' ')"


def _window_sql(column: str, since: datetime | None, until: datetime | None) -> tuple[list[str], list[str]]:
    """Return SQL WHERE fragments + params approximating the time window (with slack).

    Timestamps are stored as ISO-8601 text (``T`` or space separated, optionally with an offset), so the
    first 19 characters compare lexicographically as UTC-ish wall-clock. Bounds are widened by
    ``_SQL_WINDOW_SLACK`` so offset-bearing rows are never wrongly excluded; the exact Python filter
    (``_in_window``) remains authoritative.
    """
    clauses: list[str] = []
    params: list[str] = []
    key = f"substr({_ts_expr(column)}, 1, 19)"
    if since is not None:
        clauses.append(f"{key} >= ?")
        params.append((ensure_utc(since) - _SQL_WINDOW_SLACK).strftime("%Y-%m-%d %H:%M:%S"))
    if until is not None:
        clauses.append(f"{key} <= ?")
        params.append((ensure_utc(until) + _SQL_WINDOW_SLACK).strftime("%Y-%m-%d %H:%M:%S"))
    return clauses, params


def _select_rows(
    conn: sqlite3.Connection,
    sql: str,
    params: list[Any],
    stats: AdapterStats | None,
    source: str,
) -> Iterator[tuple]:
    """Iterate query rows; a database error mid-read ends the source and is counted, never raised."""
    try:
        cursor = conn.execute(sql, params)
        for row in cursor:
            yield row
    except sqlite3.Error:
        _skip(stats, source, "sqlite_error")


def _normalize_repo_slug(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    parts = [p for p in raw.strip().split("/") if p]
    if not parts:
        return None
    normed = [normalize_token(p) for p in parts]
    if any(p is None for p in normed):
        return None
    return _clip("_".join(p for p in normed if p is not None))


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


def _row_time(
    raw: Any,
    since: datetime | None,
    until: datetime | None,
    stats: AdapterStats | None,
    source: str,
) -> datetime | None:
    """Parse a row timestamp; return it only when in window. Unparseable values are counted."""
    at = parse_timestamp(raw) if isinstance(raw, str) else None
    if at is None:
        _skip(stats, source, "bad_timestamp")
        return None
    if not _in_window(at, since, until):
        return None
    return at


def _llm_row(
    row: tuple,
    since: datetime | None,
    until: datetime | None,
    include_bench: bool,
    stats: AdapterStats | None,
) -> list[Observation]:
    source = "llm"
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
    at = _row_time(recorded_at, since, until, stats, source)
    if at is None:
        return []
    if stats is not None:
        stats.inc_row(source)

    is_bench = bool(run_id)
    if is_bench and not include_bench:
        if stats is not None:
            stats.skipped_bench += 1
        return []

    kind_tok = normalize_token(kind or "unknown")
    op_tok = normalize_token(operation or "unknown")
    model_tok = normalize_token(model or "unknown")
    if not kind_tok or not op_tok or not model_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []

    ep_label = normalize_endpoint(endpoint)
    pop = "bench" if is_bench else "live"
    subject = f"llm/{kind_tok}/{op_tok}/{model_tok}/{ep_label}/run={pop}"
    ref = ("llm_usage_events", _key_part(call_id))
    ctx: dict[str, str] = {"run": pop}
    tier_tok = normalize_token(service_tier)
    if tier_tok:
        ctx["service_tier"] = tier_tok

    emitted: list[Observation] = []
    status_lower = str(status or "").strip().lower()
    duration = _finite(duration_ms)
    if status_lower == "completed":
        emitted.append(
            Observation(
                subject=subject,
                signal="outcome",
                kind=ValueKind.OUTCOME,
                value=Outcome.OK,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                context=ctx,
                evidence_ref=ref,
            )
        )
        if duration is not None and duration >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="duration_ms",
                    kind=ValueKind.NUMBER,
                    value=duration,
                    at=at,
                    namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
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
                        value=_clip(":".join(s for s in segs if s is not None)),
                        at=at,
                        namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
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
            namespace=_DEPLOYMENT_NAMESPACE,
            context=ctx,
            evidence_ref=ref,
        )
    )
    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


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
    try:
        cols = _table_columns(conn, "llm_usage_events")
    except sqlite3.Error:
        cols = set()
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
    clauses, params = _window_sql("recorded_at", since, until)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT {', '.join(select_cols)} FROM llm_usage_events{where} "
        f"ORDER BY {_ts_expr('recorded_at')} ASC, call_id ASC"
    )
    for row in _select_rows(conn, sql, params, stats, source):
        try:
            emitted = _llm_row(row, since, until, include_bench, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


def _failure_row(
    row: tuple,
    since: datetime | None,
    until: datetime | None,
    stats: AdapterStats | None,
) -> list[Observation]:
    source = "failures"
    row_id, recorded_at, operation, classification, error_type, processing_attempt = row
    at = _row_time(recorded_at, since, until, stats, source)
    if at is None:
        return []
    if stats is not None:
        stats.inc_row(source)

    op_tok = normalize_token(operation)
    if not op_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []

    subject = f"ingest/{op_tok}"
    ref = ("failure_events", _key_part(row_id))
    emitted: list[Observation] = [
        Observation(
            subject=subject,
            signal="failures",
            kind=ValueKind.OCCURRENCE,
            value=None,
            at=at,
            namespace=_DEPLOYMENT_NAMESPACE,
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
                value=_clip(f"{cls_tok}:{err_tok}"),
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )

    attempt = _as_int(processing_attempt)
    attempt_outcome = Outcome.RETRY if attempt is not None and attempt > 1 else Outcome.FAIL
    emitted.append(
        Observation(
            subject=subject,
            signal="attempt",
            kind=ValueKind.OUTCOME,
            value=attempt_outcome,
            at=at,
            namespace=_DEPLOYMENT_NAMESPACE,
            evidence_ref=ref,
        )
    )
    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


def iter_failures(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``failure_events`` (never reads ``error`` or ``details_json``)."""
    source = "failures"
    try:
        cols = _table_columns(conn, "failure_events")
    except sqlite3.Error:
        cols = set()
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
    clauses, params = _window_sql("recorded_at", since, until)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT {', '.join(select_cols)} FROM failure_events{where} "
        f"ORDER BY {_ts_expr('recorded_at')} ASC, id ASC"
    )
    for row in _select_rows(conn, sql, params, stats, source):
        try:
            emitted = _failure_row(row, since, until, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


def _revision_row(
    row: tuple,
    since: datetime | None,
    until: datetime | None,
    stats: AdapterStats | None,
) -> list[Observation]:
    source = "revisions"
    row_id, recorded_at, node_uuid, field_name, changed_by = row
    at = _row_time(recorded_at, since, until, stats, source)
    if at is None:
        return []
    if stats is not None:
        stats.inc_row(source)

    field_tok = normalize_token(field_name)
    if not field_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []
    if field_tok in _EXCLUDED_REVISION_FIELDS:
        return []

    subject = f"revision/{field_tok}"
    ref = ("memory_revisions", _key_part(row_id))
    emitted: list[Observation] = [
        Observation(
            subject=subject,
            signal="revisions",
            kind=ValueKind.OCCURRENCE,
            value=None,
            at=at,
            namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
                context={"repeat_only": "1"},
                evidence_ref=ref,
            )
        )

    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


def iter_revisions(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``memory_revisions`` (never reads ``old_value`` / ``new_value``)."""
    source = "revisions"
    try:
        cols = _table_columns(conn, "memory_revisions")
    except sqlite3.Error:
        cols = set()
    if not cols or not {"id", "recorded_at", "node_uuid", "field", "changed_by"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("memory_revisions")
        return

    clauses, params = _window_sql("recorded_at", since, until)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT id, recorded_at, node_uuid, field, changed_by "
        f"FROM memory_revisions{where} ORDER BY {_ts_expr('recorded_at')} ASC, id ASC"
    )
    for row in _select_rows(conn, sql, params, stats, source):
        try:
            emitted = _revision_row(row, since, until, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


def _mcp_row(
    row: tuple,
    since: datetime | None,
    until: datetime | None,
    namespace: str | None,
    include_bench: bool,
    stats: AdapterStats | None,
) -> list[Observation]:
    source = "mcp"
    row_id, started_at, duration_ms, operation, success, stage, row_ns, client_name, refused = row
    at = _row_time(started_at, since, until, stats, source)
    if at is None:
        return []
    if stats is not None:
        stats.inc_row(source)

    # Raw namespace identity: stored exactly as recorded, never normalized.
    if row_ns is None or row_ns == "":
        ns = "default"
    elif not isinstance(row_ns, str) or not _RAW_NAMESPACE_RE.fullmatch(row_ns):
        _skip(stats, source, "invalid_namespace")
        return []
    elif row_ns == _DEPLOYMENT_NAMESPACE:
        _skip(stats, source, "reserved_namespace")
        return []
    else:
        ns = row_ns

    if not include_bench and namespace is None and _is_ephemeral_namespace(ns):
        if stats is not None:
            stats.skipped_bench += 1
        return []
    if namespace is not None and ns != namespace:
        return []

    op_tok = normalize_token(operation)
    if not op_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []

    succ = _as_int(success)
    if succ is None:
        _skip(stats, source, "bad_success")
        return []

    subject = f"tool/{op_tok}"
    ref = ("mcp_events", _key_part(row_id))
    ctx: dict[str, str] = {}
    client_tok = normalize_token(client_name)
    if client_tok:
        ctx["client"] = client_tok

    stage_tok = normalize_token(stage) if stage else None
    duration = _finite(duration_ms)
    emitted: list[Observation] = []

    if succ == 1:
        emitted.append(
            Observation(
                subject=subject,
                signal="outcome",
                kind=ValueKind.OUTCOME,
                value=Outcome.OK,
                at=at,
                namespace=ns,
                context=ctx,
                evidence_ref=ref,
            )
        )
        if duration is not None and duration >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="duration_ms",
                    kind=ValueKind.NUMBER,
                    value=duration,
                    at=at,
                    namespace=ns,
                    context=ctx,
                    evidence_ref=ref,
                )
            )
    else:
        # Denied calls and tool refusals are policy rejections, not failures of the tool's work.
        is_refused = _as_int(refused) == 1
        if is_refused:
            _skip(stats, source, "refused")
        if stage_tok != "denied" and not is_refused:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="outcome",
                    kind=ValueKind.OUTCOME,
                    value=Outcome.FAIL,
                    at=at,
                    namespace=ns,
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
                        namespace=ns,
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
            namespace=ns,
            context=ctx,
            evidence_ref=ref,
        )
    )
    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


def iter_mcp_events(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    namespace: str | None = None,
    include_bench: bool = False,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``mcp_events`` (never reads ``error`` or ``payload_preview``).

    Only tool-call rows (``kind = 'tool'``) are read when the ``kind`` column exists. The raw
    ``namespace`` column value is carried through unchanged (NULL/empty -> ``default``); invalid or
    reserved (``_deployment``) values are skipped and counted. ``namespace`` filters by exact equality.
    """
    source = "mcp"
    try:
        cols = _table_columns(conn, "mcp_events")
    except sqlite3.Error:
        cols = set()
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
        "CASE WHEN error = 'McpToolRefusal' THEN 1 ELSE 0 END AS refused"
        if "error" in cols
        else "0 AS refused",
    ]
    clauses, params = _window_sql("started_at", since, until)
    if "kind" in cols:
        clauses.append("kind = 'tool'")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT {', '.join(select_cols)} FROM mcp_events{where} "
        f"ORDER BY {_ts_expr('started_at')} ASC, id ASC"
    )
    for row in _select_rows(conn, sql, params, stats, source):
        try:
            emitted = _mcp_row(row, since, until, namespace, include_bench, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


_LIFECYCLE_PAIRS: tuple[tuple[str, str], ...] = (
    ("runtime_init", "new_session"),
    ("runtime_init", "preflight"),
    ("circuit_breaker", "closed->open"),
    ("ingest_worker", "add_episode_timeout_wrapper"),
    ("ingest_worker", "episode_ready"),
    ("ingest_worker", "episode_failed"),
)


def _lifecycle_row(
    row: tuple,
    since: datetime | None,
    until: datetime | None,
    stats: AdapterStats | None,
) -> list[Observation]:
    source = "lifecycle"
    row_id, recorded_at, phase, event, status = row
    at = _row_time(recorded_at, since, until, stats, source)
    if at is None:
        return []
    if stats is not None:
        stats.inc_row(source)

    ref = ("lifecycle_events", _key_part(row_id))
    st = str(status).strip().lower() if status is not None else ""
    emitted: list[Observation] = []

    def _obs(subject: str, signal: str, kind: ValueKind, value: Any) -> None:
        emitted.append(
            Observation(
                subject=subject,
                signal=signal,
                kind=kind,
                value=value,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )

    if phase == "runtime_init" and event == "new_session" and st == "completed":
        _obs("runtime/startup", "occurrence", ValueKind.OCCURRENCE, None)
    elif phase == "runtime_init" and event == "preflight" and st == "degraded":
        _obs("runtime/preflight_degraded", "occurrence", ValueKind.OCCURRENCE, None)
    elif phase == "circuit_breaker" and event == "closed->open":
        _obs("runtime/breaker_open", "occurrence", ValueKind.OCCURRENCE, None)
    elif phase == "ingest_worker" and event == "add_episode_timeout_wrapper":
        if st == "completed":
            _obs("ingest/add_episode", "outcome", ValueKind.OUTCOME, Outcome.OK)
        elif st in {"failed", "timeout"}:
            _obs("ingest/add_episode", "outcome", ValueKind.OUTCOME, Outcome.FAIL)
            _obs("ingest/add_episode", "status", ValueKind.CATEGORY, st)
    elif phase == "ingest_worker" and event == "episode_ready" and st == "completed":
        _obs("ingest/episode", "outcome", ValueKind.OUTCOME, Outcome.OK)
    elif phase == "ingest_worker" and event == "episode_failed" and st == "failed":
        _obs("ingest/episode", "outcome", ValueKind.OUTCOME, Outcome.FAIL)

    if not emitted:
        _skip(stats, source, "ignored")
        return []
    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


def iter_lifecycle_events(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
    *,
    stats: AdapterStats | None = None,
) -> Iterator[Observation]:
    """Yield Observations from ``lifecycle_events`` (never reads ``details_json``)."""
    source = "lifecycle"
    try:
        cols = _table_columns(conn, "lifecycle_events")
    except sqlite3.Error:
        cols = set()
    if not cols or not {"id", "recorded_at", "phase", "event", "status"}.issubset(cols):
        if stats is not None:
            stats.missing_tables.append("lifecycle_events")
        return

    clauses, params = _window_sql("recorded_at", since, until)
    pair_sql = " OR ".join("(phase = ? AND event = ?)" for _ in _LIFECYCLE_PAIRS)
    clauses.append(f"({pair_sql})")
    for phase, event in _LIFECYCLE_PAIRS:
        params.extend([phase, event])
    sql = (
        "SELECT id, recorded_at, phase, event, status FROM lifecycle_events "
        f"WHERE {' AND '.join(clauses)} ORDER BY {_ts_expr('recorded_at')} ASC, id ASC"
    )
    for row in _select_rows(conn, sql, params, stats, source):
        try:
            emitted = _lifecycle_row(row, since, until, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


def iter_restart_markers(
    conn: sqlite3.Connection,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[datetime]:
    """Return sorted UTC timestamps of server restarts from ``lifecycle_events``."""
    try:
        cols = _table_columns(conn, "lifecycle_events")
    except sqlite3.Error:
        return []
    if not cols or not {"recorded_at", "phase"}.issubset(cols):
        return []

    clauses, params = _window_sql("recorded_at", since, until)
    clauses.insert(0, "phase = 'runtime_init'")
    sql = (
        "SELECT recorded_at FROM lifecycle_events "
        f"WHERE {' AND '.join(clauses)} ORDER BY {_ts_expr('recorded_at')} ASC"
    )
    markers: list[datetime] = []
    for (recorded_at,) in _select_rows(conn, sql, params, None, "lifecycle"):
        at = parse_timestamp(recorded_at) if isinstance(recorded_at, str) else None
        if _in_window(at, since, until):
            assert at is not None
            markers.append(at)
    markers.sort()
    return markers


def _decode_json_line(raw: str | bytes) -> dict | None:
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    s = raw.strip().lstrip("﻿")
    if not s:
        return None
    try:
        obj = json.loads(s)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _iter_jsonl_records(
    source: Path | Iterable[str],
    stats: AdapterStats | None = None,
    stats_source: str = "jsonl",
) -> Iterator[dict]:
    """Yield dict records; bad lines, undecodable bytes, or an unreadable path are skipped and counted."""
    if isinstance(source, Path):
        try:
            if not source.exists():
                return
            fh = source.open("rb")
        except OSError:
            _skip(stats, stats_source, "unreadable_log")
            return
        try:
            with fh:
                for line in fh:
                    if not line.strip():
                        continue
                    obj = _decode_json_line(line)
                    if obj is None:
                        _skip(stats, stats_source, "bad_line")
                        continue
                    yield obj
        except OSError:
            _skip(stats, stats_source, "unreadable_log")
    else:
        for line in source:
            if not line or not line.strip():
                continue
            obj = _decode_json_line(line)
            if obj is None:
                _skip(stats, stats_source, "bad_line")
                continue
            yield obj


def _record_time(raw: Any, since: datetime | None, until: datetime | None) -> datetime | None:
    at = parse_timestamp(raw) if isinstance(raw, str) else None
    return at if _in_window(at, since, until) else None


def _ci_row(at: datetime, rec: dict, stats: AdapterStats | None) -> list[Observation]:
    source = "ci"
    if stats is not None:
        stats.inc_row(source)
    repo_tok = _normalize_repo_slug(rec.get("repo"))
    wf_tok = _normalize_ci_label(rec.get("workflow"))
    job_tok = _normalize_ci_label(rec.get("job"))
    if not repo_tok or not wf_tok or not job_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []

    base_subject = f"ci/{repo_tok}/{wf_tok}/{job_tok}"
    subject = base_subject
    branch_token = rec.get("branch_token")
    if (
        isinstance(branch_token, str)
        and branch_token.strip()
        and normalize_token(rec.get("branch_kind")) != "main"
    ):
        branch_tok = _key_part(branch_token)
        subject = f"{base_subject}/b/{branch_tok}"
    run_id = _key_part(rec.get("run_id", "0"), 31)
    job_id = _key_part(rec.get("job_id", "0"), 31)
    ref = ("ci_runs", f"{run_id}:{job_id}")
    ctx: dict[str, str] = {}
    ev_tok = normalize_token(rec.get("event"))
    if ev_tok:
        ctx["event"] = ev_tok
    bk_tok = normalize_token(rec.get("branch_kind"))
    if bk_tok:
        ctx["branch_kind"] = bk_tok
    # A new PR branch's first failure is routine; only a branch that keeps failing (repeat) is notable.
    cat_ctx = {**ctx, "repeat_only": "1"} if subject != base_subject else ctx

    conclusion = normalize_token(rec.get("conclusion") or "unknown") or "unknown"
    duration = _finite(rec.get("duration_ms"))
    emitted: list[Observation] = []

    if conclusion == "success":
        emitted.append(
            Observation(
                subject=subject,
                signal="outcome",
                kind=ValueKind.OUTCOME,
                value=Outcome.OK,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                context=ctx,
                evidence_ref=ref,
            )
        )
        if duration is not None and duration >= 0.0:
            emitted.append(
                Observation(
                    subject=subject,
                    signal="duration_ms",
                    kind=ValueKind.NUMBER,
                    value=duration,
                    at=at,
                    namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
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
                namespace=_DEPLOYMENT_NAMESPACE,
                context=cat_ctx,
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
                namespace=_DEPLOYMENT_NAMESPACE,
                context=cat_ctx,
                evidence_ref=ref,
            )
        )

    attempt = _as_int(rec.get("run_attempt"))
    if conclusion == "success" and attempt is not None and attempt > 1:
        emitted.append(
            Observation(
                subject=f"{base_subject}/flake",
                signal="flake",
                kind=ValueKind.OCCURRENCE,
                value=None,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                context=ctx,
                evidence_ref=ref,
            )
        )

    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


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
    parsed: list[tuple[datetime, dict]] = []
    for rec in _iter_jsonl_records(source_path, stats, source):
        raw_at = rec.get("completed_at") or rec.get("started_at")
        if parse_timestamp(raw_at) is None if isinstance(raw_at, str) else True:
            _skip(stats, source, "bad_timestamp")
            continue
        at = _record_time(raw_at, since, until)
        if at is not None:
            parsed.append((at, rec))
    parsed.sort(key=lambda item: (item[0], str(item[1].get("run_id", "")), str(item[1].get("job_id", ""))))

    for at, rec in parsed:
        try:
            emitted = _ci_row(at, rec, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
        yield from emitted


def _test_row(at: datetime, rec: dict, stats: AdapterStats | None) -> list[Observation]:
    source = "tests"
    if stats is not None:
        stats.inc_row(source)
    repo_tok = _normalize_repo_slug(rec.get("repo") or "menhir")
    suite_tok = _normalize_suite_label(rec.get("suite"))
    if not repo_tok or not suite_tok:
        if stats is not None:
            stats.inc_drop(source)
        return []

    exit_code = _as_int(rec.get("exit_code", 0))
    if exit_code is None:
        _skip(stats, source, "bad_exit_code")
        return []
    if exit_code == _PYTEST_NO_TESTS:
        # No tests collected: neither a pass nor a failure.
        _skip(stats, source, "no_tests_collected")
        return []

    subject = f"test/{repo_tok}/{suite_tok}"
    ref = ("test_runs", _key_part(rec.get("run_id", "0")))
    duration = _finite(rec.get("duration_ms"))
    collected = _finite(rec.get("collected"))
    skipped = _finite(rec.get("skipped"))

    emitted: list[Observation] = []
    if exit_code in _PYTEST_ERROR_CODES:
        # Interrupted / internal error / usage error: a separate `error` category, not a test FAIL.
        emitted.append(
            Observation(
                subject=subject,
                signal="error",
                kind=ValueKind.CATEGORY,
                value=f"exit_{exit_code}",
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )
    else:
        emitted.append(
            Observation(
                subject=subject,
                signal="outcome",
                kind=ValueKind.OUTCOME,
                value=Outcome.OK if exit_code == 0 else Outcome.FAIL,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )
    emitted.append(
        Observation(
            subject=subject,
            signal="runs",
            kind=ValueKind.OCCURRENCE,
            value=None,
            at=at,
            namespace=_DEPLOYMENT_NAMESPACE,
            evidence_ref=ref,
        )
    )

    if exit_code == 0 and duration is not None and duration >= 0.0:
        emitted.append(
            Observation(
                subject=subject,
                signal="duration_ms",
                kind=ValueKind.NUMBER,
                value=duration,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )
    if collected is not None and collected >= 0.0:
        emitted.append(
            Observation(
                subject=subject,
                signal="test_count",
                kind=ValueKind.NUMBER,
                value=collected,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )
    if skipped is not None and skipped >= 0.0:
        emitted.append(
            Observation(
                subject=subject,
                signal="skipped_count",
                kind=ValueKind.NUMBER,
                value=skipped,
                at=at,
                namespace=_DEPLOYMENT_NAMESPACE,
                evidence_ref=ref,
            )
        )

    if stats is not None:
        stats.inc_obs(source, len(emitted))
    return emitted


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

    Exit codes: 0 -> ok, 1 (and other non-error nonzero codes) -> fail, 5 (no tests collected)
    -> skipped and counted, 2/3/4 -> a separate ``error`` category observation (not a FAIL).
    """
    source = "tests"
    parsed: list[tuple[datetime, dict]] = []
    for rec in _iter_jsonl_records(source_path, stats, source):
        raw_at = rec.get("at")
        if not isinstance(raw_at, str) or parse_timestamp(raw_at) is None:
            _skip(stats, source, "bad_timestamp")
            continue
        at = _record_time(raw_at, since, until)
        if at is not None:
            parsed.append((at, rec))
    parsed.sort(key=lambda item: (item[0], str(item[1].get("run_id", ""))))

    for at, rec in parsed:
        try:
            emitted = _test_row(at, rec, stats)
        except (TypeError, ValueError, OverflowError):
            _skip(stats, source, "bad_row")
            continue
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
