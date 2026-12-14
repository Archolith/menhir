"""Survivor/peer merge-state reads.

Part of CorrelationRepository; composed by menhir.infrastructure.correlation_queries.
"""

from __future__ import annotations

from typing import Any

class CorrelationMergeStateMixin:
    """Survivor/peer merge-state reads."""

    def fetch_survivor_properties(self, survivor_uuid: str) -> dict[str, Any] | None:
        """The survivor's current merge-owned properties, for the invariant-9 newer-state check.

        Returns EVERY key in ``merge_delta.MERGE_OWNED_SURVIVOR_PROPERTIES``. Guard 2 compares this
        against the replayed merge output key by key, so a property the merge writes but this query
        omits reads back as None and can never match -- which is why the four-field version refused
        every unmerge of a post-`01a10e4` merge with SURVIVOR_CHANGED_SINCE_MERGE, `sources` and
        `corroboration` reported as missing on a survivor that in fact held them.
        """
        rows = self._neo4j.execute(
            "MATCH (s:Entity {uuid: $u}) RETURN s.summary AS summary, s.content AS content, "
            "s.source AS source, s.source_confidence AS source_confidence, "
            "s.sources AS sources, s.corroboration AS corroboration",
            params={"u": survivor_uuid},
        )
        return dict(rows[0]) if rows else None

    def peers_exist(self, uuids: list[str]) -> set[str]:
        """Which of these uuids currently exist (any label). Used to detect a snapshot peer that has
        since been deleted -- unmerge must REPORT that, never fabricate the peer."""
        if not uuids:
            return set()
        rows = self._neo4j.execute(
            "MATCH (n) WHERE n.uuid IN $uuids RETURN collect(DISTINCT n.uuid) AS found",
            params={"uuids": list(uuids)},
        )
        return {str(u) for u in (rows[0].get("found") or [])} if rows else set()

    def fetch_merge_state(self, survivor_uuid: str, absorbed_uuid: str) -> dict[str, Any]:
        """The material after-state of a merge, for the saga's before/after fingerprint (Phase 4).

        Deliberately small and total: presence of both nodes, whether the survivor's lineage records
        this absorption, and which operation last merged into the survivor. That is exactly what
        distinguishes 'not yet merged' from 'merged by THIS op' from 'something else happened'.
        """
        rows = self._neo4j.execute(
            """
            OPTIONAL MATCH (s:Entity {uuid: $s})
            OPTIONAL MATCH (a:Entity {uuid: $a})
            RETURN s IS NOT NULL AS survivor_present,
                   a IS NOT NULL AS absorbed_present,
                   coalesce($a IN coalesce(s.merged_from, []), false) AS lineage_recorded,
                   s.last_merge_op_id AS last_merge_op_id
            """,
            params={"s": survivor_uuid, "a": absorbed_uuid},
        )
        if not rows:
            return {
                "survivor_present": False, "absorbed_present": False,
                "lineage_recorded": False, "last_merge_op_id": None,
            }
        return dict(rows[0])
