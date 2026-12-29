"""Merge snapshot capture and restore.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from collections.abc import Iterable
from math import isfinite
from typing import Any
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.neo4j import SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.publish_fence import copy_refusal, execute_copy_fenced
from menhir.infrastructure.correlation_queries_core import (
    _DYNAMIC_RESTORE_REL_BLOCKS, _native_restore_rel_groups, undo_copy_sources,
)

class CorrelationSnapshotMixin:
    """Merge snapshot capture and restore."""

    def capture_merge_snapshot(
        self, survivor_uuid: str, absorbed_uuid: str, *, similarity: float | None = None
    ) -> dict[str, Any]:
        """Complete, versioned, checksummed snapshot of BOTH merge participants (plan Phase 4).

        The survivor is snapshotted too: an exact unmerge must reverse the survivor's merge-owned
        delta (content/summary/source/confidence/provenance/bridges), not just recreate the absorbed
        node. Raises if either node is missing -- a snapshot that cannot express the inverse must not
        be written.
        """
        from menhir.domain import merge_snapshot as ms

        survivor = self.capture_node_state(survivor_uuid)
        absorbed = self.capture_node_state(absorbed_uuid)
        missing = [u for u, s in ((survivor_uuid, survivor), (absorbed_uuid, absorbed)) if s is None]
        if missing:
            raise ms.SnapshotSchemaError(f"cannot snapshot merge: node(s) not found: {missing}")
        return ms.build_snapshot(survivor=survivor, absorbed=absorbed, similarity=similarity)

    def undo_copy_refusal(
        self, survivor_uuid: str, *, read_epoch: int, anchor_uuids: Iterable[str]
    ) -> str | None:
        """Why the merge undo write would be refused now, or None. Reads only."""
        return copy_refusal(
            self._neo4j,
            None,
            read_epoch,
            undo_copy_sources(survivor_uuid),
            key_from_uuid=survivor_uuid,
            anchor_uuids=anchor_uuids,
        )

    def restore_merge_snapshot(
        self,
        *,
        survivor_uuid: str,
        absorbed_uuid: str,
        absorbed_labels: list[str],
        absorbed_properties: dict[str, Any],
        out_rels: list[dict[str, Any]],
        in_rels: list[dict[str, Any]],
        survivor_properties: dict[str, Any],
        rebound_episodes: list[str],
        operation_id: str,
        read_epoch: int,
        anchor_uuids: Iterable[str],
        rebound_retention_sources: list[str] | None = None,
        fact_out: list[dict[str, Any]] | None = None,
        fact_in: list[dict[str, Any]] | None = None,
        mention_surface_drops: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Invert a merge in ONE atomic Cypher transaction (plan Phase 5).

        The legacy script did this in five separate statements with a skip-if-the-node-exists guard,
        so a crash midway left a bare node that every rerun then SKIPPED -- permanently half-restored.
        One statement removes that failure mode entirely: it all lands or none of it does.

        Neo4j 5.26 dynamic labels (``:$(...)``) and dynamic relationship types (``-[r:$(t)]->``) let
        this stay fully parameterized -- no string interpolation of graph identifiers, so a label or
        type from a snapshot cannot inject Cypher.

        The statement is admitted as a copy of text (ADR 0028): ``read_epoch`` is the survivor's
        erase epoch read before the snapshot, and ``anchor_uuids`` every item the snapshot
        mentions. A refused write raises ``CopyFenced`` and changes nothing.

        What it does:
          * recreate the absorbed node with its EXACT labels and typed properties;
          * recreate every incident relationship instance (both directions, with properties);
          * restore the survivor's merge-owned property delta to its pre-merge values (content and
            provenance only; the survivor's scope and TTL are left as they are, so retention only
            ever rises across a merge/unmerge cycle);
          * clear ``ttl_expires`` on the restored node (the snapshot value may be expired);
          * delete only the bridges this merge created (``bridged_from = absorbed``);
          * delete only the MENTIONS this merge rebound onto the survivor;
          * subtract each ``mention_surface_drops`` entry's surfaces from the survivor's CURRENT
            MENTIONS edge for that episode (null when none remain), never overwriting from the
            snapshot;
          * remove this absorption from the survivor's lineage SUBTRACTIVELY, so absorptions made by
            OTHER merges after this one survive;
          * move each fact edge the merge moved (``fact_out``/``fact_in``, matched by edge uuid on
            the survivor) back to the absorbed node with its CURRENT properties, so a later expiry
            or episode append survives; a fact with no survivor copy (a pre-fix merge, or deleted
            since) is recreated from the snapshot.

        Callers must have already verified that every referenced peer exists -- this query does not
        fabricate peers, and a missing one must abstain upstream, not silently drop an edge.
        """
        dialect = dialect_for(self._neo4j)
        labels, params = dialect.labels("absorbed_labels", list(absorbed_labels))
        params.update(dialect.now_params("restored_at"))
        restored_at = dialect.now("restored_at")
        restore_name_embedding = ""
        if dialect.native:
            # Falkor's Python driver decodes Vectorf32 as a list and the snapshot
            # preserves that list. Bind it separately so the map SET can't restore it
            # as a list and break cosine search. Keep other snapshot properties intact.
            name_embedding = absorbed_properties.get("name_embedding")
            if isinstance(name_embedding, list) and name_embedding and all(
                type(value) in (int, float) and isfinite(value) for value in name_embedding
            ):
                absorbed_properties = dict(absorbed_properties)
                del absorbed_properties["name_embedding"]
                params["absorbed_name_embedding"] = name_embedding
                restore_name_embedding = "a.name_embedding = vecf32($absorbed_name_embedding),\n                "
            # FalkorDB 4.22 has no dynamic relationship types (#1215): one restore block per type,
            # each type a validated literal so a snapshot value can never inject Cypher.
            groups, sums, rel_params = _native_restore_rel_groups(out_rels, in_rels)
            params.update(rel_params)
            # One CALL per validated literal type. Each body imports the whole outer row and
            # its count joins the ONE `counts` list, so the row around every CALL stays as
            # narrow as its body (see "Subquery width" in cypher_dialect.py).
            rel_blocks = ""
            for index, (pattern, param, count) in enumerate(groups):
                imported = "s, a" if index == 0 else "s, a, counts"
                rel_blocks += (
                    "            CALL {\n"
                    f"                WITH {imported}\n"
                    f"                UNWIND ${param} AS rel\n"
                    "                MATCH (peer {uuid: rel.peer_uuid})\n"
                    f"                CREATE {pattern}\n"
                    "                SET r += rel.properties\n"
                    f"                RETURN count(r) AS {count}\n"
                    "            }\n"
                )
                added = f"[{count}]" if index == 0 else f"counts + [{count}]"
                rel_blocks += f"            WITH s, a, {added} AS counts\n"
            if groups:
                aliases = ", ".join(
                    f"counts[{index}] AS {count}"
                    for index, (_pattern, _param, count) in enumerate(groups)
                )
                rel_blocks += f"            WITH s, a, {aliases}\n"
            rel_blocks += f"            WITH s, a, {sums}\n"
        else:
            rel_blocks = _DYNAMIC_RESTORE_REL_BLOCKS
        # Both forms end with the same two counts; packed, the shared blocks see (s, a, counts).
        rel_blocks += "            WITH s, a, [out_restored, in_restored] AS counts\n"
        query = (
            """
            MATCH (s:Entity {uuid: $survivor})
            CREATE (a__LABELS__)
            SET a = $absorbed_properties,
                __RESTORE_NAME_EMBEDDING__a.restored_from_merge = $survivor,
                a.restored_by_op = $operation_id,
                a.restored_at = __RESTORED_AT__,
                // The snapshot TTL may already be past, and a restored node must not be sweepable.
                a.ttl_expires = null
            WITH s, a
__REL_BLOCKS__            // Fact edges the merge moved onto the survivor go back with their current state. Every
            // survivor copy with the uuid moves (parallel duplicates included); with none, the edge
            // is recreated from the snapshot. One $fact_out/$fact_in entry per (uuid, peer).
            CALL {
                WITH s, a, counts
                UNWIND $fact_out AS rel
                MATCH (peer {uuid: rel.peer_uuid})
                OPTIONAL MATCH (s)-[cur:RELATES_TO {uuid: rel.uuid}]->(peer)
                WITH s, a, counts, peer, rel, collect(cur) AS curs
                WITH s, a, counts, peer, curs,
                     CASE WHEN size(curs) = 0 THEN [rel.properties]
                          ELSE [c IN curs | properties(c)] END AS prop_sets
                FOREACH (p IN prop_sets |
                    CREATE (a)-[r:RELATES_TO]->(peer)
                    SET r = p,
                        r.source_uuid = CASE WHEN p.source_uuid IS NULL THEN NULL ELSE a.uuid END,
                        r.source_node_uuid =
                            CASE WHEN p.source_node_uuid IS NULL THEN NULL ELSE a.uuid END
                )
                FOREACH (c IN curs | DELETE c)
                RETURN sum(size(prop_sets)) AS fact_out_restored,
                       sum(size(curs)) AS fact_out_moved_back
            }
            WITH s, a, counts + [fact_out_restored, fact_out_moved_back] AS counts
            CALL {
                WITH s, a, counts
                UNWIND $fact_in AS rel
                MATCH (peer {uuid: rel.peer_uuid})
                OPTIONAL MATCH (peer)-[cur:RELATES_TO {uuid: rel.uuid}]->(s)
                WITH s, a, counts, peer, rel, collect(cur) AS curs
                WITH s, a, counts, peer, curs,
                     CASE WHEN size(curs) = 0 THEN [rel.properties]
                          ELSE [c IN curs | properties(c)] END AS prop_sets
                FOREACH (p IN prop_sets |
                    CREATE (peer)-[r:RELATES_TO]->(a)
                    SET r = p,
                        r.target_uuid = CASE WHEN p.target_uuid IS NULL THEN NULL ELSE a.uuid END,
                        r.target_node_uuid =
                            CASE WHEN p.target_node_uuid IS NULL THEN NULL ELSE a.uuid END
                )
                FOREACH (c IN curs | DELETE c)
                RETURN sum(size(prop_sets)) AS fact_in_restored,
                       sum(size(curs)) AS fact_in_moved_back
            }
            WITH s, a, counts + [fact_in_restored, fact_in_moved_back] AS counts
            // Reverse the survivor's merge-owned delta (content/summary/source/confidence).
            SET s += $survivor_properties
            WITH s, a, counts
            CALL {
                WITH s, a, counts
                MATCH (s)-[b:RELATES_TO {bridged_from: $absorbed}]-()
                DELETE b
                RETURN count(b) AS bridges_removed
            }
            WITH s, a, counts + [bridges_removed] AS counts
            CALL {
                WITH s, a, counts
                MATCH (ep:Episodic)-[m:MENTIONS]->(s)
                WHERE ep.uuid IN $rebound_episodes
                DELETE m
                RETURN count(m) AS mentions_removed
            }
            WITH s, a, counts + [mentions_removed] AS counts
            // Subtractive: remove only the surfaces this merge added to a shared episode's edge.
            // Null (never []) when nothing remains. Known limit: a surface that this merge added and
            // that a later write or a second, still active merge also contributed is removed too,
            // because the edge records each surface once and not who contributed it.
            CALL {
                WITH s, a, counts
                UNWIND $mention_surface_drops AS d
                MATCH (ep:Episodic {uuid: d.episode_uuid})-[m:MENTIONS]->(s)
                WHERE m.surfaces IS NOT NULL
                WITH s, a, counts, m, [x IN m.surfaces WHERE NOT x IN d.surfaces] AS kept
                SET m.surfaces = CASE WHEN size(kept) = 0 THEN NULL ELSE kept END
                RETURN count(m) AS mention_surfaces_dropped
            }
            WITH s, a, counts + [mention_surfaces_dropped] AS counts
            CALL {
                WITH s, a, counts
                MATCH (source:Episodic)-[r:RETENTION_SOURCE]->(s)
                WHERE source.uuid IN $rebound_retention_sources
                  AND __RETENTION_SOURCE_TENANT__
                  AND coalesce(r.direct, false) = false
                DELETE r
                RETURN count(r) AS retention_sources_removed
            }
            WITH s, a, counts + [retention_sources_removed] AS counts
            // Subtractive lineage: drop ONLY this absorption, keeping any later ones.
            //
            // merge_audit is matched on the absorbed_uuid FIELD, not a bare-substring CONTAINS of the
            // uuid. An audit entry embeds the absorbed node's relationships, each with a peer_uuid --
            // so when two RELATED nodes are absorbed into the same survivor, one entry's JSON contains
            // the OTHER's uuid. A substring match would strip that sibling entry too, silently
            // corrupting its recoverability record. $absorbed_audit_marker is the serialized field
            // (`"absorbed_uuid": "<uuid>"`), which is unique to this absorption's own entry.
            SET s.merged_from = [x IN coalesce(s.merged_from, []) WHERE x <> $absorbed],
                s.merge_audit = [x IN coalesce(s.merge_audit, [])
                                 WHERE NOT x CONTAINS $absorbed_audit_marker]
            // counts holds: [out_restored, in_restored, fact_out_restored, fact_out_moved_back,
            // fact_in_restored, fact_in_moved_back, bridges_removed, mentions_removed,
            // mention_surfaces_dropped, retention_sources_removed].
            RETURN counts[0] AS out_restored,
                   counts[1] AS in_restored,
                   counts[6] AS bridges_removed,
                   counts[7] AS mentions_removed,
                   counts[9] AS retention_sources_removed,
                   counts[3] + counts[5] AS facts_moved_back,
                   counts[2] + counts[4] - counts[3] - counts[5] AS facts_recreated
            """
            .replace("__RETENTION_SOURCE_TENANT__", same_tenant_cypher("source", "s"))
            .replace("__LABELS__", labels)
            .replace("__RESTORED_AT__", restored_at)
            .replace("__RESTORE_NAME_EMBEDDING__", restore_name_embedding)
            .replace("__REL_BLOCKS__", rel_blocks)
        )
        statement_params = {
            **params,
            "survivor": survivor_uuid,
            "absorbed": absorbed_uuid,
            # Mirrors merge_entity's json.dumps(default separators ": ") for the top-level field.
            "absorbed_audit_marker": f'"absorbed_uuid": "{absorbed_uuid}"',
            "absorbed_labels": absorbed_labels,
            "absorbed_properties": absorbed_properties,
            "out_rels": out_rels,
            "in_rels": in_rels,
            "survivor_properties": survivor_properties,
            "rebound_episodes": rebound_episodes,
            "rebound_retention_sources": rebound_retention_sources or [],
            "fact_out": fact_out or [],
            "fact_in": fact_in or [],
            "mention_surface_drops": mention_surface_drops or [],
            "operation_id": operation_id,
        }

        rows = execute_copy_fenced(
            self._neo4j,
            None,
            read_epoch,
            undo_copy_sources(survivor_uuid),
            lambda tx: tx.execute(
                query, params=statement_params, timeout_s=SAGA_MUTATION_TIMEOUT_S
            ),
            key_from_uuid=survivor_uuid,
            anchor_uuids=anchor_uuids,
            timeout_s=SAGA_MUTATION_TIMEOUT_S,  # bounded for ownership ageing (CF-211)
        )
        if not rows:
            return {"restored": 0}
        row = dict(rows[0])
        row["restored"] = 1
        return row
