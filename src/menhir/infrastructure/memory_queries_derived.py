"""Part of MemoryQueryRepository: Derived-erasure Cypher builders for fact edges and shared entities.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

import functools
import json

from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.anchored_time_persist import PRESERVED_EDGE_ATTRIBUTES
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_receipts import receipt_clause
from menhir.infrastructure.graph_text_inventory import (
    ABSORBED_BLOCK_SEPARATOR,
    ENTITY_STRUCTURAL_PROPERTIES,
)
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


#: CF-332: the absorbed-block header written by conflict resolution, as a Cypher literal.
ABSORBED_BLOCK_SEPARATOR_CYPHER = json.dumps(ABSORBED_BLOCK_SEPARATOR)


#: #902: the uuids whose text goes from holder ``h``: the cut set, and every memory whose block in
#: ``h`` carries the text of one of them (``absorbed_via``, ``<source>><carrier>``).
def _holder_cut(dialect: CypherDialect) -> str:
    c_gt = dialect.join_text(["c", "'>'"])
    return (
        "(cut_uuids + [v IN coalesce(h.absorbed_via, []) "
        f"WHERE any(c IN cut_uuids WHERE v STARTS WITH ({c_gt})) | split(v, '>')[1]])"
    )


#: Whether ``h`` took in the text of ``u``, directly or inside another memory's block.
def _absorbed(dialect: CypherDialect) -> str:
    gt_u = dialect.join_text(["'>'", "u"])
    return (
        "(u IN coalesce(h.absorbed_from, []) "
        f"OR any(v IN coalesce(h.absorbed_via, []) WHERE v ENDS WITH ({gt_u})))"
    )


def _absorbed_block_cut(expr: str, dialect: CypherDialect) -> str:
    """Cypher: ``expr`` with every absorbed block whose source is in :func:`_holder_cut` removed
    (null stays null)."""
    sep = ABSORBED_BLOCK_SEPARATOR_CYPHER
    holder_cut = _holder_cut(dialect)
    u_paren = dialect.join_text(["u", "')'"])
    if dialect.native:
        kept = (
            f"[p IN tail(split({expr}, {sep})) "
            f"WHERE NOT coalesce(any(u IN {holder_cut} WHERE p STARTS WITH ({u_paren})), false)]"
        )
        pieces = (
            f"CASE WHEN {expr} IS NULL THEN null WHEN {expr} = '' THEN [''] "
            f"ELSE [head(split({expr}, {sep}))] + {kept} END"
        )
        return f"string.join({pieces}, {sep})"
    return (
        f"CASE WHEN {expr} IS NULL THEN null ELSE reduce(acc = head(split({expr}, {sep})), "
        f"p IN tail(split({expr}, {sep})) | CASE WHEN any(u IN {holder_cut} "
        f"WHERE p STARTS WITH ({u_paren})) THEN acc ELSE acc + {sep} + p END) END"
    )


def _has_block(expr: str, dialect: CypherDialect) -> str:
    """Cypher: whether ``expr`` holds the absorbed block of ``u``. Never true for ``h`` itself: a
    block headed by its own id is an older copy, and cutting it leaves ``h``'s own words."""
    sep_u_paren = dialect.join_text([ABSORBED_BLOCK_SEPARATOR_CYPHER, "u", "')'"])
    return (
        f"(coalesce(u <> h.uuid, true) AND "
        f"coalesce({expr}, '') CONTAINS ({sep_u_paren}))"
    )

#: Keys a shared entity keeps through a derived erasure on FalkorDB (CF-330): the structural keys,
#: the summary (blanked, then re-derived) and the rederive state. The Neo4j form keeps any key
#: starting with ``rederive_``; FalkorDB has no dynamic key access, so these are the ones written.
_ENTITY_SCRUB_KEEP_KEYS = ENTITY_STRUCTURAL_PROPERTIES | {
    "summary",
    "rederive_pending",
    "rederive_reason",
    "rederive_flagged_at",
    "rederive_pending_key",
    "rederive_from_sources",
    "rederive_flagged_uuids",
    "rederive_requeued",
    "rederive_attempts_exhausted",
}

#: The neo4j-side keep set (``__ENTITY_KEEP_ONLY__``): structural keys and the summary, plus any key
#: starting with ``rederive_``. FalkorDB lists the ``rederive_*`` keys it knows instead.
_ENTITY_KEEP_KEYS = ENTITY_STRUCTURAL_PROPERTIES | {"summary"}
_ENTITY_REDERIVE_PREFIX = "rederive_"
_ENTITY_REDERIVE_KEYS = frozenset(
    k for k in _ENTITY_SCRUB_KEEP_KEYS if k.startswith(_ENTITY_REDERIVE_PREFIX)
)

class DerivedErasureMixin(MemoryQueryBase):
    """Derived-erasure Cypher builders for fact edges and shared entities."""

    # CF-332: conflict resolution appended an erased memory's content to a kept entity, as a block
    # headed by the marker below. Cut those blocks out (the holder keeps its own text), blank the
    # summary that may restate them and flag the holder. Legacy holders have no absorbed_from, so
    # the marker text is the fallback selector. A block is a copy of its source entity's text, so
    # it goes whenever that text goes: the erase targets, and in the cascade also every entity it
    # deleted or scrubbed (__CUT_SET__). Shared by the cascade and the target-absent path.
    # #902: a holder whose content was rewritten over the block goes back to its own full text,
    # without the blocks; with no such text to go back to, it is blanked. Going back also drops what
    # was merged in since, so its links go too: a later erase must not blank the text over them.
    # Text that reached the holder inside another memory's block takes that block with it
    # (__HOLDER_CUT__).
    @staticmethod
    def _render_erasure(template: str, dialect: CypherDialect) -> str:
        """Fill the engine-specific slots of a derived-erasure template (#1220)."""
        sep = ABSORBED_BLOCK_SEPARATOR_CYPHER
        c_gt = dialect.join_text(["c", "'>'"])
        sep_u_paren = dialect.join_text([sep, "u", "')'"])
        holder_cut = _holder_cut(dialect)
        absorbed = _absorbed(dialect)
        in_content = _has_block("h.content", dialect)
        in_original = _has_block("h.original_content", dialect)
        content_restates = f"({absorbed} OR {in_original}) AND NOT {in_content}"
        original_restorable = (
            "((h.freshness = 'COMPRESSED' OR h IN restating) "
            "AND h.compressed_summary_sha256 IS NOT NULL "
            f"AND all(u IN {holder_cut} WHERE u IS NULL "
            f"OR NOT ({absorbed} OR {in_content}) OR {in_original})) "
            "OR (h IN restating AND h.original_content IS NOT NULL "
            "AND coalesce(h.freshness, 'ACTIVE') = 'ACTIVE' AND h.compressed_summary_sha256 IS NULL "
            "AND coalesce(toInteger(h.rehydration_count), 0) = 0)"
        )
        return (
            template.replace("__NOW__", dialect.now("erasure_now"))
            .replace("__EID_X__", dialect.element_id("x"))
            .replace(
                "__EDGE_TIME_REMOVE__", dialect.remove_keys("x", PRESERVED_EDGE_ATTRIBUTES)
            )
            .replace(
                "__ENTITY_KEEP_ONLY__",
                dialect.keep_only_keys(
                    "e",
                    _ENTITY_KEEP_KEYS,
                    prefix=_ENTITY_REDERIVE_PREFIX,
                    prefixed=_ENTITY_REDERIVE_KEYS,
                ),
            )
            .replace("__C_GT__", c_gt)
            .replace("__SEP_U_PAREN__", sep_u_paren)
            .replace("__HOLDER_CUT__", holder_cut)
            .replace("__RESTATES__", content_restates)
            .replace("__IN_ORIGINAL__", in_original)
            .replace("__IN_CONTENT__", in_content)
            .replace("__RESTORABLE__", original_restorable)
            .replace("__CUT__(h.content)", _absorbed_block_cut("h.content", dialect))
            .replace(
                "__CUT__(h.original_content)",
                _absorbed_block_cut("h.original_content", dialect),
            )
            .replace("__REPAIR_KEY_H__", dialect.join_text(["$node_uuid", r"'\u001f'", "h.uuid"]))
            .replace(
                "__REPAIR_KEY_X__",
                dialect.join_text([
                    "$node_uuid", r"'\u001f'", f"coalesce(x.uuid, {dialect.element_id('x')})"
                ]),
            )
            .replace("__REPAIR_KEY_E__", dialect.join_text(["$node_uuid", r"'\u001f'", "e.uuid"]))
        )

    @classmethod
    @functools.cache
    def _holder_scrub_fragment(cls, dialect: CypherDialect) -> str:
        """Holder scrub text for one engine (CF-332)."""
        return cls._render_erasure((
        """
        WITH __CARRY__ __CUT_SET__ AS cut_uuids
        OPTIONAL MATCH (h:Entity)
        WHERE NOT h.uuid IN $erased_uuids AND NOT h.uuid IN __DELETED__
          AND (any(u IN coalesce(h.absorbed_from, []) WHERE u IN cut_uuids)
               OR any(v IN coalesce(h.absorbed_via, [])
                      WHERE any(c IN cut_uuids WHERE v STARTS WITH (__C_GT__)))
               OR any(u IN cut_uuids
                      WHERE coalesce(h.content, '') CONTAINS (__SEP_U_PAREN__)
                         OR coalesce(h.original_content, '') CONTAINS (__SEP_U_PAREN__)))
          __HOLDER_NS_FILTER__
        WITH __CARRY__ cut_uuids,
             [x IN collect(DISTINCT h) WHERE x IS NOT NULL] AS holders
        WITH __CARRY__ cut_uuids, holders,
             [h IN holders WHERE any(u IN __HOLDER_CUT__ WHERE __RESTATES__)] AS restating,
             [h IN holders WHERE any(u IN __HOLDER_CUT__ WHERE __RESTATES__
                                     AND NOT __IN_ORIGINAL__)] AS restating_original
        WITH __CARRY__ cut_uuids, holders, restating, restating_original,
             [h IN holders WHERE __RESTORABLE__] AS restored
        FOREACH (h IN [x IN restating WHERE NOT x IN restored] | SET h.content = null)
        FOREACH (h IN [x IN restating_original WHERE NOT x IN restored] |
            SET h.original_content = null)
        FOREACH (h IN restored |
            SET h.absorbed_from = [u IN coalesce(h.absorbed_from, [])
                                   WHERE __IN_ORIGINAL__ OR NOT __IN_CONTENT__],
                h.absorbed_via = [w IN coalesce(h.absorbed_via, [])
                                  WHERE any(u IN [split(w, '>')[1]]
                                            WHERE __IN_ORIGINAL__ OR NOT __IN_CONTENT__)]
        )
        FOREACH (h IN restored |
            SET h.content = h.original_content, h.freshness = 'ACTIVE'
            REMOVE h.compressed_summary_sha256
        )
        FOREACH (h IN holders |
            SET h.content = __CUT__(h.content),
                h.original_content = __CUT__(h.original_content),
                h.summary = '',
                h.absorbed_from = [u IN coalesce(h.absorbed_from, [])
                                   WHERE NOT u IN __HOLDER_CUT__],
                h.rederive_pending = true,
                h.rederive_reason = 'source_erased',
                h.rederive_flagged_at = __NOW__
            REMOVE h.content_embedding
        )
        FOREACH (h IN holders |
            SET h.absorbed_via = [w IN coalesce(h.absorbed_via, [])
                                  WHERE NOT split(w, '>')[0] IN cut_uuids
                                    AND NOT split(w, '>')[1] IN __HOLDER_CUT__]
        )
        // No text left: links to it would make a later erase blank text merged in afterwards.
        FOREACH (h IN holders |
            SET h.absorbed_from = CASE WHEN __NO_TEXT__ THEN [] ELSE h.absorbed_from END,
                h.absorbed_via = CASE WHEN __NO_TEXT__ THEN [] ELSE h.absorbed_via END
        )
        FOREACH (h IN holders |
            MERGE (rr:DerivedRederiveRepair {repair_key: __REPAIR_KEY_H__})
            ON CREATE SET rr.item_uuid = h.uuid,
                          rr.item_kind = 'entity',
                          rr.namespace = CASE
                              WHEN trim(toString(coalesce(h.namespace, h.group_id, ''))) = ''
                              THEN 'default'
                              ELSE trim(toString(coalesce(h.namespace, h.group_id)))
                          END,
                          rr.status = 'pending',
                          rr.created_at = __NOW__
            ON MATCH SET rr.attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.attempts ELSE 0 END,
                         rr.embed_attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.embed_attempts ELSE 0 END,
                         rr.last_error = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_error ELSE null END,
                         rr.last_attempt_at = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_attempt_at ELSE null END,
                         rr.status = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.status ELSE 'pending' END
        )
        """
    ).replace(
        "__NO_TEXT__", "coalesce(h.content, '') = '' AND coalesce(h.original_content, '') = ''"
    ).replace(
        "__ABSORB_SEP__", ABSORBED_BLOCK_SEPARATOR_CYPHER
    ), dialect)

    #: The live target's own fact edges, about to go with it (#895).
    _LIVE_TARGET_EDGES = (
        """OPTIONAL MATCH (:Entity {uuid: $node_uuid})-[inc:RELATES_TO]-()
        WITH hit_edges, [x IN collect(DISTINCT inc) WHERE x IS NOT NULL] AS node_edges"""
    )
    #: Target gone: nothing here deletes the node, so a node re-created under the same uuid after
    #: the existence check must keep its edges.
    _ABSENT_TARGET_EDGES = "WITH hit_edges, [] AS node_edges"

    # Derived-fact cleanup (#423). Fact edges first: strip erased episodes, delete emptied edges,
    # flag survivors. The entity step reads the stripped edges, so this must run before it.
    @classmethod
    @functools.cache
    def _derived_edge_body(cls, dialect: CypherDialect) -> str:
        """The fact-edge cleanup statement body for one engine (#423)."""
        return cls._render_erasure((
        """
        OPTIONAL MATCH (:Entity)-[fe:RELATES_TO]->(:Entity)
        WHERE fe.fact IS NOT NULL
          AND any(u IN coalesce(fe.episodes, []) WHERE u IN $erased_uuids)
          __EDGE_NS_FILTER__
        WITH [x IN collect(DISTINCT fe) WHERE x IS NOT NULL] AS hit_edges
        // #895: an Entity's own RELATES_TO edges are dropped by its DETACH DELETE in this
        // statement whatever their fact, episodes or namespace say. Count them as deleted and
        // never scrub or flag an edge about to vanish.
        __TARGET_EDGES__
        WITH hit_edges, node_edges,
             [x IN node_edges | coalesce(x.uuid, __EID_X__)] AS node_edge_uuids
        WITH node_edges, node_edge_uuids,
             [x IN hit_edges
              WHERE NOT coalesce(x.uuid, __EID_X__) IN node_edge_uuids
                AND size([u IN coalesce(x.episodes, []) WHERE NOT u IN $erased_uuids]) = 0
             ] AS dead_hit_edges,
             [x IN hit_edges
              WHERE NOT coalesce(x.uuid, __EID_X__) IN node_edge_uuids
                AND size([u IN coalesce(x.episodes, []) WHERE NOT u IN $erased_uuids]) > 0
             ] AS live_edges
        // A target edge without a uuid is dropped but not recorded: the ids go into the erase
        // receipt, and an engine id must never be stored.
        WITH dead_hit_edges + node_edges AS dead_edges, live_edges,
             [x IN dead_hit_edges | coalesce(x.uuid, __EID_X__)]
             + [x IN node_edges WHERE x.uuid IS NOT NULL | x.uuid] AS edges_deleted_uuids,
             [x IN live_edges | coalesce(x.uuid, __EID_X__)] AS edges_flagged_uuids
        // Owner ruling 2026-11-09: scrub at erase. The text may restate the erased episode; the
        // rederive job rebuilds it from the remaining sources ('' keeps Graphiti's str field valid).
        FOREACH (x IN live_edges |
            SET x.episodes = [u IN coalesce(x.episodes, []) WHERE NOT u IN $erased_uuids],
                x.fact = '',
                x.fact_embedding = null,
                x.rederive_pending = true,
                x.rederive_reason = 'source_erased',
                x.rederive_flagged_at = __NOW__
        )
        // CF-330: time_expression quotes the memory; the rest of the anchored-time contract was
        // resolved from the scrubbed fact, so it goes with it.
        FOREACH (x IN live_edges |
            __EDGE_TIME_REMOVE__
        )
        FOREACH (x IN live_edges |
            MERGE (rr:DerivedRederiveRepair {
                repair_key: __REPAIR_KEY_X__
            })
            ON CREATE SET rr.item_uuid = coalesce(x.uuid, __EID_X__),
                          rr.item_kind = 'fact',
                          rr.namespace = CASE
                              WHEN trim(toString(coalesce(x.namespace, x.group_id, ''))) = ''
                              THEN 'default'
                              ELSE trim(toString(coalesce(x.namespace, x.group_id)))
                          END,
                          rr.status = 'pending',
                          rr.created_at = __NOW__
            ON MATCH SET rr.attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.attempts ELSE 0 END,
                         rr.embed_attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.embed_attempts ELSE 0 END,
                         rr.last_error = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_error ELSE null END,
                         rr.last_attempt_at = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_attempt_at ELSE null END,
                         rr.status = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.status ELSE 'pending' END
        )
        FOREACH (x IN dead_edges | DELETE x)
        // CF-331: a conflict record copies its kept and cause facts. It goes when either edge
        // was deleted or scrubbed, when an erased episode caused it (the cause edge may never
        // have persisted), or when one of its endpoint entities is erased (#895).
        // The brackets are required: FalkorDB reads `x IN a + b` as `(x IN a) + b`, always true.
        WITH edges_deleted_uuids, edges_flagged_uuids
        OPTIONAL MATCH (c:EdgeInvalidationConflict)
        WHERE (c.kept_edge_uuid IN (edges_deleted_uuids + edges_flagged_uuids)
               OR c.cause_edge_uuid IN (edges_deleted_uuids + edges_flagged_uuids)
               OR any(u IN coalesce(c.cause_episode_uuids, []) WHERE u IN $erased_uuids)
               OR any(u IN coalesce(c.endpoint_uuids, []) WHERE u IN $erased_uuids))
          __CONFLICT_NS_FILTER__
        WITH edges_deleted_uuids, edges_flagged_uuids,
             [x IN collect(DISTINCT c) WHERE x IS NOT NULL] AS conflicts
        FOREACH (x IN conflicts | DETACH DELETE x)
        // E2c: a surviving ended fact must not keep naming an erased episode or a deleted edge.
        WITH edges_deleted_uuids, edges_flagged_uuids, conflicts
        OPTIONAL MATCH (:Entity)-[en:RELATES_TO]->(:Entity)
        WHERE (en.ended_by_episode IN $erased_uuids OR en.ended_by_edge IN edges_deleted_uuids)
          __ENDED_BY_NS_FILTER__
        WITH edges_deleted_uuids, edges_flagged_uuids, conflicts,
             [x IN collect(DISTINCT en) WHERE x IS NOT NULL] AS ended_by_edges
        FOREACH (x IN ended_by_edges |
            REMOVE x.ended_by_reason, x.ended_by_episode, x.ended_by_edge
        )
        RETURN edges_deleted_uuids, edges_flagged_uuids, size(conflicts) AS conflicts_deleted
        """
    ), dialect)
    _DERIVED_EDGE_NS_FILTER = (
        """AND (CASE
                  WHEN trim(toString(coalesce(fe.namespace, fe.group_id, ''))) = ''
                  THEN 'default'
                  ELSE trim(toString(coalesce(fe.namespace, fe.group_id)))
              END = $namespace_key)"""
    )
    _DERIVED_CONFLICT_NS_FILTER = _DERIVED_EDGE_NS_FILTER.replace(
        "coalesce(fe.namespace, fe.group_id", "coalesce(c.group_id"
    )
    _DERIVED_ENDED_BY_NS_FILTER = _DERIVED_EDGE_NS_FILTER.replace("fe.", "en.")

    @classmethod
    @functools.cache
    def _derived_edge_scoped_body(cls, dialect: CypherDialect) -> str:
        return (
            cls._derived_edge_body(dialect)
            .replace("__EDGE_NS_FILTER__", cls._DERIVED_EDGE_NS_FILTER)
            .replace("__CONFLICT_NS_FILTER__", cls._DERIVED_CONFLICT_NS_FILTER)
            .replace("__ENDED_BY_NS_FILTER__", cls._DERIVED_ENDED_BY_NS_FILTER)
        )

    @classmethod
    @functools.cache
    def _derived_edge_call(cls, dialect: CypherDialect) -> str:
        body = cls._derived_edge_scoped_body(dialect).replace(
            "__TARGET_EDGES__", cls._LIVE_TARGET_EDGES
        )
        return "\n            CALL {" + body + "}\n"

    # Target gone: its fact edges and its absorbed blocks (CF-332) can still carry the text. One
    # statement, so the holder scrub commits with the edge scrub.
    _DERIVED_EDGE_RETURN = (
        "RETURN edges_deleted_uuids, edges_flagged_uuids, size(conflicts) AS conflicts_deleted"
    )

    @classmethod
    @functools.cache
    def _absent_holder_tail(cls, dialect: CypherDialect) -> str:
        return (
            "WITH edges_deleted_uuids, edges_flagged_uuids, size(conflicts) AS conflicts_deleted"
            + cls._holder_scrub_fragment(dialect).replace("__DELETED__", "[]").replace(
                "__CARRY__", "edges_deleted_uuids, edges_flagged_uuids, conflicts_deleted,"
            ).replace("__CUT_SET__", "$erased_uuids")
            + receipt_clause("edges_deleted_uuids", "edges_flagged_uuids + [h IN holders | h.uuid]")
            + "RETURN edges_deleted_uuids, edges_flagged_uuids, conflicts_deleted,\n"
            "               [h IN holders | h.uuid] AS holders_flagged_uuids\n"
        )

    @classmethod
    @functools.cache
    def _derived_edge_only_statement(cls, dialect: CypherDialect) -> str:
        """Target gone: the edge cleanup plus the holder scrub, unscoped."""
        return cls._derived_edge_body(dialect).replace("__EDGE_NS_FILTER__", "").replace(
            "__CONFLICT_NS_FILTER__", ""
        ).replace("__ENDED_BY_NS_FILTER__", "").replace(
            "__TARGET_EDGES__", cls._ABSENT_TARGET_EDGES
        ).replace(
            cls._DERIVED_EDGE_RETURN,
            cls._absent_holder_tail(dialect).replace("__HOLDER_NS_FILTER__", ""),
        )

    @classmethod
    @functools.cache
    def _derived_edge_only_scoped_statement(cls, dialect: CypherDialect) -> str:
        """Target gone, caller scoped: only edges and holders in the caller's namespace (F4)."""
        return cls._derived_edge_scoped_body(dialect).replace(
            "__TARGET_EDGES__", cls._ABSENT_TARGET_EDGES
        ).replace(
            cls._DERIVED_EDGE_RETURN,
            cls._absent_holder_tail(dialect).replace(
                "__HOLDER_NS_FILTER__", cls._DERIVED_EDGE_NS_FILTER.replace("fe.", "h.")
            ),
        )

    # Target gone, raw captures left behind (#895): no node is scanned for candidates, so the
    # entity statement runs from an empty typed node list. A bare [] carries no node type for the
    # DETACH DELETE below, hence the `(nobody:Entity)` match that can never succeed.
    _ABSENT_RAW_CAPTURE_PRELUDE = """
        OPTIONAL MATCH (nobody:Entity) WHERE nobody.uuid IS NULL AND nobody.uuid IS NOT NULL
        WITH collect(nobody) AS doomed
        WITH 0 AS unknown_n, doomed, doomed AS shared
        WITH unknown_n, doomed, shared,
             [e IN doomed | e.uuid] AS entities_deleted_uuids,
             [e IN shared | e.uuid] AS entities_flagged_uuids
        """
    #: The existence check and this statement are separate transactions: a node re-created under
    #: an erased uuid must never be matched as a raw capture to delete.
    _ABSENT_RAW_CAPTURE_NS_FILTER = "AND (rc.uuid IS NULL OR NOT rc.uuid IN $erased_uuids)"
    _DERIVED_ENTITY_RETURN_ANCHOR = "RETURN unknown_n AS derived_unknown_provenance"

    @classmethod
    def _absent_raw_capture_form(cls, dialect: CypherDialect, *, scoped: bool) -> str:
        """The target-absent raw-capture statement; ``scoped`` adds the caller's silo filters."""
        rc_filter = cls._ABSENT_RAW_CAPTURE_NS_FILTER
        holder_filter = conflict_filter = ended_by_filter = ""
        if scoped:
            rc_filter += " " + cls._DERIVED_ENTITY_NS_FILTER.replace("e.", "rc.")
            holder_filter = cls._DERIVED_ENTITY_NS_FILTER.replace("e.", "h.")
            conflict_filter = cls._DERIVED_CONFLICT_NS_FILTER
            ended_by_filter = cls._DERIVED_ENDED_BY_NS_FILTER
        body = cls._ABSENT_RAW_CAPTURE_PRELUDE + cls._derived_entity_write(dialect).replace(
            "__RC_NS_FILTER__", rc_filter
        ).replace("__HOLDER_NS_FILTER__", holder_filter).replace(
            "__CONFLICT_NS_FILTER__", conflict_filter
        ).replace("__ENDED_BY_NS_FILTER__", ended_by_filter)
        anchor = cls._DERIVED_ENTITY_RETURN_ANCHOR
        assert body.count(anchor) == 1, "the entity RETURN anchor must occur exactly once"
        # Brackets are required: FalkorDB reads `x IN a + b` as `(x IN a) + b`, always true.
        flagged = (
            "[u IN (entities_flagged_uuids"
            " + [h IN holders WHERE NOT h.uuid IN entities_flagged_uuids | h.uuid])"
            " WHERE u IS NOT NULL]"
        )
        receipt = receipt_clause(
            "[u IN (entities_deleted_uuids + dropped_edge_uuids) WHERE u IS NOT NULL]", flagged
        )
        return body.replace(anchor, receipt + anchor)

    @classmethod
    @functools.cache
    def _derived_raw_capture_only_statement(cls, dialect: CypherDialect) -> str:
        """Target gone: the raw captures left behind and their dropped records, unscoped."""
        return cls._absent_raw_capture_form(dialect, scoped=False)

    @classmethod
    @functools.cache
    def _derived_raw_capture_only_scoped_statement(cls, dialect: CypherDialect) -> str:
        """Target gone, caller scoped: only raw captures and records in the caller's namespace."""
        return cls._absent_raw_capture_form(dialect, scoped=True)

    # Entities reached from the target episode; views/artifacts/structure/TEMPORAL are skipped.
    _DERIVED_ENTITY_CANDIDATES = (
        """
        OPTIONAL MATCH (:Episodic {uuid: $node_uuid})-[:MENTIONS|RETENTION_SOURCE]->(e:Entity)
        WHERE NOT (coalesce(e.is_view, false)
                   OR coalesce(e.is_quantstate, false)
                   OR e.view_kind IS NOT NULL)
          AND NOT coalesce(e.is_artifact, false)
          AND coalesce(e.type, '') <> 'TEMPORAL'
          AND ("""
        + non_structural_memory_cypher("e")
        + """)
          AND NOT e.uuid IN $erased_uuids
          __ENTITY_NS_FILTER__
        WITH collect(DISTINCT e) AS cands
        """
    )
    _DERIVED_ENTITY_MATCH = _DERIVED_ENTITY_CANDIDATES + """
        WITH cands,
             [e IN cands WHERE EXISTS {
                 MATCH (e)-[r:RELATES_TO]-(:Entity)
                 WHERE r.fact IS NOT NULL AND size(coalesce(r.episodes, [])) = 0
             }] AS unknown
        WITH [e IN cands WHERE NOT e IN unknown] AS rest, size(unknown) AS unknown_n,
             [e IN unknown | e.uuid] AS unknown_uuids
        WITH rest, unknown_n, unknown_uuids,
             [e IN rest
              WHERE NOT EXISTS {
                      MATCH (o:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
                      WHERE NOT o.uuid IN $erased_uuids
                  }
                AND NOT EXISTS {
                      MATCH (e)-[r:RELATES_TO]-(:Entity)
                      WHERE r.fact IS NOT NULL AND size(coalesce(r.episodes, [])) > 0
                  }
                // Only entities the erasure fenced at PREPARE; the rest are flagged, not deleted.
                AND ($deletable_entity_uuids IS NULL OR e.uuid IN $deletable_entity_uuids)
                // #883: an anchored self entity is never deleted, only flagged and scrubbed.
                AND NOT coalesce(e.is_self, false)
             ] AS doomed
        WITH unknown_n, unknown_uuids, doomed, [e IN rest WHERE NOT e IN doomed] AS shared
        WITH unknown_n, unknown_uuids, doomed, shared,
             [e IN doomed | e.uuid] AS entities_deleted_uuids,
             [e IN shared | e.uuid] AS entities_flagged_uuids
    """
    # Match each candidate in its own row. Falkor 4.22 can report a candidate as shared
    # when the relationship pattern is nested inside a list filter over all candidates.
    _NATIVE_DERIVED_ENTITY_MATCH = _DERIVED_ENTITY_CANDIDATES + """
        UNWIND CASE WHEN size(cands) = 0 THEN [null] ELSE cands END AS e
        OPTIONAL MATCH (e)-[r:RELATES_TO]-(:Entity)
        WHERE r.fact IS NOT NULL
        WITH e,
             max(CASE WHEN r IS NOT NULL AND size(coalesce(r.episodes, [])) = 0
                      THEN 1 ELSE 0 END) AS unknown,
             max(CASE WHEN size(coalesce(r.episodes, [])) > 0 THEN 1 ELSE 0 END) AS has_fact
        OPTIONAL MATCH (o:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
        WHERE NOT (o.uuid IN $erased_uuids)
        WITH e, unknown, has_fact, count(o) AS source_count
        WITH e, unknown,
             (has_fact = 0 AND source_count = 0
              AND ($deletable_entity_uuids IS NULL OR e.uuid IN $deletable_entity_uuids)
              // #883: an anchored self entity is never deleted, only flagged and scrubbed.
              AND NOT coalesce(e.is_self, false)) AS removable
        WITH sum(unknown) AS unknown_n,
             collect(CASE WHEN unknown = 0 AND removable THEN e END) AS doomed,
             collect(CASE WHEN unknown = 0 AND NOT removable THEN e END) AS shared
        WITH unknown_n, doomed, shared,
             [e IN doomed | e.uuid] AS entities_deleted_uuids,
             [e IN shared | e.uuid] AS entities_flagged_uuids
    """
    _DERIVED_ENTITY_NS_FILTER = (
        """AND (CASE
                  WHEN trim(toString(coalesce(e.namespace, e.group_id, ''))) = ''
                  THEN 'default'
                  ELSE trim(toString(coalesce(e.namespace, e.group_id)))
              END = $namespace_key)"""
    )
    @classmethod
    @functools.cache
    def _derived_entity_write(cls, dialect: CypherDialect) -> str:
        """The shared-entity scrub and doomed-entity delete for one engine (#423)."""
        return cls._render_erasure((
        """
        // Scrub at erase (owner ruling 2026-11-09): summary/content may restate the erased episode.
        FOREACH (e IN shared |
            SET e.summary = '',
                e.content = null,
                e.absorbed_from = null,
                e.absorbed_via = null,
                e.rederive_pending = true,
                e.rederive_reason = 'source_erased',
                e.rederive_flagged_at = __NOW__
        )
        // CF-330: every non-structural key is text (graph_text_inventory), e.g. original_content
        // and Graphiti custom attributes. Rederive restores only the summary (v2 S1.3).
        FOREACH (e IN shared |
            __ENTITY_KEEP_ONLY__
        )
        FOREACH (e IN shared |
            MERGE (rr:DerivedRederiveRepair {repair_key: __REPAIR_KEY_E__})
            ON CREATE SET rr.item_uuid = e.uuid,
                          rr.item_kind = 'entity',
                          rr.namespace = $namespace_key,
                          rr.status = 'pending',
                          rr.created_at = __NOW__
            ON MATCH SET rr.attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.attempts ELSE 0 END,
                         rr.embed_attempts = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.embed_attempts ELSE 0 END,
                         rr.last_error = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_error ELSE null END,
                         rr.last_attempt_at = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.last_attempt_at ELSE null END,
                         rr.status = CASE WHEN rr.status IN ['pending', 'embed_pending'] THEN rr.status ELSE 'pending' END
        )
        // CF-327: a raw capture is the erased episode's full text; delete it even when its
        // MENTIONS link is missing (legacy two-statement writer). Resolved before any delete so
        // its dropped fact edges are cleaned up with the doomed entities' (#895).
        WITH unknown_n, doomed, entities_deleted_uuids, entities_flagged_uuids
        OPTIONAL MATCH (rc:Entity)
        WHERE rc.raw_capture_for IN $erased_uuids AND NOT rc.uuid IN entities_deleted_uuids
          __RC_NS_FILTER__
        WITH unknown_n, doomed, entities_deleted_uuids, entities_flagged_uuids,
             [x IN collect(DISTINCT rc) WHERE x IS NOT NULL] AS rcs
        WITH unknown_n, doomed, rcs,
             entities_deleted_uuids + [x IN rcs | x.uuid] AS entities_deleted_uuids,
             [u IN entities_flagged_uuids WHERE NOT u IN [x IN rcs | x.uuid]]
                 AS entities_flagged_uuids
        // #895: every RELATES_TO edge incident to a deleted entity or raw capture is dropped by
        // its DETACH DELETE (null fact, unknown episodes and any namespace included). Collect
        // those edges before the nodes go, so records naming an edge or an endpoint entity can
        // be removed.
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids,
             doomed + rcs AS gone
        UNWIND CASE WHEN size(gone) = 0 THEN [null] ELSE gone END AS d
        OPTIONAL MATCH (d)-[inc:RELATES_TO]-()
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, gone,
             collect(DISTINCT inc) AS incident_edges
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids,
             [x IN incident_edges WHERE x.uuid IS NOT NULL | x.uuid] AS dropped_edge_uuids,
             gone
        FOREACH (x IN gone | DETACH DELETE x)
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, dropped_edge_uuids
        OPTIONAL MATCH (c:EdgeInvalidationConflict)
        WHERE (c.kept_edge_uuid IN dropped_edge_uuids
               OR c.cause_edge_uuid IN dropped_edge_uuids
               OR any(u IN coalesce(c.endpoint_uuids, []) WHERE u IN entities_deleted_uuids))
          __CONFLICT_NS_FILTER__
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, dropped_edge_uuids,
             [x IN collect(DISTINCT c) WHERE x IS NOT NULL] AS dropped_conflicts
        FOREACH (x IN dropped_conflicts | DETACH DELETE x)
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, dropped_edge_uuids,
             size(dropped_conflicts) AS dropped_conflicts_deleted
        OPTIONAL MATCH (:Entity)-[en:RELATES_TO]->(:Entity)
        WHERE (en.ended_by_episode IN $erased_uuids OR en.ended_by_edge IN dropped_edge_uuids)
          __ENDED_BY_NS_FILTER__
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, dropped_edge_uuids,
             dropped_conflicts_deleted,
             [x IN collect(DISTINCT en) WHERE x IS NOT NULL] AS ended_by_edges
        FOREACH (x IN ended_by_edges |
            REMOVE x.ended_by_reason, x.ended_by_episode, x.ended_by_edge
        )
        WITH unknown_n, entities_deleted_uuids, entities_flagged_uuids, dropped_edge_uuids,
             dropped_conflicts_deleted
        __HOLDER_SCRUB__
        RETURN unknown_n AS derived_unknown_provenance, entities_deleted_uuids,
               entities_flagged_uuids
               + [h IN holders WHERE NOT h.uuid IN entities_flagged_uuids | h.uuid]
               AS entities_flagged_uuids,
               dropped_edge_uuids, dropped_conflicts_deleted
        """
    ).replace(
        "__HOLDER_SCRUB__",
        cls._holder_scrub_fragment(dialect).replace("__DELETED__", "entities_deleted_uuids").replace(
            "__CARRY__", "unknown_n, entities_deleted_uuids, entities_flagged_uuids,"
            " dropped_edge_uuids, dropped_conflicts_deleted,"
        ).replace(
            # toStringOrNull types the list as strings; Cypher's checker rejects `'...' + u`
            # over the cascade's computed lists otherwise.
            "__CUT_SET__",
            "[x IN $erased_uuids + entities_deleted_uuids + entities_flagged_uuids"
            " | " + dialect.to_string_or_null("x") + "]",
        ),
    ), dialect)

    @classmethod
    @functools.cache
    def _scoped_derived_entity_write(cls, dialect: CypherDialect) -> str:
        return (
            cls._derived_entity_write(dialect)
            .replace("__HOLDER_NS_FILTER__", cls._DERIVED_ENTITY_NS_FILTER.replace("e.", "h."))
            .replace("__RC_NS_FILTER__", cls._DERIVED_ENTITY_NS_FILTER.replace("e.", "rc."))
            .replace("__CONFLICT_NS_FILTER__", cls._DERIVED_CONFLICT_NS_FILTER)
            .replace("__ENDED_BY_NS_FILTER__", cls._DERIVED_ENDED_BY_NS_FILTER)
        )

    @classmethod
    @functools.cache
    def _derived_entity_call(cls, dialect: CypherDialect) -> str:
        """The entity cleanup CALL block; FalkorDB matches each candidate in its own row."""
        match = cls._NATIVE_DERIVED_ENTITY_MATCH if dialect.native else cls._DERIVED_ENTITY_MATCH
        return (
            "\n            CALL {"
            + match.replace("__ENTITY_NS_FILTER__", cls._DERIVED_ENTITY_NS_FILTER)
            + cls._scoped_derived_entity_write(dialect)
            + "}\n"
        )

    # Re-derive repair (#423 follow-up): rewrite or delete items flagged `rederive_pending` by an
    # erasure. Text-bearing values are only ever passed as parameters; nothing here logs them.
    _REDERIVE_CLEAR = (
        "{v}.rederive_pending = null, {v}.rederive_reason = null, {v}.rederive_flagged_at = null"
    )

    @staticmethod
    def _rederive_edge_match(dialect: CypherDialect) -> str:
        return (
            "MATCH ()-[r:RELATES_TO]->() "
            "WHERE (r.uuid = $item_uuid OR "
            f"(r.uuid IS NULL AND {dialect.element_id('r')} = $item_uuid))"
        )

#: Erasure's derived-data classification, public for the in-place re-extraction detach (#469,
#: ``namespace_rebuild_erase``): it must classify a removed episode's edges and entities exactly as
#: erasure does, so it uses these rather than copies.
DERIVED_ENTITY_MATCH_SCOPED = DerivedErasureMixin._DERIVED_ENTITY_MATCH.replace(
    "__ENTITY_NS_FILTER__", DerivedErasureMixin._DERIVED_ENTITY_NS_FILTER
)
DERIVED_EDGE_NS_FILTER = DerivedErasureMixin._DERIVED_EDGE_NS_FILTER
DERIVED_CONFLICT_NS_FILTER = DerivedErasureMixin._DERIVED_CONFLICT_NS_FILTER
