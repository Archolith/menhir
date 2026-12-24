"""Part of MemoryQueryRepository: Touch, flag, promote, retire, and restore mutations for memory nodes.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.bootstrap_scope import (
    normalize_bootstrap_scope,
    normalize_pin_priority,
)
from menhir.domain.namespace import tenant_scope_params, verified_memory_scope_cypher
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import destructive_retention_allowed_cypher, same_tenant_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence import marker_absent_cypher
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


class MemoryRetentionMixin(MemoryQueryBase):
    """Touch, flag, promote, retire, and restore mutations for memory nodes."""

    def touch_retrieved_nodes(self, node_uuids: list[str], *, namespace: str | None = None) -> int:
        """Update last_accessed for retrieved nodes, return count touched.

        With a ``namespace``, a uuid naming a node outside it is left unchanged.
        """
        if not node_uuids:
            return 0
        dialect = self._dialect
        now_expression = dialect.now("retrieved_at")
        params = {"uuids": node_uuids, **tenant_scope_params(namespace)}
        params.update(dialect.now_params("retrieved_at"))
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.uuid IN $uuids
              AND {verified_memory_scope_cypher("n")}
            SET n.last_accessed = {now_expression}
            RETURN count(n) AS touched
            """,
            params=params,
        )
        return int(rows[0].get("touched", 0)) if rows else 0

    def unflag_structural_nodes(self) -> int:
        """One-time cleanup: remove user_flagged from structural graph nodes.

        These were accidentally flagged in earlier sessions. Structural nodes
        (project, directory, file, symbol, etc.) are not useful as bootstrap
        context and waste tokens.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE coalesce(n.user_flagged, false) = true
              AND NOT ({non_structural_memory_cypher("n")})
            SET n.user_flagged = false,
                n.bootstrap_scope = null,
                n.pin_priority = null
            RETURN count(n) AS unflagged
            """
        )
        return int(rows[0].get("unflagged", 0)) if rows else 0

    # --- Flag & delete ------------------------------------------------------

    def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        """Persist the explicit v1 retention override on a node.

        Rejects structural graph nodes (project-scan entities) because they
        are not semantic memories and waste bootstrap tokens. ``pin_priority``
        (0-100) orders startup pins; ``None`` keeps the stored value.

        Acts on the whole episode pair (queue node and resolved twin): the
        probe reports a refusal for any node of the pair, and the single
        write re-checks every node before setting the flag on every node.
        """
        normalized_priority = normalize_pin_priority(pin_priority)
        native = self._dialect.native
        # Erasure guard, per engine exactly as retire_memory: FalkorDB aggregates
        # ErasureMarker nodes into _em_cnt (no NOT EXISTS{MATCH ...: x.uuid} in a
        # lambda); Neo4j uses marker_absent_cypher inside the per-node predicate.
        # The erased_at / deleted_by_user terms are EPISODE_NOT_ERASED over ``x``.
        if native:
            marker_match = (
                "OPTIONAL MATCH (_em:ErasureMarker) "
                "WHERE _em.subject_uuid IN [x IN nodes | x.uuid] "
                "WITH n, nodes, count(_em) AS _em_cnt "
            )
            not_erased_x = (
                "(x['erased_at'] IS NULL "
                "AND coalesce(x.processing_substage, '') <> 'deleted_by_user')"
            )
            erased_probe_expr = f"(_em_cnt > 0 OR any(x IN nodes WHERE NOT {not_erased_x}))"
            erased_write_guard = f"_em_cnt = 0 AND all(x IN nodes WHERE {not_erased_x})"
        else:
            marker_match = ""
            not_erased_x = (
                "(x['erased_at'] IS NULL "
                "AND coalesce(x.processing_substage, '') <> 'deleted_by_user' "
                f"AND {marker_absent_cypher('x')})"
            )
            erased_probe_expr = f"any(x IN nodes WHERE NOT {not_erased_x})"
            erased_write_guard = f"all(x IN nodes WHERE {not_erased_x})"
        # Not-retired guard over the pair, folded per node exactly as retire folds
        # its retention guard: on FalkorDB the retired predicate's pattern
        # comprehensions cannot bind the lambda variable, so it is projected per
        # node first and the collected list is folded after aggregation.
        not_retired_x = f"NOT ({memory_retired_cypher('x', native=native)})"
        retired_project, not_retired_all = self._pair_retention_fold(
            not_retired_x, native=native
        )
        # Probe: boolean predicates over every node of the pair, so a node with
        # structure_role='' (legacy) is refused on the boolean, not on the
        # truthiness of its role string. The role is only a label for the message.
        probe = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            {marker_match}
            {retired_project}
            RETURN any(x IN nodes WHERE NOT ({non_structural_memory_cypher("x")}))
                       AS structural,
                   any(x IN nodes WHERE NOT ({non_derived_view_cypher("x")}))
                       AS is_view,
                   any(x IN nodes WHERE coalesce(x.is_evidence_projection, false))
                       AS evidence_projection,
                   {erased_probe_expr} AS erased,
                   NOT ({not_retired_all}) AS retired,
                   CASE WHEN n.structure_role IS NULL THEN 'legacy_project_scan'
                        WHEN n.structure_role = '' THEN 'unknown'
                        ELSE n.structure_role END AS role
            LIMIT 1
            """,
            params={"node_uuid": node_uuid},
        )
        if not probe:
            return False
        self._refuse_unflaggable(probe[0])

        normalized_scope = (
            normalize_bootstrap_scope(bootstrap_scope)
            if bootstrap_scope is not None
            else None
        )
        scope_set = (
            ", x.bootstrap_scope = $bootstrap_scope"
            if bootstrap_scope is not None
            else ""
        )
        params: dict[str, Any] = {"node_uuid": node_uuid}
        if bootstrap_scope is not None:
            params["bootstrap_scope"] = normalized_scope
        priority_set = ""
        if normalized_priority is not None:
            priority_set = ", x.pin_priority = $pin_priority"
            params["pin_priority"] = normalized_priority
        write_with = (
            "WITH n, nodes, _em_cnt, _x_rets" if native else "WITH n, nodes"
        )
        rows = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            {marker_match}
            {retired_project}
            {write_with}
            WHERE all(x IN nodes WHERE {non_structural_memory_cypher("x")})
              AND all(x IN nodes WHERE {non_derived_view_cypher("x")})
              AND {erased_write_guard}
              AND {not_retired_all}
            FOREACH (x IN nodes |
                SET x.user_flagged = true{scope_set}{priority_set})
            RETURN size(nodes) AS nodes_updated
            """,
            params=params,
        )
        if not rows or int(rows[0].get("nodes_updated", 0) or 0) == 0:
            raise ValueError(
                "Cannot flag memory: it changed concurrently; retry."
            )
        return True

    @staticmethod
    def _refuse_unflaggable(row: dict[str, Any]) -> None:
        """Raise the ValueError for the first guard the flag probe row reports."""
        if row.get("erased"):
            raise ValueError("Cannot flag an erased memory. The memory is erased or being erased.")
        if row.get("evidence_projection"):
            raise ValueError("Cannot flag an evidence projection. Flag semantic memories only.")
        if row.get("structural"):
            role = row.get("role") or "unknown"
            raise ValueError(
                f"Cannot flag structural graph node (role={role}). Flag semantic memories only."
            )
        if row.get("is_view"):
            raise ValueError("Cannot flag a derived View. Flag semantic memories only.")
        if row.get("retired"):
            raise ValueError(
                "Cannot flag a retired memory. Restore it first (restore_memory); an entity hidden "
                "because every memory mentioning it is retired comes back when one of those is "
                "restored."
            )

    def unflag_memory(self, node_uuid: str) -> bool:
        """Remove the explicit user retention override from a memory node.

        Unlike flag_memory, this does NOT check for structural nodes —
        removing a flag from any node type is safe and idempotent. Acts on
        the whole episode pair in a single statement.
        """
        rows = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            FOREACH (x IN nodes |
                SET x.user_flagged = false,
                    x.bootstrap_scope = null,
                    x.pin_priority = null)
            RETURN size(nodes) AS nodes_updated
            """,
            params={"node_uuid": node_uuid},
        )
        return bool(rows and int(rows[0].get("nodes_updated", 0) or 0) > 0)

    def promote_memory(self, node_uuid: str) -> bool:
        """Promote a PERSISTENT memory to PROMOTED: operator-curated, verified ground truth (SSOT-08).

        Distinct from user_flagged (direct retention intent, decay-immune but still
        an ordinary claim): PROMOTED is a stronger,
        deliberate curation action, never auto-set, meaning "this claim is
        verified and cannot be false." Confidence is pinned at 1.0 at
        promotion time; CorrelationService.classify_pair separately refuses
        to ever merge a PROMOTED node into/out of another identity, so this
        pin cannot drift via absorption afterward.

        Guarded on scope='PERSISTENT' — only an already-durable memory can be
        promoted (never SESSION/CANDIDATE, which haven't earned durability yet).
        Idempotent: promoting an already-PROMOTED node is a safe no-op success.

        Returns True if a PERSISTENT (or already-PROMOTED) node was updated,
        False if no such node exists.
        """
        dialect = self._dialect
        if dialect.native:
            query = f"""
            MATCH (n:Entity)
            WHERE n.uuid = $node_uuid AND n.scope IN ['PERSISTENT', 'PROMOTED']
              AND n['erased_at'] IS NULL
              AND coalesce(n.processing_substage, '') <> 'deleted_by_user'
              AND {non_derived_view_cypher("n")}
              AND {non_structural_memory_cypher("n")}
            WITH n, (NOT {memory_retired_cypher("n", native=True)}) AS _n_active
            WHERE _n_active
            OPTIONAL MATCH (_em:ErasureMarker)
            WHERE _em.subject_uuid = n.uuid
            WITH n, count(_em) AS _em_cnt
            WHERE _em_cnt = 0
            SET n.scope = 'PROMOTED',
                n.source_confidence = 1.0,
                n.promoted_at = coalesce(n.promoted_at, {dialect.now("now")})
            RETURN count(n) AS nodes_updated
            """
        else:
            query = f"""
            MATCH (n:Entity)
            WHERE n.uuid = $node_uuid AND n.scope IN ['PERSISTENT', 'PROMOTED']
              AND NOT {memory_retired_cypher("n", native=False)}
              AND n['erased_at'] IS NULL
              AND coalesce(n.processing_substage, '') <> 'deleted_by_user'
              AND {marker_absent_cypher("n")}
              AND {non_derived_view_cypher("n")}
              AND {non_structural_memory_cypher("n")}
            SET n.scope = 'PROMOTED',
                n.source_confidence = 1.0,
                n.promoted_at = coalesce(n.promoted_at, {dialect.now("now")})
            RETURN count(n) AS nodes_updated
            """
        rows = self.neo4j.execute(
            query,
            params={"node_uuid": node_uuid, **dialect.now_params("now")},
        )
        return bool(rows and int(rows[0].get("nodes_updated", 0)) > 0)

    # --- Retire / restore (visibility only) ----------------------------------

    #: Label-anchored lookup by uuid (an unlabelled `MATCH (n)` would scan every node).
    _MEMORY_BY_UUID = (
        "CALL { MATCH (x:Entity {uuid: $node_uuid}) RETURN x "
        "UNION MATCH (x:Episodic {uuid: $node_uuid}) RETURN x } "
        "WITH x AS n "
    )
    #: The resolved-twin pair of an episode (queue node <-> Graphiti episode), both directions,
    #: as two index-backed matches (an OR between them would defeat both indexes).
    _EPISODE_PAIR_MATCH = (
        "OPTIONAL MATCH (pa:Episodic {uuid: n.resolved_episode_uuid}) "
        f"WHERE n:Episodic AND pa.uuid <> n.uuid AND {same_tenant_cypher('pa', 'n')} "
        "OPTIONAL MATCH (pb:Episodic) "
        f"WHERE n:Episodic AND pb.resolved_episode_uuid = n.uuid AND pb.uuid <> n.uuid AND {same_tenant_cypher('pb', 'n')} "
        "WITH n, pa, collect(pb) AS pbs "
        "WITH n, [n] + CASE WHEN pa IS NULL THEN [] ELSE [pa] END + pbs AS nodes "
    )

    @staticmethod
    def _pair_retention_fold(retention_x: str, *, native: bool) -> tuple[str, str]:
        """(projection clause, fold expression) for the pair retention guard over ``nodes``."""
        # FalkorDB does not bind a lambda variable inside the retention pattern comprehensions
        # (#1229), so a native query projects the guard per node and folds the list instead.
        if native:
            return (
                "UNWIND nodes AS x "
                f"WITH n, nodes, _em_cnt, x, ({retention_x}) AS _x_ret "
                "WITH n, nodes, _em_cnt, collect(_x_ret) AS _x_rets",
                "all(r IN _x_rets WHERE r)",
            )
        return "", f"all(x IN nodes WHERE {retention_x})"

    def retire_memory(
        self, node_uuid: str, *, reason: str = "", retired_by: str = ""
    ) -> dict[str, Any]:
        """Hide a memory from default recall without touching anything else (retire_memory).

        Sets ``memory_retired`` (and at/reason/by) on the node and, for an episode, on its
        queue-node/resolved-twin pair. It never touches edges, assertions, Views, counts or
        history. Returns ``{"status": "retired" | "already_retired", "uuid", "retired_at"}``,
        ``{"status": "not_found"}``, or ``{"status": "refused", "code", "detail"}`` where code is
        one of ``structural``, ``is_view``, ``candidate_scope``, ``episode_in_flight``,
        ``user_flagged``, ``retention_protected`` (or ``changed`` if the node moved between the
        check and the write). Idempotent: a retired memory keeps its first ``retired_at``.
        """
        native = self._dialect.native
        dialect = self._dialect
        clock = dialect.now("now")
        # G-q: refuse any node of the pair with an erase marker, erased_at or deleted_by_user, in
        # the probe and again in the write, so retire never writes its reason onto erased text.
        if native:
            marker_match = (
                "OPTIONAL MATCH (_em:ErasureMarker) "
                "WHERE _em.subject_uuid IN [x IN nodes | x.uuid] "
                "WITH n, nodes, count(_em) AS _em_cnt "
            )
            not_erased_x = (
                "(x['erased_at'] IS NULL "
                "AND coalesce(x.processing_substage, '') <> 'deleted_by_user')"
            )
            erased_probe_expr = f"(_em_cnt > 0 OR any(x IN nodes WHERE NOT {not_erased_x}))"
            erased_write_guard = f"_em_cnt = 0 AND all(x IN nodes WHERE {not_erased_x})"
        else:
            marker_match = ""
            not_erased_x = (
                "(x['erased_at'] IS NULL "
                "AND coalesce(x.processing_substage, '') <> 'deleted_by_user' "
                f"AND {marker_absent_cypher('x')})"
            )
            erased_probe_expr = f"any(x IN nodes WHERE NOT {not_erased_x})"
            erased_write_guard = f"all(x IN nodes WHERE {not_erased_x})"
        # The write marks every node of an episode pair, so every guard is checked on every node.
        in_flight_x = (
            "(x:Episodic AND coalesce(x.processing_state, '') IN ['PENDING', 'ENRICHING'])"
        )
        retention_x = destructive_retention_allowed_cypher("x", native=native)
        retention_project, retention_all = self._pair_retention_fold(retention_x, native=native)
        probe = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            {marker_match}
            {retention_project}
            RETURN n.uuid AS uuid,
                   any(x IN nodes WHERE NOT ({non_structural_memory_cypher("x")})) AS structural,
                   any(x IN nodes WHERE NOT ({non_derived_view_cypher("x")})) AS is_view,
                   {erased_probe_expr} AS erased,
                   any(x IN nodes WHERE coalesce(x.scope, 'PERSISTENT') = 'CANDIDATE')
                       AS candidate,
                   any(x IN nodes WHERE {in_flight_x}) AS in_flight,
                   any(x IN nodes WHERE coalesce(x.user_flagged, false)) AS user_flagged,
                   {retention_all}
                       AS retention_allowed,
                   all(x IN nodes WHERE coalesce(x.memory_retired, false)) AS already_retired,
                   toString(n.memory_retired_at) AS retired_at
            LIMIT 1
            """,
            params={"node_uuid": node_uuid},
        )
        if not probe:
            return {"status": "not_found", "uuid": node_uuid}
        row = probe[0]
        refusal = None
        if row.get("erased"):
            refusal = ("erased", "the memory is erased or being erased")
        elif row.get("structural"):
            refusal = ("structural", "a structural graph node is not a semantic memory")
        elif row.get("is_view"):
            refusal = ("is_view", "a View is derived state and cannot be retired")
        elif row.get("candidate"):
            refusal = ("candidate_scope", "a CANDIDATE memory is not recallable; review it instead")
        elif row.get("in_flight"):
            refusal = ("episode_in_flight", "the episode is still PENDING/ENRICHING")
        elif row.get("user_flagged"):
            refusal = ("user_flagged", "the memory is flagged; unflag it first")
        elif not row.get("retention_allowed"):
            refusal = (
                "retention_protected",
                "the memory is retention-protected; unflag its source first",
            )
        if refusal is not None:
            return {"status": "refused", "uuid": node_uuid, "code": refusal[0], "detail": refusal[1]}
        write_params: dict[str, Any] = {
            "node_uuid": node_uuid, "reason": reason, "retired_by": retired_by,
        }
        write_params.update(dialect.now_params("now"))
        if native:
            retention_filter = (
                f"{retention_project}\n"
                "            WHERE all(r IN _x_rets WHERE r)\n"
            )
            retention_where = ""
        else:
            retention_filter = ""
            retention_where = f"              AND all(x IN nodes WHERE {retention_x})\n"
        rows = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            {marker_match}
            {retention_filter}
            WITH n, nodes{', _em_cnt' if native else ''}
            WHERE all(x IN nodes WHERE {non_structural_memory_cypher("x")})
              AND all(x IN nodes WHERE {non_derived_view_cypher("x")})
              AND {erased_write_guard}
              AND none(x IN nodes WHERE coalesce(x.scope, 'PERSISTENT') = 'CANDIDATE')
              AND none(x IN nodes WHERE {in_flight_x})
              AND none(x IN nodes WHERE coalesce(x.user_flagged, false))
{retention_where}            WITH n, nodes,
                 all(x IN nodes WHERE coalesce(x.memory_retired, false)) AS already,
                 [x IN nodes WHERE NOT coalesce(x.memory_retired, false)] AS to_mark
            FOREACH (x IN to_mark |
                SET x.memory_retired = true,
                    x.memory_retired_at = {clock},
                    x.memory_retired_reason = $reason,
                    x.memory_retired_by = $retired_by)
            RETURN n.uuid AS uuid, already, toString(n.memory_retired_at) AS retired_at
            LIMIT 1
            """,
            params=write_params,
        )
        if not rows:
            return {"status": "refused", "uuid": node_uuid, "code": "changed",
                    "detail": "the memory changed state while retiring; retry"}
        return {
            "status": "already_retired" if rows[0].get("already") else "retired",
            "uuid": node_uuid,
            "retired_at": rows[0].get("retired_at"),
        }

    def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        """Undo ``retire_memory``: clear the marker on the node (and its episode twin pair).

        Keeps ``memory_retired_at`` as history, stamps ``memory_restored_at`` and removes the
        reason/by. Returns ``{"status": "restored" | "not_retired" | "not_found", "uuid"}``.
        """
        dialect = self._dialect
        clock = dialect.now("now")
        params: dict[str, Any] = {"node_uuid": node_uuid}
        params.update(dialect.now_params("now"))
        rows = self.neo4j.execute(
            f"""
            {self._MEMORY_BY_UUID}
            {self._EPISODE_PAIR_MATCH}
            WITH n, [x IN nodes WHERE coalesce(x.memory_retired, false)] AS retired_nodes
            FOREACH (x IN retired_nodes |
                SET x.memory_retired = false,
                    x.memory_restored_at = {clock}
                REMOVE x.memory_retired_reason, x.memory_retired_by)
            RETURN n.uuid AS uuid, size(retired_nodes) > 0 AS was_retired
            LIMIT 1
            """,
            params=params,
        )
        if not rows:
            return {"status": "not_found", "uuid": node_uuid}
        return {
            "status": "restored" if rows[0].get("was_retired") else "not_retired",
            "uuid": node_uuid,
        }
