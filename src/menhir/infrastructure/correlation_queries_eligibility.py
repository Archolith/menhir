"""Merge eligibility evaluation and node-state capture.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import source_retention_protected_cypher
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor import FalkorLiteRepository

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.domain.merge_eligibility import MergeEligibility, NodeSignals


class CorrelationEligibilityMixin:
    """Merge eligibility evaluation and node-state capture."""

    def fetch_node_signals(self, uuids: list[str]) -> dict[str, NodeSignals]:
        """Read each uuid's material merge-eligibility signals in ONE query (plan Phase 3).

        A uuid with no matching :Entity is returned as an ``exists=False`` entry, so the
        policy still sees the missing participant without a second read. The query fields are
        exactly those ``evaluate_merge_eligibility`` has always read.
        """
        from menhir.domain import merge_eligibility as me

        native = dialect_for(self._neo4j).native
        rows = self._neo4j.execute(
            f"""
            MATCH (n:Entity) WHERE n.uuid IN $uuids
            RETURN n.uuid AS uuid,
                   ({self._ineligible_role_predicate}) AS ineligible_role,
                   coalesce(n.namespace, n.group_id, 'default') AS namespace,
                   n.freshness AS freshness,
                   n.scope AS scope,
                   coalesce(n.user_flagged, false) AS user_flagged,
                   {memory_retired_cypher("n", native=native)} AS memory_retired,
                   {source_retention_protected_cypher("n", native=native)} AS source_retention_protected,
                   n.conflict_status AS conflict_status,
                   n.restored_from_merge AS restored_from_merge,
                   coalesce(n.merged_from, []) AS merged_from
            """,
            params={
                "uuids": list(uuids),
                "ineligible_path_regex": self._INELIGIBLE_PATH_REGEX,
            },
        )
        by_uuid = {str(r["uuid"]): dict(r) for r in rows}

        def _signals(uuid: str) -> me.NodeSignals:
            r = by_uuid.get(uuid)
            if r is None:
                return me.NodeSignals(
                    uuid=uuid, exists=False, ineligible_role=False, namespace="",
                    freshness=None, scope=None, user_flagged=False, conflict_status=None,
                    source_retention_protected=False,
                )
            return me.NodeSignals(
                uuid=uuid,
                exists=True,
                ineligible_role=bool(r.get("ineligible_role", False)),
                namespace=str(r.get("namespace") or ""),
                freshness=(str(r["freshness"]) if r.get("freshness") is not None else None),
                scope=(str(r["scope"]) if r.get("scope") is not None else None),
                user_flagged=bool(r.get("user_flagged", False)),
                conflict_status=(
                    str(r["conflict_status"]) if r.get("conflict_status") is not None else None
                ),
                source_retention_protected=bool(r.get("source_retention_protected", False)),
                memory_retired=bool(r.get("memory_retired", False)),
                restored_from_merge=(
                    str(r["restored_from_merge"])
                    if r.get("restored_from_merge") is not None else None
                ),
                merged_from=tuple(str(u) for u in (r.get("merged_from") or [])),
            )

        return {uuid: _signals(uuid) for uuid in uuids}

    def evaluate_merge_eligibility(
        self, survivor_uuid: str, absorbed_uuid: str
    ) -> MergeEligibility:
        """Gather both nodes' material state in ONE read and decide eligibility (plan Phase 3).

        The decision itself is the pure ``domain.merge_eligibility.evaluate``; this method only owns
        the Cypher that reads the signals. Used as the final mutation-time precondition in
        ``merge_entity`` AND callable by the service classifier, so one policy governs both.
        """
        from menhir.domain import merge_eligibility as me

        signals = self.fetch_node_signals([survivor_uuid, absorbed_uuid])
        return me.evaluate(signals[survivor_uuid], signals[absorbed_uuid])

    def capture_node_state(self, uuid: str) -> dict[str, Any] | None:
        """Read ONE node's complete state for a lossless snapshot (plan Phase 4, section 2).

        Complete means: all labels, ``properties(n)`` with driver types intact (no stringifying), and
        EVERY incident relationship instance regardless of peer label -- with its type, direction, and
        full ``properties(r)``, plus the peer's uuid/labels and a best-effort identity used only to
        REPORT an unresolvable peer.

        Parallel edges are preserved: the OPTIONAL MATCH yields one row per relationship INSTANCE, so
        two edges of the same type to the same peer appear twice (the legacy snapshot collapsed them
        into a (peer, type, direction) set and could not restore multiplicity).

        Returns None when the node does not exist.
        """
        from menhir.infrastructure.falkor_backend._correlation_and_episodes_cypher import (
            capture_node_state_falkor,
        )

        if isinstance(self._neo4j, FalkorLiteRepository):
            return capture_node_state_falkor(self._neo4j, uuid)
        rows = self._neo4j.execute(
            """
            MATCH (n {uuid: $u})
            OPTIONAL MATCH (n)-[r]-(peer)
            WITH n, r, peer,
                 CASE WHEN r IS NULL THEN NULL
                      WHEN elementId(startNode(r)) = elementId(n) THEN 'out' ELSE 'in' END AS direction
            RETURN n.uuid AS uuid,
                   labels(n) AS labels,
                   properties(n) AS properties,
                   collect(CASE WHEN r IS NULL THEN NULL ELSE {
                       type: type(r),
                       direction: direction,
                       properties: properties(r),
                       peer_uuid: peer.uuid,
                       peer_labels: labels(peer),
                       peer_identity: coalesce(peer.uuid, peer.name, elementId(peer))
                   } END) AS relationships
            """,
            params={"u": uuid},
        )
        if not rows:
            return None
        row = dict(rows[0])
        rels = [dict(r) for r in (row.get("relationships") or []) if r]
        from menhir.domain import merge_snapshot as ms

        return ms.encode_node(
            uuid=str(row["uuid"]),
            labels=list(row.get("labels") or []),
            properties=dict(row.get("properties") or {}),
            relationships=rels,
        )
