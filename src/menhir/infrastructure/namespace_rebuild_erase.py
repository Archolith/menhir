"""Erase a namespace's whole Graphiti layer before an in-place rebuild (#469, bench only).

Plan: ``.agent/plans/menhir-469-namespace-rebuild-plan-2026-12-05.md`` (workspace root).

One write transaction, holding the namespace fence lock for the whole erase:
  1. lock the fence and read ``erasing_ops``/``erasure_epoch``;
  2. lock and read every planned queue node and its twin;
  3. count twins of the namespace the plan does not cover;
  4. refuse, writing nothing, unless every check passes;
  5. count unknown provenance for the planned twins;
  6. bump ``erasure_epoch``: an in-flight publish may hold an entity this deletes, and the
     publish fence requeues it on a moved epoch (same mechanism as erasure);
  7. strip every planned twin from fact edges, deleting emptied edges and their conflicts;
  8. delete entities only the planned twins and queue nodes supported (the erasure
     classification; enrichment records RETENTION_SOURCE on the queue node);
  9. reset the queue nodes, drop their retention edges and delete the twins, so each
     episode can be re-extracted in original order with its original twin uuid.

The fence lock must be held for the whole erase: a publish that slipped in between the
checks and the deletes would otherwise write into a layer that is being removed.

Neo4j only (#1215): the erase is one read-check-write transaction, which FalkorDB cannot run, and
its only caller, ``menhir ingest-reextract``, takes a Bolt URI. On FalkorDB it is refused with
``requires_neo4j`` before anything is read or written.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar
from uuid import uuid4

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED, FORCE_RESET_SET
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    KIND_TWIN,
    Departure,
    record_departures,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    fence_lock_cypher,
    marker_absent_cypher,
)
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_queries import (
    DERIVED_CONFLICT_NS_FILTER,
    DERIVED_EDGE_NS_FILTER,
    DERIVED_ENTITY_MATCH_SCOPED,
)

#: Step 1: lock the namespace fence; the SET takes its write lock for the whole transaction.
FENCE_LOCK_CYPHER = (
    "WITH $namespace_key AS key "
    + fence_lock_cypher("key")
    + " RETURN size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "coalesce(f.erasure_epoch, 0) AS epoch"
)

#: Step 2: lock and read every planned queue node and its twin in one statement.
LOCK_AND_READ_CYPHER = (
    "UNWIND $planned AS p "
    "OPTIONAL MATCH (n:Episodic {uuid: p.q}) "
    "FOREACH (_ IN CASE WHEN n IS NULL THEN [] ELSE [1] END | "
    "SET n.lock_nonce = $fence_nonce, n.locked_at = datetime()) "
    "WITH p, n "
    "OPTIONAL MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) "
    "RETURN p.q AS q, p.t AS planned_twin, n IS NOT NULL AS found, "
    f"{fence_key_cypher('n')} AS key, "
    "n.processing_state AS state, n.resolved_episode_uuid AS twin_uuid, "
    f"({EPISODE_NOT_ERASED}) AS not_erased, "
    f"({EPISODE_NOT_MARKED}) AS no_marker, "
    "t IS NOT NULL AS twin_found, t.menhir_memory_uuid AS twin_owner, "
    f"{fence_key_cypher('t')} AS twin_key, "
    f"CASE WHEN t IS NULL THEN true ELSE {marker_absent_cypher('t')} END AS twin_no_marker, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { (t)-[:ADMITTED_ON]->(:TurnEvidence) } END "
    "AS anchored_turns, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { MATCH (v:Entity) "
    "WHERE t.uuid IN coalesce(v.episode_uuids, []) } END AS anchored_views, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { MATCH (a:TypedAssertion) "
    "WHERE a.episode_uuid = t.uuid } END AS anchored_assertions"
)

#: Step 3: twins of the namespace that the plan does not cover. A twin is marked by
#: either ``menhir_memory_uuid`` (its queue owner) or ``ingest_graphiti_publish_seq``:
#: legacy twins predate the publish seq and carry NULL for it, but are still twins,
#: and a twin with a publish seq but no queue owner is still a twin.
UNPLANNED_CYPHER = (
    "MATCH (t:Episodic) "
    "WHERE (t.menhir_memory_uuid IS NOT NULL OR t.ingest_graphiti_publish_seq IS NOT NULL) "
    f"AND {fence_key_cypher('t')} = $namespace_key "
    "AND NOT t.uuid IN $twin_uuids "
    "RETURN count(t) AS n"
)


#: Step 5: unknown-provenance entities for one source (read only), with uuids so
#: ``_count_unknown`` can count an entity shared by several sources once.
UNKNOWN_CYPHER = DERIVED_ENTITY_MATCH_SCOPED + " RETURN unknown_n, unknown_uuids"
#: Step 6.
BUMP_EPOCH_CYPHER = (
    "MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1 "
    "RETURN f.erasure_epoch AS epoch"
)

#: Step 7. Erasure's dead/live split with one twin as the only removed source, minus the scrub
#: and rederive flag. A conflict record goes when its edge was deleted or the twin caused it;
#: re-extraction records it again if it still holds.
EDGE_CYPHER = (
    """
    OPTIONAL MATCH (:Entity)-[fe:RELATES_TO]->(:Entity)
    WHERE fe.fact IS NOT NULL
      AND $node_uuid IN coalesce(fe.episodes, [])
      __EDGE_NS_FILTER__
    WITH [x IN collect(DISTINCT fe) WHERE x IS NOT NULL] AS hit
    WITH [x IN hit WHERE size([u IN coalesce(x.episodes, []) WHERE u <> $node_uuid]) = 0]
             AS dead,
         [x IN hit WHERE size([u IN coalesce(x.episodes, []) WHERE u <> $node_uuid]) > 0]
             AS live
    FOREACH (x IN live |
        SET x.episodes = [u IN coalesce(x.episodes, []) WHERE u <> $node_uuid])
    WITH dead, size(live) AS live_n, [x IN dead | coalesce(x.uuid, elementId(x))] AS dead_uuids
    FOREACH (x IN dead | DELETE x)
    WITH dead_uuids, live_n
    OPTIONAL MATCH (c:EdgeInvalidationConflict)
    WHERE (c.kept_edge_uuid IN dead_uuids
           OR c.cause_edge_uuid IN dead_uuids
           OR $node_uuid IN coalesce(c.cause_episode_uuids, []))
      __CONFLICT_NS_FILTER__
    WITH dead_uuids, live_n, [x IN collect(DISTINCT c) WHERE x IS NOT NULL] AS conflicts
    FOREACH (x IN conflicts | DETACH DELETE x)
    WITH dead_uuids, live_n, conflicts
    OPTIONAL MATCH (:Entity)-[en:RELATES_TO]->(:Entity)
    WHERE (en.ended_by_episode = $node_uuid OR en.ended_by_edge IN dead_uuids)
      __ENDED_BY_NS_FILTER__
    WITH dead_uuids, live_n, conflicts, [x IN collect(DISTINCT en) WHERE x IS NOT NULL] AS ended
    FOREACH (x IN ended |
        REMOVE x.ended_by_reason, x.ended_by_episode, x.ended_by_edge)
    RETURN dead_uuids, live_n, size(conflicts) AS conflicts_deleted
    """
    .replace("__EDGE_NS_FILTER__", DERIVED_EDGE_NS_FILTER)
    .replace("__CONFLICT_NS_FILTER__", DERIVED_CONFLICT_NS_FILTER)
    .replace("__ENDED_BY_NS_FILTER__", DERIVED_EDGE_NS_FILTER.replace("fe.", "en."))
)

#: Step 8. Reads the stripped edges, so it runs after step 7 (same order as erasure).
ENTITY_CYPHER = (
    DERIVED_ENTITY_MATCH_SCOPED
    + """
    FOREACH (e IN doomed | DETACH DELETE e)
    RETURN unknown_n, entities_deleted_uuids, entities_flagged_uuids, size(shared) AS shared_n
    """
)

#: Step 9. Retention edges from the queue node go too: enrichment records them on the queue
#: node and the rebuild records them again. ``verbatim_skip_revoked`` keeps the capture's decision
#: to extract. ``reextracted_from`` keeps lineage as ``<old twin uuid>:<publish_seq>``; the twin's
#: receipts stay in the caller's run store, so nothing is copied onto the queue node.
RESET_CYPHER = (
    "UNWIND $planned AS p "
    "MATCH (n:Episodic {uuid: p.q}) MATCH (t:Episodic {uuid: p.t}) "
    "SET n.reextracted_from = coalesce(n.reextracted_from, []) "
    "+ [t.uuid + ':' + coalesce(toString(t.ingest_graphiti_publish_seq), '')], "
    "n.resolved_episode_uuid = null, n.resolved_extraction_outcome = null, "
    "n.resolved_policy_empty_reason = null, n.resolved_self_bound = null, "
    "n.retry_after = null, n.policy_empty_reason = null, "
    "n.enriched_nodes_touched = null, n.enriched_edges_touched = null, "
    "n.reextract_detached_at = datetime(), n.reextract_run_id = $run_id, "
    # Every planned queue was extracted at capture (it has a twin). The verbatim skip depends on
    # whether the projection existed at claim time, so an ordered rebuild could skip it instead.
    "n.verbatim_skip_revoked = true, "
    + ", ".join(FORCE_RESET_SET)
    + " FOREACH (k IN [k IN keys(n) WHERE k STARTS WITH 'ingest_graphiti_'"
    " OR k STARTS WITH 'reextract_src_'] | REMOVE n[k]) "
    "WITH n, t OPTIONAL MATCH (n)-[rs:RETENTION_SOURCE]->(:Entity) "
    "WITH n, t, [x IN collect(rs) WHERE x IS NOT NULL] AS rss "
    "FOREACH (x IN rss | DELETE x) "
    "DETACH DELETE t "
    "RETURN count(n) AS reset"
)


_T = TypeVar("_T")


class _Tx(Protocol):
    def execute(self, query: str, params: Mapping[str, object]) -> Iterable[Mapping[str, Any]]: ...


class _Neo4j(Protocol):
    def execute_write(self, work: Callable[[_Tx], _T]) -> _T: ...


class EraseRefused(Exception):
    """The erase was refused; nothing was written. ``reason`` names the failed check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class NamespaceEraseResult:
    namespace_key: str
    queues_reset: int
    twins_deleted: int
    edges_deleted: int
    edges_stripped: int
    conflicts_deleted: int
    entities_deleted: int
    entities_kept: int
    unknown: int
    epoch: int


def erase_refusal(
    rows: list[dict],
    planned: Sequence[tuple[str, str]],
    *,
    namespace_key: str,
    erasing_ops: int,
    unplanned_twins: int,
) -> str | None:
    """Pure: the first failed check, or None."""
    if erasing_ops > 0:
        return "erasing_ops"
    if unplanned_twins > 0:
        return f"unplanned_twins:{unplanned_twins}"
    if not planned:
        return "empty_plan"
    queues = [q for q, _ in planned]
    twins = [t for _, t in planned]
    if len(set(queues)) != len(queues):
        return "duplicate_queue"
    if len(set(twins)) != len(twins):
        return "duplicate_twin"
    by_queue = {str(row.get("q")): row for row in rows}
    for q, twin in planned:
        reason = _row_refusal(by_queue.get(q), q, twin, namespace_key)
        if reason is not None:
            return reason
    return None


def _row_refusal(row: dict | None, q: str, twin: str, namespace_key: str) -> str | None:
    """The first failed check of one planned row, or None."""
    if row is None or not row.get("found"):
        return f"queue_node_missing:{q}"
    reason = _queue_refusal(row, namespace_key) or _twin_refusal(row, q, twin, namespace_key)
    return f"{reason}:{q}" if reason is not None else None


def _queue_refusal(row: dict, namespace_key: str) -> str | None:
    if row.get("key") != namespace_key:
        return "namespace_mismatch"
    if not row.get("not_erased"):
        return "erased"
    if not row.get("no_marker") or not row.get("twin_no_marker"):
        return "erasure_marker"
    if row.get("state") != "READY":
        return "not_ready"
    return None


def _twin_refusal(row: dict, q: str, twin: str, namespace_key: str) -> str | None:
    if row.get("twin_uuid") != twin:
        return "twin_changed"
    if not row.get("twin_found"):
        return "twin_missing"
    if normalize_namespace(row.get("twin_key")) != normalize_namespace(namespace_key):
        return "twin_namespace_mismatch"
    if row.get("twin_owner") != q:
        return "twin_owner_mismatch"
    for carrier in ("turns", "views", "assertions"):
        if int(row.get(f"anchored_{carrier}") or 0) > 0:
            return f"twin_anchored_{carrier}"
    return None


def _read_fence(tx: _Tx, namespace_key: str, nonce: str) -> int:
    """Lock the fence and return its ``erasing_ops`` count."""
    rows = list(tx.execute(FENCE_LOCK_CYPHER, {"namespace_key": namespace_key, "fence_nonce": nonce}))
    return int(dict(rows[0]).get("erasing_ops") or 0) if rows else 0


def _lock_and_read(tx: _Tx, plan: list[tuple[str, str]], nonce: str) -> list[dict]:
    params = {"planned": [{"q": q, "t": t} for q, t in plan], "fence_nonce": nonce}
    return [dict(row) for row in tx.execute(LOCK_AND_READ_CYPHER, params)]


def _count_unplanned(tx: _Tx, namespace_key: str, twins: list[str]) -> int:
    params = {"namespace_key": namespace_key, "twin_uuids": twins}
    rows = list(tx.execute(UNPLANNED_CYPHER, params))
    return int(dict(rows[0]).get("n") or 0) if rows else 0


def _count_unknown(tx: _Tx, sources: list[str], params: dict[str, object]) -> int:
    seen: set[str] = set()
    for source in sources:
        rows = list(tx.execute(UNKNOWN_CYPHER, {**params, "node_uuid": source}))
        row = dict(rows[0]) if rows else {}
        seen.update(str(u) for u in row.get("unknown_uuids") or [] if u)
    return len(seen)


def _bump_epoch(tx: _Tx, namespace_key: str) -> int:
    rows = list(tx.execute(BUMP_EPOCH_CYPHER, {"namespace_key": namespace_key}))
    return int(dict(rows[0])["epoch"]) if rows else 0


def _erase_edges(tx: _Tx, twins: list[str], params: dict[str, object]) -> tuple[int, int, int]:
    """Strip every twin from fact edges; returns (dead, stripped, conflicts)."""
    dead: set[str] = set()
    stripped = 0
    conflicts = 0
    for twin in twins:
        rows = list(tx.execute(EDGE_CYPHER, {**params, "node_uuid": twin}))
        row = dict(rows[0]) if rows else {}
        dead.update(str(u) for u in row.get("dead_uuids") or [])
        stripped += int(row.get("live_n") or 0)
        conflicts += int(row.get("conflicts_deleted") or 0)
    return len(dead), stripped, conflicts


def _erase_entities(tx: _Tx, sources: list[str], params: dict[str, object]) -> tuple[list[str], int]:
    """Delete entities only the planned sources supported; returns (deleted_uuids, kept)."""
    deleted: set[str] = set()
    kept: set[str] = set()
    for source in sources:
        rows = list(tx.execute(ENTITY_CYPHER, {**params, "node_uuid": source}))
        row = dict(rows[0]) if rows else {}
        deleted.update(str(u) for u in row.get("entities_deleted_uuids") or [])
        kept.update(str(u) for u in row.get("entities_flagged_uuids") or [])
    return sorted(deleted), len(kept)


def _reset_and_delete(tx: _Tx, plan: list[tuple[str, str]], run_id: str) -> int:
    params = {"planned": [{"q": q, "t": t} for q, t in plan], "run_id": run_id}
    rows = list(tx.execute(RESET_CYPHER, params))
    return int(dict(rows[0]).get("reset") or 0) if rows else 0


def erase_namespace_for_rebuild(
    neo4j: _Neo4j,
    namespace_key: str,
    planned: Sequence[tuple[str, str]],
    *,
    run_id: str,
    max_unknown: int = 0,
) -> NamespaceEraseResult:
    """Erase the namespace's Graphiti layer in one transaction. Raises ``EraseRefused``."""
    if isinstance(neo4j, FalkorLiteRepository):
        raise EraseRefused("requires_neo4j")
    namespace_key = normalize_namespace(namespace_key)
    plan = [(str(q), str(t)) for q, t in planned]
    twins = [t for _, t in plan]
    # Enrichment records RETENTION_SOURCE on the queue node, so the queue nodes are erased
    # sources too; otherwise their edges keep every entity alive.
    sources = twins + [q for q, _ in plan]

    def work(tx: _Tx) -> NamespaceEraseResult:
        nonce = uuid4().hex
        erasing_ops = _read_fence(tx, namespace_key, nonce)
        rows = _lock_and_read(tx, plan, nonce)
        unplanned = _count_unplanned(tx, namespace_key, twins)
        reason = erase_refusal(
            rows,
            plan,
            namespace_key=namespace_key,
            erasing_ops=erasing_ops,
            unplanned_twins=unplanned,
        )
        if reason is not None:
            raise EraseRefused(reason)
        params: dict[str, object] = {
            "erased_uuids": sources,
            "deletable_entity_uuids": None,
            "namespace_key": namespace_key,
        }
        unknown = _count_unknown(tx, sources, params)
        if unknown > max_unknown:
            raise EraseRefused(f"unknown_provenance:{unknown}")
        epoch = _bump_epoch(tx, namespace_key)
        edges_deleted, edges_stripped, conflicts = _erase_edges(tx, twins, params)
        entities_deleted_uuids, entities_kept = _erase_entities(tx, sources, params)
        reset = _reset_and_delete(tx, plan, run_id)
        if reset != len(plan):
            raise EraseRefused("reset_failed")
        # Every delete has succeeded; record the planned twins and the entities actually deleted
        # under the namespace, still inside the transaction (#895). A recording failure raises
        # here and rolls the whole graph transaction back.
        record_departures(
            [
                *(Departure(twin, namespace_key, KIND_TWIN) for twin in twins),
                *(Departure(uuid, namespace_key, KIND_NODE) for uuid in entities_deleted_uuids),
            ]
        )
        return NamespaceEraseResult(
            namespace_key=namespace_key,
            queues_reset=reset,
            twins_deleted=reset,
            edges_deleted=edges_deleted,
            edges_stripped=edges_stripped,
            conflicts_deleted=conflicts,
            entities_deleted=len(entities_deleted_uuids),
            entities_kept=entities_kept,
            unknown=unknown,
            epoch=epoch,
        )

    return neo4j.execute_write(work)
