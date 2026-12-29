"""Entity split: its reads, and the split and undo statements.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.domain import merge_eligibility as me
from menhir.domain.entity_split import (
    NEW_ABSENT,
    NEW_FOREIGN,
    NEW_FROM_THIS_SPLIT,
    AssertionGrounding,
    SplitState,
    has_split_audit_entry,
)
from menhir.domain.namespace import tenant_scope_params
from menhir.domain.retention import same_tenant_cypher
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.live_visibility_cypher import (
    live_mentions_match,
    live_mentions_where,
    visible_entity_match,
)
from menhir.infrastructure.saga_timeout import SAGA_MUTATION_TIMEOUT_S

#: (Anchor Episodic, its resolved Graphiti episode) pairs that mention O, for one grounding.
#: The branch starts from the grounded uuid or the grounded turn; it never scans every Episodic.
_SPLIT_GROUNDINGS = """
UNWIND $groundings AS g
MATCH (o:Entity {uuid: $uuid})
OPTIONAL MATCH (start:Episodic {uuid: g})
OPTIONAL MATCH (turn:TurnEvidence {turn_id: g})<-[:ADMITTED_ON]-(admitted:Episodic)
WITH o, g, collect(DISTINCT start) + collect(DISTINCT admitted) AS anchors
UNWIND anchors AS anchor
OPTIONAL MATCH (resolved:Episodic {uuid: anchor.resolved_episode_uuid})
WITH o, g, collect(DISTINCT anchor) + collect(DISTINCT resolved) AS all_anchors
UNWIND all_anchors AS e
MATCH (e)-[:MENTIONS]->(o)
RETURN DISTINCT g AS grounding_id, e.uuid AS episode_uuid
"""


def split_moved_fact_cypher(
    dialect: CypherDialect, *, original: str = "o", fact: str = "f", peer: str = "peer"
) -> str:
    """The Cypher form of ``domain.entity_split.is_split_moved_fact`` for one fact edge.

    The edge is matched ``(o)-[:RELATES_TO]-(peer:Entity)`` (both directions), so the pattern
    carries the type and the peer's label; this fragment adds the rest of the rule: a non-null
    ``fact``, a non-empty string uuid, a peer that is not O, and a non-empty ``episodes`` list
    whose every entry is picked (``$episode_uuids``). Expired facts (``expired_at`` /
    ``invalid_at``) count the same as live ones. The split mutation and the parity test both
    render this one fragment, so the Python rule cannot drift from the statement.
    """
    return (
        f"{fact}.fact IS NOT NULL "
        f"AND {dialect.is_string_not_null(f'{fact}.uuid')} "
        f"AND {fact}.uuid <> '' "
        f"AND {peer}.uuid IS NOT NULL AND {peer}.uuid <> {original}.uuid "
        f"AND {fact}.episodes IS NOT NULL AND size({fact}.episodes) > 0 "
        f"AND all(ep IN {fact}.episodes WHERE ep IN $episode_uuids)"
    )


class CorrelationSplitMixin:
    """Entity-split reads and mutations: live mention joins, groundings, split state."""

    def list_split_episodes(self, uuid: str, *, namespace: str | None) -> list[str]:
        """Episode uuids mentioning O that a live read would show, inside O's silo/scope.

        Uses the shared live-entity and live-mentions predicates from
        ``menhir.infrastructure.live_visibility_cypher`` (retired, tenant, withheld, and erase-row
        gates) rather than a second copy. An invisible O, or one outside the caller's namespace,
        yields no rows.
        """
        dialect = dialect_for(self._neo4j)
        query = (
            f"{visible_entity_match('n.uuid = $uuid', dialect=dialect)}"
            f"{live_mentions_match(same_tenant_cypher('e', 'n'), dialect=dialect)}"
            "RETURN DISTINCT e.uuid AS uuid\n"
            "ORDER BY uuid"
        )
        rows = self._neo4j.execute(
            query, params={"uuid": uuid, **tenant_scope_params(namespace)}
        )
        return [str(row["uuid"]) for row in rows or [] if row.get("uuid")]

    def fetch_split_groundings(self, uuid: str) -> list[AssertionGrounding]:
        """Every ``(O)-[:HAS_ASSERTION]->(:TypedAssertion)`` grounding, one per source_key.

        ``a.episode_uuid`` is either an Episodic uuid or a TurnEvidence turn_id. Anchors are that
        episode, every Episodic ``ADMITTED_ON`` that turn, and each anchor's
        ``resolved_episode_uuid`` episode; only anchors with a ``MENTIONS`` edge to O are kept. A
        source_key whose assertions resolve to no mentioning anchor is still returned with ``()``.
        """
        rows = self._neo4j.execute(
            """
            MATCH (o:Entity {uuid: $uuid})-[:HAS_ASSERTION]->(a:TypedAssertion)
            WHERE a.source_key IS NOT NULL
            RETURN DISTINCT a.source_key AS source_key, a.episode_uuid AS grounding_id
            """,
            params={"uuid": uuid},
        )
        groundings_by_key: dict[str, set[str]] = {}
        for row in rows or []:
            source_key = row.get("source_key")
            if not isinstance(source_key, str) or not source_key:
                continue
            key_groundings = groundings_by_key.setdefault(source_key, set())
            grounding_id = row.get("grounding_id")
            if isinstance(grounding_id, str) and grounding_id:
                key_groundings.add(grounding_id)
        if not groundings_by_key:
            return []
        all_groundings = sorted(
            {g for groundings in groundings_by_key.values() for g in groundings}
        )
        episodes_by_grounding = self._split_anchor_episodes(uuid, all_groundings)
        return [
            AssertionGrounding(
                source_key,
                tuple(
                    sorted(
                        {
                            episode
                            for grounding_id in groundings
                            for episode in episodes_by_grounding.get(grounding_id, ())
                        }
                    )
                ),
            )
            for source_key, groundings in sorted(groundings_by_key.items())
        ]

    def _split_anchor_episodes(
        self, uuid: str, groundings: list[str]
    ) -> dict[str, set[str]]:
        if not groundings:
            return {}
        rows = self._neo4j.execute(
            _SPLIT_GROUNDINGS, params={"uuid": uuid, "groundings": groundings}
        )
        out: dict[str, set[str]] = {}
        for row in rows or []:
            grounding_id = row.get("grounding_id")
            episode_uuid = row.get("episode_uuid")
            if not grounding_id or not episode_uuid:
                continue
            out.setdefault(str(grounding_id), set()).add(str(episode_uuid))
        return out

    def fetch_split_state(
        self, original_uuid: str, new_uuid: str, op_id: str
    ) -> SplitState:
        """Observe the split's three state fields for classification."""
        rows = self._neo4j.execute(
            """
            OPTIONAL MATCH (o:Entity {uuid: $original_uuid})
            OPTIONAL MATCH (n {uuid: $new_uuid})
            RETURN o IS NOT NULL AS original_present,
                   o.split_audit AS split_audit,
                   n IS NOT NULL AS new_present,
                   CASE WHEN n IS NULL THEN [] ELSE labels(n) END AS new_labels,
                   n.split_from AS new_split_from,
                   n.split_by_op AS new_split_by_op
            """,
            params={"original_uuid": original_uuid, "new_uuid": new_uuid},
        )
        row: dict[str, Any] = dict(rows[0]) if rows else {}
        split_audit = row.get("split_audit")
        audit_entries = (
            [str(entry) for entry in split_audit]
            if isinstance(split_audit, (list, tuple))
            else None
        )
        labels = row.get("new_labels")
        new_labels = [str(label) for label in labels] if isinstance(labels, (list, tuple)) else []
        if not row.get("new_present"):
            new_node = NEW_ABSENT
        elif (
            len(rows) == 1  # a second node holding either uuid means this is not the split's own state
            and "Entity" in new_labels
            and row.get("new_split_from") == original_uuid
            and row.get("new_split_by_op") == op_id
        ):
            new_node = NEW_FROM_THIS_SPLIT
        else:
            new_node = NEW_FOREIGN
        return SplitState(
            original_present=bool(row.get("original_present")),
            new_node=new_node,
            audit_recorded=has_split_audit_entry(audit_entries, op_id),
        )

    def split_entity(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        op_id: str,
        name: str,
        name_embedding: list[float] | None,
        labels: list[str],
        episode_uuids: list[str],
        moved_fact_uuids: list[str],
        moved_mention_count: int,
        audit_entry: str,
    ) -> dict[str, int] | None:
        """Split O into N in ONE fenced statement: None when any plan-time check drifted.

        ``episode_uuids`` (E) and ``moved_fact_uuids`` are the plan's picks; the statement re-reads
        them under a lock and abstains (no row, nothing written) unless they still hold, so a fact
        or mention added, removed or retired since planning never lands on the wrong side.

        G-copy: ``execute_copy_fenced`` with O and E as sources and ``NEW_TEXT`` -- the name came
        from the operator, not from text read earlier, and a completed namespace erase leaves no O
        to match. A marker on O or a picked episode, or an erase in flight, refuses (``CopyFenced``
        propagates); a missing O (``key_node_missing``) returns None.

        Returns ``mentions_moved``, ``facts_moved`` and ``retention_copied``.
        """
        from menhir.infrastructure.publish_fence import (
            NEW_TEXT,
            CopyFenced,
            execute_copy_fenced,
        )

        dialect = dialect_for(self._neo4j)
        picks = sorted({str(ep) for ep in episode_uuids if ep})
        label_text, label_params = dialect.labels("split_labels", list(labels))
        how = dialect.now("split_now")
        embedding = dialect.vector_or_null("$name_embedding")
        picked_live = live_mentions_where(
            same_tenant_cypher("pe", "o"), dialect=dialect, episode="pe"
        )
        other_live = live_mentions_where(
            same_tenant_cypher("oe", "o"), dialect=dialect, episode="oe"
        )
        fact_live = split_moved_fact_cypher(dialect, original="o", fact="lf", peer="lp")
        fact_ids = split_moved_fact_cypher(dialect, original="o", fact="fx", peer="fpx")
        query = (
            f"""
            MATCH (o:Entity {{uuid: $original_uuid}})
            // Lock O before reading it: promotion takes no journal lock, and a scope, flag or
            // conflict read before its commit would be written back over it.
            SET o._merge_lock = true
            REMOVE o._merge_lock
            WITH o, ({me.single_node_mutable_cypher('o', dialect=dialect)}) AS mutation_eligible
            WHERE mutation_eligible
            // The new uuid must be free, or N would be a second node under one identity.
            OPTIONAL MATCH (existing {{uuid: $new_uuid}})
            WITH o, existing
            WHERE existing IS NULL
            WITH o
            // counts holds one entry per number a CALL returns, in the order the CALLs run, so
            // the outer row stays narrow and every body can import all of it:
            // [picked_mention_count, picked_episode_count, other_mention_count, mentions_moved,
            //  facts_moved_out, facts_moved_in, retention_copied].
            // Picked mentions: only live episodes of O's own silo count, and the live edge count
            // must equal the plan's, so a mention added, removed or retired since planning abstains.
            CALL {{
                WITH o
                MATCH (pe:Episodic)-[pmr:MENTIONS]->(o)
                WHERE pe.uuid IN $episode_uuids AND {picked_live}
                RETURN count(pmr) AS picked_mention_count,
                       count(DISTINCT pe.uuid) AS picked_episode_count
            }}
            WITH o, [picked_mention_count, picked_episode_count] AS counts
            // An unpicked episode is no fence source, so its own erase state is read here: one
            // being erased must not count as the mention that keeps O alive.
            CALL {{
                WITH o, counts
                MATCH (oe:Episodic)-[omr:MENTIONS]->(o)
                WHERE NOT (oe.uuid IN $episode_uuids) AND {other_live}
                {row_erasure_gate_cypher('oe', 'oe, omr, o, counts')}
                RETURN count(omr) AS other_mention_count
            }}
            WITH o, counts + [other_mention_count] AS counts
            // Every fact edge the rule moves, and the ids of every edge this split deletes. Each
            // pattern comprehension gets its own WITH: FalkorDB 6 loses rows when one projection
            // holds two of them. coalesce() keeps FalkorDB off its relationship index, which
            // answers an undirected match in one direction only and would leave the incoming
            // facts behind.
            WITH o, counts,
                 [(o)-[lf:RELATES_TO]-(lp:Entity) WHERE {fact_live} | lf.uuid] AS live_fact_uuids
            WITH o, counts, live_fact_uuids,
                 [(mx:Episodic)-[mmx:MENTIONS]->(o) WHERE mx.uuid IN $episode_uuids
                  | __MENTION_REL_ID__] AS mention_rel_ids
            WITH o, counts, live_fact_uuids, mention_rel_ids,
                 [(o)-[fx:RELATES_TO]-(fpx:Entity) WHERE {fact_ids}
                    AND coalesce(fx.uuid, '') IN $moved_fact_uuids | __FACT_REL_ID__] AS fact_rel_ids
            WITH o, counts, live_fact_uuids, mention_rel_ids + fact_rel_ids AS moved_rel_ids,
                 counts[0] AS picked_mention_count,
                 counts[1] AS picked_episode_count,
                 counts[2] AS other_mention_count
            WHERE size(live_fact_uuids) = size($moved_fact_uuids)
              AND all(u IN live_fact_uuids WHERE u IN $moved_fact_uuids)
              AND all(u IN $moved_fact_uuids WHERE u IN live_fact_uuids)
              AND picked_mention_count = $moved_mention_count
              AND picked_episode_count = size($episode_uuids)
              AND other_mention_count > 0
            // N carries only the listed properties; a null namespace or group_id stays absent.
            CREATE (n{label_text})
            SET n.uuid = $new_uuid,
                n.name = $name,
                n.name_embedding = {embedding},
                n.group_id = o.group_id,
                n.namespace = o.namespace,
                n.scope = o.scope,
                n.freshness = 'ACTIVE',
                n.created_at = {how},
                n.split_from = $original_uuid,
                n.split_by_op = $op_id
            WITH o, n, counts, moved_rel_ids
            // Move the picked MENTIONS edges with every property, one new edge per old edge.
            // Every move goes by the ids the delete uses: a dense node's lock does not stop a
            // new edge, and one matched here but not deleted would sit on both nodes.
            CALL {{
                WITH o, n, counts, moved_rel_ids
                MATCH (me:Episodic)-[mm:MENTIONS]->(o)
                WHERE {dialect.element_id('mm')} IN moved_rel_ids
                CREATE (me)-[mnew:MENTIONS]->(n)
                SET mnew = properties(mm)
                RETURN count(mnew) AS mentions_moved
            }}
            WITH o, n, counts + [mentions_moved] AS counts, moved_rel_ids
            // Move the moved facts with every property. Endpoint uuids are rewritten only where the
            // old edge carried them (Graphiti's bulk save writes source_node_uuid/target_node_uuid,
            // its single save source_uuid/target_uuid).
            CALL {{
                WITH o, n, counts, moved_rel_ids
                MATCH (o)-[fo:RELATES_TO]->(po:Entity)
                WHERE {dialect.element_id('fo')} IN moved_rel_ids
                CREATE (n)-[mout:RELATES_TO]->(po)
                SET mout = properties(fo)
                SET mout.source_uuid =
                        CASE WHEN fo.source_uuid IS NULL THEN NULL ELSE n.uuid END,
                    mout.source_node_uuid =
                        CASE WHEN fo.source_node_uuid IS NULL THEN NULL ELSE n.uuid END
                RETURN count(mout) AS facts_moved_out
            }}
            WITH o, n, counts + [facts_moved_out] AS counts, moved_rel_ids
            CALL {{
                WITH o, n, counts, moved_rel_ids
                MATCH (pi:Entity)-[fi:RELATES_TO]->(o)
                WHERE {dialect.element_id('fi')} IN moved_rel_ids
                CREATE (pi)-[minc:RELATES_TO]->(n)
                SET minc = properties(fi)
                SET minc.target_uuid =
                        CASE WHEN fi.target_uuid IS NULL THEN NULL ELSE n.uuid END,
                    minc.target_node_uuid =
                        CASE WHEN fi.target_node_uuid IS NULL THEN NULL ELSE n.uuid END
                RETURN count(minc) AS facts_moved_in
            }}
            WITH o, n, counts + [facts_moved_in] AS counts, moved_rel_ids
            // Copy the picked episodes' retention provenance to N; O keeps its own.
            CALL {{
                WITH o, n, counts, moved_rel_ids
                MATCH (re:Episodic)-[rr:RETENTION_SOURCE]->(o)
                WHERE re.uuid IN $episode_uuids AND {same_tenant_cypher('re', 'o')}
                CREATE (re)-[rc:RETENTION_SOURCE]->(n)
                SET rc = properties(rr)
                RETURN count(rc) AS retention_copied
            }}
            WITH o, n, counts + [retention_copied] AS counts, moved_rel_ids
            // Delete exactly the edges read as moved, by relationship id, so an edge added since
            // the read is never destroyed. Then record the split on O and touch nothing else there.
            CALL {{
                WITH o, n, counts, moved_rel_ids
                MATCH (o)-[x]-()
                WHERE {dialect.element_id('x')} IN moved_rel_ids
                WITH DISTINCT x, o, n, counts, moved_rel_ids
                DELETE x
                RETURN count(x) AS rels_deleted
            }}
            SET o.split_audit = coalesce(o.split_audit, []) + [$audit_entry]
            WITH counts[3] AS mentions_moved,
                 counts[4] AS facts_moved_out,
                 counts[5] AS facts_moved_in,
                 counts[6] AS retention_copied
            RETURN mentions_moved, facts_moved_out + facts_moved_in AS facts_moved,
                   retention_copied
            """
        ).replace("__MENTION_REL_ID__", dialect.element_id("mmx")).replace(
            "__FACT_REL_ID__", dialect.element_id("fx")
        )
        params: dict[str, Any] = {
            "original_uuid": original_uuid,
            "new_uuid": new_uuid,
            "op_id": op_id,
            "name": name,
            "name_embedding": list(name_embedding) if name_embedding is not None else None,
            "episode_uuids": picks,
            "moved_fact_uuids": [str(u) for u in moved_fact_uuids],
            "moved_mention_count": int(moved_mention_count),
            "audit_entry": audit_entry,
            **label_params,
            **me.MUTABLE_PREDICATE_PARAMS,
            **tenant_scope_params(None),
            **dialect.now_params("split_now"),
        }
        try:
            rows = execute_copy_fenced(
                self._neo4j, None, NEW_TEXT, [original_uuid, *picks],
                lambda tx: tx.execute(query, params, timeout_s=SAGA_MUTATION_TIMEOUT_S),
                key_from_uuid=original_uuid, timeout_s=SAGA_MUTATION_TIMEOUT_S,
            )
        except CopyFenced as fenced:
            if fenced.reason == "key_node_missing":
                return None
            raise
        if not rows:
            return None
        row = dict(rows[0])
        return {
            "mentions_moved": int(row.get("mentions_moved") or 0),
            "facts_moved": int(row.get("facts_moved") or 0),
            "retention_copied": int(row.get("retention_copied") or 0),
        }

    def undo_split_entity(
        self,
        *,
        original_uuid: str,
        new_uuid: str,
        op_id: str,
        episode_uuids: list[str],
        moved_fact_uuids: list[str],
        rebound_source_keys: list[str],
        audit_entry: str,
    ) -> dict[str, int] | None:
        """Undo one split in ONE fenced statement: None when any undo blocker holds.

        Re-checks every blocker ``domain.entity_split.undo_blockers`` names, in Cypher, under a lock
        on O and N (taken in uuid order, so two callers cannot deadlock). Only N's own pickable
        relationships are allowed to exist: any other relationship -- or any other assertion source
        key, a fact now pointing at O, a `merged_from` or `split_audit`, a flag, an episode that
        mentions both nodes -- refuses without writing.

        The sources are O and N alone, so a picked episode erased since the split does not block
        the undo. G-copy runs with ``NEW_TEXT`` (the name came from the operator, and a completed
        namespace erase leaves no O to match); a marker on O or N or an erase in flight refuses
        (``CopyFenced`` propagates), a missing O (``key_node_missing``) returns None.

        N's MENTIONS and facts move back with their CURRENT properties; N's remaining relationships
        are deleted by id, then N is deleted with a plain DELETE and only this split's audit entry
        leaves ``O.split_audit`` (null when it becomes empty). Nothing is recreated from saved data.
        Returns ``mentions_moved``, ``facts_moved``, ``retention_removed``,
        ``assertion_links_removed``.
        """
        from menhir.infrastructure.publish_fence import (
            NEW_TEXT,
            CopyFenced,
            execute_copy_fenced,
        )

        dialect = dialect_for(self._neo4j)
        low_uuid, high_uuid = sorted((str(original_uuid), str(new_uuid)))
        rel_id = dialect.element_id("x")
        query = f"""
            MATCH (low:Entity {{uuid: $low_uuid}})
            MATCH (high:Entity {{uuid: $high_uuid}})
            // The label write also holds off new links: one of the two is deleted below.
            SET low:Entity, high:Entity, low._merge_lock = true, high._merge_lock = true
            REMOVE low._merge_lock, high._merge_lock
            WITH low, high
            WITH CASE WHEN low.uuid = $original_uuid THEN low ELSE high END AS o,
                 CASE WHEN low.uuid = $original_uuid THEN high ELSE low END AS n
            WHERE n.split_from = $original_uuid
              AND n.split_by_op = $op_id
              AND $audit_entry IN coalesce(o.split_audit, [])
              AND size(coalesce(n.merged_from, [])) = 0
              AND size(coalesce(n.split_audit, [])) = 0
              AND coalesce(n.user_flagged, false) = false
              AND NOT {stored_memory_retired_cypher('n')}
              AND NOT toLower(trim(coalesce(n.conflict_status, '')))
                      IN $protected_conflict_states
            // One pattern comprehension per WITH: FalkorDB 6 loses rows when one projection holds
            // two of them.
            WITH o, n, size([(n)-[allr]-() | allr]) AS new_rel_count
            WITH o, n, new_rel_count, [(n)-[x]-() | {rel_id}] AS known_rel_ids
            WITH o, n, new_rel_count, known_rel_ids,
                 size([(men:Episodic)-[mnr:MENTIONS]->(n)
                       WHERE men.uuid IN $episode_uuids | mnr]) AS new_mentions
            WITH o, n, new_rel_count, known_rel_ids, new_mentions,
                 // coalesce(): see the split statement.
                 size([(n)-[fr:RELATES_TO]-(fp)
                       WHERE coalesce(fr.uuid, '') IN $moved_fact_uuids
                         AND fp.uuid <> $original_uuid | fr]) AS new_facts
            WITH o, n, new_rel_count, known_rel_ids, new_mentions, new_facts,
                 size([(ren:Episodic)-[rsr:RETENTION_SOURCE]->(n)
                       WHERE ren.uuid IN $episode_uuids | rsr]) AS retention_removed
            WITH o, n, new_rel_count, known_rel_ids, new_mentions, new_facts,
                 retention_removed,
                 size([(n)-[ar:HAS_ASSERTION]->(ass)
                       WHERE ass.source_key IN $rebound_source_keys | ar])
                     AS assertion_links_removed
            WITH o, n, new_rel_count, known_rel_ids, new_mentions, new_facts,
                 retention_removed, assertion_links_removed,
                 [(on:Episodic)-[:MENTIONS]->(o) WHERE on.uuid IN $episode_uuids
                  | on.uuid] AS original_picked
            WITH o, n, new_rel_count, known_rel_ids, new_mentions, new_facts,
                 retention_removed, assertion_links_removed, original_picked,
                 [(nn:Episodic)-[:MENTIONS]->(n) WHERE nn.uuid IN $episode_uuids
                  | nn.uuid] AS new_picked
            // Every relationship of N must be one the split's own undo can account for: count the
            // allowed edges and compare with the total, so an unknown type can never slip through.
            WHERE new_rel_count = new_mentions + new_facts + retention_removed
                                   + assertion_links_removed
              AND NOT any(shared IN original_picked WHERE shared IN new_picked)
            // counts holds the numbers the CALLs return, in the order they run: [mentions_moved,
            // facts_moved_out, facts_moved_in]. Every body imports the whole outer row and carries
            // all of it through its own WITH, so FalkorDB 6 cannot narrow a body below the row.
            WITH o, n, known_rel_ids, retention_removed, assertion_links_removed
            // Move N's mentions and facts back with their CURRENT properties (and rewritten
            // endpoint uuids, only where the edge carried them).
            CALL {{
                WITH o, n, known_rel_ids, retention_removed, assertion_links_removed
                MATCH (mn:Episodic)-[mback0:MENTIONS]->(n)
                CREATE (mn)-[mback1:MENTIONS]->(o)
                SET mback1 = properties(mback0)
                RETURN count(mback1) AS mentions_moved
            }}
            WITH o, n, known_rel_ids, retention_removed, assertion_links_removed,
                 [mentions_moved] AS counts
            CALL {{
                WITH o, n, known_rel_ids, retention_removed, assertion_links_removed, counts
                MATCH (n)-[fout0:RELATES_TO]->(pout)
                CREATE (o)-[fout1:RELATES_TO]->(pout)
                SET fout1 = properties(fout0)
                SET fout1.source_uuid =
                        CASE WHEN fout0.source_uuid IS NULL THEN NULL ELSE o.uuid END,
                    fout1.source_node_uuid =
                        CASE WHEN fout0.source_node_uuid IS NULL THEN NULL ELSE o.uuid END
                RETURN count(fout1) AS facts_moved_out
            }}
            WITH o, n, known_rel_ids, retention_removed, assertion_links_removed,
                 counts + [facts_moved_out] AS counts
            CALL {{
                WITH o, n, known_rel_ids, retention_removed, assertion_links_removed, counts
                MATCH (pin)-[fin0:RELATES_TO]->(n)
                CREATE (pin)-[fin1:RELATES_TO]->(o)
                SET fin1 = properties(fin0)
                SET fin1.target_uuid =
                        CASE WHEN fin0.target_uuid IS NULL THEN NULL ELSE o.uuid END,
                    fin1.target_node_uuid =
                        CASE WHEN fin0.target_node_uuid IS NULL THEN NULL ELSE o.uuid END
                RETURN count(fin1) AS facts_moved_in
            }}
            WITH o, n, known_rel_ids, retention_removed, assertion_links_removed,
                 counts + [facts_moved_in] AS counts
            // Delete exactly the relationships read on N, by id, then N itself by plain DELETE.
            // Nothing that is no longer on N is recreated: retention copies and assertion links
            // are simply gone.
            CALL {{
                WITH o, n, known_rel_ids, retention_removed, assertion_links_removed, counts
                MATCH (n)-[x]-()
                WHERE {rel_id} IN known_rel_ids
                WITH DISTINCT x, o, n, known_rel_ids, retention_removed,
                     assertion_links_removed, counts
                DELETE x
                RETURN count(x) AS rels_deleted
            }}
            DELETE n
            WITH o, retention_removed, assertion_links_removed, counts,
                 [entry IN coalesce(o.split_audit, []) WHERE entry <> $audit_entry] AS kept_audit
            SET o.split_audit = CASE WHEN size(kept_audit) = 0 THEN null ELSE kept_audit END
            WITH counts[0] AS mentions_moved,
                 counts[1] AS facts_moved_out,
                 counts[2] AS facts_moved_in,
                 retention_removed, assertion_links_removed
            RETURN mentions_moved, facts_moved_out + facts_moved_in AS facts_moved,
                   retention_removed, assertion_links_removed
            """
        params: dict[str, Any] = {
            "original_uuid": original_uuid,
            "new_uuid": new_uuid,
            "low_uuid": low_uuid,
            "high_uuid": high_uuid,
            "op_id": op_id,
            "audit_entry": audit_entry,
            "episode_uuids": sorted({str(ep) for ep in episode_uuids if ep}),
            "moved_fact_uuids": [str(u) for u in moved_fact_uuids],
            "rebound_source_keys": [str(k) for k in rebound_source_keys if k],
            **me.MUTABLE_PREDICATE_PARAMS,
        }
        try:
            rows = execute_copy_fenced(
                self._neo4j, None, NEW_TEXT, [original_uuid, new_uuid],
                lambda tx: tx.execute(query, params, timeout_s=SAGA_MUTATION_TIMEOUT_S),
                key_from_uuid=original_uuid, timeout_s=SAGA_MUTATION_TIMEOUT_S,
            )
        except CopyFenced as fenced:
            if fenced.reason == "key_node_missing":
                return None
            raise
        if not rows:
            return None
        row = dict(rows[0])
        return {
            "mentions_moved": int(row.get("mentions_moved") or 0),
            "facts_moved": int(row.get("facts_moved") or 0),
            "retention_removed": int(row.get("retention_removed") or 0),
            "assertion_links_removed": int(row.get("assertion_links_removed") or 0),
        }
