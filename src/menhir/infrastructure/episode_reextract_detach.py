"""Detach a READY episode's Graphiti extraction so it can be re-extracted in place (#469).

Plan: ``.agent/plans/menhir-469-inplace-reextraction-plan-2026-12-06.md`` (workspace root), 3.2.

One write transaction:
  1. lock the namespace fence and the queue node (serializes with erasure seals, publishes and
     claims) and re-read under the lock;
  2. refuse, writing nothing, unless the node is READY, linked to its own twin, unerased and
     unmarked, no erasure is in progress, the twin anchors no View, TypedAssertion or turn
     admission, and the twin's entities have no unknown provenance (above ``max_unknown``);
  3. bump ``erasure_epoch``: an in-flight publish in the namespace may hold an entity this
     deletes, and the publish fence requeues it on a moved epoch (same mechanism as erasure);
  4. strip the twin from fact edges (an edge left with no episode is deleted);
  5. delete entities only the twin supported (the erasure classification,
     ``_DERIVED_ENTITY_MATCH``); shared ones lose the twin's MENTIONS with the twin;
  6. delete the twin, and reset the queue node with ``force_reenrich``'s reset.

Owner decision R4: shared text keeps its wording; nothing is flagged for rederive.
Known limit: an edge the old extraction expired (Graphiti invalidation) stays expired; the
invalidation records no cause, so it cannot be attributed here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, EPISODE_NOT_MARKED
from menhir.infrastructure.episode_maintenance import FORCE_RESET_SET
from menhir.infrastructure.erasure_fence import fence_key_cypher, fence_lock_cypher
from menhir.infrastructure.erasure_fence import marker_absent_cypher
from menhir.infrastructure.memory_queries import MemoryQueryRepository as _Q

#: Step 1: lock the fence of the queue node's namespace, then the node; read the facts the
#: detach rests on, all under those locks.
LOCK_AND_READ_CYPHER = (
    "MATCH (n:Episodic {uuid: $q_uuid}) "
    f"WITH n, {fence_key_cypher('n')} AS key "
    + fence_lock_cypher("key")
    + " SET n.lock_nonce = $fence_nonce, n.locked_at = datetime() "
    "WITH n, f, key "
    "OPTIONAL MATCH (t:Episodic {uuid: n.resolved_episode_uuid}) "
    "RETURN key, n.processing_state AS state, n.resolved_episode_uuid AS twin_uuid, "
    f"({EPISODE_NOT_ERASED}) AS not_erased, "
    f"({EPISODE_NOT_MARKED}) AS no_marker, "
    "size(coalesce(f.erasing_ops, [])) AS erasing_ops, "
    "t IS NOT NULL AS twin_found, t.menhir_memory_uuid AS twin_owner, "
    f"CASE WHEN t IS NULL THEN true ELSE {marker_absent_cypher('t')} END AS twin_no_marker, "
    "t.ingest_graphiti_publish_seq AS publish_seq, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { (t)-[:ADMITTED_ON]->(:TurnEvidence) } END "
    "AS anchored_turns, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { MATCH (v:Entity) "
    "WHERE t.uuid IN coalesce(v.episode_uuids, []) } END AS anchored_views, "
    "CASE WHEN t IS NULL THEN 0 ELSE COUNT { MATCH (a:TypedAssertion) "
    "WHERE a.episode_uuid = t.uuid } END AS anchored_assertions"
)

#: Step 2: unknown-provenance count for the twin's entities (read only).
UNKNOWN_CYPHER = (
    _Q._DERIVED_ENTITY_MATCH.replace("__ENTITY_NS_FILTER__", _Q._DERIVED_ENTITY_NS_FILTER)
    + " RETURN unknown_n"
)

#: Step 3.
BUMP_EPOCH_CYPHER = (
    "MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key}) "
    "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1 "
    "RETURN f.erasure_epoch AS epoch"
)

#: Step 4. Erasure's dead/live split with the twin as the only removed source, minus the scrub
#: and rederive flag (R4). A conflict record goes when its edge was deleted or the twin caused it;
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
    RETURN dead_uuids, live_n, size(conflicts) AS conflicts_deleted
    """
    .replace("__EDGE_NS_FILTER__", _Q._DERIVED_EDGE_NS_FILTER)
    .replace("__CONFLICT_NS_FILTER__", _Q._DERIVED_CONFLICT_NS_FILTER)
)

#: Step 5. Reads the stripped edges, so it runs after step 4 (same order as erasure).
ENTITY_CYPHER = (
    _Q._DERIVED_ENTITY_MATCH.replace("__ENTITY_NS_FILTER__", _Q._DERIVED_ENTITY_NS_FILTER)
    + """
    FOREACH (e IN doomed | DETACH DELETE e)
    RETURN unknown_n, entities_deleted_uuids, size(shared) AS shared_n
    """
)

#: Prefix of the old twin's receipt copied onto the queue node: a crash between this detach
#: and the publish must still find the reusable answers (the twin is gone by then).
SOURCE_RECEIPT_PREFIX = "reextract_src_"

#: Step 6. ``reextracted_from`` keeps lineage as ``<old twin uuid>:<publish_seq>``;
#: ``reextract_run_id`` names the run that detached it (a resume skips its own finished work).
RESET_CYPHER = (
    "MATCH (n:Episodic {uuid: $q_uuid}) MATCH (t:Episodic {uuid: $node_uuid}) "
    "SET n.reextracted_from = coalesce(n.reextracted_from, []) "
    "+ [t.uuid + ':' + coalesce(toString(t.ingest_graphiti_publish_seq), '')], "
    "n.resolved_episode_uuid = null, n.resolved_extraction_outcome = null, "
    "n.resolved_policy_empty_reason = null, n.resolved_self_bound = null, "
    "n.reextract_detached_at = datetime(), n.reextract_run_id = $run_id, "
    + ", ".join(FORCE_RESET_SET)
    + " FOREACH (k IN [k IN keys(n) WHERE k STARTS WITH 'ingest_graphiti_'"
    f" OR k STARTS WITH '{SOURCE_RECEIPT_PREFIX}'] | REMOVE n[k]) "
    "FOREACH (k IN [k IN keys(t) WHERE k STARTS WITH 'ingest_graphiti_'] | "
    f"SET n['{SOURCE_RECEIPT_PREFIX}' + k] = t[k]) "
    "DETACH DELETE t "
    "RETURN count(n) AS reset"
)


class DetachRefused(Exception):
    """The detach was refused; nothing was written. ``reason`` names the failed check."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class DetachResult:
    queue_uuid: str
    twin_uuid: str
    namespace_key: str
    publish_seq: int | None
    edges_deleted: int
    edges_stripped: int
    conflicts_deleted: int
    entities_deleted: int
    entities_shared: int
    epoch: int
    deleted_edge_uuids: list[str] = field(default_factory=list)
    deleted_entity_uuids: list[str] = field(default_factory=list)


def detach_refusal(
    row: dict[str, Any] | None, q_uuid: str, *, namespace_key: str | None
) -> str | None:
    """The first failed check of the locked read, or None. Pure."""
    if row is None:
        return "queue_node_missing"
    if namespace_key is not None and row.get("key") != namespace_key:
        return "namespace_mismatch"
    if not row.get("not_erased"):
        return "erased"
    if not row.get("no_marker") or not row.get("twin_no_marker"):
        return "erasure_marker"
    if int(row.get("erasing_ops") or 0) > 0:
        return "erasing_ops"
    if row.get("state") != "READY":
        return "not_ready"
    if not row.get("twin_uuid"):
        return "not_linked"
    if not row.get("twin_found"):
        return "twin_missing"
    if row.get("twin_owner") != q_uuid:
        return "twin_owner_mismatch"
    for carrier in ("turns", "views", "assertions"):
        if int(row.get(f"anchored_{carrier}") or 0) > 0:
            return f"twin_anchored_{carrier}"
    return None


def detach_ready_episode(
    neo4j: Any,
    q_uuid: str,
    *,
    namespace_key: str | None = None,
    max_unknown: int = 0,
    run_id: str | None = None,
) -> DetachResult:
    """Detach ``q_uuid``'s extraction in one transaction. Raises ``DetachRefused``."""

    def work(tx: Any) -> DetachResult:
        rows = list(tx.execute(LOCK_AND_READ_CYPHER, {"q_uuid": q_uuid, "fence_nonce": uuid4().hex}))
        row = dict(rows[0]) if rows else None
        reason = detach_refusal(row, q_uuid, namespace_key=namespace_key)
        if reason is not None:
            raise DetachRefused(reason)
        assert row is not None
        key = str(row["key"])
        twin = str(row["twin_uuid"])
        params = {
            "q_uuid": q_uuid,
            "node_uuid": twin,
            "erased_uuids": [twin],
            "deletable_entity_uuids": None,
            "namespace_key": key,
            "run_id": run_id,
        }
        unknown = list(tx.execute(UNKNOWN_CYPHER, params))
        unknown_n = int(unknown[0].get("unknown_n") or 0) if unknown else 0
        if unknown_n > max_unknown:
            raise DetachRefused(f"unknown_provenance:{unknown_n}")
        epoch_rows = list(tx.execute(BUMP_EPOCH_CYPHER, {"namespace_key": key}))
        edge = dict(list(tx.execute(EDGE_CYPHER, params))[0])
        ent = dict(list(tx.execute(ENTITY_CYPHER, params))[0])
        reset = list(tx.execute(RESET_CYPHER, params))
        if not reset or int(reset[0].get("reset") or 0) != 1:
            raise DetachRefused("reset_failed")
        seq = row.get("publish_seq")
        return DetachResult(
            queue_uuid=q_uuid,
            twin_uuid=twin,
            namespace_key=key,
            publish_seq=int(seq) if seq is not None else None,
            edges_deleted=len(edge.get("dead_uuids") or []),
            edges_stripped=int(edge.get("live_n") or 0),
            conflicts_deleted=int(edge.get("conflicts_deleted") or 0),
            entities_deleted=len(ent.get("entities_deleted_uuids") or []),
            entities_shared=int(ent.get("shared_n") or 0),
            epoch=int(epoch_rows[0]["epoch"]) if epoch_rows else 0,
            deleted_edge_uuids=[str(u) for u in edge.get("dead_uuids") or []],
            deleted_entity_uuids=[str(u) for u in ent.get("entities_deleted_uuids") or []],
        )

    return neo4j.execute_write(work)
