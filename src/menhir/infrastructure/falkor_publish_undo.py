"""Undo journal that gives a fenced FalkorDBLite publish Neo4j's rollback (#1347).

On Neo4j, Graphiti's entity and edge writes and both publish-fence hooks share one managed
transaction, so a failure or a fence veto anywhere undoes all of it. FalkorDBLite runs each
statement as its own atomic command and has no multi-statement rollback, so the shared Falkor
session journals a fenced publish and undoes it on any failure or veto.

What a publish owns
    Around every statement the journal reads the records the statement addresses (by the ids in
    its parameters) just before and just after it runs. Only the difference between those two
    reads belongs to the publish: records that appeared, and properties and labels that changed.
    A change another writer makes between two statements of the publish is never the publish's.
    A statement the server refused changed nothing (FalkorDB commands are atomic). A statement
    that never reported back (a cancel, a lost connection) is read again when the undo starts,
    after a write barrier that waits for it to finish.

The undo
    * A relationship the publish created is deleted, wherever another writer has moved it.
    * A node the publish created is deleted, unless something outside the publish now links to
      it: then it is kept and logged, because deleting it would take another writer's
      relationships with it.
    * A property or label the publish changed is put back, but only where the current value is
      still the one the publish wrote. A relationship is followed by its uuid, so a fact another
      writer moved to a new endpoint is restored there rather than deleted.
    * The reserved twin, when the publish created it, goes last with ``cleanup_unlinked_twin`` and
      everything attached to it that no statement addressed by uuid (``READ_CONTEXT`` edges),
      unless the queue node links it. A twin that already existed gets its own properties and its
      ``READ_CONTEXT`` edges put back as they were before the publish.
    The undo starts with a write barrier, then checks whether the commit statement linked the twin:
    a publish that committed, even in the statement a cancel interrupted, is never undone.

Durability
    Each publish appends to a JSON-lines file of its own beside the database. The undo runs under
    the namespace fence lock and is retried there; what it reads back is journaled too, so a later
    retry does not read it again. If it still fails, the journal stays, and every later publish in
    that namespace first tries to finish it, both before its paid extraction and at publish. Until
    it can, those publishes are vetoed with the transient reason ``rollback_pending``; after
    ``UNDO_FAILURE_LIMIT`` failed attempts, or when a file cannot be read, the reason becomes the
    permanent ``rollback_failed`` or ``rollback_unreadable`` and publishes are parked for review.
    No later publish commits on top of an unfinished one. A crash leaves the journal for the next
    start, which undoes journals newest first and sets aside any file it cannot read.

Limits
    Another writer that does not take the namespace lock and writes, during the publish, exactly
    the value the publish wrote to the same property has that value undone too: the two cannot be
    told apart. So does one that writes a record a statement addresses while that one statement
    runs, since the reads before and after it cannot tell whose change it was. Readers can see a
    publish's writes before they are undone.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from menhir.infrastructure.cypher_dialect import literal_identifier

logger = logging.getLogger(__name__)

JOURNAL_VERSION = 2

#: Properties Falkor stores as native vectors. The Python driver reads a vector back as a list, so
#: a restore must wrap it in ``vecf32`` or cosine search breaks (see #1477, #1478).
VECTOR_PROPERTIES = frozenset({"name_embedding", "fact_embedding"})

#: Node labels a publish writes by uuid (each has a uuid index).
UUID_NODE_LABELS = ("Entity", "Episodic")
#: Relationship types a publish writes by uuid (each has a uuid index).
UUID_EDGE_TYPES = ("RELATES_TO", "MENTIONS")
#: ``KEPT_CONFLICT_CYPHER`` merges this label on a natural key, not on its uuid.
CONFLICT_LABEL = "EdgeInvalidationConflict"

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
#: Marks a property that is absent. Never a stored value: it is not a graph type.
_MISSING: tuple[str] = ("__menhir_undo_missing__",)

Record = dict[str, Any]
Rows = list[dict[str, Any]]
SyncQuery = Callable[[str, dict[str, Any]], Rows]
AsyncQuery = Callable[[str, dict[str, Any]], Awaitable[Rows]]
Statement = tuple[str, dict[str, Any]]


# --------------------------------------------------------------------------- ids and snapshots
def _is_id_key(key: object) -> bool:
    return isinstance(key, str) and (
        key == "uuid" or key == "uuids" or key.endswith("_uuid") or key.endswith("_uuids")
    )


def collect_ids(params: object, *, exclude: Iterable[str] = ()) -> set[str]:
    """Every string a statement's parameters hold under an id-shaped key, minus ``exclude``."""
    found: set[str] = set()

    def visit(value: object, keyed: bool) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                visit(item, _is_id_key(key))
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item, keyed)
        elif keyed and isinstance(value, str) and value:
            found.add(value)

    visit(params, False)
    return found - set(exclude)


def mentions_conflicts(params: object) -> bool:
    """Whether a statement may write ``EdgeInvalidationConflict`` records (it carries their key)."""
    if isinstance(params, Mapping):
        return "kept_edge_uuid" in params or any(mentions_conflicts(v) for v in params.values())
    if isinstance(params, (list, tuple)):
        return any(mentions_conflicts(v) for v in params)
    return False


_NODE_COLUMNS = "labels(n) AS labels, null AS start_uuid, null AS end_uuid, properties(n) AS props"

NODE_SNAPSHOT_CYPHER = " UNION ALL ".join(
    f"UNWIND $ids AS id MATCH (n:{literal_identifier(label)} {{uuid: id}}) "
    f"RETURN 'node' AS kind, n.uuid AS uuid, {_NODE_COLUMNS}"
    for label in UUID_NODE_LABELS
)
EDGE_SNAPSHOT_CYPHER = " UNION ALL ".join(
    f"UNWIND $ids AS id MATCH (a)-[r:{literal_identifier(rel)} {{uuid: id}}]->(b) "
    "RETURN 'edge' AS kind, r.uuid AS uuid, [type(r)] AS labels, a.uuid AS start_uuid, "
    "b.uuid AS end_uuid, properties(r) AS props"
    for rel in UUID_EDGE_TYPES
)
CONFLICT_SNAPSHOT_CYPHER = (
    f"MATCH (n:{literal_identifier(CONFLICT_LABEL)}) "
    "WHERE n.uuid IN $ids OR (n.kept_edge_uuid IN $ids AND n.cause_edge_uuid IN $ids) "
    f"RETURN 'conflict' AS kind, n.uuid AS uuid, {_NODE_COLUMNS}"
)


def snapshot_queries(*, conflicts: bool) -> list[str]:
    queries = [NODE_SNAPSHOT_CYPHER, EDGE_SNAPSHOT_CYPHER]
    if conflicts:
        queries.append(CONFLICT_SNAPSHOT_CYPHER)
    return queries


COMMITTED_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) WHERE q.resolved_episode_uuid = $twin_uuid "
    "RETURN count(q) AS committed"
)
TWIN_CYPHER = "MATCH (g:Episodic {uuid: $twin_uuid}) RETURN count(g) AS present"
#: Deletes the twin unless the queue node links it: a committed publish keeps its twin.
DELETE_TWIN_CYPHER = (
    "MATCH (g:Episodic {uuid: $twin_uuid}) "
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) WHERE q.resolved_episode_uuid = $twin_uuid "
    "WITH g, count(q) AS linked WHERE linked = 0 DETACH DELETE g RETURN count(*) AS deleted"
)
#: The twin's READ_CONTEXT edges carry no uuid, so a twin that already existed has them read whole.
TWIN_CONTEXT_CYPHER = (
    "MATCH (g:Episodic {uuid: $twin_uuid})-[r:READ_CONTEXT]->(o) "
    "RETURN r.kind AS kind, coalesce(o.uuid, o.turn_id) AS target, properties(r) AS props"
)
_TWIN_CONTEXT_MATCH = (
    "MATCH (g:Episodic {uuid: $twin_uuid})-[x:READ_CONTEXT]->(o) "
    "WHERE x.kind = $kind AND coalesce(o.uuid, o.turn_id) = $target"
)

#: Undo attempts after which a namespace's unfinished undo parks its publishes for review.
UNDO_FAILURE_LIMIT = 5

#: A write that matches nothing. FalkorDB runs write queries one at a time per graph, so this
#: returns only after a write already sent (a cancelled statement still in flight) has finished.
BARRIER_CYPHER = "MATCH (b:MenhirPublishUndoBarrier {key: $key}) SET b.seen = true"


def record_key(record: Mapping[str, Any]) -> str:
    """Identity of one stored record. An edge instance includes its endpoints."""
    kind = record["kind"]
    if kind == "edge":
        return f"edge:{record['labels'][0]}:{record['uuid']}:{record['start']}:{record['end']}"
    if kind == "conflict":
        props = record["props"]
        natural = [props.get("group_id"), props.get("kept_edge_uuid"), props.get("cause_edge_uuid")]
        return "conflict:" + json.dumps(natural)
    return f"node:{record['uuid']}"


def owner_key(record: Mapping[str, Any]) -> str:
    """Identity whose properties the publish owns. A relationship is followed by its uuid."""
    if record["kind"] == "edge":
        return f"edge:{record['labels'][0]}:{record['uuid']}"
    return record_key(record)


def parse_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, Record]:
    out: dict[str, Record] = {}
    for row in rows:
        record = {
            "kind": row["kind"],
            "uuid": None if row.get("uuid") is None else str(row["uuid"]),
            "labels": sorted(str(label) for label in (row.get("labels") or [])),
            "start": row.get("start_uuid"),
            "end": row.get("end_uuid"),
            "props": dict(row.get("props") or {}),
        }
        if record["kind"] != "conflict" and not record["uuid"]:
            continue
        out[record_key(record)] = record
    return out


def snapshot(query: SyncQuery, ids: Iterable[str], *, conflicts: bool) -> dict[str, Record]:
    """Read the records ``ids`` address with blocking queries."""
    wanted = sorted(set(ids))
    out: dict[str, Record] = {}
    if wanted:
        for cypher in snapshot_queries(conflicts=conflicts):
            out.update(parse_rows(query(cypher, {"ids": wanted})))
    return out


def _same(left: object, right: object) -> bool:
    """Value equality where NaN equals NaN, so an untouched NaN never looks changed."""
    if left is _MISSING or right is _MISSING:
        return left is right
    if isinstance(left, float) and isinstance(right, float) and math.isnan(left) and math.isnan(right):
        return True
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    # A type change (1 to 1.0 or True) is a change: Python equality would hide it.
    return type(left) is type(right) and bool(left == right)


# --------------------------------------------------------------------------- journal state
@dataclass
class JournalState:
    """Everything the undo needs, folded from journal events (in memory and from a file)."""

    q_uuid: str
    twin_uuid: str
    namespace: str
    seq: int = 0
    #: Whether the reserved twin existed before the first statement (None: no statement ran).
    twin_existed: bool | None = None
    #: Owner keys seen in any before-read: those records are not the publish's to delete.
    preexisting: set[str] = field(default_factory=set)
    #: record_key -> the record as the publish last wrote it, for records it created.
    created: dict[str, Record] = field(default_factory=dict)
    #: owner_key -> {"record": ..., "props": {name: [original, written]}, "labels": {label: added}}.
    owned: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: statement number -> {"ids", "conflicts", "before"} for statements with no after-read yet.
    pending: dict[int, dict[str, Any]] = field(default_factory=dict)
    #: A twin that already existed: its READ_CONTEXT edges before the publish (no uuid on them).
    twin_context: list[dict[str, Any]] | None = None
    #: Undo attempts that failed for this journal, across publishes and starts.
    failed_attempts: int = 0

    def apply(self, event: Mapping[str, Any]) -> None:
        if "twin_existed" in event:
            self.twin_existed = bool(event["twin_existed"])
        if "twin_context" in event:
            self.twin_context = list(event["twin_context"])
        if "undo_failed" in event:
            self.failed_attempts += 1
        if "before" in event:
            self.pending[int(event["stmt"])] = {
                "ids": list(event["ids"]),
                "conflicts": bool(event.get("conflicts")),
                "before": event["before"],
            }
        if "after" in event:
            pending = self.pending.pop(int(event["stmt"]), None)
            if pending is not None:
                self.record(pending["before"], event["after"])

    def record(self, before: Mapping[str, Record], after: Mapping[str, Record]) -> None:
        """Fold one statement's own changes (``after`` minus ``before``) into what it owns."""
        created_owners = {owner_key(r) for r in self.created.values()}
        for key, record in before.items():
            # A record the publish created, even one another writer since moved, stays created.
            if key not in self.created and owner_key(record) not in created_owners:
                self.preexisting.add(owner_key(record))
        gone = {owner_key(before[key]): before[key] for key in before.keys() - after.keys()}
        for key, new in after.items():
            old = before.get(key)
            if old is None and key not in self.created:
                moved = gone.get(owner_key(new)) if new["kind"] == "edge" else None
                if moved is not None and record_key(moved) not in self.created:
                    self._own(moved, new)  # an existing edge moved to new endpoints, not a new one
                else:
                    self.created[key] = new  # it appeared while this statement ran
                continue
            if key in self.created:
                self.created[key] = new
                continue
            self._own(old, new)

    def _own(self, old: Record, new: Record) -> None:
        props = {
            name: (old["props"].get(name, _MISSING), new["props"].get(name, _MISSING))
            for name in set(old["props"]) | set(new["props"])
            if not _same(old["props"].get(name, _MISSING), new["props"].get(name, _MISSING))
        }
        added = set(new["labels"]) - set(old["labels"]) if new["kind"] != "edge" else set()
        removed = set(old["labels"]) - set(new["labels"]) if new["kind"] != "edge" else set()
        if not props and not added and not removed:
            return
        entry = self.owned.setdefault(owner_key(new), {"record": new, "props": {}, "labels": {}})
        entry["record"] = new
        for name, (before_value, after_value) in props.items():
            mine = entry["props"].get(name)
            if mine is not None and _same(mine[1], before_value):
                mine[1] = after_value  # the publish changed its own value again
            else:
                entry["props"][name] = [before_value, after_value]  # first change, or after another writer
        for label in added:
            entry["labels"][label] = True
        for label in removed:
            entry["labels"][label] = False


# --------------------------------------------------------------------------- undo plan
def _match(record: Record) -> tuple[str, dict[str, Any]]:
    if record["kind"] == "edge":
        rel = literal_identifier(record["labels"][0])
        return (
            f"MATCH (a)-[x:{rel} {{uuid: $uuid}}]->(b) WHERE a.uuid = $start AND b.uuid = $end",
            {"uuid": record["uuid"], "start": record["start"], "end": record["end"]},
        )
    if record["kind"] == "conflict":
        props = record["props"]
        return (
            # The record's own identity, not a tenancy filter: a missing group id matches only
            # another missing group id.
            f"MATCH (x:{literal_identifier(CONFLICT_LABEL)} {{kept_edge_uuid: $kept, cause_edge_uuid: $cause}}) "
            "WHERE coalesce(x.group_id, '') = coalesce($group, '')",
            {
                "kept": props.get("kept_edge_uuid"),
                "cause": props.get("cause_edge_uuid"),
                "group": props.get("group_id"),
            },
        )
    label = next((name for name in UUID_NODE_LABELS if name in record["labels"]), record["labels"][0])
    return f"MATCH (x:{literal_identifier(label)} {{uuid: $uuid}})", {"uuid": record["uuid"]}


def _is_vector(name: str, value: object) -> bool:
    return (
        name in VECTOR_PROPERTIES
        and isinstance(value, list)
        and bool(value)
        and all(type(item) in (int, float) and math.isfinite(item) for item in value)
    )


def _property_changes(
    entry: Mapping[str, Any], cur: Record, params: dict[str, Any]
) -> tuple[list[str], list[str]]:
    sets: list[str] = []
    removes: list[str] = []
    odd: dict[str, Any] = {}
    for name, (original, written) in sorted(entry["props"].items()):
        if not _same(cur["props"].get(name, _MISSING), written):
            continue  # another writer changed it since: theirs now
        if not _IDENTIFIER.fullmatch(name):
            # No literal is safe for this key: a map sets it, and a null in the map removes it.
            odd[name] = None if original is _MISSING else original
        elif original is _MISSING:
            removes.append(f"x.`{name}`")
        else:
            param = f"p{len(params)}"
            params[param] = original
            value = f"vecf32(${param})" if _is_vector(name, original) else f"${param}"
            sets.append(f"x.`{name}` = {value}")
    if odd:
        params["odd"] = odd
        sets.append("x += $odd")
    return sets, removes


def _label_changes(entry: Mapping[str, Any], cur: Record) -> tuple[list[str], list[str]]:
    sets: list[str] = []
    removes: list[str] = []
    for label, added in sorted(entry["labels"].items()):
        if not _IDENTIFIER.fullmatch(label):
            logger.warning("Falkor publish undo cannot restore the label %r safely", label)
        elif added and label in cur["labels"]:
            removes.append(f"x:`{label}`")
        elif not added and label not in cur["labels"]:
            sets.append(f"x:`{label}`")
    return sets, removes


def _restore(entry: Mapping[str, Any], cur: Record) -> Statement | None:
    """Put back what the publish wrote and still owns on ``cur``."""
    match, params = _match(cur)
    sets, removes = _property_changes(entry, cur, params)
    if cur["kind"] != "edge":
        label_sets, label_removes = _label_changes(entry, cur)
        sets += label_sets
        removes += label_removes
    if not sets and not removes:
        return None
    text = match + (" SET " + ", ".join(sets) if sets else "")
    text += " REMOVE " + ", ".join(removes) if removes else ""
    return text, params


#: Deletes a node the publish created unless something outside the publish links to it. It runs
#: after the publish's own edges are deleted, so only links to the twin (removed last) are its own.
_GUARDED_NODE_DELETE = (
    " OPTIONAL MATCH (x)-[r]-(o) WHERE coalesce(o.uuid, '') <> $twin_uuid"
    " WITH x, count(r) AS outside WHERE outside = 0 DETACH DELETE x RETURN count(*) AS deleted"
)


def plan_undo(state: JournalState, current: Mapping[str, Record]) -> dict[str, list[Statement]]:
    """The undo in three phases: created edges, restores, then created nodes.

    ``current`` is a fresh read of every record the journal knows. Pure, and safe to re-run after
    a partial undo: a restored value no longer equals what the publish wrote.
    """
    twin = f"node:{state.twin_uuid}"
    created_edge_owners = {
        owner_key(r) for r in state.created.values() if r["kind"] == "edge"
    } - state.preexisting
    edges: list[Statement] = []
    nodes: list[Statement] = []
    restores: list[Statement] = []
    for key, cur in sorted(current.items()):
        if key == twin and state.twin_existed is not True:
            continue  # a twin the publish created goes whole, last
        if cur["kind"] == "edge" and (key in state.created or owner_key(cur) in created_edge_owners):
            match, params = _match(cur)
            edges.append((f"{match} DELETE x", params))  # created by the publish, wherever it is now
            continue
        if key in state.created and cur["kind"] != "edge":
            match, params = _match(cur)
            nodes.append((match + _GUARDED_NODE_DELETE, {**params, "twin_uuid": state.twin_uuid}))
            continue
        if key in state.created:
            continue
        entry = state.owned.get(owner_key(cur))
        if entry is not None:
            statement = _restore(entry, cur)
            if statement is not None:
                restores.append(statement)
    return {"edges": edges, "restores": restores, "nodes": nodes}


def _known_ids(state: JournalState) -> tuple[set[str], bool]:
    ids: set[str] = set()
    conflicts = False
    records = [*state.created.values(), *(entry["record"] for entry in state.owned.values())]
    for record in records:
        if record["uuid"]:
            ids.add(record["uuid"])
        for name in ("kept_edge_uuid", "cause_edge_uuid"):
            if record["props"].get(name):
                ids.add(str(record["props"][name]))
        conflicts = conflicts or record["kind"] == "conflict"
    for pending in state.pending.values():
        ids.update(pending["ids"])
        conflicts = conflicts or pending["conflicts"]
    return ids - {state.q_uuid}, conflicts


def _context_key(row: Mapping[str, Any]) -> str:
    return json.dumps([row.get("kind"), row.get("target")])


def read_twin_context(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"kind": row.get("kind"), "target": row.get("target"), "props": dict(row.get("props") or {})}
        for row in rows
        if row.get("target") is not None
    ]


def plan_twin_context(state: JournalState, current: Iterable[Mapping[str, Any]]) -> list[Statement]:
    """Put a twin that already existed back to its READ_CONTEXT edges from before the publish."""
    if state.twin_existed is not True or state.twin_context is None:
        return []
    original = {_context_key(row): row for row in state.twin_context}
    statements: list[Statement] = []
    for row in current:
        params = {"twin_uuid": state.twin_uuid, "kind": row["kind"], "target": row["target"]}
        old = original.get(_context_key(row))
        if old is None:
            statements.append((f"{_TWIN_CONTEXT_MATCH} DELETE x", params))
            continue
        props = {
            name: [old["props"].get(name, _MISSING), value]
            for name, value in row["props"].items()
            if not _same(old["props"].get(name, _MISSING), value)
        }
        sets, removes = _property_changes({"props": props}, {"props": row["props"]}, params)
        if sets or removes:
            text = _TWIN_CONTEXT_MATCH + (" SET " + ", ".join(sets) if sets else "")
            text += " REMOVE " + ", ".join(removes) if removes else ""
            statements.append((text, params))
    return statements


def undo_publish(
    state: JournalState,
    query: SyncQuery,
    cleanup_twin: Callable[[str, str], object],
    persist: Callable[[Mapping[str, Any]], object] | None = None,
) -> bool:
    """Undo one journaled publish with blocking queries. False when it had already committed.

    ``persist`` journals the read-back of statements that never reported back, so a later retry
    does not read them again and take another writer's changes for the publish's own. Raises on
    any failure; every step is safe to run again.
    """
    # First let anything this publish already sent finish, the commit statement included.
    query(BARRIER_CYPHER, {"key": uuid4().hex})
    rows = query(COMMITTED_CYPHER, {"q_uuid": state.q_uuid, "twin_uuid": state.twin_uuid})
    if rows and int(rows[0].get("committed") or 0):
        return False
    # A statement that never reported back: whatever it did is visible now, and is its own.
    for stmt in sorted(state.pending):
        pending = state.pending[stmt]
        event = {"stmt": stmt, "after": snapshot(query, pending["ids"], conflicts=pending["conflicts"])}
        if persist is not None:
            persist(event)
        state.apply(event)
    ids, conflicts = _known_ids(state)
    plan = plan_undo(state, snapshot(query, ids, conflicts=conflicts))
    context = plan_twin_context(
        state, read_twin_context(query(TWIN_CONTEXT_CYPHER, {"twin_uuid": state.twin_uuid}))
    ) if state.twin_existed is True else []
    for cypher, params in (*plan["edges"], *context, *plan["restores"]):
        query(cypher, params)
    for cypher, params in plan["nodes"]:
        result = query(cypher, params)
        if not (result and int(result[0].get("deleted") or 0)):
            logger.warning(
                "Falkor publish undo kept node %s: something outside the publish links to it",
                params.get("uuid"),
            )
    if state.twin_existed is False:
        present = query(TWIN_CYPHER, {"twin_uuid": state.twin_uuid})
        if present and int(present[0].get("present") or 0):
            # The twin goes with what only it used, then itself even if the queue node is gone.
            cleanup_twin(state.q_uuid, state.twin_uuid)
            query(DELETE_TWIN_CYPHER, {"twin_uuid": state.twin_uuid, "q_uuid": state.q_uuid})
    return True


# --------------------------------------------------------------------------- journal files
def _encode(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        return {"$float": repr(value)}
    if isinstance(value, dict):
        return {str(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"a graph value of type {type(value).__name__} cannot be journaled")


def _decode(value: object) -> object:
    if isinstance(value, dict):
        if set(value) == {"$float"}:
            return float(value["$float"])
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def journal_dir(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".publish-undo")


def _namespace_tag(namespace: str) -> str:
    return hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:16]


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    # Names are <namespace tag>-<start time, ns, 20 digits>-<random>.jsonl.
    return sorted(paths, key=lambda path: path.name.split("-", 1)[-1], reverse=True)


def namespace_journals(db_path: Path | None, namespace: str) -> list[Path]:
    """This namespace's unfinished journals, newest first."""
    if db_path is None:
        return []
    directory = journal_dir(db_path)
    if not directory.is_dir():
        return []
    return _newest_first(directory.glob(f"{_namespace_tag(namespace)}-*.jsonl"))


def namespace_hold_reason(db_path: Path | None, namespace: str) -> str | None:
    """Why a publish in this namespace must wait for an earlier undo, or None.

    ``rollback_unreadable`` and ``rollback_failed`` are permanent: an operator has to look at the
    files under the database's ``.publish-undo`` folder. ``rollback_pending`` clears on a retry.
    """
    if db_path is None:
        return None
    directory = journal_dir(db_path)
    if not directory.is_dir():
        return None
    tag = _namespace_tag(namespace)
    if any(directory.glob(f"{tag}-*.jsonl.unreadable")):
        return "rollback_unreadable"
    paths = namespace_journals(db_path, namespace)
    if not paths:
        return None
    for path in paths:
        try:
            if load_journal(path).failed_attempts >= UNDO_FAILURE_LIMIT:
                return "rollback_failed"
        except Exception:
            return "rollback_unreadable"
    return "rollback_pending"


def append_event(path: Path, event: Mapping[str, Any]) -> None:
    """Append one event to an existing journal. It starts on a fresh line: the last may be torn."""
    line = json.dumps(_encode(dict(event)), separators=(",", ":"))
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n" + line + "\n")
        handle.flush()


class JournalUnwritable(Exception):
    """The journal could not be written, so the statement was not sent (the session vetoes it)."""


class PublishUndoJournal:
    """Journal of one fenced publish. ``before``/``after``/``refused`` wrap each statement."""

    def __init__(
        self, query: AsyncQuery, *, q_uuid: str, twin_uuid: str, namespace: str, db_path: Path | None
    ) -> None:
        self._query = query  # the publish's own async connection
        seq = time.time_ns()
        self.state = JournalState(q_uuid=q_uuid, twin_uuid=twin_uuid, namespace=namespace, seq=seq)
        self.path = (
            None
            if db_path is None
            else journal_dir(db_path) / f"{_namespace_tag(namespace)}-{seq:020d}-{uuid4().hex[:8]}.jsonl"
        )
        self._stmt = 0
        self._started = False
        self._closed = False
        self._torn = False
        self._lock = threading.Lock()

    @property
    def memory_only(self) -> bool:
        return self.path is None

    def _write(self, event: Mapping[str, Any]) -> None:
        with self._lock:
            if self._closed or self.path is None:
                return  # discarded: a late write must not bring back a file with no header
            try:
                line = json.dumps(_encode(dict(event)), separators=(",", ":"))
            except (TypeError, ValueError):
                # Only crash safety is lost for this publish; the in-process undo still has it all.
                logger.warning(
                    "Falkor publish journal for %s kept in memory only", self.state.twin_uuid, exc_info=True
                )
                self._remove()
                self.path = None
                return
            try:
                self._append(line)
            except OSError:
                self._torn = True  # a partial line may be on disk: the next one starts fresh
                raise

    def append(self, event: Mapping[str, Any]) -> None:
        """Journal an event outside a statement (an undo's read-back). Never raises."""
        try:
            self._write(event)
        except Exception:
            logger.warning("Falkor publish journal write failed", exc_info=True)

    def _append(self, line: str) -> None:
        assert self.path is not None
        if not self._started:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            header = {
                "version": JOURNAL_VERSION,
                "q_uuid": self.state.q_uuid,
                "twin_uuid": self.state.twin_uuid,
                "namespace": self.state.namespace,
                "seq": self.state.seq,
                "started_at": datetime.now(UTC).isoformat(),
            }
            with self.path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(header) + "\n")
            self._started = True
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(("\n" if self._torn else "") + line + "\n")
            handle.flush()
        self._torn = False

    async def _snapshot(self, ids: Iterable[str], conflicts: bool) -> dict[str, Record]:
        wanted = sorted(set(ids))
        out: dict[str, Record] = {}
        if wanted:
            for cypher in snapshot_queries(conflicts=conflicts):
                out.update(parse_rows(await self._query(cypher, {"ids": wanted})))
        return out

    async def before(self, params: Mapping[str, Any]) -> int:
        """Read and journal what this statement addresses. A raise stops the statement."""
        event: dict[str, Any] = {}
        if self.state.twin_existed is None:
            rows = await self._query(TWIN_CYPHER, {"twin_uuid": self.state.twin_uuid})
            event["twin_existed"] = bool(rows and int(rows[0].get("present") or 0))
            if event["twin_existed"]:
                context = await self._query(TWIN_CONTEXT_CYPHER, {"twin_uuid": self.state.twin_uuid})
                event["twin_context"] = read_twin_context(context)
        twin_existed = event.get("twin_existed", self.state.twin_existed)
        exclude = (self.state.q_uuid,) if twin_existed else (self.state.q_uuid, self.state.twin_uuid)
        # A created twin goes whole, so its own changes need no undo and its text stays out.
        ids = collect_ids(params, exclude=exclude)
        conflicts = mentions_conflicts(params)
        self._stmt += 1
        event.update(
            {"stmt": self._stmt, "ids": sorted(ids), "conflicts": conflicts, "before": await self._snapshot(ids, conflicts)}
        )
        try:
            await asyncio.to_thread(self._write, event)
        except OSError as exc:
            # Nothing ran yet: without a journal the statement could not be undone after a crash.
            logger.warning("Falkor publish journal could not be written", exc_info=True)
            raise JournalUnwritable(str(exc)) from exc
        self.state.apply(event)
        return self._stmt

    async def after(self, stmt: int) -> None:
        """Journal what the statement did. Never raises: an unread statement is re-read later."""
        pending = self.state.pending.get(stmt)
        if pending is None:
            return
        try:
            event = {"stmt": stmt, "after": await self._snapshot(pending["ids"], pending["conflicts"])}
        except Exception:
            logger.warning("Falkor publish journal could not read statement %d back", stmt, exc_info=True)
            return
        self.state.apply(event)
        try:
            await asyncio.to_thread(self._write, event)
        except Exception:
            logger.warning("Falkor publish journal write failed", exc_info=True)

    def refused(self, stmt: int) -> None:
        """The server refused the statement: it changed nothing (Falkor commands are atomic)."""
        pending = self.state.pending.get(stmt)
        if pending is None:
            return
        event = {"stmt": stmt, "after": pending["before"]}
        self.state.apply(event)
        self.append(event)

    def discard(self) -> None:
        """The publish committed or was undone: drop the file, and write nothing to it again."""
        with self._lock:
            self._closed = True
            self._remove()

    def _remove(self) -> None:
        if self.path is None:
            return
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Falkor publish journal %s could not be removed", self.path, exc_info=True)


def load_journal(path: Path) -> JournalState:
    """Fold a journal file. A torn line (a crash or a failed write mid-line) is skipped.

    Every event is written before what it describes can happen (a statement runs only once its
    ``before`` is on disk), so a torn ``before`` names a statement that never ran, and a torn
    ``after`` leaves its statement pending, to be read back by the undo.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise ValueError("empty publish undo journal")
    header = json.loads(lines[0])
    if header.get("version") != JOURNAL_VERSION:
        raise ValueError(f"unknown publish undo journal version {header.get('version')!r}")
    state = JournalState(
        q_uuid=str(header["q_uuid"]),
        twin_uuid=str(header["twin_uuid"]),
        namespace=str(header["namespace"]),
        seq=int(header["seq"]),
    )
    for index, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        try:
            event = _decode(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("Falkor publish undo journal %s: torn line %d skipped", path.name, index)
            continue
        if not isinstance(event, dict):
            raise ValueError(f"line {index} of {path.name} is not an event")
        state.apply(event)
    return state


def finish_journals(
    paths: Iterable[Path], query: SyncQuery, cleanup_twin: Callable[[str, str], object]
) -> dict[str, int]:
    """Undo each journal in the order given and delete it.

    A file that cannot be read is renamed ``*.unreadable`` and logged. A journal whose undo
    fails stays in place for the next try; the count says how many did.
    """
    counts = {"undone": 0, "committed": 0, "unreadable": 0, "failed": 0}
    for path in paths:
        try:
            state = load_journal(path)
        except Exception:
            counts["unreadable"] += 1
            logger.exception(
                "Falkor publish undo journal %s cannot be read; set aside, and publishes in its "
                "namespace are parked until an operator removes it",
                path.name,
            )
            try:
                os.replace(path, path.with_name(path.name + ".unreadable"))
            except OSError:
                logger.exception("Falkor publish undo journal %s could not be set aside", path.name)
            continue
        try:
            undone = undo_publish(state, query, cleanup_twin, lambda event, p=path: append_event(p, event))
        except Exception:
            counts["failed"] += 1
            logger.exception("Falkor publish undo for %s failed; it stays for the next try", path.name)
            _note_failure(path, state)
            continue
        counts["undone" if undone else "committed"] += 1
        if undone:
            logger.warning(
                "Undid an unfinished Falkor publish for q_uuid=%s twin_uuid=%s", state.q_uuid, state.twin_uuid
            )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Falkor publish undo journal %s is finished but could not be removed", path.name)
    return counts


def _note_failure(path: Path, state: JournalState) -> None:
    try:
        append_event(path, {"undo_failed": True})
    except Exception:
        logger.exception("Falkor publish undo journal %s: failure not recorded", path.name)
        return
    if state.failed_attempts + 1 >= UNDO_FAILURE_LIMIT:
        logger.error(
            "Falkor publish undo for %s failed %d times; publishes in its namespace are parked until "
            "it is finished (it is retried on each publish and at start) or the file is removed",
            path.name,
            state.failed_attempts + 1,
        )


def recover_publish_undo_journals(
    db_path: Path, query: SyncQuery, cleanup_twin: Callable[[str, str], object]
) -> dict[str, int]:
    """Startup: undo every journal a crash or a failed undo left, newest first. Never raises."""
    directory = journal_dir(db_path)
    if not directory.is_dir():
        return {"undone": 0, "committed": 0, "unreadable": 0, "failed": 0}
    counts = finish_journals(_newest_first(directory.glob("*.jsonl")), query, cleanup_twin)
    try:
        os.rmdir(directory)
    except OSError:
        pass
    return counts
