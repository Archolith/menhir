"""Subject-data export: produce a machine-readable copy of everything menhir holds (CF-180).

CF-180 recorded that no export path exists. What it also established is that the hard part was
already built twice, for deletion: an exhaustive map of where one subject's data lives. This module
is the READ counterpart of that map, not a new subsystem.

  * sidecar (SQLite): `erasure_inventory.CONTENT_COLUMNS` -- 21 content columns across 11 tables,
    each declaring the subject keys that address it.
  * graph (Neo4j): every label, exported whole.

Three properties this export must have, in descending order of how badly getting them wrong would
hurt:

1. **It must not serve content an erasure is withholding.** Between a committed erasure intent and
   a finished purge the rows still hold their text, and the `erasure_subjects` table is the
   read-suppression record for exactly that window. The full suppressed set is read up front --
   NOT "which of these candidates is suppressed" -- because a candidate-scoped check can only
   suppress things it was asked about, and under a namespace filter the far endpoint of an edge is
   never among the candidates. If the suppression state cannot be read, this **refuses to export at
   all**: the one failure mode worse than no export is an export of content someone asked to have
   erased. An erase can also start underneath the export, so the graph's per-namespace erasure
   fences are read twice -- before the suppression record and again after every graph and sidecar read,
   before the manifest -- and an active in-scope fence in either reading, a moved epoch, or a
   failed fence read refuses the export. The bundle is built in a staging folder beside the output
   folder and moved in only when complete, so a refusal leaves the output folder as it was.
2. **It must state its own coverage.** 34% of sidecar content rows carry NULL in their only key
   column and are unreachable by any subject set. `count_unaddressable_content` already measures
   that, so the manifest reports it rather than the export quietly inheriting it. Owner ruling
   2026-08-23: ship with a stated gap rather than closing it first.
3. **It must never write.** Enforced rather than asserted: the sidecar is opened through a
   `mode=ro` URI, so a write is refused by SQLite itself. This matters more than it looks --
   `ErasureSubjectStore.has_live_erasure` calls `_ensure_ready`, which issues `CREATE TABLE` and
   `CREATE INDEX` and `mkdir`s the parent directory. Using the obvious helper would have made an
   "export" mutate the operator's telemetry database on a path that does not exist yet.

Scope, per owner ruling: the whole store by default, with an OPTIONAL namespace filter. The filter
is a convenience for extracting one project, NOT a subject boundary -- there is one human subject
here, and namespaces are project scopes (`archolith`, `yawn`, `menhir`). A filtered bundle is
narrowed on BOTH sides: graph edges are kept only when both endpoints are in scope, so the bundle
has no dangling references, and a sidecar table that cannot be narrowed by any key this filter
knows is OMITTED rather than exported whole. Over-exporting another project's content into a
scoped extract is the direction that leaks, so omission is the safe side of that trade and the
manifest names every table it dropped.

**Known limit, stated because the code does not enforce it:** `Neo4jRepository.execute` returns
materialized rows, so the graph halves are read fully into memory before being written. At the
current corpus (52k nodes, 148k relationships) that is fine; this is not a design that scales to an
arbitrarily large graph, and making it stream needs a repository that yields.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from menhir.domain.namespace import namespace_spellings, normalize_namespace
from menhir.infrastructure.graph_backend import GraphBackend, build_graph_backend

logger = logging.getLogger(__name__)

#: Properties excluded from every exported row: derived vectors, not content. A 1536-float array per
#: node would dominate the bundle while carrying nothing a reader could use -- they are recomputable
#: from the text that IS exported. Named here rather than filtered ad hoc so the manifest can state
#: exactly what was dropped.
EXCLUDED_PROPERTIES: frozenset[str] = frozenset(
    {"name_embedding", "content_embedding", "fact_embedding"}
)
_MANIFEST = "manifest.json"

class ExportRefused(Exception):
    """Raised when the export cannot prove it is safe to read. Never a partial bundle."""


@dataclass
class SuppressionState:
    """Subjects covered by a committed but unpurged erasure. Read whole, not per-candidate."""

    node_uuids: frozenset[str] = frozenset()
    namespaces: frozenset[str] = frozenset()
    episode_uuids: frozenset[str] = frozenset()
    session_ids: frozenset[str] = frozenset()

    @property
    def any_live(self) -> bool:
        return bool(
            self.node_uuids or self.namespaces or self.episode_uuids or self.session_ids
        )


@dataclass
class ExportCoverage:
    """What the bundle contains, and -- more importantly -- what it does not."""

    unaddressable_rows: dict[str, int] = field(default_factory=dict)
    unaddressable_total: int = 0
    suppressed_namespaces: list[str] = field(default_factory=list)
    omitted_sidecar_tables: dict[str, str] = field(default_factory=dict)
    excluded_properties: list[str] = field(default_factory=list)
    namespace_filter: str | None = None
    notes: list[str] = field(default_factory=list)


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean(properties: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in properties.items() if k not in EXCLUDED_PROPERTIES}


def _write_jsonl(path: Path, rows) -> int:
    """Write rows to JSONL one at a time. Returns the count written.

    The WRITE is incremental; the READ that feeds it is not (see the module docstring).
    """
    written = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, default=str, ensure_ascii=False) + "\n")
            written += 1
    return written


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open the sidecar in a mode where a write is impossible, not merely unintended.

    A read-only URI is what makes the module's "never writes" claim provable. The alternative --
    using ErasureSubjectStore -- issues DDL through `_ensure_ready` and would have an export
    creating tables and directories in the operator's telemetry store.

    Encode literal # and % in the path. Otherwise SQLite can open a different file and
    discard the read-only option, hiding active erasures from the suppression check.
    """
    if not db_path.exists():
        raise ExportRefused(f"sidecar not found at {db_path}")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _read_suppression_state(db_path: Path) -> SuppressionState:
    """Read every live erasure subject. Fails CLOSED by refusing, never by returning empty.

    An empty return and an unreadable store are indistinguishable to the caller, and one of them
    means "export everything" -- so the unreadable case must raise instead.
    """
    try:
        conn = _connect_readonly(db_path)
    except ExportRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - refusing is the point; the cause is reported
        raise ExportRefused(f"cannot open the sidecar to read suppression state: {exc}") from exc

    try:
        with conn:
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='erasure_subjects' LIMIT 1"
            ).fetchone()
            if present is None:
                # A valid sidecar that has never recorded an erasure. Distinguishable from an
                # unreadable store precisely because the query above SUCCEEDED.
                return SuppressionState()
            rows = conn.execute(
                "SELECT subject_type, subject_value FROM erasure_subjects WHERE purged_at IS NULL"
            ).fetchall()
    except ExportRefused:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExportRefused(
            "cannot read erasure suppression state, so this export cannot prove it would not "
            f"include content a pending erasure is withholding: {exc}"
        ) from exc
    finally:
        conn.close()

    by_type: dict[str, set[str]] = {}
    for row in rows:
        by_type.setdefault(str(row[0]), set()).add(str(row[1]))
    # Match suppressed_node_uuids, including shared rows waiting for column purge.
    uuid_types = ("NODE_UUID", "DERIVED_UUID", "FLAGGED_UUID", "DEPARTED_UUID", "EPISODE_UUID")
    return SuppressionState(
        node_uuids=frozenset(value for kind in uuid_types for value in by_type.get(kind, ())),
        namespaces=frozenset(normalize_namespace(ns) for ns in by_type.get("NAMESPACE", ())),
        episode_uuids=frozenset(by_type.get("EPISODE_UUID", set())),
        session_ids=frozenset(by_type.get("SESSION_ID", set())),
    )


_FenceReading = dict[str, tuple[bool, int]]


def _reduce_fence_rows(rows: list[dict[str, Any]]) -> _FenceReading:
    """Reduce fence rows to ``{namespace_key: (erasing_any, epoch_sum)}``.

    Duplicate rows for one key collapse: any active row makes the key active, epochs sum. A key
    absent from a reading is idle at epoch 0, which is how a newly appearing fence row is seen.
    """
    reduced: _FenceReading = {}
    for row in rows:
        key = str(row.get("namespace_key") or "")
        erasing = bool(row.get("erasing"))
        epoch = int(row.get("erasure_epoch") or 0)
        was_erasing, was_epoch = reduced.get(key, (False, 0))
        reduced[key] = (was_erasing or erasing, was_epoch + epoch)
    return reduced


def _read_fence_states(backend: GraphBackend) -> _FenceReading:
    """Read and reduce the graph's erasure fences. A failed read REFUSES, never reads as empty."""
    try:
        rows = backend.erasure_fence_states()
    except Exception as exc:
        raise ExportRefused(
            "cannot read erasure fence state, so this export cannot prove no erase is in "
            f"progress ({type(exc).__name__})"
        ) from exc
    return _reduce_fence_rows(list(rows or ()))


def _fence_refusal(namespace: str | None) -> ExportRefused:
    """Refusal message. It names no namespace beyond the optional filter."""
    scope = "" if namespace is None else f" for namespace {normalize_namespace(namespace)!r}"
    return ExportRefused(f"an erase is in progress{scope}; try again once it has finished")


def _in_scope(key: str, scope_key: str | None) -> bool:
    return scope_key is None or key == scope_key


def _check_fence_active(reading: _FenceReading, namespace: str | None) -> None:
    scope_key = None if namespace is None else normalize_namespace(namespace)
    for key, (erasing, _epoch) in reading.items():
        if erasing and _in_scope(key, scope_key):
            raise _fence_refusal(namespace)


def _check_fence_epochs(
    before: _FenceReading, after: _FenceReading, namespace: str | None
) -> None:
    """Refuse when an in-scope key's epoch moved, comparing over the union of keys."""
    scope_key = None if namespace is None else normalize_namespace(namespace)
    for key in set(before) | set(after):
        if not _in_scope(key, scope_key):
            continue
        if before.get(key, (False, 0))[1] != after.get(key, (False, 0))[1]:
            raise _fence_refusal(namespace)


def export_subject_data(
    neo4j,
    *,
    output_dir: Path | str,
    telemetry_db_path: Path | str | None = None,
    namespace: str | None = None,
) -> dict[str, Any]:
    """Write a bundle of everything menhir holds. Read-only; returns the manifest.

    Args:
        neo4j: the selected graph backend or a compatible graph repository.
        output_dir: new directory for the bundle. Existing destinations are refused so files
            from earlier exports cannot survive under a new manifest.
        telemetry_db_path: sidecar path. Defaults to the configured telemetry DB.
        namespace: optional project-scope filter. NOT a subject boundary; see the module docstring.
            A blank value means the default namespace; only None exports everything.
    """
    from menhir.infrastructure.telemetry import default_telemetry_db_path

    # Resolved once: the graph reads treat a blank filter as "no filter", so a blank value passed
    # through would export namespaces whose fences were never checked.
    namespace = None if namespace is None else normalize_namespace(namespace)
    out = Path(output_dir)
    if out.exists() or out.is_symlink():
        raise ExportRefused(f"export requires a new output directory: {out}")
    db_path = Path(telemetry_db_path) if telemetry_db_path else Path(default_telemetry_db_path())

    coverage = ExportCoverage(
        excluded_properties=sorted(EXCLUDED_PROPERTIES), namespace_filter=namespace
    )

    # Fence reading 1 comes BEFORE the suppression read: an erase that finishes between the two
    # then moves the epoch and refuses, instead of leaving a stale suppression set in use.
    backend = build_graph_backend(neo4j)
    fences_before = _read_fence_states(backend)
    _check_fence_active(fences_before, namespace)

    # (1) Suppression, read WHOLE. No subject data is read from the graph until this holds.
    suppression = _read_suppression_state(db_path)
    coverage.suppressed_namespaces = sorted(suppression.namespaces)
    if namespace is not None and namespace in suppression.namespaces:
        raise ExportRefused(
            f"namespace {namespace!r} is under a live, unpurged erasure; exporting it would serve "
            "content that erasure is withholding"
        )

    # A bundle without a manifest still LOOKS like a record, so nothing reaches the output folder
    # until every read and the second fence check have passed.
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.partial-", dir=out.parent))
    try:
        manifest = _export(
            backend, staging, db_path, namespace, suppression, coverage, fences_before
        )
        _publish_bundle(staging, out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    logger.info(
        "subject export written to %s: %d nodes, %d relationships, %d sidecar rows",
        out,
        manifest["graph_nodes"],
        manifest["graph_relationships"],
        manifest["sidecar_rows_total"],
    )
    return manifest


def _publish_bundle(staging: Path, out: Path) -> None:
    """Publish the entire staged directory in one rename on the same filesystem."""
    if out.exists() or out.is_symlink():
        raise ExportRefused(f"export requires a new output directory: {out}")
    try:
        staging.rename(out)
    except OSError as exc:
        if out.exists() or out.is_symlink():
            raise ExportRefused(f"export destination already exists: {out}") from exc
        raise


def _export(
    backend: GraphBackend,
    out: Path,
    db_path: Path,
    namespace: str | None,
    suppression: SuppressionState,
    coverage: ExportCoverage,
    fences_before: _FenceReading,
) -> dict[str, Any]:
    # (2) Graph nodes. Every label, whole. Structural rows are counted separately rather than
    #     dropped -- a silent omission is the failure this export exists to avoid.
    node_rows = backend.subject_export_nodes(namespace)

    def _is_suppressed(uuid: str, ns: str) -> bool:
        return uuid in suppression.node_uuids or normalize_namespace(ns) in suppression.namespaces

    kept_nodes = [
        r
        for r in node_rows
        if not _is_suppressed(str(r.get("uuid") or ""), str(r.get("namespace") or ""))
    ]
    withheld = len(node_rows) - len(kept_nodes)
    node_count = _write_jsonl(
        out / "graph_nodes.jsonl",
        (
            {
                "uuid": r["uuid"],
                "labels": r["labels"],
                "namespace": r["namespace"],
                "structural": bool(r["structural"]),
                "properties": _clean(dict(r["properties"] or {})),
            }
            for r in kept_nodes
        ),
    )
    structural_count = sum(1 for r in kept_nodes if r.get("structural"))
    exported_uuids = {str(r["uuid"]) for r in kept_nodes if r.get("uuid")}
    episode_uuids = {
        str(r["uuid"]) for r in kept_nodes if "Episodic" in (r.get("labels") or [])
    }

    # (3) Relationships, filtered on BOTH endpoints. Filtering only the start node would export
    #     edges whose end_uuid names a node absent from the bundle -- dangling references in a
    #     record that is supposed to stand alone -- and, under a namespace filter, would carry the
    #     edge's `fact` text about a node outside the scope, including a suppressed one.
    rel_rows = backend.subject_export_relationships(namespace)

    def _edge_ok(r) -> bool:
        start, end = str(r.get("start_uuid") or ""), str(r.get("end_uuid") or "")
        if _is_suppressed(start, str(r.get("start_namespace") or "")):
            return False
        if _is_suppressed(end, str(r.get("end_namespace") or "")):
            return False
        # Closure: never reference a node the bundle does not contain.
        return not (start and start not in exported_uuids) and not (
            end and end not in exported_uuids
        )

    rel_count = _write_jsonl(
        out / "graph_relationships.jsonl",
        (
            {
                "type": r["type"],
                "start_uuid": r["start_uuid"],
                "end_uuid": r["end_uuid"],
                "properties": _clean(dict(r["properties"] or {})),
            }
            for r in rel_rows
            if _edge_ok(r)
        ),
    )

    # (4) Sidecar, driven by the erasure registry so a new content column joins the export the
    #     moment it is classified.
    sidecar_counts, unaddressable, omitted = _export_sidecar(
        db_path, out, namespace, exported_uuids, episode_uuids, suppression, coverage
    )
    coverage.unaddressable_rows = unaddressable
    coverage.unaddressable_total = sum(unaddressable.values())
    coverage.omitted_sidecar_tables = omitted

    # Fence reading 2, after every graph and sidecar read and BEFORE the manifest is written: an
    # erase that started, or an epoch that moved, during the export refuses the bundle.
    fences_after = _read_fence_states(backend)
    _check_fence_active(fences_after, namespace)
    _check_fence_epochs(fences_before, fences_after, namespace)

    coverage.notes = [
        "Embeddings are excluded: derived vectors, recomputable from the exported text.",
        "unaddressable_rows counts content rows NO subject key can reach (CF-165); they are "
        "operational telemetry, and no unaddressable row exceeds 1,000 characters.",
        "structural_nodes are code-structure index rows from the project scanner, not authored "
        "content. They are included and counted, never silently dropped.",
        "Relationships are included only when BOTH endpoints are in the bundle, so no exported "
        "edge references a node this bundle does not contain.",
    ]
    if namespace is not None:
        coverage.notes.append(
            "NAMESPACE-FILTERED BUNDLE: a project scope, not a subject boundary. This is not a "
            "complete record of everything menhir holds about the subject."
        )
        if omitted:
            coverage.notes.append(
                "Sidecar tables that cannot be narrowed by this filter were OMITTED rather than "
                "exported whole, so the bundle does not carry other namespaces' content: "
                + ", ".join(sorted(omitted))
            )
    if coverage.suppressed_namespaces:
        coverage.notes.append(
            "Namespaces under a live unpurged erasure were excluded: "
            + ", ".join(coverage.suppressed_namespaces)
        )
    if withheld:
        coverage.notes.append(
            f"{withheld} node(s) withheld: covered by a committed but unpurged erasure."
        )

    manifest = {
        "created_at": _utc_stamp(),
        "graph_nodes": node_count,
        "graph_nodes_structural": structural_count,
        "graph_relationships": rel_count,
        "sidecar_rows": sidecar_counts,
        "sidecar_rows_total": sum(sidecar_counts.values()),
        "withheld_node_uuids": withheld,
        "coverage": asdict(coverage),
    }
    (out / _MANIFEST).write_text(
        json.dumps(manifest, indent=2, default=str), encoding="utf-8"
    )
    return manifest


def _export_sidecar(
    db_path: Path,
    out: Path,
    namespace: str | None,
    node_uuids: set[str],
    episode_uuids: set[str],
    suppression: SuppressionState,
    coverage: ExportCoverage,
) -> tuple[dict[str, int], dict[str, int], dict[str, str]]:
    """Export every classified content column, one JSONL per table.

    Rows are emitted whole (all columns), not just the content column: a content value without the
    row that carried it is not a record of anything.

    Under a namespace filter each table is narrowed by whichever of its registry-declared key
    columns this filter can resolve. A table with no resolvable key is OMITTED and named in the
    manifest -- exporting it whole would put other projects' content in a scoped extract.
    """
    from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
    from menhir.infrastructure.telemetry.erasure_purge import count_unaddressable_content

    tables: dict[str, set[str]] = {}
    for entry in CONTENT_COLUMNS:
        tables.setdefault(entry.table, set()).update(entry.key_columns)

    counts: dict[str, int] = {}
    omitted: dict[str, str] = {}
    conn = _connect_readonly(db_path)
    try:
        with conn:
            unaddressable = count_unaddressable_content(conn)
            for table, key_columns in sorted(tables.items()):
                if not _table_exists(conn, table):
                    continue
                clauses, params = _subject_clauses(
                    conn, table, key_columns, namespace, node_uuids, episode_uuids
                )
                if namespace is not None and not clauses:
                    omitted[table] = (
                        "no key column this namespace filter can resolve; exporting it whole "
                        "would include other namespaces' content"
                    )
                    continue
                # Withhold rows addressed by a suppressed subject, the same way the graph half does.
                supp_clauses, supp_params = _suppression_clauses(conn, table, suppression)
                where_parts = ([" OR ".join(clauses)] if clauses else []) + supp_clauses
                where = f" WHERE {' AND '.join(f'({c})' for c in where_parts)}" if where_parts else ""
                rows = conn.execute(
                    f"SELECT * FROM {table}{where}",  # noqa: S608 - table/column names from registry
                    params + supp_params,
                )
                counts[table] = _write_jsonl(
                    out / f"sidecar_{table}.jsonl", (dict(r) for r in rows)
                )
    finally:
        conn.close()
    return counts, unaddressable, omitted


def _subject_clauses(conn, table, key_columns, namespace, node_uuids, episode_uuids):
    """Positive selection under a namespace filter. Empty when nothing can be resolved."""
    if namespace is None:
        return [], []
    clauses: list[str] = []
    params: list[Any] = []
    spellings = namespace_spellings(namespace) or []
    if table == "merge_audit":
        # A snapshot contains both parties, including historical nodes no longer in the graph.
        # Without both lineage columns we cannot prove it belongs to this project.
        lineage = ("survivor_namespace", "absorbed_namespace")
        if not all(_column_exists(conn, table, column) for column in lineage):
            return [], []
        markers = ",".join("?" * len(spellings))
        return [" AND ".join(f"{column} IN ({markers})" for column in lineage)], spellings * 2
    resolvable = {
        "namespace": spellings,
        "node_uuid": sorted(node_uuids),
        "episode_uuid": sorted(episode_uuids),
    }
    for column in sorted(key_columns):
        values = resolvable.get(column)
        if not values or not _column_exists(conn, table, column):
            continue
        clauses.append(f"{column} IN ({','.join('?' * len(values))})")
        params.extend(values)
    return clauses, params


def _suppression_clauses(conn, table, suppression: SuppressionState):
    """Exclude rows addressed by a subject under a live erasure."""
    clauses: list[str] = []
    params: list[Any] = []
    namespaces = {
        alias for ns in suppression.namespaces for alias in (namespace_spellings(ns) or ())
    }
    if table == "merge_audit" and namespaces:
        for column in ("survivor_namespace", "absorbed_namespace"):
            if not _column_exists(conn, table, column):
                return ["0"], []
            clauses.append(f"{column} IS NOT NULL")
    for column, values in (
        ("node_uuid", suppression.node_uuids),
        ("source_uuid", suppression.node_uuids),
        ("survivor_uuid", suppression.node_uuids),
        ("absorbed_uuid", suppression.node_uuids),
        ("namespace", namespaces),
        ("survivor_namespace", namespaces),
        ("absorbed_namespace", namespaces),
        ("episode_uuid", suppression.node_uuids),
        ("session_id", suppression.session_ids),
    ):
        if not values or not _column_exists(conn, table, column):
            continue
        ordered = sorted(values)
        clauses.append(
            f"{column} IS NULL OR {column} NOT IN ({','.join('?' * len(ordered))})"
        )
        params.extend(ordered)
    return clauses, params


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
    ).fetchone()
    return row is not None


def _column_exists(conn, table: str, column: str) -> bool:
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))
