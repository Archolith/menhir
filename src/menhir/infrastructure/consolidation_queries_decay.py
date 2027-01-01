"""Decay and compression delegates, including the gated decay delete.

Part of ConsolidationRepository; composed by menhir.infrastructure.consolidation_queries.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from menhir.domain.namespace import tenant_scope_params, verified_memory_scope_cypher
from menhir.domain.recall import adjacency_edge_pattern
from menhir.domain.retention import canonical_tenant_cypher
from menhir.infrastructure.cypher import (
    Cypher,
    memory_recency_cypher,
    memory_timestamp_cypher,
)
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.publish_fence import (
    CopyFenced,
    execute_copy_fenced,
)
from menhir.infrastructure.consolidation_queries_core import (
    MAX_BRIDGE_NEIGHBOURS,
    _DECAY_CANDIDATE_LIMIT,
    _bridge_neighbour_filter_cypher,
    bridge_cypher,
    harmful_automatic_mutation_allowed_cypher,
    lifecycle_mutation_protection_cypher,
    logger,
    summary_sha256,
)


class DecayMixin:
    """Decay and compression delegates, including the gated decay delete."""

    # -------------------------------------------------------------------------
    # Decay / compression
    # -------------------------------------------------------------------------

    def fetch_decay_candidates(
        self,
        freshness: str,
        *,
        min_days_since_accessed: float,
        max_edge_count: int,
        max_sharpness: float | None = None,
        limit: int = _DECAY_CANDIDATE_LIMIT,
    ) -> list[dict[str, object]]:
        """Fetch PERSISTENT decay candidates using current cached graph signals.

        Sharpness filtering:
        - Compress phase (max_sharpness=None): include nodes with null sharpness
          for inline recomputation before deciding.
        - Delete phase (max_sharpness set): exclude null sharpness (protective gate:
          unknown uniqueness never justifies deletion).
        """

        query = (Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'PERSISTENT'",
                   "n.freshness = $freshness",
                   harmful_automatic_mutation_allowed_cypher("n"),
                   f"{memory_recency_cypher(native=False)} < datetime() - duration({{days: $min_days_since_accessed}})",
                   # MemoryTypePolicy decides TEMPORAL by target_date, not edge count.
                   "(coalesce(toInteger(n.edge_count), 0) < $max_edge_count OR n.type = 'TEMPORAL')",
                   # CF-338: a node an erase scrubbed waits for rederive; never compress it.
                   "NOT coalesce(n.rederive_pending, false)",
                   "NOT coalesce(n.decay_exempt, false)")
            .where_if(max_sharpness is not None, "n.sharpness IS NOT NULL AND toFloat(n.sharpness) < $max_sharpness")
            .raw(row_erasure_gate_cypher("n", "n"))
            .with_clause(
                f"n, {memory_timestamp_cypher('n.decay_last_selected_at')} AS selected_at, "
                f"toString({memory_recency_cypher(native=False)}) AS recency"
            )
            .return_raw("""n.uuid AS uuid,
       recency AS recency,
       n.type AS type,
       n.name AS name,
       n.content AS content,
       n.summary AS summary,
       n.scope AS scope,
       n.sharpness AS sharpness,
       n.edge_count AS edge_count,
       n.freshness AS freshness,
       n.user_flagged AS user_flagged,
       n.last_accessed AS last_accessed,
       coalesce(n.decay_exempt, false) AS decay_exempt,
       """ + canonical_tenant_cypher("n") + """ AS namespace,
       coalesce(toInteger(n.rehydration_count), 0) AS rehydration_count,
       CASE WHEN n.target_date IS NOT NULL AND date(n.target_date) < date() THEN true ELSE false END AS target_date_passed,
       n.created_at AS created_at,
       """ + fence_key_cypher("n") + """ AS fence_key,
       coalesce(head(COLLECT { MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key = """
                + fence_key_cypher("n") + """
                      RETURN coalesce(f.erasure_epoch, 0) }), 0) AS fence_epoch""")
            .order_by(
                f"selected_at IS NOT NULL ASC, selected_at ASC, "
                f"coalesce({memory_timestamp_cypher('n.created_at')}, "
                f"{memory_timestamp_cypher('n.last_accessed')}) ASC, n.uuid"
            )
            .limit()
            .build())
        params: dict[str, object] = {
            "freshness": freshness,
            "min_days_since_accessed": min_days_since_accessed,
            "max_edge_count": max_edge_count,
            "limit": limit,
        }
        if max_sharpness is not None:
            params["max_sharpness"] = max_sharpness
        return self.neo4j.execute(query, params=params)

    def mark_decay_candidates_selected(self, node_uuids: list[str]) -> int:
        """Persist scheduling progress, independently of eligibility or processing success."""
        if not node_uuids:
            return 0
        rows = self.neo4j.execute(
            """
            MATCH (n:Entity) WHERE n.uuid IN $uuids
            SET n.decay_last_selected_at = datetime()
            RETURN count(n) AS marked
            """,
            {"uuids": list(dict.fromkeys(node_uuids))},
        )
        return int(rows[0].get("marked", 0)) if rows else 0

    @staticmethod
    def _updated_unless_fenced(node_uuid: str, fenced_write: Callable[[], Any]) -> bool:
        """Run a G-copy single-node write; False when it matched nothing or was fenced.

        ``fenced_write`` calls ``execute_copy_fenced`` with ``key_from_uuid=node_uuid``: without a
        fence key the node's key is resolved inside the fenced transaction.
        """
        try:
            rows = fenced_write()
        except CopyFenced as fenced:
            logger.info(
                "Lifecycle write to %s refused by the erasure fence (%s)", node_uuid, fenced.reason
            )
            return False
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def compress_node(
        self,
        node_uuid: str,
        compressed_summary: str,
        *,
        read_content: str | None,
        min_days_since_accessed: float,
        read_summary: str | None = None,
        read_epoch: int,
        fence_key: str | None = None,
    ) -> bool:
        """Transition a PERSISTENT ACTIVE node to COMPRESSED with a summary.

        G-copy (CF-338): the summary is derived from the content the decay sweep read, so the
        write is refused if an erase touched the namespace since ``read_epoch`` (read with that
        content by ``fetch_decay_candidates``), and never lands on a node an erase scrubbed.

        ``read_content`` and ``read_summary`` are the raw ``n.content`` and ``n.summary`` the
        candidate row carried; the text summarised is the content, or the summary when the content
        is blank. Under the node lock the write re-checks that the node still qualifies and still
        holds what was read, then stores the summarised text as ``original_content`` together with
        a digest of the new summary that binds it to this compression.
        """

        source_text = read_content or read_summary or None

        # The MATCH reads without a lock and Neo4j does not re-check a WHERE after a write waits
        # for one: take the node's write lock, then decide.
        query = f"""
            MATCH (n:Entity {{uuid: $node_uuid}})
            SET n._decay_compress_lock = true
            REMOVE n._decay_compress_lock
            WITH n
            WHERE n.scope = 'PERSISTENT' AND n.freshness = 'ACTIVE'
              AND NOT coalesce(n.rederive_pending, false)
              AND NOT coalesce(n.decay_exempt, false)
              AND {harmful_automatic_mutation_allowed_cypher("n")}
              AND coalesce(n.content, '') = coalesce($read_content, '')
              AND (coalesce($read_content, '') <> ''
                   OR coalesce(n.summary, '') = coalesce($read_summary, ''))
              AND {memory_recency_cypher(native=False)} < datetime() - duration({{days: $min_days}})
            SET n.original_content = $source_text,
                n.content = $compressed_summary,
                n.compressed_summary_sha256 = $summary_sha,
                n.freshness = 'COMPRESSED'
            RETURN count(n) AS updated
            """
        params = {
            "node_uuid": node_uuid,
            "compressed_summary": compressed_summary,
            "summary_sha": summary_sha256(compressed_summary),
            "read_content": read_content,
            "read_summary": read_summary,
            "source_text": source_text,
            "min_days": min_days_since_accessed,
        }
        return self._updated_unless_fenced(node_uuid, lambda: execute_copy_fenced(
            self.neo4j, fence_key, read_epoch, [node_uuid],
            lambda tx: tx.execute(query, params), key_from_uuid=node_uuid,
        ))

    def fetch_node_freshness(self, node_uuids: list[str]) -> dict[str, str]:
        """Return {uuid: freshness} for the given Entity nodes."""
        if not node_uuids:
            return {}
        query = (Cypher()
            .match("(n:Entity)")
            .where("n.uuid IN $uuids")
            .return_raw("n.uuid AS uuid, coalesce(n.freshness, 'ACTIVE') AS freshness")
            .build())
        rows = self.neo4j.execute(query, params={"uuids": list(dict.fromkeys(node_uuids))})
        return {
            str(row["uuid"]): str(row.get("freshness") or "ACTIVE")
            for row in rows
            if row.get("uuid")
        }

    def fetch_rehydration_state(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, object]:
        """What a rehydrate reads from the node, in one statement.

        ``content``, ``original_content`` and the summary digest are null when the node is
        ``rederive_pending``; the fence key and epoch are read with them. A node outside
        ``namespace``, when one is given, reads as not found.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{uuid: $node_uuid}})
            WHERE {verified_memory_scope_cypher("n")}
            RETURN CASE WHEN coalesce(n.rederive_pending, false) THEN null ELSE n.content END AS content,
                   CASE WHEN coalesce(n.rederive_pending, false) THEN null
                        ELSE n.original_content END AS original_content,
                   CASE WHEN coalesce(n.rederive_pending, false) THEN null
                        ELSE n.compressed_summary_sha256 END AS compressed_summary_sha256,
                   coalesce(toInteger(n.rehydration_count), 0) AS rehydration_count,
                   size(coalesce(n.absorbed_from, [])) AS absorbed_count,
                   {fence_key_cypher("n")} AS fence_key,
                   coalesce(head(COLLECT {{ MATCH (f:EvidenceNamespaceFence)
                                   WHERE f.namespace_key = {fence_key_cypher("n")}
                                   RETURN coalesce(f.erasure_epoch, 0) }}), 0) AS fence_epoch,
                   true AS found,
                   coalesce(n.rederive_pending, false) AS rederive_pending
            """,
            params={"node_uuid": node_uuid, **tenant_scope_params(namespace)},
        )
        if not rows:
            return {"content": None, "original_content": None, "compressed_summary_sha256": None,
                    "rehydration_count": 0, "absorbed_count": 0, "fence_key": None,
                    "fence_epoch": None, "found": False, "rederive_pending": False}
        return dict(rows[0])

    def complete_rehydration(
        self,
        node_uuid: str,
        updated_content: str | None = None,
        *,
        read_summary: str | None,
        read_base: str | None,
        source_uuids: tuple[str, ...] = (),
        read_epoch: int,
        namespace: str | None = None,
    ) -> bool:
        """Transition a PERSISTENT COMPRESSED node back to ACTIVE.

        A node outside ``namespace``, when one is given, is neither locked nor changed. The
        text-copying path still takes the fence lock of the node's own silo first.

        With ``updated_content`` (an LLM merge of the compression's replaced body and new context,
        or that body restored as it was) the write runs under G-copy with the node and
        ``source_uuids`` (the context's episode) as sources, and never lands on a node an erase
        scrubbed (CF-338). ``read_epoch`` is the fence epoch read with that body; a state flip
        copies no text and does not compare it.
        ``read_summary`` and ``read_base`` are the ``content`` and ``original_content`` the caller
        read: a text-copying write refuses if either moved.

        Without ``updated_content`` the node only flips state.
        """
        copies_text = updated_content is not None
        params: dict[str, object] = {
            "node_uuid": node_uuid,
            "read_summary": read_summary,
            "read_base": read_base,
            "updated_content": updated_content,
            **tenant_scope_params(namespace),
        }

        # Lock, then decide: the MATCH reads without a lock and Neo4j does not re-check a WHERE
        # after a write waits for one. The scope test before the lock keeps a foreign node unwritten.
        query = f"""
            MATCH (n:Entity {{uuid: $node_uuid}})
            WHERE {verified_memory_scope_cypher("n")}
            SET n._decay_compress_lock = true
            REMOVE n._decay_compress_lock
            WITH n
            WHERE n.scope = 'PERSISTENT' AND n.freshness = 'COMPRESSED'
              AND {verified_memory_scope_cypher("n")}
              AND {lifecycle_mutation_protection_cypher("n")}
              AND NOT coalesce(n.rederive_pending, false)
              AND ($updated_content IS NULL OR (
                    coalesce(n.content, '') = coalesce($read_summary, '')
                    AND coalesce(n.original_content, '') = coalesce($read_base, '')))
            SET n.content = coalesce($updated_content, n.content),
                n.freshness = 'ACTIVE',
                n.last_accessed = datetime(),
                n.rehydration_count = coalesce(toInteger(n.rehydration_count), 0) + 1
            RETURN count(n) AS updated
            """
        if not copies_text:
            # A state flip; no text is copied.
            rows = self.neo4j.execute(query, params=params)
            return bool(rows and int(rows[0].get("updated", 0)) > 0)
        sources = [node_uuid, *(u for u in source_uuids if u)]
        return self._updated_unless_fenced(node_uuid, lambda: execute_copy_fenced(
            self.neo4j, None, read_epoch, sources,
            lambda tx: tx.execute(query, params), key_from_uuid=node_uuid,
        ))

    @staticmethod
    def _decay_delete_gate_cypher() -> str:
        """Every fact the delete decision was made from, as a WHERE body on the bound ``n``.

        The read values are the ones the caller saw; the live node may only be as stale or staler
        (no higher edge count or sharpness, no fresher recency), of the same type, not exempt, and
        still carrying exactly the incident relationships the before-snapshot recorded.
        """
        return f"""n.scope = 'PERSISTENT'
              AND n.freshness = 'COMPRESSED'
              AND NOT coalesce(n.rederive_pending, false)
              AND NOT coalesce(n.decay_exempt, false)
              AND coalesce(n.type, 'SEMANTIC') = $read_type
              AND ($requires_target_date = false
                   OR (n.target_date IS NOT NULL AND date(n.target_date) < date()))
              AND {memory_recency_cypher("n", native=False)} < datetime() - duration({{days: $min_days}})
              AND {memory_recency_cypher("n", native=False)} <= datetime($read_recency)
              AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count
              AND coalesce(toInteger(n.edge_count), 0) <= $read_edge_count
              AND n.sharpness IS NOT NULL AND toFloat(n.sharpness) < $max_sharpness
              AND toFloat(n.sharpness) <= $read_sharpness
              AND size([(n)-[incident]-() | incident]) = $read_rel_count
              AND all(sig IN $read_rel_signatures WHERE
                    size([live_sig IN [
                    (n)-[incident]-(peer) | type(incident) + '|'
                    + CASE WHEN startNode(incident) = n THEN 'out' ELSE 'in' END + '|'
                    + coalesce(peer.uuid, peer.name, elementId(peer))] WHERE live_sig = sig])
                    = size([read_sig IN $read_rel_signatures WHERE read_sig = sig]))"""

    def bridge_and_delete(
        self,
        node_uuid: str,
        *,
        min_days: float,
        max_edge_count: int,
        max_sharpness: float,
        read_type: str,
        read_edge_count: int,
        read_sharpness: float,
        read_recency: str,
        requires_target_date: bool,
        read_rel_count: int,
        read_rel_signatures: list[str],
    ) -> dict[str, Any]:
        """Bridge entity neighbors around a node, then delete it, in one statement.

        Only ``DeleteCoordinator`` (DECAY_DELETE) calls this, after journaling a before-snapshot.
        There is no ungated form: the node is locked and every fact the decision was made from is
        re-checked on the live node (``_decay_delete_gate_cypher``), so a node rehydrated, recalled,
        retyped or re-linked after selection is left alone: ``deleted`` is 0.

        A node with more than ``MAX_BRIDGE_NEIGHBOURS`` live neighbours is also refused
        (``reason`` ``bridge_cap_exceeded``, ``bridge_skipped_hubs``): that degree proves its cached
        edge count stale, and deleting it unbridged would sever them. Bridges follow
        ``bridge_cypher``; ``bridge_uuids`` lists the edges this call created.
        """
        params: dict[str, Any] = {
            "node_uuid": node_uuid,
            "min_days": min_days,
            "max_edge_count": max_edge_count,
            "max_sharpness": max_sharpness,
            "read_type": read_type,
            "read_edge_count": read_edge_count,
            "read_sharpness": read_sharpness,
            "read_recency": read_recency,
            "requires_target_date": requires_target_date,
            "read_rel_count": read_rel_count,
            "read_rel_signatures": read_rel_signatures,
        }
        query = f"""
            MATCH (n:Entity {{uuid: $node_uuid}})
            WHERE {harmful_automatic_mutation_allowed_cypher("n")}
            // The label write also holds off new links, which the gate below compares.
            SET n:Entity, n._decay_delete_lock = true
            REMOVE n._decay_delete_lock
            WITH n
            // Re-check under the lock: a concurrent rehydrate or recall may have changed the node.
            WHERE {harmful_automatic_mutation_allowed_cypher("n")}
              AND {self._decay_delete_gate_cypher()}
            {bridge_cypher(excluded="[$node_uuid]")}
            WITH n, edges_bridged, bridge_uuids, bridge_skipped
            FOREACH (_ IN CASE WHEN bridge_skipped THEN [] ELSE [1] END | DETACH DELETE n)
            RETURN edges_bridged AS edges_bridged, bridge_uuids AS bridge_uuids,
                   CASE WHEN bridge_skipped THEN 0 ELSE 1 END AS deleted,
                   bridge_skipped AS bridge_skipped
            """
        rows = self.neo4j.execute(query, params=params, timeout_s=SAGA_MUTATION_TIMEOUT_S)
        if not rows:
            return {"edges_bridged": 0, "deleted": 0}
        row = rows[0]
        result: dict[str, Any] = {
            "edges_bridged": int(row.get("edges_bridged", 0) or 0),
            "deleted": int(row.get("deleted", 0) or 0),
            "bridge_uuids": [str(u) for u in (row.get("bridge_uuids") or [])],
        }
        if row.get("bridge_skipped"):
            result["bridge_skipped_hubs"] = [node_uuid]
            result["reason"] = "bridge_cap_exceeded"
        return result

    def decay_delete_gate_passes(
        self,
        node_uuid: str,
        *,
        min_days: float,
        max_edge_count: int,
        max_sharpness: float,
        read_type: str,
        read_edge_count: int,
        read_sharpness: float,
        read_recency: str,
        requires_target_date: bool,
        read_rel_count: int,
        read_rel_signatures: list[str],
    ) -> bool:
        """READ-ONLY: would ``bridge_and_delete`` delete this node right now (same gate, cap)."""
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{uuid: $node_uuid}})
            WHERE {harmful_automatic_mutation_allowed_cypher("n")}
              AND {self._decay_delete_gate_cypher()}
            CALL {{
                WITH n
                OPTIONAL MATCH (n)-[:{adjacency_edge_pattern()}]-(neighbor:Entity)
                WHERE {_bridge_neighbour_filter_cypher("n", "neighbor", "[$node_uuid]")}
                WITH DISTINCT neighbor LIMIT {MAX_BRIDGE_NEIGHBOURS + 1}
                RETURN count(neighbor) AS k
            }}
            RETURN k <= {MAX_BRIDGE_NEIGHBOURS} AS passes
            """,
            params={
                "node_uuid": node_uuid, "min_days": min_days, "max_edge_count": max_edge_count,
                "max_sharpness": max_sharpness, "read_type": read_type,
                "read_edge_count": read_edge_count, "read_sharpness": read_sharpness,
                "read_recency": read_recency, "requires_target_date": requires_target_date,
                "read_rel_count": read_rel_count, "read_rel_signatures": read_rel_signatures,
            },
        )
        return bool(rows and rows[0].get("passes"))

    def update_sharpness(self, node_uuid: str, sharpness: float) -> bool:
        """Write computed sharpness to a node."""

        query = (Cypher()
            .match("(n:Entity)")
            .where("n.uuid = $node_uuid", lifecycle_mutation_protection_cypher("n"))
            .set("n.sharpness = $sharpness")
            .return_raw("count(n) AS updated")
            .build())
        rows = self.neo4j.execute(query, params={"node_uuid": node_uuid, "sharpness": sharpness})
        return bool(rows and int(rows[0].get("updated", 0)) > 0)
