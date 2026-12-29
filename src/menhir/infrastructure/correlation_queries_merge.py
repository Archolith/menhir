"""Entity merge execution.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from menhir.domain import merge_delta as md
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.publish_fence import (
    COPY_NODE_KEY_CYPHER,
    CopyFenced,
    copy_refusal,
    execute_copy_fenced,
    read_copy_epoch,
)
from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.correlation_queries_core import (
    logger, merge_copy_sources, _PROVENANCE_GUARD_CYPHER, _moved_fact_where,
)

#: Abstention reason when the write admission refused the merge; ``fence_reason`` says why.
MERGE_REFUSED_BY_FENCE = "MERGE_REFUSED_BY_ERASE_FENCE"


def _mention_tokens_cypher(dialect: CypherDialect, carry: str = "survivor, absorbed") -> str:
    """WITH segments that project ``live_mention_tokens``, joined by ``$mention_sep``.

    FalkorDB 6 loses data when one projection holds two pattern comprehensions, so each side gets
    its own ``WITH``. ``carry`` lists the variables the rest of the statement still needs; it must
    include ``survivor``, ``absorbed`` and ``absorbed_mention_eps``. The text ends with
    ``live_mention_tokens`` in scope.
    """
    if dialect.native:
        absorbed_part = (
            "[(ep:Episodic)-[am:MENTIONS]->(absorbed)\n"
            "                  WHERE am.surfaces IS NOT NULL AND ep.uuid IS NOT NULL\n"
            "                  | string.join(CASE WHEN any(sf IN am.surfaces WHERE sf IS NULL)\n"
            "                               THEN null ELSE ['a', ep.uuid] + am.surfaces END, $mention_sep)]"
        )
        survivor_part = (
            "[(sp:Episodic)-[sm:MENTIONS]->(survivor)\n"
            "                  WHERE sm.surfaces IS NOT NULL AND sp.uuid IN absorbed_mention_eps\n"
            "                  | string.join(CASE WHEN any(sf IN sm.surfaces WHERE sf IS NULL)\n"
            "                               THEN null ELSE ['s', sp.uuid] + sm.surfaces END, $mention_sep)]"
        )
    else:
        absorbed_part = (
            "[(ep:Episodic)-[am:MENTIONS]->(absorbed)\n"
            "                  WHERE am.surfaces IS NOT NULL AND ep.uuid IS NOT NULL\n"
            "                  | reduce(tok = 'a' + $mention_sep + ep.uuid, "
            "sf IN am.surfaces | tok + $mention_sep + sf)]"
        )
        survivor_part = (
            "[(sp:Episodic)-[sm:MENTIONS]->(survivor)\n"
            "                  WHERE sm.surfaces IS NOT NULL AND sp.uuid IN absorbed_mention_eps\n"
            "                  | reduce(tok = 's' + $mention_sep + sp.uuid, "
            "sf IN sm.surfaces | tok + $mention_sep + sf)]"
        )
    return (
        f"WITH {carry}, {absorbed_part} AS absorbed_mention_tokens\n"
        f"            WITH {carry}, absorbed_mention_tokens,\n"
        f"                 {survivor_part} AS survivor_mention_tokens\n"
        f"            WITH {carry}, absorbed_mention_tokens + survivor_mention_tokens\n"
        "                     AS live_mention_tokens"
    )


class CorrelationMergeMixin:
    """Entity merge execution."""

    def merge_copy_refusal(
        self,
        survivor_uuid: str,
        absorbed_uuid: str,
        *,
        read_epoch: int,
    ) -> str | None:
        """Why the merge write would be refused now, or None. Reads only."""
        return copy_refusal(
            self._neo4j,
            None,
            read_epoch,
            merge_copy_sources(survivor_uuid, absorbed_uuid),
            key_from_uuid=survivor_uuid,
        )

    def read_merge_copy_epoch(self, survivor_uuid: str) -> int | None:
        """The erase epoch of the survivor's fence; None when the survivor is gone.

        A merge or undo reads it before any text and passes it to its graph write.
        """
        found = self._neo4j.execute(COPY_NODE_KEY_CYPHER, {"uuid": survivor_uuid})
        key = dict(found[0]).get("fence_key") if found else None
        return None if key is None else read_copy_epoch(self._neo4j, str(key))

    def merge_entity(
        self,
        survivor_uuid: str,
        absorbed_uuid: str,
        *,
        similarity: float,
        read_epoch: int,
        operation_id: str | None = None,
        expected_fact_uuids: list[str] | None = None,
        expected_mention_surfaces: list[str] | None = None,
    ) -> dict[str, int]:
        """Merge *absorbed_uuid* into *survivor_uuid*.

        ``operation_id`` stamps the survivor with ``last_merge_op_id`` so a crash-replay can
        recognize its OWN completed work instead of re-running or forking (plan Phase 4). It is an
        idempotency aid, never a substitute for full after-state verification.

        ``expected_fact_uuids`` is the PREPARE snapshot's moved-fact set
        (``merge_snapshot.moved_fact_uuids``). The absorbed node's fact edges are moved onto the
        survivor, and the merge abstains (``ELIGIBILITY_CHANGED_AT_MUTATION``) unless the live set
        equals this one, because unmerge moves back only the snapshot's facts.

        ``expected_mention_surfaces`` is the PREPARE snapshot's MENTIONS surface tokens
        (``merge_snapshot.mention_surface_tokens``); the merge abstains
        (``ELIGIBILITY_CHANGED_AT_MUTATION``) unless the live tokens equal it as sets; ``None``
        disables the guard.

        Strategy:
        1. Keep the richer summary/content (>20% longer = substantially more context).
        2. Union the source provenance (concatenate distinct values).
        3. Bump confidence (multiple independent observations = stronger signal).
        3b. Survivor takes the higher live scope (SESSION < PERSISTENT) and its TTL is cleared, so a
            merge never makes content easier to delete. Only SESSION/PERSISTENT pairs may merge.
        4. Bridge absorbed node's edges to the survivor.
        5. Part 3: Snapshot the absorbed node before deletion (audit trail for unmerge).
        6. Delete the absorbed node.

        Part 3: Snapshot preserves uuid, all properties, and relationships so
        the absorbed node is fully recoverable from the merge_audit trail.

        ``read_epoch`` is ``read_merge_copy_epoch(survivor_uuid)`` as read before the caller
        read any text of the pair. The mutation runs under the write admission: after an
        erase of either node, or of anything in the survivor's namespace since that read,
        it abstains with ``MERGE_REFUSED_BY_FENCE``.

        Returns dict with keys: merged, edges_bridged, episodes_rebound, retention_sources_rebound,
        facts_moved, deleted (plus ``reason`` on abstention).
        """
        import json
        from datetime import datetime, timezone

        from menhir.domain import merge_eligibility as me
        from menhir.infrastructure.telemetry import read_merge_audit_watermark, record_merge

        # Phase 0 (fail-closed precondition, plan invariant 7): recheck eligibility on CURRENT graph
        # state immediately before any mutation. Earlier candidate discovery is not authorization --
        # a stale pair, a direct repository caller, or a node whose freshness/scope/flag changed
        # after discovery must abstain HERE, not merge. A structured abstention carries the reason
        # code; it never partially mutates.
        eligibility = self.evaluate_merge_eligibility(survivor_uuid, absorbed_uuid)
        if not eligibility.allowed:
            logger.info(
                "merge_entity ABSTAIN %s <- %s: %s %s",
                survivor_uuid, absorbed_uuid, eligibility.reason_code, eligibility.diagnostics,
            )
            return {
                "merged": 0, "edges_bridged": 0, "episodes_rebound": 0, "deleted": 0,
                "reason": eligibility.reason_code,
            }

        # Read before any text, like the epoch: the audit row is written after the fence is
        # released, when an erase may already have purged that table.
        audit_watermark = read_merge_audit_watermark()

        # Phase 1 (read-only): snapshot the absorbed node's properties and relationships for the
        # audit trail. This Neo4j has no JSON function (no APOC) and a node property cannot hold a
        # nested map or a list of maps, so the audit entry is serialized to a JSON string in Python
        # and stored as one element of the survivor.merge_audit string list. Returning maps to the
        # driver here is fine — the map/list restriction only applies to *stored* property values.
        snap_rows = self._neo4j.execute(
            """
            MATCH (absorbed:Entity {uuid: $absorbed_uuid})
            OPTIONAL MATCH (absorbed)-[r]-(peer:Entity)
            WITH absorbed, collect(
                CASE WHEN r IS NULL THEN NULL ELSE {
                    peer_uuid: CASE WHEN id(absorbed) = id(startNode(r)) THEN endNode(r).uuid ELSE startNode(r).uuid END,
                    rel_type: type(r),
                    weight: r.weight,
                    direction: CASE WHEN id(absorbed) = id(startNode(r)) THEN 'out' ELSE 'in' END
                } END
            ) AS rels
            // Episode provenance: the absorbed node's MENTIONS sources. Captured here so the
            // audit trail can reconstruct it -- the Entity-only peer collection above misses
            // it, and DETACH DELETE below would otherwise destroy it irrecoverably.
            OPTIONAL MATCH (ep:Episodic)-[:MENTIONS]->(absorbed)
            WITH absorbed, rels, collect(DISTINCT ep.uuid) AS episode_uuids
            // The survivor's PRE-MERGE episode set. Needed to invert the rebind exactly:
            // the merge below re-points the absorbed node's MENTIONS onto the survivor, and
            // an unmerge must remove only the edges the merge ADDED. Without this, unmerge
            // either leaves the survivor holding fabricated provenance (an episode appearing
            // to mention both identities -- which would then trip the co-mention veto), or,
            // if it removed them all, would strip provenance the survivor legitimately had.
            OPTIONAL MATCH (sep:Episodic)-[:MENTIONS]->(:Entity {uuid: $survivor_uuid})
            WITH absorbed, rels, episode_uuids, collect(DISTINCT sep.uuid) AS survivor_episode_uuids
            OPTIONAL MATCH (retention_source:Episodic)-[:RETENTION_SOURCE]->(absorbed)
            WHERE __ABSORBED_RETENTION_TENANT__
            WITH absorbed, rels, episode_uuids, survivor_episode_uuids,
                 collect(DISTINCT retention_source.uuid) AS retention_source_uuids
            OPTIONAL MATCH (survivor_source:Episodic)-[:RETENTION_SOURCE]->(survivor_target:Entity {uuid: $survivor_uuid})
            WHERE __SURVIVOR_RETENTION_TENANT__
            WITH absorbed, rels, episode_uuids, survivor_episode_uuids, retention_source_uuids,
                 collect(DISTINCT survivor_source.uuid) AS survivor_retention_source_uuids
            // The survivor's own provenance. Needed here because the merged contributor list is
            // computed in PYTHON (the tier table is the single authority and cannot be expressed in
            // Cypher), so Phase 2 receives finished values rather than deriving them itself.
            //
            // EVERY provenance input the derivation reads is returned for BOTH nodes -- source,
            // sources AND source_confidence. Reading only `source` made the derivation lossy in two
            // ways: an already-merged absorbed node's non-primary contributors were dropped (its
            // `source` holds only the lowest-tier one), and the guard below could not detect a
            // concurrent change to the values it did not read.
            MATCH (survivor:Entity {uuid: $survivor_uuid})
            RETURN survivor.source AS survivor_source, survivor.sources AS survivor_sources,
                   survivor.source_confidence AS survivor_source_confidence,
                   absorbed.uuid AS uuid, absorbed.name AS name, absorbed.summary AS summary,
                   absorbed.content AS content, absorbed.source AS source,
                   absorbed.source_confidence AS source_confidence,
                   absorbed.sources AS sources, absorbed.corroboration AS corroboration,
                   absorbed.type AS type,
                   absorbed.scope AS scope, toString(absorbed.created_at) AS created_at,
                   absorbed.namespace AS namespace,
                   [x IN rels WHERE x IS NOT NULL] AS relationships,
                   [x IN episode_uuids WHERE x IS NOT NULL] AS mentioned_by_episodes,
                   [x IN survivor_episode_uuids WHERE x IS NOT NULL] AS survivor_episodes_before,
                   [x IN retention_source_uuids WHERE x IS NOT NULL] AS retention_sources,
                   [x IN survivor_retention_source_uuids WHERE x IS NOT NULL]
                       AS survivor_retention_sources_before
            """.replace(
                "__ABSORBED_RETENTION_TENANT__",
                same_tenant_cypher("retention_source", "absorbed"),
            ).replace(
                "__SURVIVOR_RETENTION_TENANT__",
                same_tenant_cypher("survivor_source", "survivor_target"),
            ),
            params={"absorbed_uuid": absorbed_uuid, "survivor_uuid": survivor_uuid},
        )
        if not snap_rows:
            return {"merged": 0, "edges_bridged": 0, "episodes_rebound": 0, "deleted": 0}
        snap = dict(snap_rows[0])
        # `sources` and `corroboration` are part of the absorbed node's provenance, so they belong in
        # the audit entry too. Omitting them would make the graph/sidecar snapshot lossy in exactly
        # the direction that matters: a degraded restore driven off this entry would resurrect the
        # node with its contributor list erased and its corroboration reset.
        snapshot = {
            k: snap.get(k)
            for k in (
                "uuid", "name", "summary", "content", "source",
                "source_confidence", "sources", "corroboration",
                "type", "scope", "created_at", "namespace",
            )
        }
        audit_entry = json.dumps(
            {
                "snapshot_at": datetime.now(timezone.utc).isoformat(),
                "absorbed_uuid": absorbed_uuid,
                "survivor_uuid": survivor_uuid,
                "similarity": similarity,
                "properties": snapshot,
                "relationships": [r for r in (snap.get("relationships") or []) if r],
                # Episode provenance of the absorbed node. Needed for unmerge (the
                # MENTIONS edges are re-pointed onto the survivor below, so unmerge must
                # know which ones came from the absorbed node) and for auditing merges
                # against the co-mention veto after the fact.
                "mentioned_by_episodes": list(snap.get("mentioned_by_episodes") or []),
                # Survivor's episode set BEFORE this merge. Unmerge subtracts this from
                # mentioned_by_episodes to remove exactly the edges the merge added.
                "survivor_episodes_before": list(snap.get("survivor_episodes_before") or []),
                "retention_sources": list(snap.get("retention_sources") or []),
                "survivor_retention_sources_before": list(
                    snap.get("survivor_retention_sources_before") or []
                ),
            },
            default=str,
        )

        # Phase 1.5 (derive, in Python): the merged contributor list and everything read off it.
        # Done here, not in Cypher, because `source_confidence_for` is the single authority for the
        # source -> tier mapping and cannot be expressed as a Cypher map lookup (it has substring
        # rules). Deriving here keeps ONE implementation of the ladder; the alternative -- a tier
        # table duplicated into Cypher -- is exactly how structure_queries once drifted from it.
        survivor_provenance = {
            "source": snap.get("survivor_source"),
            "sources": snap.get("survivor_sources"),
            "source_confidence": snap.get("survivor_source_confidence"),
        }
        # `derive_merged_provenance` is the SAME function merge_delta replays for the unmerge guard.
        # Calling it here rather than re-assembling the four values keeps the write and its inverse
        # provably identical; an exact unmerge is only possible while that holds.
        provenance = md.derive_merged_provenance(survivor_provenance, snapshot)

        # Phase 2 (mutate): pick the richer text, write derived provenance, append the
        # audit entry, bridge the absorbed node's edges onto the survivor, then delete it. FOREACH
        # bridges over the (possibly empty) neighbor list without gating the row, so the merge always
        # reaches the final DELETE and RETURN even when the absorbed node had no bridgeable neighbors.
        # FalkorDB 4.22 differs in four places, each swapped in below (#1215): relationship identity
        # is id() not elementId(), there is no datetime(), no `IS :: STRING`, and the retired and
        # retention terms are pattern comprehensions that it evaluates in a projection but not in
        # WHERE -- so the mutable predicates are projected into `mutation_eligible` and then filtered,
        # which is equivalent on Neo4j. Its plain DELETE also detaches instead of failing on an
        # unread relationship; FalkorDBLite has a single writer, so no relationship can appear
        # between the read and the delete inside this one statement.
        dialect = dialect_for(self._neo4j)
        native = dialect.native
        refused: list[str] = []

        def admitted(query: str, *, params: dict, timeout_s: float) -> list:
            """The one mutation statement, run only if no erase forbids it.

            Markers on linked episodes and entities are not checked. The epoch covers every
            erase in this namespace, and a marker is permanent: one on a kept tombstone or a
            recreated self entity would refuse the merge for good.
            """
            try:
                return execute_copy_fenced(
                    self._neo4j,
                    None,
                    read_epoch,
                    merge_copy_sources(survivor_uuid, absorbed_uuid),
                    lambda tx: tx.execute(query, params, timeout_s=timeout_s),
                    key_from_uuid=survivor_uuid,
                    timeout_s=timeout_s,
                )
            except CopyFenced as exc:
                refused.append(exc.reason)
                return []

        rows = admitted(
            (
            """
            MATCH (survivor:Entity {uuid: $survivor_uuid})
            MATCH (absorbed:Entity {uuid: $absorbed_uuid})
            // Lock both nodes before reading them: promotion takes no journal lock, and a scope read
            // before its commit would be written back over it. The label write also holds off new
            // links to the row deleted below (tests/test_neo4j_delete_locks.py).
            SET absorbed:Entity, survivor._merge_lock = true, absorbed._merge_lock = true
            REMOVE survivor._merge_lock, absorbed._merge_lock
            WITH survivor, absorbed
            // Defense in depth (plan Phase 3): repeat the MUTABLE material predicates inside the
            // mutation. The preflight above already gated the pair, but another writer could change
            // freshness/scope/flag/conflict/namespace in the window before this statement runs.
            // Fail closed: if any no longer holds, this MATCH yields no row and the merge abstains
            // (see the empty-rows guard below). Structural role and existence cannot change
            // mid-merge, so they are not re-checked here. Canonical-self markers ARE repeated by
            // the emitted mutable predicate: a migration or repair may stamp them after preflight,
            // and that race must abstain.
            WITH survivor, absorbed, ("""
            + me.mutable_eligibility_cypher(native=native)
            + """) AS mutation_eligible
            WHERE mutation_eligible
              // Provenance was read in Phase 1 and derived in Python; if another writer changed ANY
              // of it in the window, the derived values are stale and writing them would silently
              // discard the concurrent writer's work. Guarding `source` alone is not enough: a
              // concurrent merge that adds a HIGHER-tier contributor leaves the lowest-tier primary
              // `source` untouched, so that check passes while `sources` is overwritten and the new
              // contributor disappears. See GUARDED_PROVENANCE for the full set and why each is in
              // it; the comparison is exact and null-safe, never collapsed onto a sentinel.
"""
            + _PROVENANCE_GUARD_CYPHER
            + """
            WITH survivor, absorbed,
                 [(mep:Episodic)-[:MENTIONS]->(absorbed) | mep.uuid] AS absorbed_mention_eps
            // One pattern list per WITH: FalkorDB 6 loses data when a projection holds two.
            WITH survivor, absorbed, absorbed_mention_eps,
                 [(absorbed)-[f:RELATES_TO]-(peer:Entity) WHERE __MOVED_FACT__ | f.uuid]
                     AS live_fact_uuids
            // MENTIONS surfaces the merge moves or appends to, one token per edge with surfaces
            // (side, episode uuid, each surface, joined by $mention_sep); mirrors
            // merge_snapshot.mention_surface_tokens.
            __MENTION_TOKENS__
            // Every relationship the absorbed node has NOW. Only these are deleted at the end,
            // and the node by plain DELETE: a relationship committed by another writer after
            // this read makes that DELETE fail, aborting the whole merge, where DETACH DELETE
            // would silently destroy it (checked on 5.26 for sparse and dense nodes).
            WITH survivor, absorbed, live_fact_uuids, live_mention_tokens,
                 [(absorbed)-[x]-() | __REL_ID_X__] AS known_rel_ids
            // Unmerge moves back exactly the facts the PREPARE snapshot recorded, so the merge may
            // move only those: a fact added or removed since the snapshot abstains here (no row).
            WHERE ($expected_fact_uuids IS NULL
               OR (size(live_fact_uuids) = size($expected_fact_uuids)
                   AND all(u IN live_fact_uuids WHERE u IN $expected_fact_uuids)
                   AND all(u IN $expected_fact_uuids WHERE u IN live_fact_uuids)))
              // Same for MENTIONS surfaces: unmerge subtracts only what the snapshot says moved. Compared
              // as SETS, since parallel edges can repeat a token.
              AND ($expected_mention_surfaces IS NULL
                   OR (all(tk IN live_mention_tokens WHERE tk IN $expected_mention_surfaces)
                       AND all(tk IN $expected_mention_surfaces WHERE tk IN live_mention_tokens)))
            // Pick richer text — prefer the longer content when >20% difference
            // Retention never drops through a merge: the survivor takes the higher LIVE scope of the
            // pair (SESSION < PERSISTENT; the WHERE above admits only those two), computed here before
            // either node changes. Same trim/upper normalization as the predicate; canonical value out.
            WITH survivor, absorbed, known_rel_ids,
                toUpper(trim(survivor.scope)) = 'PERSISTENT'
                    OR toUpper(trim(absorbed.scope)) = 'PERSISTENT' AS merged_persistent,
                toUpper(trim(survivor.scope)) <> 'PERSISTENT' AS survivor_rises,
                CASE
                    WHEN size(coalesce(absorbed.summary, absorbed.content, '')) >
                         size(coalesce(survivor.summary, survivor.content, '')) * 1.2
                    THEN absorbed
                    ELSE survivor
                END AS richer
            // Update survivor properties + append the Python-serialized audit entry
            SET survivor.scope = CASE WHEN merged_persistent THEN 'PERSISTENT' ELSE 'SESSION' END,
                survivor.ttl_expires = null,
                survivor.promoted_at = CASE
                    WHEN merged_persistent AND survivor_rises
                    THEN coalesce(survivor.promoted_at, __NOW__)
                    ELSE survivor.promoted_at
                END,
                survivor.summary = coalesce(richer.summary, richer.content, survivor.summary),
                survivor.content = CASE
                    WHEN size(coalesce(absorbed.content, '')) >
                         size(coalesce(survivor.content, '')) * 1.2
                    THEN absorbed.content
                    ELSE survivor.content
                END,
                // Provenance is DERIVED, not accumulated. These four values are computed in Python
                // above via the domain tier table, so this statement performs NO arithmetic and no
                // string surgery -- the previous version added 0.1 per merge and comma-appended the
                // source, which made trust a function of how many duplicates a node absorbed (four
                // absorptions took a claude-code entity from 0.7 to 1.0, the user tier). Keeping the
                // tier logic in one Python function is also what stops this clause from drifting
                // away from `source_confidence_for` the way the project-scan mapping once did.
                survivor.sources = $sources,
                survivor.corroboration = $corroboration,
                survivor.source_confidence = $authority,
                survivor.source = $primary_source,
                survivor.last_accessed = __NOW__,
                // Carry the absorbed node's OWN lineage forward. If the absorbed node was
                // itself a survivor of an earlier merge, its merged_from/merge_audit are the
                // only record of those earlier absorptions -- DETACH DELETE below would
                // destroy them, making the chain B -> A -> C lose B entirely (unrecoverable,
                // since B's snapshot lived in A.merge_audit).
                survivor.merged_from = coalesce(survivor.merged_from, []) + [$absorbed_uuid]
                                       + coalesce(absorbed.merged_from, []),
                survivor.merge_audit = coalesce(survivor.merge_audit, []) + [$audit_entry]
                                       + coalesce(absorbed.merge_audit, []),
                // Idempotency marker (plan Phase 4): lets a crash-replay recognize its OWN completed
                // work. coalesce keeps any prior value when this is an unjournaled direct call.
                survivor.last_merge_op_id = coalesce($op_id, survivor.last_merge_op_id)
            // Move the absorbed node's Graphiti fact edges onto the survivor: deleting the absorbed
            // node below would destroy them, and a bridge carries no fact. Same uuid and properties, so a
            // uuid-keyed Graphiti re-save finds the moved edge and unmerge can move it back.
            // Facts between the two participants are not moved (they would become self-loops).
            // Endpoint properties: Graphiti's bulk save writes source_node_uuid/target_node_uuid,
            // its single save source_uuid/target_uuid; whichever is present is rewritten.
            WITH survivor, absorbed, known_rel_ids
            CALL {
                WITH survivor, absorbed
                MATCH (absorbed)-[f:RELATES_TO]->(peer:Entity)
                WHERE __MOVED_FACT__
                CREATE (survivor)-[m:RELATES_TO]->(peer)
                SET m = properties(f)
                SET m.source_uuid = CASE WHEN f.source_uuid IS NULL THEN NULL ELSE survivor.uuid END,
                    m.source_node_uuid =
                        CASE WHEN f.source_node_uuid IS NULL THEN NULL ELSE survivor.uuid END
                RETURN count(m) AS facts_moved_out
            }
            CALL {
                WITH survivor, absorbed
                MATCH (peer:Entity)-[f:RELATES_TO]->(absorbed)
                WHERE __MOVED_FACT__
                CREATE (peer)-[m:RELATES_TO]->(survivor)
                SET m = properties(f)
                SET m.target_uuid = CASE WHEN f.target_uuid IS NULL THEN NULL ELSE survivor.uuid END,
                    m.target_node_uuid =
                        CASE WHEN f.target_node_uuid IS NULL THEN NULL ELSE survivor.uuid END
                RETURN count(m) AS facts_moved_in
            }
            // Bridge edges from absorbed to survivor (skip ANCHORED_TO and structural)
            WITH survivor, absorbed, known_rel_ids, facts_moved_out + facts_moved_in AS facts_moved
            OPTIONAL MATCH (absorbed)-[r]-(neighbor:Entity)
            WHERE NOT type(r) = 'ANCHORED_TO'
            AND neighbor.structure_role IS NULL
            AND neighbor.uuid <> survivor.uuid
            // A bridge must not join tenants: an absorbed node's existing cross-tenant edge
            // would otherwise become a new one on the survivor.
            AND __BRIDGE_SAME_TENANT__
            WITH survivor, absorbed, known_rel_ids, facts_moved,
                 collect(DISTINCT neighbor) AS neighbors
            FOREACH (n IN neighbors |
                MERGE (survivor)-[bridge:RELATES_TO]->(n)
                ON CREATE SET
                    bridge.type = 'bridged',
                    bridge.bridged_from = $absorbed_uuid,
                    bridge.weight = 1.0,
                    bridge.source = 'system-derived',
                    bridge.scope = 'PERSISTENT',
                    bridge.created_at = __NOW__,
                    bridge.last_traversed = __NOW__
            )
            WITH survivor, absorbed, known_rel_ids, facts_moved, size(neighbors) AS edges_bridged
            // Preserve episode provenance. The Entity-only bridge above does not touch
            // (:Episodic)-[:MENTIONS]->(absorbed), so DETACH DELETE used to destroy the
            // absorbed node's source episodes outright. Re-point them onto the survivor:
            // the survivor now carries the union of both nodes' provenance, which is also
            // what the co-mention veto reads.
            OPTIONAL MATCH (ep:Episodic)-[:MENTIONS]->(absorbed)
            WITH survivor, absorbed, known_rel_ids, facts_moved, edges_bridged,
                 collect(DISTINCT ep) AS episodes
            FOREACH (e IN episodes | MERGE (e)-[:MENTIONS]->(survivor))
            WITH survivor, absorbed, known_rel_ids, facts_moved, edges_bridged,
                 size(episodes) AS episodes_rebound
            // Carry the absorbed edges' surfaces onto the survivor's edge for the same episode: the
            // MERGE above drops edge properties. Survivor's own surfaces keep their order and come
            // first; only ones held by none of its parallel edges for that episode are appended,
            // because unmerge subtracts against their union. Ends in an aggregate so the merge
            // always reaches the final DELETE.
            CALL {
                WITH survivor, absorbed
                MATCH (ep:Episodic)-[am:MENTIONS]->(absorbed)
                WHERE am.surfaces IS NOT NULL
                UNWIND am.surfaces AS surface
                WITH survivor, ep, collect(DISTINCT surface) AS moved
                MATCH (ep)-[own:MENTIONS]->(survivor)
                WITH moved, collect(own) AS edges, collect(coalesce(own.surfaces, [])) AS held
                WITH edges, [x IN moved WHERE NOT any(h IN held WHERE x IN h)] AS added
                UNWIND edges AS sm
                SET sm.surfaces = CASE WHEN size(added) = 0 THEN sm.surfaces
                                       ELSE coalesce(sm.surfaces, []) + added END
                RETURN count(sm) AS mention_surfaces_merged
            }
            WITH survivor, absorbed, known_rel_ids, facts_moved, edges_bridged, episodes_rebound
            // Preserve source-derived retention provenance independently of MENTIONS.
            OPTIONAL MATCH (retention_source:Episodic)-[:RETENTION_SOURCE]->(absorbed)
            WHERE __ABSORBED_RETENTION_TENANT__
            WITH survivor, absorbed, known_rel_ids, facts_moved, edges_bridged, episodes_rebound,
                 collect(DISTINCT retention_source) AS retention_sources
            FOREACH (source IN retention_sources |
                MERGE (source)-[:RETENTION_SOURCE]->(survivor)
            )
            WITH survivor, absorbed, known_rel_ids, facts_moved, edges_bridged, episodes_rebound,
                 size(retention_sources) AS retention_sources_rebound
            // Remove the absorbed node: the relationships read at the guard, then the node itself
            // with a plain DELETE (fails, aborting the merge, if another writer added one since).
            CALL {
                WITH absorbed, known_rel_ids
                MATCH (absorbed)-[x]-()
                WHERE __REL_ID_X__ IN known_rel_ids
                WITH DISTINCT x
                DELETE x
                RETURN count(x) AS rels_deleted
            }
            DELETE absorbed
            RETURN edges_bridged, episodes_rebound, retention_sources_rebound, facts_moved,
                   1 AS deleted,
                   coalesce(survivor.namespace, survivor.group_id, 'default') AS merge_namespace
            """
            ).replace(
                "__ABSORBED_RETENTION_TENANT__",
                same_tenant_cypher("retention_source", "absorbed"),
            ).replace(
                "__BRIDGE_SAME_TENANT__", same_tenant_cypher("survivor", "neighbor"),
            ).replace(
                "__MOVED_FACT__", _moved_fact_where(dialect),
            ).replace(
                "__REL_ID_X__", dialect.element_id("x"),
            ).replace(
                "__NOW__", dialect.now("merge_now"),
            ).replace(
                "__MENTION_TOKENS__",
                _mention_tokens_cypher(
                    dialect, "survivor, absorbed, absorbed_mention_eps, live_fact_uuids"
                ),
            ),
            params={
                **dialect.now_params("merge_now"),
                # CF-47: the mutable predicates in the WHERE above are emitted by
                # `domain.merge_eligibility`, and these are the values they bind. They come from
                # the same constants the preflight decides on, so the two can no longer disagree
                # by being edited apart.
                **me.MUTABLE_PREDICATE_PARAMS,
                "survivor_uuid": survivor_uuid,
                "absorbed_uuid": absorbed_uuid,
                "audit_entry": audit_entry,
                "op_id": operation_id,
                # None only for an unjournaled direct call, which has no exact unmerge to protect.
                "expected_fact_uuids": (
                    None if expected_fact_uuids is None else list(expected_fact_uuids)
                ),
                "mention_sep": "\n",
                # None only for an unjournaled direct call; see expected_fact_uuids.
                "expected_mention_surfaces": (
                    None if expected_mention_surfaces is None else list(expected_mention_surfaces)
                ),
                "sources": provenance["sources"],
                "corroboration": provenance["corroboration"],
                "authority": provenance["source_confidence"],
                "primary_source": provenance["source"],
                # Fail closed if EITHER node's provenance changed between Phase 1 and Phase 2: the
                # values above were derived from what Phase 1 read, so writing them over a
                # concurrently-changed input would silently discard the other writer's work.
                # Mirrors the mutable-predicate re-checks already in the WHERE.
                #
                # Passed RAW, exactly as Phase 1 read them -- no `or ''`, no list coercion, no
                # sentinel for a malformed value. Normalizing here would compare the tidied parameter
                # against the untidied graph: a node whose `sources` is absent is NOT the same as one
                # holding `[]` (the derivation reads them differently), and a node whose confidence is
                # malformed would never again equal a sentinel the graph does not contain, making it
                # permanently unmergeable. `_unchanged_since_phase_one` handles null on both sides.
                "expected_survivor_source": snap.get("survivor_source"),
                "expected_survivor_sources": snap.get("survivor_sources"),
                "expected_survivor_confidence": snap.get("survivor_source_confidence"),
                "expected_absorbed_source": snap.get("source"),
                "expected_absorbed_sources": snap.get("sources"),
                "expected_absorbed_confidence": snap.get("source_confidence"),
                "expected_absorbed_corroboration": snap.get("corroboration"),
            },
            # Bounded so an ownership claim on this saga can be aged out safely (CF-211). The
            # read-only snapshot above is deliberately left unbounded: only the MUTATION needs a
            # provable upper bound, and capping reads would be a behaviour change recovery has no
            # reason to require.
            timeout_s=SAGA_MUTATION_TIMEOUT_S,
        )
        if refused:
            logger.info(
                "merge_entity ABSTAIN %s <- %s: write admission refused: %s",
                survivor_uuid, absorbed_uuid, refused[0],
            )
            return {
                "merged": 0, "edges_bridged": 0, "episodes_rebound": 0, "deleted": 0,
                "reason": MERGE_REFUSED_BY_FENCE, "fence_reason": refused[0],
            }
        if not rows:
            # The preflight passed but the mutation matched nothing: a concurrent writer changed a
            # material predicate (freshness/scope/flag/conflict/namespace) or one of the provenance
            # inputs the Python derivation read in Phase 1, or the absorbed node's fact edges differ
            # from the PREPARE snapshot, and the in-mutation WHERE failed closed.
            # No partial merge occurred.
            logger.info(
                "merge_entity ABSTAIN %s <- %s: eligibility, provenance or fact edges changed "
                "between preflight and mutation",
                survivor_uuid, absorbed_uuid,
            )
            return {
                "merged": 0, "edges_bridged": 0, "episodes_rebound": 0, "deleted": 0,
                "reason": "ELIGIBILITY_CHANGED_AT_MUTATION",
            }

        # Durable audit. survivor.merge_audit (written above) is a convenience
        # denormalization that dies with the node -- decay, orphan cleanup, and user
        # deletes all DETACH DELETE the survivor, destroying the only snapshot of every
        # node it ever absorbed. This sidecar row outlives the graph, so an absorbed node
        # stays recoverable regardless of what later happens to its survivor.
        # Best-effort: telemetry must never break the merge.
        row = rows[0]
        merge_namespace = str(row.get("merge_namespace") or "default")
        record_merge(
            survivor_uuid=survivor_uuid,
            absorbed_uuid=absorbed_uuid,
            similarity=similarity,
            snapshot_json=audit_entry,
            survivor_namespace=merge_namespace,
            absorbed_namespace=merge_namespace,
            erasure_watermark=audit_watermark,
        )

        return {
            "merged": 1,
            "edges_bridged": int(row.get("edges_bridged", 0) or 0),
            "episodes_rebound": int(row.get("episodes_rebound", 0) or 0),
            "retention_sources_rebound": int(row.get("retention_sources_rebound", 0) or 0),
            "facts_moved": int(row.get("facts_moved", 0) or 0),
            "deleted": int(row.get("deleted", 0) or 0),
        }
