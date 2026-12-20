"""Undo journal that gives a fenced FalkorDBLite publish Neo4j's rollback (#1347).

On Neo4j, Graphiti's entity and edge writes and both publish-fence hooks share one managed
transaction, so a failure or a fence veto anywhere undoes all of it. FalkorDBLite runs each
statement as its own atomic command and has no multi-statement rollback. A failed publish used to
be repaired by ``cleanup_unlinked_twin``, which removes the twin and the edges only it used, but
left new entities, summaries Graphiti merged into existing entities, and the expiry Graphiti set on
older facts the episode contradicted. A veto skipped even that cleanup.

The journal records the state of every node and edge a statement addresses *before* the
statement runs (its before-image) and again after it succeeds (its after-image). On failure it
undoes the publish:

* a node or edge that did not exist before the publish is deleted;
* a property or label the publish changed is put back, but only where the current value is still
  the one the publish wrote. A value another writer changed since is left alone. For a statement
  that failed or never reported back, the current value counts as the publish's own.

Records are addressed by the ids in each statement's parameters: every value under a ``uuid`` key
or a key ending in ``_uuid``, ``_uuids`` or ``uuids``. Every node or edge a publish writes is
addressed that way, except ``READ_CONTEXT`` and ``MENTIONS`` edges, which hang off the new twin and
go with it. The queue node is never journaled: only the final commit statement writes it, and that
statement is atomic.

Each step is also appended to a JSON-lines file next to the database, so a process that dies
mid-publish is rolled back by ``recover_publish_undo_journals`` at the next start. A publish whose
commit statement already linked the twin is committed and is never rolled back.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from menhir.infrastructure.cypher_dialect import literal_identifier

logger = logging.getLogger(__name__)

#: Properties Falkor stores as native vectors. The Python driver reads a vector back as a list, so
#: a restore must wrap it in ``vecf32`` or cosine search breaks (see #1477, #1478).
VECTOR_PROPERTIES = frozenset({"name_embedding", "fact_embedding"})

#: Node labels a publish writes, looked up by ``uuid`` (each has a uuid index).
JOURNALED_NODE_LABELS = ("Entity", "Episodic", "EdgeInvalidationConflict")
#: Relationship types a publish writes by ``uuid`` (each has a uuid index).
JOURNALED_EDGE_TYPES = ("RELATES_TO", "MENTIONS")

JOURNAL_VERSION = 1

_MISSING: Any = object()

Query = Callable[[str, dict[str, Any]], Awaitable[list[dict[str, Any]]]]
SyncQuery = Callable[[str, dict[str, Any]], list[dict[str, Any]]]
Record = dict[str, Any]
Statement = tuple[str, dict[str, Any]]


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


def _snapshot_cypher() -> str:
    blocks = [
        f"UNWIND $ids AS id MATCH (n:{literal_identifier(label)} {{uuid: id}}) "
        "RETURN 'node' AS kind, n.uuid AS uuid, labels(n) AS labels, null AS start_uuid, null AS end_uuid, "
        "properties(n) AS props"
        for label in JOURNALED_NODE_LABELS
    ]
    # KEPT_CONFLICT_CYPHER merges on the natural key, so a record written under an older uuid
    # derivation is found by its kept and cause edge uuids, not by the row's uuid.
    blocks.append(
        "MATCH (n:EdgeInvalidationConflict) "
        "WHERE n.kept_edge_uuid IN $ids AND n.cause_edge_uuid IN $ids "
        "RETURN 'node' AS kind, n.uuid AS uuid, labels(n) AS labels, null AS start_uuid, null AS end_uuid, "
        "properties(n) AS props"
    )
    blocks.extend(
        f"UNWIND $ids AS id MATCH (a)-[r:{literal_identifier(rel)} {{uuid: id}}]->(b) "
        "RETURN 'edge' AS kind, r.uuid AS uuid, [type(r)] AS labels, a.uuid AS start_uuid, "
        "b.uuid AS end_uuid, properties(r) AS props"
        for rel in JOURNALED_EDGE_TYPES
    )
    return " UNION ALL ".join(blocks)


SNAPSHOT_CYPHER = _snapshot_cypher()

COMMITTED_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) WHERE q.resolved_episode_uuid = $twin_uuid "
    "RETURN count(q) AS committed"
)


def record_key(record: Mapping[str, Any]) -> str:
    """Identity of a snapshot row. Edges include their endpoints: a uuid can repeat across them."""
    if record["kind"] == "edge":
        return f"edge:{record['labels'][0]}:{record['uuid']}:{record['start']}:{record['end']}"
    return f"node:{record['uuid']}"


def parse_snapshot(rows: Iterable[Mapping[str, Any]]) -> dict[str, Record]:
    """Snapshot rows keyed by ``record_key``; rows without a uuid are not addressable."""
    out: dict[str, Record] = {}
    for row in rows:
        if not row.get("uuid"):
            continue
        record = {
            "kind": row["kind"],
            "uuid": str(row["uuid"]),
            "labels": sorted(str(label) for label in (row.get("labels") or [])),
            "start": row.get("start_uuid"),
            "end": row.get("end_uuid"),
            "props": dict(row.get("props") or {}),
        }
        out[record_key(record)] = record
    return out


def _primary_label(labels: list[str]) -> str:
    for label in JOURNALED_NODE_LABELS:
        if label in labels:
            return label
    return labels[0]


def _value_expr(key: str, value: object, name: str) -> str:
    if (
        key in VECTOR_PROPERTIES
        and isinstance(value, list)
        and value
        and all(type(item) in (int, float) and math.isfinite(item) for item in value)
    ):
        return f"vecf32(${name})"
    return f"${name}"


def _match_clause(record: Record) -> tuple[str, dict[str, Any]]:
    if record["kind"] == "edge":
        rel = literal_identifier(record["labels"][0])
        return (
            f"MATCH (a)-[x:{rel} {{uuid: $uuid}}]->(b) WHERE a.uuid = $start AND b.uuid = $end",
            {"uuid": record["uuid"], "start": record["start"], "end": record["end"]},
        )
    label = literal_identifier(_primary_label(record["labels"]))
    return f"MATCH (x:{label} {{uuid: $uuid}})", {"uuid": record["uuid"]}


def _restore_statement(pre: Record, post: Record, cur: Record) -> Statement | None:
    """Put back what the publish changed, where the current value is still the publish's."""
    match, params = _match_clause(cur)
    sets: list[str] = []
    removes: list[str] = []
    pre_props, post_props, cur_props = pre["props"], post["props"], cur["props"]
    for key in sorted(set(pre_props) | set(post_props)):
        before = pre_props.get(key, _MISSING)
        written = post_props.get(key, _MISSING)
        if before == written or cur_props.get(key, _MISSING) != written:
            continue
        prop = f"x.{literal_identifier(key)}"
        if before is _MISSING:
            removes.append(prop)
        else:
            name = f"p{len(params)}"
            params[name] = before
            sets.append(f"{prop} = {_value_expr(key, before, name)}")
    if cur["kind"] == "node":
        pre_labels, post_labels, cur_labels = set(pre["labels"]), set(post["labels"]), set(cur["labels"])
        removes.extend(
            f"x:{literal_identifier(label)}" for label in sorted((post_labels - pre_labels) & cur_labels)
        )
        sets.extend(
            f"x:{literal_identifier(label)}" for label in sorted((pre_labels - post_labels) - cur_labels)
        )
    if not sets and not removes:
        return None
    text = match
    if sets:
        text += " SET " + ", ".join(sets)
    if removes:
        text += " REMOVE " + ", ".join(removes)
    return text, params


def _delete_statement(cur: Record) -> Statement:
    match, params = _match_clause(cur)
    verb = "DELETE x" if cur["kind"] == "edge" else "DETACH DELETE x"
    return f"{match} {verb}", params


@dataclass
class JournalState:
    """What a journal knows: ids looked up, before-images, after-images, unconfirmed ids."""

    q_uuid: str
    twin_uuid: str
    queried: set[str] = field(default_factory=set)
    pre: dict[str, Record] = field(default_factory=dict)
    post: dict[str, Record] = field(default_factory=dict)
    in_flight: set[str] = field(default_factory=set)

    def apply(self, event: Mapping[str, Any]) -> None:
        """Fold one journal event (the in-memory steps and the file lines are the same events)."""
        if "queried" in event:
            self.queried.update(event["queried"])
            for key, record in event.get("pre", {}).items():
                self.pre.setdefault(key, record)
        if "in_flight" in event:
            self.in_flight = set(event["in_flight"])
        if "post" in event:
            self.post.update(event["post"])
            self.in_flight = set()


def plan_rollback(
    state: JournalState, current: Mapping[str, Record], *, keep: frozenset[str] = frozenset()
) -> list[Statement]:
    """The statements that undo the publish, edges first, created nodes last.

    ``current`` is a snapshot of ``state.queried`` taken now. A created node whose uuid is in
    ``keep`` is left for the caller (the twin, which ``cleanup_unlinked_twin`` removes together
    with anything attached to it that no statement addressed by uuid). Pure: safe to re-run after
    a partial rollback, because a restored value no longer matches the publish's after-image.
    """
    edge_deletes: list[Statement] = []
    edge_restores: list[Statement] = []
    node_restores: list[Statement] = []
    node_deletes: list[Statement] = []
    for key in sorted(current):
        cur = current[key]
        if cur["uuid"] not in state.queried:
            continue
        pre = state.pre.get(key)
        if pre is None:
            if cur["kind"] == "edge":
                edge_deletes.append(_delete_statement(cur))
            elif cur["uuid"] not in keep:
                node_deletes.append(_delete_statement(cur))
            continue
        post = state.post.get(key)
        if post is None or cur["uuid"] in state.in_flight:
            post = cur
        statement = _restore_statement(pre, post, cur)
        if statement is not None:
            (edge_restores if cur["kind"] == "edge" else node_restores).append(statement)
    for key in sorted(set(state.pre) - set(current)):
        logger.warning("Falkor publish rollback: %s was removed by another writer; left removed", key)
    return [*edge_deletes, *edge_restores, *node_restores, *node_deletes]


def journal_dir(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".publish-undo")


def journal_path(db_path: Path, twin_uuid: str) -> Path:
    digest = hashlib.sha256(twin_uuid.encode("utf-8")).hexdigest()[:32]
    return journal_dir(db_path) / f"{digest}.jsonl"


class PublishUndoJournal:
    """Journal of one fenced publish. Call ``before``/``after`` around each statement."""

    def __init__(self, query: Query, *, q_uuid: str, twin_uuid: str, path: Path | None) -> None:
        self._query = query
        self.state = JournalState(q_uuid=q_uuid, twin_uuid=twin_uuid)
        self._path = path
        self._started = False

    def _write(self, event: Mapping[str, Any]) -> None:
        if self._path is None:
            return
        # Fail closed: a value that cannot be written could not be restored after a crash.
        line = json.dumps(event, allow_nan=False, separators=(",", ":"))
        if not self._started:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            header = json.dumps(
                {"version": JOURNAL_VERSION, "q_uuid": self.state.q_uuid, "twin_uuid": self.state.twin_uuid}
            )
            with self._path.open("w", encoding="utf-8") as handle:
                handle.write(header + "\n")
            self._started = True
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()

    async def _snapshot(self, ids: set[str]) -> dict[str, Record]:
        if not ids:
            return {}
        return parse_snapshot(await self._query(SNAPSHOT_CYPHER, {"ids": sorted(ids)}))

    async def before(self, params: Mapping[str, Any]) -> set[str]:
        """Record the before-image of records this statement addresses for the first time.

        A record found here whose own uuid no earlier statement addressed existed before the
        publish: every record a publish creates carries a uuid from the creating statement's
        parameters, so the publish cannot have made it.
        """
        # The twin is always journaled, even by a statement that names it under another key.
        ids = collect_ids(params, exclude=(self.state.q_uuid,)) | {self.state.twin_uuid}
        found = await self._snapshot(ids)
        known = self.state.queried
        pre = {
            key: record
            for key, record in found.items()
            if record["uuid"] not in known and key not in self.state.pre
        }
        addressed = ids | {record["uuid"] for record in found.values()}
        event: dict[str, Any] = {
            "queried": sorted(addressed - known),
            "pre": pre,
            "in_flight": sorted(addressed),
        }
        await asyncio.to_thread(self._write, event)
        self.state.apply(event)
        return addressed

    async def after(self, ids: set[str]) -> None:
        """Record the after-image of a statement that reported success."""
        event = {"post": await self._snapshot(ids)}
        await asyncio.to_thread(self._write, event)
        self.state.apply(event)

    async def rollback(self) -> int:
        """Undo the publish unless its commit statement already linked the twin.

        A created twin is left in place for ``cleanup_unlinked_twin``, which the caller runs next.
        Returns the number of statements run.
        """
        rows = await self._query(
            COMMITTED_CYPHER, {"q_uuid": self.state.q_uuid, "twin_uuid": self.state.twin_uuid}
        )
        if rows and int(rows[0].get("committed") or 0):
            return 0
        plan = plan_rollback(
            self.state,
            await self._snapshot(set(self.state.queried)),
            keep=frozenset({self.state.twin_uuid}),
        )
        for cypher, params in plan:
            await self._query(cypher, params)
        return len(plan)

    def discard(self) -> None:
        if self._path is not None and self._started:
            self._path.unlink(missing_ok=True)


def load_journal(path: Path) -> JournalState | None:
    """Fold a journal file. A torn last line (a crash mid-write) is ignored."""
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        return None
    header = json.loads(lines[0])
    if header.get("version") != JOURNAL_VERSION:
        raise ValueError(f"unknown publish undo journal version in {path.name}")
    state = JournalState(q_uuid=str(header["q_uuid"]), twin_uuid=str(header["twin_uuid"]))
    for index, line in enumerate(lines[1:], start=2):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            if index == len(lines):
                break
            raise
        state.apply(event)
    return state


def recover_publish_undo_journals(
    db_path: Path, query: SyncQuery, cleanup_twin: Callable[[str, str], object]
) -> dict[str, int]:
    """Startup: roll back every publish a crash left journaled, then delete its journal.

    ``cleanup_twin(q_uuid, twin_uuid)`` removes the twin last, as the in-process undo does. A
    journal whose twin is linked belongs to a committed publish and is only deleted.
    """
    directory = journal_dir(db_path)
    counts = {"rolled_back": 0, "committed": 0, "statements": 0}
    if not directory.is_dir():
        return counts
    for path in sorted(directory.glob("*.jsonl")):
        state = load_journal(path)
        if state is None:
            path.unlink(missing_ok=True)
            continue
        rows = query(COMMITTED_CYPHER, {"q_uuid": state.q_uuid, "twin_uuid": state.twin_uuid})
        if rows and int(rows[0].get("committed") or 0):
            counts["committed"] += 1
        else:
            current = parse_snapshot(query(SNAPSHOT_CYPHER, {"ids": sorted(state.queried)})) if state.queried else {}
            plan = plan_rollback(state, current, keep=frozenset({state.twin_uuid}))
            for cypher, params in plan:
                query(cypher, params)
            cleanup_twin(state.q_uuid, state.twin_uuid)
            counts["rolled_back"] += 1
            counts["statements"] += len(plan)
            logger.warning(
                "Rolled back an interrupted Falkor publish for q_uuid=%s twin_uuid=%s (%d statements)",
                state.q_uuid,
                state.twin_uuid,
                len(plan),
            )
        path.unlink(missing_ok=True)
    try:
        os.rmdir(directory)
    except OSError:
        pass
    return counts
