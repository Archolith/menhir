"""Reads for entity split: split episodes, assertion groundings, and split state.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import Any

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
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.live_visibility_cypher import (
    live_mentions_match,
    visible_entity_match,
)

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


class CorrelationSplitMixin:
    """Entity-split reads: a live mention join, assertion groundings, and split state."""

    def list_split_episodes(self, uuid: str, *, namespace: str | None) -> list[str]:
        """Episode uuids mentioning O that a live read would show, inside O's silo/scope.

        Uses the shared live-entity and live-mentions predicates from
        ``menhir.infrastructure.live_visibility_cypher`` (retired, tenant, withheld, and erase-row
        gates) rather than a second copy. An invisible O, or one outside the caller's namespace,
        yields no rows.
        """
        native = dialect_for(self._neo4j).native
        query = (
            f"{visible_entity_match('n.uuid = $uuid', native=native)}"
            f"{live_mentions_match(same_tenant_cypher('e', 'n'), native=native)}"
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
