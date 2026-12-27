"""Registry-driven executor that purges content-bearing columns in the telemetry sidecar.

Deleting a memory in the graph only removes the node; the content that addresses that
subject survives in the SQLite sidecar. This module turns the classification registry
(``erasure_inventory.CONTENT_COLUMNS``) into an executor: given a set of subjects, it
purges the content those subjects address.

The purge is *registry-driven*: every table and column touched is derived from
``CONTENT_COLUMNS``, never hard-coded here. A newly classified column is therefore
purged automatically the moment it is added to the registry, and a column reclassified
from ``UNADDRESSABLE`` to a keyed shape starts being purged on the next run -- no
executor change needed. This is the whole point of keeping the classification registry
as the single source of truth.

``UNADDRESSABLE`` columns are reported rather than silently skipped. They carry content
(a memory-text preview, a raw message, an error embedding request payload) but have no
subject key, so a subject-keyed purge structurally cannot reach them. Silently ignoring
them would let a subclass of content survive an erasure with no trace; reporting them in
``PurgeResult.skipped_unaddressable`` keeps the gap visible to the caller so it can be
audited (and, eventually, closed by a schema fix).

Semantics:

- Each content column's ``key_columns`` resolve to subject sets by column name:
  ``namespace`` -> namespaces, ``episode_uuid`` -> episode_uuids, ``session_id`` ->
  session_ids, and every other key column (``node_uuid``, ``survivor_uuid``,
  ``absorbed_uuid``, ...) -> node_uuids.
- Single-key shapes (``DIRECT_SUBJECT_UUID``, ``NAMESPACE_KEYED``,
  ``DERIVABLE_SUBJECT``) match rows where that key column IS IN its subject set.
- ``TWO_PARTY_UUID`` and ``ANY_SUBJECT`` match rows where ANY resolved key column matches
  (OR across key columns, never AND). The former models multi-party recovery records; the
  latter models content that may legitimately be addressed through different subject dimensions.
- Purge NULLs the content column; it never deletes rows, because rows carry non-content
  operational columns other findings depend on (erase the content, keep the shape).
- An entry whose key columns resolve to no subjects at all is skipped instead of
  emitting a ``WHERE x IN ()``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from menhir.domain.erasure import ERASED_MARKER
from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    CONTEXT_HOLDER_COLUMNS,
    ContentColumn,
    ErasureShape,
    unreachable_row_sql,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ErasureSubjects:
    """The set of subjects whose content should be purged.

    Each set is drawn from by the name of a content column's key column: a key column
    named ``namespace`` uses ``namespaces``, ``episode_uuid`` uses ``episode_uuids``,
    ``session_id`` uses ``session_ids``, and every other key column (``node_uuid``,
    ``survivor_uuid``, ``absorbed_uuid``, ...) uses ``node_uuids``.
    """

    node_uuids: frozenset[str] = frozenset()
    namespaces: frozenset[str] = frozenset()
    episode_uuids: frozenset[str] = frozenset()
    session_ids: frozenset[str] = frozenset()
    #: FLAGGED_UUID: live shared items. Their node-keyed content is purged; rows are never deleted.
    flagged_uuids: frozenset[str] = frozenset()
    #: CONTEXT_HOLDER_UUID: only ``CONTEXT_HOLDER_COLUMNS`` are purged, keyed by episode_uuid.
    context_holder_uuids: frozenset[str] = frozenset()
    #: When set, subjects are NOT read from the sets above: every clause is a subquery over
    #: ``erasure_subjects WHERE op_id = ?``, so the size of the subject set never meets SQLite's
    #: bound-variable limit (a 40k-member namespace erase).
    op_id: str | None = None


# How each namespace-keyed table is bounded to a frozen seal. One declaration, one place:
#   "id":                        the table has an INTEGER PRIMARY KEY; bound by ``pk <= max_id``.
#   "gate_epoch":                bound by the table's own ``gate_epoch <= sealed_epoch`` column.
#   "via_observation_gate_epoch": bound THROUGH the observation the row links to, by its
#                                 ``gate_epoch`` (the row carries no epoch of its own).
NAMESPACE_BOUND_RULES: dict[str, str] = {
    "merge_audit": "id",
    "mcp_events": "id",
    "recall_lab_runs": "id",
    "recall_query_log": "id",
    "extraction_lab_runs": "id",
    "graphiti_observations": "gate_epoch",
    "graphiti_replay_vectors": "via_observation_gate_epoch",
}

#: The column on ``graphiti_observations`` carrying the seal epoch a namespace erase freezes on.
_OBSERVATION_GATE_EPOCH_COLUMN = "gate_epoch"
#: The shared key linking ``graphiti_replay_vectors`` to its observation.
_OBSERVATION_KEY_COLUMN = "observation_sha256"


@dataclass(frozen=True)
class NamespaceBounds:
    """A frozen boundary for namespace-keyed sidecar purges.

    A namespace erase seals against the live graph at an epoch, then purges the sidecar.
    Without a boundary the purge keeps matching rows written *after* the seal -- rows that
    belong to traffic the erase never sealed and must not touch. ``NamespaceBounds`` freezes
    the sidecar at the moment of the seal so only pre-existing rows are ever purged or
    counted.

    Attributes:
        id_bounds: ``table name`` -> ``MAX(pk)`` at capture time (``0`` for an empty table),
            for every namespace-keyed table with an INTEGER PRIMARY KEY.
        sealed_epoch: the seal epoch. Namespace-keyed tables without an integer id are bounded
            by ``gate_epoch <= sealed_epoch``, directly or through their observation.
    """

    id_bounds: Mapping[str, int]
    sealed_epoch: int


def capture_namespace_bounds(
    conn: sqlite3.Connection, *, sealed_epoch: int
) -> NamespaceBounds:
    """Snapshot the frozen boundary for namespace-keyed tables at seal time.

    For every ``NAMESPACE_BOUND_RULES`` table that has an INTEGER PRIMARY KEY, records
    ``SELECT MAX(pk)`` (0 when the table is empty). The ``gate_epoch``-bounded tables record
    nothing here: their boundary is ``sealed_epoch`` itself. A rule-"id" table the database has
    not created yet is recorded with an explicit bound of 0: it holds nothing now, and any row it
    gets later is newer than the seal. Leaving it out would be indistinguishable from a record
    that lost the entry (see :func:`namespace_bounds_missing_tables`).
    """
    id_bounds: dict[str, int] = {}
    for table, rule in NAMESPACE_BOUND_RULES.items():
        if rule != "id":
            continue
        if not _table_exists(conn, table):
            id_bounds[table] = 0
            continue
        pk = _integer_pk(conn, table)
        if pk is None:
            continue
        row = conn.execute(f"SELECT MAX({pk}) FROM {table}").fetchone()
        id_bounds[table] = int(row[0]) if row and row[0] is not None else 0
    return NamespaceBounds(id_bounds=id_bounds, sealed_epoch=int(sealed_epoch))


def namespace_bounds_missing_tables(
    conn: sqlite3.Connection, bounds: NamespaceBounds
) -> list[str]:
    """Rule-"id" tables that exist now, have an integer primary key and have no entry in ``bounds``.

    The purge reads a missing entry as bound 0, so such a table keeps every old row it holds and
    the erase would otherwise report complete. The result is sorted, empty when nothing is missing,
    and changes nothing.
    """
    return sorted(
        table
        for table, rule in NAMESPACE_BOUND_RULES.items()
        if rule == "id"
        and table not in bounds.id_bounds
        and _table_exists(conn, table)
        and _integer_pk(conn, table) is not None
    )


# SUBJECT_TYPE values (``erasure_subjects.subject_type``) feeding each purge bucket.
_OP_BUCKET_TYPES: dict[str, tuple[str, ...]] = {
    "node": ("NODE_UUID", "DERIVED_UUID", "DEPARTED_UUID", "EPISODE_UUID", "FLAGGED_UUID"),
    "episode": ("NODE_UUID", "DERIVED_UUID", "DEPARTED_UUID", "EPISODE_UUID"),
    "namespace": ("NAMESPACE",),
    "session": ("SESSION_ID",),
}
#: Subject types whose value is the uuid of a graph node or fact.
NODE_SUBJECT_TYPES = _OP_BUCKET_TYPES["node"]


@dataclass(frozen=True)
class PurgeResult:
    """Outcome of a purge.

    Attributes:
        rows_affected: Mapping of ``"table.column"`` to the number of rows whose content
            was purged (or would be purged, for a dry run).
        skipped_unaddressable: ``"table.column"`` entries no subject key could reach.
    """

    rows_affected: dict[str, int]
    skipped_unaddressable: tuple[str, ...]
    #: ``"table.column"`` entries this operation resolved NO subject for, so nothing was
    #: matched. Distinct from ``skipped_unaddressable``: those columns can never be reached by
    #: anyone, these simply were not addressed by THIS erasure. Reported because the silent
    #: version of this skip is what let episode-keyed content survive a namespace erasure --
    #: the clause built empty, the entry was passed over, and the outcome looked clean.
    skipped_no_subjects: tuple[str, ...] = ()


def _bucket_for(key_column: str) -> str:
    """Resolve a key column name to the subject bucket that addresses it.

    Matched by suffix as well as exact name so per-party lineage columns
    (``survivor_namespace``, ``absorbed_namespace``) resolve to namespaces rather than falling
    through to the uuid default. Getting that wrong is silent: the clause would still build and
    run, just matching namespace values against a set of uuids and finding nothing.
    """
    if key_column == "namespace" or key_column.endswith("_namespace"):
        return "namespace"
    if key_column == "episode_uuid":
        return "episode"
    if key_column == "session_id":
        return "session"
    return "node"


def _subject_set_for(
    key_column: str, subjects: ErasureSubjects, *, holders: bool = False
) -> frozenset[str]:
    """In-memory subject set addressing ``key_column`` (ignored when ``subjects.op_id`` is set)."""
    bucket = _bucket_for(key_column)
    if bucket == "namespace":
        return subjects.namespaces
    if bucket == "episode":
        if holders:
            return subjects.episode_uuids | subjects.context_holder_uuids
        return subjects.episode_uuids
    if bucket == "session":
        return subjects.session_ids
    return subjects.node_uuids | subjects.flagged_uuids


def _in_values(
    key_column: str,
    subjects: ErasureSubjects,
    present: "frozenset[str] | None",
    holders: bool,
) -> tuple[str, list[str]] | None:
    """The right-hand side of ``key IN (...)`` and its params, or None when no subject exists.

    Op mode returns a subquery over ``erasure_subjects`` (one bound op id); in-memory mode
    binds the subject set as ONE JSON array expanded by ``json_each``, so the statement's
    bound-variable count stays at one however many subjects there are (SQLite caps them).
    ``present`` is the set of subject types the op holds (None means unknown: assume every
    bucket is populated).
    """
    if subjects.op_id is not None:
        bucket = _bucket_for(key_column)
        types = list(_OP_BUCKET_TYPES[bucket])
        if holders and bucket == "episode":
            types.append("CONTEXT_HOLDER_UUID")
        if present is not None:
            types = [t for t in types if t in present]
        if not types:
            return None
        literal = ",".join(f"'{t}'" for t in types)
        return (
            "SELECT subject_value FROM erasure_subjects "
            f"WHERE op_id = ? AND subject_type IN ({literal})",
            [subjects.op_id],
        )
    values = _subject_set_for(key_column, subjects, holders=holders)
    if not values:
        return None
    return "SELECT value FROM json_each(?)", [json.dumps(list(values))]


def _present_types(conn: sqlite3.Connection, subjects: ErasureSubjects) -> "frozenset[str] | None":
    if subjects.op_id is None:
        return None
    return frozenset(
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT subject_type FROM erasure_subjects WHERE op_id = ?",
            (subjects.op_id,),
        )
    )


def _namespace_bound_predicate(
    conn: sqlite3.Connection, table: str, bounds: NamespaceBounds
) -> tuple[str, list[int]] | None:
    """The bound predicate for a namespace-keyed table, or None when rules don't cover it.

    The predicate is emitted against the table's OWN columns (its integer pk, its
    ``gate_epoch``, or its observation link), so it is valid in any clause over that table.
    """
    rule = NAMESPACE_BOUND_RULES.get(table)
    if rule is None:
        return None
    if rule == "id":
        pk = _integer_pk(conn, table)
        if pk is None:
            return None
        max_id = int(bounds.id_bounds.get(table, 0))
        return f"{pk} <= ?", [max_id]
    if rule == "gate_epoch":
        return f"{_OBSERVATION_GATE_EPOCH_COLUMN} <= ?", [int(bounds.sealed_epoch)]
    # via_observation_gate_epoch: bound through the observation the row links to.
    return (
        f"{_OBSERVATION_KEY_COLUMN} IN (SELECT {_OBSERVATION_KEY_COLUMN} "
        f"FROM graphiti_observations "
        f"WHERE {_OBSERVATION_GATE_EPOCH_COLUMN} <= ?)",
        [int(bounds.sealed_epoch)],
    )


def _resolved_predicates(
    key_columns: tuple[str, ...],
    subjects: ErasureSubjects,
    present: "frozenset[str] | None",
    holders: bool,
    bound: tuple[str, list[int]] | None,
) -> list[tuple[str, str, list, str | None]]:
    """``(key_column, rhs_sql, params, bound_sql)`` for every key column that resolves a subject.

    The namespace bucket's ``bound_sql`` is set so the caller ANDs it onto that sub-clause only.
    """
    resolved: list[tuple[str, str, list, str | None]] = []
    for key_column in key_columns:
        got = _in_values(key_column, subjects, present, holders)
        if got is None:
            continue
        sql, vals = got
        if _bucket_for(key_column) == "namespace" and bound is not None:
            resolved.append((key_column, sql, [*vals, *bound[1]], bound[0]))
        else:
            resolved.append((key_column, sql, vals, None))
    return resolved


def _indexed_extra_clause(
    entry: ContentColumn,
    subjects: ErasureSubjects,
    present: "frozenset[str] | None",
    bound: tuple[str, list[int]] | None,
) -> tuple[str, list] | None:
    """The extra-key-column clause of an ``INDEXED_SUBJECT`` entry (a namespace erase path)."""
    key_parts: list[str] = []
    key_params: list = []
    for key_column in entry.extra_key_columns:
        got = _in_values(key_column, subjects, present, False)
        if got is None:
            continue
        part = f"{key_column} IN ({got[0]})"
        params = list(got[1])
        if _bucket_for(key_column) == "namespace" and bound is not None:
            part = f"({part} AND {bound[0]})"
            params.extend(bound[1])
        key_parts.append(part)
        key_params.extend(params)
    if not key_parts:
        return None
    return f"({' OR '.join(key_parts)})", key_params


def _where_clause_for(
    shape: ErasureShape,
    key_columns: tuple[str, ...],
    subjects: ErasureSubjects,
    entry: ContentColumn | None = None,
    present: "frozenset[str] | None" = None,
    *,
    conn: sqlite3.Connection | None = None,
    bounds: NamespaceBounds | None = None,
) -> tuple[str, list] | None:
    """Build a WHERE fragment + bound params for an entry, or None if unreachable.

    Returns None when no key column resolves to any subject, so the caller skips the
    entry instead of emitting a ``WHERE x IN ()``. The fragment uses ``?`` placeholders
    for all VALUES; column names are resolved here from the registry and are never
    caller input. ``entry`` is required for ``INDEXED_SUBJECT`` (it carries the side table).

    When ``bounds`` is given, every namespace bucket sub-clause is ANDed with the table's
    frozen bound predicate (the namespace sub-clause only, never the whole OR), so a
    namespace-keyed match never reaches a row written after the seal. Uuid-, episode- and
    session-keyed predicates stay unbounded -- they are ORed alongside. A namespace-keyed
    table with no bound rule raises ``ValueError`` when ``bounds`` is given (fail closed).
    """
    holders = (
        entry is not None and (entry.table, entry.column) in CONTEXT_HOLDER_COLUMNS
    )
    if shape is ErasureShape.INDEXED_SUBJECT:
        if entry is None or not (
            entry.via_table and entry.via_key and entry.via_subject and entry.row_key
        ):
            return None
        via = _indexed_via_clause(entry, subjects, present)
        if not entry.extra_key_columns:
            return via
        # Only entries that declare extra key columns also match by them (a namespace erase).
        # The bound predicate is applied to the namespace sub-clause and ANDed in.
        extra = _indexed_extra_clause(
            entry, subjects, present, _bound_for_entry(conn, entry, bounds)
        )
        clauses = ([via[0]] if via else []) + ([extra[0]] if extra else [])
        if not clauses:
            return None
        return f"({' OR '.join(clauses)})", [*(via[1] if via else []), *(extra[1] if extra else [])]
    bound = _bound_for_entry(conn, entry, bounds)
    resolved = _resolved_predicates(key_columns, subjects, present, holders, bound)
    if not resolved:
        return None
    if shape in {ErasureShape.TWO_PARTY_UUID, ErasureShape.ANY_SUBJECT}:
        # Match on ANY resolved key column (OR, never AND). One-sided matching would leave
        # recovery material or telemetry content for an erased subject. Only the namespace
        # sub-clause carries the bound predicate.
        clauses: list[str] = []
        params: list = []
        for key_column, sql, vals, bound_sql in resolved:
            part = f"{key_column} IN ({sql})"
            if bound_sql is not None:
                part = f"({part} AND {bound_sql})"
            clauses.append(part)
            params.extend(vals)
        return f"({' OR '.join(clauses)})", params
    key_column, sql, vals, bound_sql = resolved[0]
    part = f"{key_column} IN ({sql})"
    if bound_sql is not None:
        part = f"{part} AND {bound_sql}"
    return part, vals


def _indexed_via_clause(
    entry: ContentColumn, subjects: ErasureSubjects, present: "frozenset[str] | None"
) -> tuple[str, list] | None:
    """The via clause of an ``INDEXED_SUBJECT`` entry: rows whose index names a subject."""
    via_parts: list[str] = []
    via_params: list = []
    for bucket_key in entry.via_bucket:
        resolved_bucket = _in_values(bucket_key, subjects, present, False)
        if resolved_bucket is None:
            continue
        via_parts.append(f"{entry.via_subject} IN ({resolved_bucket[0]})")
        via_params.extend(resolved_bucket[1])
    if not via_parts:
        return None
    return (
        f"{entry.row_key} IN (SELECT {entry.via_key} FROM {entry.via_table} "
        f"WHERE {' OR '.join(via_parts)})",
        via_params,
    )


def _bound_for_entry(
    conn: sqlite3.Connection | None,
    entry: ContentColumn | None,
    bounds: NamespaceBounds | None,
) -> tuple[str, list[int]] | None:
    """The bound predicate for ``entry``'s table, or None when ``bounds`` is None.

    Raises ``ValueError`` when ``bounds`` is given for a namespace-keyed table the rule
    table does not cover -- a namespace purge must never run unbounded.
    """
    if bounds is None or entry is None:
        return None
    has_namespace_bucket = any(
        _bucket_for(col) == "namespace"
        for col in (*entry.key_columns, *entry.extra_key_columns)
    )
    if not has_namespace_bucket:
        return None
    if conn is None:
        raise ValueError(f"namespace bounds for {entry.table} require a connection")
    bound = _namespace_bound_predicate(conn, entry.table, bounds)
    if bound is None:
        raise ValueError(
            f"namespace-keyed table {entry.table!r} has no entry in NAMESPACE_BOUND_RULES; "
            "refusing an unbounded namespace purge"
        )
    return bound


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """Whether ``table`` exists. A registry entry for a missing table holds no content.

    Skipping is correct rather than lenient: the registry is a static declaration, so it can
    legitimately name a table a given database has not created yet.
    """
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1", (table,)
    ).fetchone()
    return row is not None


def _is_not_null(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Whether ``column`` is declared NOT NULL, so redaction must use '' rather than NULL."""
    for row in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if row[1] == column:
            return bool(row[3])
    return False


def _has_content(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Whether the column holds any populated content right now."""
    row = conn.execute(
        f"SELECT 1 FROM {table} WHERE {column} IS NOT NULL AND {column} != '' "
        f"AND {column} != ? LIMIT 1",
        (ERASED_MARKER,),
    ).fetchone()
    return row is not None


def count_residual_content(
    conn: sqlite3.Connection,
    subjects: ErasureSubjects,
    *,
    bounds: NamespaceBounds | None = None,
) -> dict[str, int]:
    """Count rows still holding content for ``subjects``, per "table.column".

    This is the verification step, and it is deliberately NOT ``purge_content(dry_run=True)``.
    That counts rows the subject keys MATCH, which a purge never changes -- the key column is
    not rewritten -- so it returns the same number before and after and could never witness
    success. Residual content means the content column itself is still populated.

    Redaction lands as NULL where the column allows it and as an empty string where the column
    is NOT NULL, so both count as erased.

    When ``bounds`` is given, namespace-keyed matches are bounded exactly as in
    ``purge_content``: rows written after the freeze are neither counted nor purged. ``None``
    keeps today's behaviour.
    """
    residual: dict[str, int] = {}
    present = _present_types(conn, subjects)
    for entry in CONTENT_COLUMNS:
        if entry.shape is ErasureShape.UNADDRESSABLE:
            continue
        if not _table_exists(conn, entry.table):
            continue
        if entry.via_table and not _table_exists(conn, entry.via_table):
            continue
        clause = _where_clause_for(
            entry.shape, entry.key_columns, subjects, entry, present, conn=conn, bounds=bounds
        )
        if clause is None:
            continue
        where, params = clause
        if entry.residual_exempt:
            # Registry-provided predicate, never caller input. Applied here and nowhere else: the
            # purge still treats these rows as content, so only the verification step is relaxed.
            where = f"({where}) AND NOT ({entry.residual_exempt})"
        # Registry-provided identifiers; every value is bound.
        # The marker counts as erased, not as residue: a NOT NULL column holds it precisely
        # because it could not hold NULL.
        row = conn.execute(
            f"SELECT COUNT(*) FROM {entry.table} WHERE {where} "
            f"AND {entry.column} IS NOT NULL AND {entry.column} != '' "
            f"AND {entry.column} != ?",
            [*params, ERASED_MARKER],
        ).fetchone()
        count = int(row[0]) if row else 0
        if count:
            residual[f"{entry.table}.{entry.column}"] = count
    return residual


_WAIVER_TABLE = "erasure_residue_waiver"


def _integer_pk(conn: sqlite3.Connection, table: str) -> str | None:
    """Name of the table's INTEGER PRIMARY KEY, or None if it has no single integer key.

    A waiver is anchored to this column, so a table without one cannot be waived at all --
    there would be nothing to bound the waiver with, and an unbounded waiver is the thing this
    design exists to prevent.
    """
    for row in conn.execute(f"PRAGMA table_info({table})"):
        if int(row[5]) == 1 and str(row[2]).upper().startswith("INT"):
            return str(row[1])
    return None


def waived_ceilings(conn: sqlite3.Connection) -> dict[str, int]:
    """Accepted-residue ceilings per ``"table.column"``: rows at or below are not reported.

    Empty when the waiver table does not exist, which is the correct reading -- no waiver has
    ever been recorded, so nothing is excluded.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_WAIVER_TABLE,)
    ).fetchone()
    if exists is None:
        return {}
    return {
        f"{r[0]}.{r[1]}": int(r[2])
        for r in conn.execute(
            f"SELECT table_name, column_name, max_id FROM {_WAIVER_TABLE}"
        )
    }


def _unreachable_where(
    conn: sqlite3.Connection, entry: ContentColumn, ceiling: int | None = None
) -> str | None:
    """Predicate for the rows of ``entry`` that hold content no subject key can reach.

    Binds one value, ``ERASED_MARKER``. None when the entry can strand nothing here. The census
    and the waiver both read it, so a waiver covers exactly the rows the census reports.
    """
    if not _table_exists(conn, entry.table):
        return None
    # Registry-provided identifiers; the one VALUE is bound.
    populated = f"{entry.column} IS NOT NULL AND {entry.column} != '' AND {entry.column} != ?"
    if ceiling is not None:
        pk = _integer_pk(conn, entry.table)
        if pk is not None:
            # Bounded exclusion: only the rows that existed when the waiver was recorded.
            # Anything written since has a higher id and is still counted.
            populated = f"{populated} AND {pk} > {int(ceiling)}"
    if entry.shape is ErasureShape.UNADDRESSABLE:
        return populated
    if entry.shape is ErasureShape.INDEXED_SUBJECT:
        if not (entry.via_table and entry.via_key and entry.row_key):
            return None
        if not _table_exists(conn, entry.via_table):
            return None
        # Populated content with no subject row at all can never be matched by an erasure.
        where = (
            f"{populated} AND NOT EXISTS (SELECT 1 FROM {entry.via_table} "
            f"WHERE {entry.via_table}.{entry.via_key} = {entry.table}.{entry.row_key})"
        )
        for col in entry.extra_key_columns:
            # A namespace key still lets a namespace erase reach the row.
            where += f" AND ({col} IS NULL OR {col} = '')"
        return where
    # Stranded only when EVERY key column is empty. One populated key still lets some
    # subject set address the row, so it is reachable in principle and not counted here.
    key_empty = unreachable_row_sql(entry)
    return f"{populated} AND {key_empty}" if key_empty else None


def waivable_columns(
    conn: sqlite3.Connection, columns: Collection[str]
) -> dict[str, ContentColumn]:
    """Registry entries for the ``"table.column"`` names, or ``ValueError`` for a bad name."""
    entries = {f"{e.table}.{e.column}": e for e in CONTENT_COLUMNS}
    named = sorted(set(columns))
    unknown = [key for key in named if key not in entries]
    if unknown:
        raise ValueError(f"not a content column of the sidecar: {', '.join(unknown)}")
    unbounded = [
        key
        for key in named
        if _table_exists(conn, entries[key].table) and _integer_pk(conn, entries[key].table) is None
    ]
    if unbounded:
        raise ValueError(
            f"cannot be waived, the table has no integer primary key: {', '.join(unbounded)}"
        )
    return {key: entries[key] for key in named}


def record_residue_waiver(
    conn: sqlite3.Connection, *, note: str, columns: Collection[str]
) -> dict[str, dict]:
    """Freeze today's unaddressable rows in ``columns`` as accepted residue. Operator action.

    ``columns`` names each accepted column as ``"table.column"``. Nothing else is waived, so
    accepting one known batch cannot also hide content stranded somewhere nobody looked.
    Raises ``ValueError``, before writing any waiver, for a name that is not in the registry
    or whose table has no integer primary key to bound the waiver with. A named column with no
    unaddressable rows records nothing. Waivers already recorded are left as they are.

    **Why a ceiling and not a rule.** The obvious implementation of "stop reporting the legacy
    batch" is a predicate like "ignore rows whose key is NULL". That would also swallow every
    row stranded from now on, which is precisely the CF-165 defect re-introduced with a
    config-shaped lid on it. This instead records the highest id among the rows being accepted,
    and only rows at or below it are excluded. ``mcp_events.id`` is ``INTEGER PRIMARY KEY
    AUTOINCREMENT``, so SQLite never reuses an id even after deletes: a row written after this
    waiver is guaranteed a strictly higher id and is therefore guaranteed to still be reported.

    Accepting residue does not erase it. The rows keep their content; what changes is that the
    erasure outcome stops counting a known, decided-upon backlog as an open question.
    """
    entries = waivable_columns(conn, columns)
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_WAIVER_TABLE} (
            table_name  TEXT NOT NULL,
            column_name TEXT NOT NULL,
            max_id      INTEGER NOT NULL,
            row_count   INTEGER NOT NULL,
            accepted_at TEXT NOT NULL,
            note        TEXT NOT NULL,
            PRIMARY KEY (table_name, column_name)
        )
        """
    )
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    recorded: dict[str, dict] = {}
    for key, entry in entries.items():
        # Any existing waiver is ignored, so re-running widens the ceiling to cover anything
        # that has stranded since -- an explicit operator act, never an automatic one.
        where = _unreachable_where(conn, entry)
        if where is None:
            continue
        # One statement: a row stranded between a count and a separate MAX would be waived
        # without ever being counted.
        count, max_id = conn.execute(
            f"SELECT COUNT(*), MAX({_integer_pk(conn, entry.table)}) "
            f"FROM {entry.table} WHERE {where}",
            [ERASED_MARKER],
        ).fetchone()
        if not count:
            continue
        conn.execute(
            f"INSERT INTO {_WAIVER_TABLE} "
            "(table_name, column_name, max_id, row_count, accepted_at, note) "
            "VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(table_name, column_name) DO UPDATE SET "
            "max_id=excluded.max_id, row_count=excluded.row_count, "
            "accepted_at=excluded.accepted_at, note=excluded.note",
            (entry.table, entry.column, int(max_id), int(count), now, note),
        )
        recorded[key] = {"max_id": int(max_id), "row_count": int(count), "accepted_at": now}
    return recorded


def count_unaddressable_content(
    conn: sqlite3.Connection, *, apply_waivers: bool = True
) -> dict[str, int]:
    """Count content-bearing rows NO subject key can ever reach, per ``"table.column"``.

    Required because ``PurgeResult.skipped_unaddressable`` does not answer this question. It
    reports entries whose declared *shape* is ``UNADDRESSABLE``, and today **no entry in the
    registry carries that shape** -- so it is always empty, and the promise in this module's
    docstring that unreachable content is "reported rather than silently skipped" currently
    reports nothing at all.

    The content that is actually stranded sits in *keyed* columns whose key is NULL: rows
    written before the lineage migration that added the key column (see the CF-165 Phase C
    notes on ``mcp_events``). Such a row matches no ``key IN (...)`` predicate, so it is
    invisible three times over -- ``purge_content`` never rewrites it, ``count_residual_content``
    never counts it, and the skipped list never names it -- and an erasure can therefore report
    success over content it did not touch.

    Counting rather than shape-listing also keeps the signal usable: a column with no subject
    key that happens to hold no content strands nothing, and must not make every erasure look
    incomplete forever.

    Takes no subject set. This is a property of the corpus, not of one erasure, so it needs no
    transactional consistency with a purge and must not run inside one -- the purge never
    rewrites a key column, so this count cannot change across it.
    """
    out: dict[str, int] = {}
    waivers = waived_ceilings(conn) if apply_waivers else {}
    for entry in CONTENT_COLUMNS:
        key = f"{entry.table}.{entry.column}"
        where = _unreachable_where(conn, entry, waivers.get(key))
        if where is None:
            continue
        row = conn.execute(
            f"SELECT COUNT(*) FROM {entry.table} WHERE {where}", [ERASED_MARKER]
        ).fetchone()
        count = int(row[0]) if row else 0
        if count:
            out[key] = count
    return out


def purge_content(
    conn: sqlite3.Connection,
    subjects: ErasureSubjects,
    *,
    dry_run: bool = False,
    bounds: NamespaceBounds | None = None,
) -> PurgeResult:
    """Purge the content addressed by ``subjects`` across the sidecar registry.

    For every ``CONTENT_COLUMNS`` entry, NULLs the content column on rows reachable by
    the entry's key columns. ``UNADDRESSABLE`` entries are reported in
    ``skipped_unaddressable`` and never touched. Never commits; the caller owns the
    transaction (this is designed to run inside a saga).

    When ``dry_run`` is True, computes the same per-column row counts via
    ``SELECT COUNT(*)`` and performs no writes.

    When ``bounds`` is given, every namespace bucket sub-clause is ANDed with the table's
    frozen bound predicate, so a namespace-keyed purge never touches rows written after the
    seal. Uuid-, episode- and session-keyed predicates stay unbounded (they are ORed
    alongside). A namespace-keyed table with no bound rule raises ``ValueError``; ``None``
    keeps today's behaviour.

    Table and column names come from ``CONTENT_COLUMNS`` (never caller input), so they
    are interpolated directly into the SQL; all VALUES are bound via placeholders.
    """
    rows_affected: dict[str, int] = {}
    skipped: list[str] = []
    no_subjects: list[str] = []
    present = _present_types(conn, subjects)
    for entry in CONTENT_COLUMNS:
        key = f"{entry.table}.{entry.column}"
        if entry.shape is ErasureShape.UNADDRESSABLE:
            skipped.append(key)
            continue
        if not _table_exists(conn, entry.table):
            continue
        if entry.via_table and not _table_exists(conn, entry.via_table):
            continue
        clause = _where_clause_for(
            entry.shape, entry.key_columns, subjects, entry, present, conn=conn, bounds=bounds
        )
        if clause is None:
            # Only worth reporting when the column actually holds something.
            if _has_content(conn, entry.table, entry.column):
                no_subjects.append(key)
            continue
        where, params = clause
        if entry.purge_filter:
            # Not applied by count_residual_content: a filtered-out row stays residue. Only rows
            # still holding content, so an already-blank row is not reported as purged.
            where = (
                f"({where}) AND ({entry.purge_filter}) AND {entry.column} IS NOT NULL "
                f"AND {entry.column} <> ''"
            )
        # Table and column names are registry-provided (never caller input), so they are
        # interpolated directly; every VALUE is bound with a placeholder.
        if dry_run:
            row = conn.execute(
                f"SELECT COUNT(*) FROM {entry.table} WHERE {where}", params
            ).fetchone()
            rows_affected[key] = int(row[0])
        else:
            # A content column declared NOT NULL (merge_audit.snapshot_json) cannot be set
            # to NULL, so it gets the erasure marker: valid JSON carrying no content, which a
            # consumer can recognise. An empty string was the first approach and it made an
            # erased record indistinguishable from a corrupt one -- the parser failed either
            # way. Deleting the row is not an option either; the operational columns are
            # depended on elsewhere.
            blank = (
                ERASED_MARKER if _is_not_null(conn, entry.table, entry.column) else None
            )
            cursor = conn.execute(
                f"UPDATE {entry.table} SET {entry.column} = ? WHERE {where}",
                [blank, *params],
            )
            rows_affected[key] = cursor.rowcount
    return PurgeResult(
        rows_affected=rows_affected,
        skipped_unaddressable=tuple(skipped),
        skipped_no_subjects=tuple(no_subjects),
    )


def saved_queries_left(conn: sqlite3.Connection, op_id: str) -> bool:
    """Whether the opt-in query log still holds query text this operation cannot address.

    Only a namespace erase reaches it (the log is namespace-keyed); a memory erase carries no
    NAMESPACE subject and leaves its rows behind. A missing table holds nothing, so it is False.
    """
    present = _present_types(conn, ErasureSubjects(op_id=op_id))
    return (
        "NAMESPACE" not in (present or frozenset())
        and _table_exists(conn, "recall_query_log")
        and _has_content(conn, "recall_query_log", "query")
    )
