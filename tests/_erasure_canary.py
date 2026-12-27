"""Shared canary search for erasure tests (remediation plan R2).

After an erase, nothing in Neo4j or the sidecar may still hold the erased memory's words. These
helpers search for a planted canary string in EVERY property of every node and relationship, and
in every TEXT/BLOB column of every sidecar table. That is a superset of both inventories
(``graph_text_inventory`` and ``telemetry/erasure_inventory.CONTENT_COLUMNS``), so a holder that was
never inventoried is reported too, with its label and property, instead of being missed.

Verified client result shapes (the venv at the time of writing had graphiti_core but no
falkordb/falkordblite package; the falkordb 1.8.2 wheel from the uv cache was read directly):
``falkordb.query_result.QueryResult`` exposes ``header`` as ``[column_type, column_name]`` pairs
and ``result_set`` as rows parsed by ``parse_scalar``. Maps become ``OrderedDict`` (nested maps
too), arrays/lists become ``list``, vecf32 values become ``list[float]``, and integer/string
scalars (including ``id(x)``) become Python ``int``/``str``. ``falkor._rows_from_falkor_result``
turns ``header`` into ``dict(zip([column[1] ...], row))``, so a RETURN alias is the dict key.
Neo4j returns the same shapes for labels/list/map/id (list, dict, int).
"""

from __future__ import annotations

import json
import math
import sqlite3
import uuid as uuidlib
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, NamedTuple


class Hit(NamedTuple):
    store: str  # "node" | "relationship" | "sqlite"
    where: str  # label(s) / rel type / table
    key: str  # uuid or elementId / rowid
    prop: str  # property or column


def new_canary(tag: str = "") -> str:
    return f"CANARY{tag}{uuidlib.uuid4().hex}"


_GRAPH_SCAN = """
MATCH (n)
UNWIND keys(n) AS k
WITH n, k, n[k] AS v
WHERE (v IS :: STRING AND v CONTAINS $c)
   OR (v IS :: LIST<STRING> AND any(x IN v WHERE x CONTAINS $c))
RETURN 'node' AS store, labels(n) AS where, coalesce(n.uuid, elementId(n)) AS key, k AS prop
UNION ALL
MATCH ()-[r]->()
UNWIND keys(r) AS k
WITH r, k, r[k] AS v
WHERE (v IS :: STRING AND v CONTAINS $c)
   OR (v IS :: LIST<STRING> AND any(x IN v WHERE x CONTAINS $c))
RETURN 'relationship' AS store, [type(r)] AS where, coalesce(r.uuid, elementId(r)) AS key,
       k AS prop
"""


def graph_hits(repo: Any, canary: str) -> list[Hit]:
    """Every node/relationship property (string or string list) containing ``canary``."""
    rows = repo.execute(_GRAPH_SCAN, params={"c": canary})
    return [Hit(r["store"], ":".join(sorted(r["where"])), str(r["key"]), r["prop"]) for r in rows]


def sqlite_hits(db_path: str | Path, canary: str) -> list[Hit]:
    """Every row of every sidecar table whose TEXT/BLOB/untyped column contains ``canary``."""
    hits: list[Hit] = []
    if not Path(db_path).exists():
        return hits
    con = sqlite3.connect(str(db_path))
    try:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        needle = canary.encode()
        for table in tables:
            cols = [
                r[1]
                for r in con.execute(f'PRAGMA table_info("{table}")')
                if (r[2] or "").upper() in {"", "TEXT", "BLOB"} or "CHAR" in (r[2] or "").upper()
            ]
            for col in cols:
                # instr on the raw bytes also finds the canary inside JSON or BLOB payloads.
                for (rowid,) in con.execute(
                    f'SELECT rowid FROM "{table}" WHERE instr(CAST("{col}" AS BLOB), ?) > 0',
                    (needle,),
                ):
                    hits.append(Hit("sqlite", table, str(rowid), col))
    finally:
        con.close()
    return hits


def all_hits(repo: Any, db_path: str | Path | None, canary: str) -> list[Hit]:
    return graph_hits(repo, canary) + (sqlite_hits(db_path, canary) if db_path else [])


# --------------------------------------------------------------------------- graph records

class GraphRecord(NamedTuple):
    """One node or relationship as returned by the engine-neutral graph scan."""

    store: str  # "node" | "relationship"
    labels: tuple[str, ...]  # labels(n) or [type(r)]
    uuid: str | None
    internal_id: str  # str(id(x))
    properties: dict[str, Any]
    start: str | None = None  # relationship source identity (uuid else labels+properties)
    end: str | None = None  # relationship target identity (uuid else labels+properties)


#: Engine-neutral scan: ``id()`` is valid on both Neo4j and FalkorDB; maps/lists/vectors come
#: back as Python dict/list, and relationship endpoints are identified by uuid or by content.
_GRAPH_RECORDS_SCAN = """
MATCH (n)
RETURN 'node' AS store, labels(n) AS labels, n.uuid AS uuid, id(n) AS internal_id,
       properties(n) AS properties,
       null AS start_uuid, null AS start_labels, null AS start_properties,
       null AS end_uuid, null AS end_labels, null AS end_properties
UNION ALL
MATCH (a)-[r]->(b)
RETURN 'relationship' AS store, [type(r)] AS labels, r.uuid AS uuid, id(r) AS internal_id,
       properties(r) AS properties,
       a.uuid AS start_uuid, labels(a) AS start_labels, properties(a) AS start_properties,
       b.uuid AS end_uuid, labels(b) AS end_labels, properties(b) AS end_properties
"""


def _labels_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(sorted(str(label) for label in value if str(label)))


def _normalize_value(value: Any) -> Any:
    """Plain, deterministic Python value: dicts sorted by key, tuples/sets to lists."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {
            str(key): _normalize_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_normalize_value(item) for item in sorted(value, key=repr)]
    return value


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _jsonable(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$bytes": bytes(value).hex()}
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return repr(value)
    return value


def _canonical(value: Any) -> str:
    return json.dumps(
        _jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _end_identity(uuid_value: Any, labels: Any, properties: Any) -> str | None:
    if uuid_value is not None and str(uuid_value) != "":
        return str(uuid_value)
    if labels is None and properties is None:
        return None
    props = _normalize_value(properties or {})
    return f"{':'.join(_labels_tuple(labels))}|{_canonical(props)}"


def _row_end(row: Mapping[str, Any], primary: str, alternate: str) -> str | None:
    for name in (primary, alternate):
        if name in row and row[name] is not None:
            raw = row[name]
            if isinstance(raw, Mapping):
                return _end_identity(raw.get("uuid"), raw.get("labels"), raw.get("properties"))
            return str(raw)
        keys = (f"{name}_uuid", f"{name}_labels", f"{name}_properties")
        if any(key in row and row[key] is not None for key in keys):
            return _end_identity(row.get(keys[0]), row.get(keys[1]), row.get(keys[2]))
    return None


def _record_from_row(row: Mapping[str, Any]) -> GraphRecord:
    store = str(row.get("store") or "")
    labels = _labels_tuple(row.get("labels", row.get("where")))
    if not labels and store == "relationship":
        labels = _labels_tuple(row.get("type"))
    properties = _normalize_value(row.get("properties", row.get("props", {})) or {})
    if not isinstance(properties, dict):
        properties = {}
    uuid_value = row.get("uuid", properties.get("uuid"))
    uuid = None if uuid_value is None else str(uuid_value)
    internal = row.get("internal_id", row.get("id", row.get("element_id")))
    internal_id = "" if internal is None else str(internal)
    return GraphRecord(
        store,
        labels,
        uuid,
        internal_id,
        properties,
        _row_end(row, "start", "source"),
        _row_end(row, "end", "target"),
    )


def _where(record: GraphRecord) -> str:
    return ":".join(sorted(record.labels))


def _key(record: GraphRecord) -> str:
    return str(record.uuid) if record.uuid not in (None, "") else str(record.internal_id)


def graph_records(repo: Any) -> list[GraphRecord]:
    """All nodes and relationships, with labels/type, uuid, internal id, properties and ends."""
    rows = repo.execute(_GRAPH_RECORDS_SCAN)
    records = [_record_from_row(row) for row in rows]
    records.sort(
        key=lambda record: (
            record.store,
            _where(record),
            _key(record),
            record.start or "",
            record.end or "",
            _canonical(record.properties),
        )
    )
    return records


# --------------------------------------------------------------------------- value search

def _markers_tuple(markers: str | bytes | Iterable[str | bytes]) -> tuple[Any, ...]:
    if isinstance(markers, (str, bytes, bytearray, memoryview)):
        return (markers,)
    return tuple(markers)


def _marker_text(marker: Any) -> str:
    if isinstance(marker, (bytes, bytearray, memoryview)):
        return bytes(marker).decode("utf-8", "ignore")
    return str(marker)


def _marker_bytes(marker: Any) -> bytes:
    if isinstance(marker, (bytes, bytearray, memoryview)):
        return bytes(marker)
    return str(marker).encode("utf-8")


def _iter_atoms(value: Any) -> Iterable[str | bytes]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (bytes, bytearray, memoryview)):
        yield bytes(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_atoms(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_atoms(item)


def _atom_matches(atom: str | bytes, markers: tuple[Any, ...]) -> bool:
    if isinstance(atom, str):
        return any(_marker_text(marker) in atom for marker in markers)
    raw = bytes(atom)
    for marker in markers:
        if _marker_bytes(marker) in raw or _marker_text(marker) in raw.decode("utf-8", "ignore"):
            return True
    return False


def value_matches(value: Any, marker: Any) -> bool:
    """Does ``value`` contain ``marker`` in a string, list/tuple, nested dict, JSON or bytes?"""
    return _value_matches_markers(value, (marker,))


def _value_matches_markers(value: Any, markers: tuple[Any, ...]) -> bool:
    for atom in _iter_atoms(value):
        if _atom_matches(atom, markers):
            return True
    return False


def _record_get(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _is_sqlite_record(record: Any) -> bool:
    if isinstance(record, Mapping):
        return "table" in record and ("values" in record or "labels" not in record)
    return hasattr(record, "table") and (hasattr(record, "values") or not hasattr(record, "labels"))


def _sqlite_values(record: Any) -> Mapping[str, Any]:
    values = _record_get(record, "values")
    if isinstance(values, Mapping):
        return values
    if isinstance(record, Mapping):
        return {key: value for key, value in record.items() if key not in {"table", "rowid"}}
    return {}


def _sqlite_record_hits(record: Any, markers: tuple[Any, ...]) -> list[Hit]:
    table = str(_record_get(record, "table") or "")
    rowid = _record_get(record, "rowid")
    key = "" if rowid is None else str(rowid)
    hits = []
    for column, value in sorted(_sqlite_values(record).items(), key=lambda pair: str(pair[0])):
        if _value_matches_markers(value, markers):
            hits.append(Hit("sqlite", table, key, str(column)))
    return hits


def find_markers(records: Iterable[Any], markers: str | bytes | Iterable[str | bytes]) -> list[Hit]:
    """One scan for many markers over graph records (or sqlite records from sqlite_records)."""
    marker_list = _markers_tuple(markers)
    hits: list[Hit] = []
    for record in records:
        if _is_sqlite_record(record):
            hits.extend(_sqlite_record_hits(record, marker_list))
            continue
        store = str(_record_get(record, "store") or "")
        labels = _record_get(record, "labels")
        if labels is None:
            labels = _record_get(record, "where")
        where = ":".join(sorted(str(label) for label in _labels_tuple(labels)))
        uuid_value = _record_get(record, "uuid")
        internal = _record_get(record, "internal_id")
        if internal is None:
            internal = _record_get(record, "id")
        key = str(uuid_value) if uuid_value not in (None, "") else str(internal or "")
        properties = _record_get(record, "properties")
        if properties is None:
            properties = _record_get(record, "props")
        if isinstance(properties, Mapping):
            for prop, value in sorted(properties.items(), key=lambda pair: str(pair[0])):
                if _value_matches_markers(value, marker_list):
                    hits.append(Hit(store, where, key, str(prop)))
    hits.sort(key=lambda hit: (hit.store, hit.where, hit.key, hit.prop))
    return hits


def find_sqlite_markers(records: Iterable[Any], markers: str | bytes | Iterable[str | bytes]) -> list[Hit]:
    """Search only sqlite records (table/rowid/values) for many markers."""
    marker_list = _markers_tuple(markers)
    hits: list[Hit] = []
    for record in records:
        if _is_sqlite_record(record):
            hits.extend(_sqlite_record_hits(record, marker_list))
    hits.sort(key=lambda hit: (hit.where, hit.key, hit.prop))
    return hits


# --------------------------------------------------------------------------- vectors

def vector_matches(
    value: Any,
    expected: Sequence[float],
    *,
    tolerance: float = 1e-5,
) -> bool:
    """Is ``value`` (list[float] / Falkor vecf32) approximately ``expected`` (float32 tol)?"""
    if isinstance(value, (str, bytes, bytearray, memoryview, Mapping)):
        return False
    if hasattr(value, "tolist") and callable(value.tolist):
        value = value.tolist()
    if not isinstance(value, Sequence):
        return False
    if len(value) != len(expected):
        return False
    for actual_item, expected_item in zip(value, expected, strict=True):
        if isinstance(actual_item, bool) or not isinstance(actual_item, (int, float)):
            return False
        if not math.isclose(
            float(actual_item), float(expected_item), rel_tol=tolerance, abs_tol=tolerance
        ):
            return False
    return True


# --------------------------------------------------------------------------- sqlite records

def _sqlite_record_dict(table: str, rowid: Any, values: Mapping[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {"table": table, "rowid": rowid, "values": dict(values)}
    for column, value in values.items():
        if column not in record:
            record[column] = value
    return record


def sqlite_records(db_path: str | Path) -> list[dict[str, Any]]:
    """Every row of every sidecar table as a dict: table, rowid, values and flattened columns."""
    records: list[dict[str, Any]] = []
    if db_path is None or not Path(db_path).exists():
        return records
    con = sqlite3.connect(str(db_path))
    try:
        tables = sorted(
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        )
        for table in tables:
            try:
                cursor = con.execute(f'SELECT rowid, * FROM "{table}"')
                header = [item[0] for item in cursor.description]
                for row in cursor:
                    values = {header[index]: row[index] for index in range(1, len(header))}
                    records.append(_sqlite_record_dict(table, row[0], values))
            except sqlite3.OperationalError:
                cursor = con.execute(f'SELECT * FROM "{table}"')
                header = [item[0] for item in cursor.description]
                for index, row in enumerate(cursor, start=1):
                    values = {header[position]: row[position] for position in range(len(header))}
                    records.append(_sqlite_record_dict(table, index, values))
    finally:
        con.close()
    return records


# --------------------------------------------------------------------------- snapshots

def _keys_tuple(keys: Iterable[str] | str) -> tuple[str, ...]:
    if isinstance(keys, str):
        values: Iterable[Any] = (keys,)
    else:
        values = keys
    return tuple(str(key) for key in values if str(key))


def _node_identity(record: GraphRecord) -> str:
    identity = _end_identity(record.uuid, record.labels, record.properties)
    return identity or f"node|{_where(record)}|{_canonical(record.properties)}"


def _relationship_type(record: GraphRecord) -> str:
    if not record.labels:
        return ""
    return record.labels[0] if len(record.labels) == 1 else ":".join(record.labels)


def _relationship_identity(record: GraphRecord) -> str:
    if record.uuid not in (None, ""):
        return str(record.uuid)
    return (
        f"{_relationship_type(record)}|{record.start or ''}->{record.end or ''}|"
        f"{_canonical(record.properties)}"
    )


def _record_matches_keys(record: GraphRecord, keys: tuple[str, ...]) -> bool:
    if not keys:
        return False
    if record.uuid not in (None, "") and any(key in str(record.uuid) for key in keys):
        return True
    return _value_matches_markers(record.properties, keys)


def snapshot(
    repo: Any,
    db_path: str | Path | None,
    keys: Iterable[str] | str,
) -> dict[str, Any]:
    """Deterministic complete records for survivor ``keys`` in the graph and sidecar."""
    key_list = _keys_tuple(keys)
    records = graph_records(repo)

    nodes: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.store != "node" or not _record_matches_keys(record, key_list):
            continue
        identity = _node_identity(record)
        nodes[identity] = {
            "labels": list(record.labels),
            "uuid": record.uuid,
            "properties": _normalize_value(record.properties),
        }
    selected_nodes = set(nodes)

    relationships: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.store != "relationship":
            continue
        matches_self = _record_matches_keys(record, key_list)
        touches_selected = record.start in selected_nodes or record.end in selected_nodes
        if not (matches_self or touches_selected):
            continue
        identity = _relationship_identity(record)
        relationships[identity] = {
            "type": _relationship_type(record),
            "start": record.start,
            "end": record.end,
            "uuid": record.uuid,
            "properties": _normalize_value(record.properties),
        }

    sqlite_rows: dict[str, dict[str, Any]] = {}
    if db_path is not None:
        for row in sqlite_records(db_path):
            table = str(row.get("table") or "")
            rowid = row.get("rowid")
            values = row.get("values") if isinstance(row.get("values"), Mapping) else {}
            if not key_list or not _value_matches_markers(values, key_list):
                continue
            sqlite_rows[f"{table}:{rowid}"] = {
                "table": table,
                "rowid": rowid,
                "values": _normalize_value(values),
            }

    return {
        "nodes": {key: nodes[key] for key in sorted(nodes)},
        "relationships": {key: relationships[key] for key in sorted(relationships)},
        "sqlite": {key: sqlite_rows[key] for key in sorted(sqlite_rows)},
    }


def _changed_paths(before: Any, after: Any, prefix: str = "") -> list[str]:
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        changes: list[str] = []
        for key in sorted(set(before) | set(after), key=str):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in before or key not in after:
                changes.append(path)
            else:
                changes.extend(_changed_paths(before[key], after[key], path))
        return changes
    if isinstance(before, (list, tuple)) and isinstance(after, (list, tuple)):
        return [prefix] if _canonical(before) != _canonical(after) else []
    return [prefix] if before != after else []


def _is_ignored(path: str, ignored: set[str]) -> bool:
    if not ignored:
        return False
    return path in ignored or any(segment in ignored for segment in path.split("."))


def _section(snap: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    section = snap.get(name) if isinstance(snap, Mapping) else None
    return section if isinstance(section, Mapping) else {}


def snapshot_diff(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    ignore: Mapping[str, str] | Iterable[str] | None = None,
) -> list[str]:
    """Name lost/added/changed records and changed fields (``ignore`` maps name -> reason)."""
    ignored = set(ignore or {})
    lines: list[str] = []
    sections = (("nodes", "node"), ("relationships", "relationship"), ("sqlite", "sqlite"))
    for section_name, kind in sections:
        old = _section(before, section_name)
        new = _section(after, section_name)
        for key in sorted(set(old) - set(new)):
            lines.append(f"lost {kind} {key}")
        for key in sorted(set(new) - set(old)):
            lines.append(f"added {kind} {key}")
        for key in sorted(set(old) & set(new)):
            changes = [
                path for path in _changed_paths(old[key], new[key])
                if not _is_ignored(path, ignored)
            ]
            if changes:
                lines.append(f"changed {kind} {key}: {', '.join(changes)}")
    return lines
