"""Part of MemoryQueryRepository: Memory overview and recent-memory listing reads.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from datetime import timezone
from typing import Any

from menhir.domain.namespace import (
    namespace_spellings,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.verbatim_skip_status import (
    effective_state_cypher,
    skip_projection_lookup_cypher,
)
from menhir.infrastructure.base.graph_reads import entity_read_fence_cypher
from menhir.infrastructure.cypher import (
    Cypher,
    EPISODE_NOT_ERASED,
    MEMORY_RETURN_FIELDS,
    memory_recency_cypher,
)
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.consolidation_queries import (
    automatic_lifecycle_protection_cypher,
)
from menhir.infrastructure.memory_queries_core import (
    MemoryQueryBase,
    STALE_PENDING_CONFLICT_DURATION,
    admission_provenance_state,
)

from menhir.infrastructure.startup_memory_reads import (
    STARTUP_READ_CLOCK,
    startup_memory_effective_cypher,
    startup_queue_twin_erasure_cypher,
)


def _iso_utc_or_none(value: Any) -> str | None:
    """Serialise a Neo4j DateTime / datetime / ISO string as an ISO-8601 UTC string."""

    if value is None:
        return None
    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, str):
        from menhir.infrastructure.telemetry.operator_warnings_store import parse_iso_utc

        value = parse_iso_utc(value)
        if value is None:
            return None
    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

class MemoryOverviewMixin(MemoryQueryBase):
    """Memory overview and recent-memory listing reads."""

    # --- Overview & listing -------------------------------------------------

    def fetch_memory_overview(self, namespace: str | None = None) -> dict[str, Any]:
        """Return high-level graph counts, optionally scoped to one silo (CF-33)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_memory_overview(namespace=namespace)

    def _fetch_memory_overview_neo4j(self, namespace: str | None = None) -> dict[str, Any]:
        """Return high-level graph counts, optionally scoped to one silo (CF-33).

        ``namespace=None`` counts every silo and is the default, because most callers of this are
        operational -- the scheduler's queue-health job and the metadata resource want the whole
        deployment. `get_memory_stats` passes the caller's (pinned) namespace so a tenant sees its
        own cardinality rather than the graph's.

        Scoping goes through the two domain helpers, never a predicate spelled here: ``:Entity`` /
        ``:Episodic`` match on graphiti's ``group_id`` (``namespace_to_group_ids``) while
        ``:TurnEvidence`` matches on its own ``namespace`` property (``namespace_spellings``).
        Both encode the same owner ruling, 2026-08-21: ``''`` and ``'default'`` are the SAME silo.

        Includes the admission-provenance pair (CF-229). `:TurnEvidence` capture and the
        `ADMITTED_ON` join it feeds are written by DIFFERENT callers, so the join can be dead while
        every unit test, every E2E and every health surface stays green -- which is exactly what
        happened: 576 turns captured, 0 edges drawn, and nothing said so. The two counts are
        reported side by side because neither is meaningful alone; it is their RATIO that reveals a
        producer that captures turns and never reports the pairing.
        """

        # Menhir's queue anchors carry `namespace` but no `group_id`, so the scope is the shared
        # tenancy predicate (namespace over group_id), not a bare group_id match.
        params: dict[str, Any] = {}
        node_filter = ""
        if namespace_spellings(namespace) is not None:
            node_filter = f" AND {tenant_scope_cypher('n')}"
            params.update(tenant_scope_params(namespace))

        rows = self.neo4j.execute(
            f"""
            MATCH (n)
            WHERE (n:Entity OR n:Episodic){node_filter}
            {skip_projection_lookup_cypher("n", "p")}
            WITH n, {effective_state_cypher("n", "p")} AS effective_state,
                 CASE WHEN n:Entity AND n.conflict_group_id IS NOT NULL
                      THEN {automatic_lifecycle_protection_cypher("n")}
                      ELSE false END AS conflict_live,
                 coalesce(n.conflict_pending_since, n.conflict_created_at) AS pending_since
            RETURN count(n) AS total_memories,
                   count(CASE WHEN n:Entity THEN 1 END) AS entity_count,
                   count(CASE WHEN n:Episodic THEN 1 END) AS episode_count,
                   count(CASE WHEN coalesce(n.user_flagged, false) THEN 1 END) AS flagged_count,
                   count(CASE WHEN n.scope = 'SESSION' THEN 1 END) AS session_count,
                   count(CASE WHEN n.scope = 'PERSISTENT' THEN 1 END) AS persistent_count,
                   count(CASE WHEN n.scope = 'PROMOTED' THEN 1 END) AS promoted_count,
                   count(CASE WHEN n:Episodic AND effective_state = 'PENDING' THEN 1 END) AS pending_count,
                   count(CASE WHEN n:Episodic AND effective_state = 'ENRICHING' THEN 1 END) AS enriching_count,
                   count(CASE WHEN n:Episodic AND effective_state = 'READY' THEN 1 END) AS ready_count,
                   count(CASE WHEN n:Episodic AND effective_state = 'FAILED' THEN 1 END) AS failed_count,
                   max(CASE WHEN n:Episodic AND effective_state = 'FAILED'
                            THEN n.processing_completed_at END) AS latest_failed_at,
                   count(DISTINCT CASE WHEN conflict_live
                                        AND n.conflict_status = 'pending_llm_review'
                                       THEN n.conflict_group_id END) AS pending_conflict_groups,
                   min(CASE WHEN conflict_live
                                 AND n.conflict_status = 'pending_llm_review'
                            THEN pending_since END) AS oldest_pending_conflict_at,
                   count(DISTINCT CASE WHEN conflict_live
                                        AND n.conflict_status = 'unresolved'
                                       THEN n.conflict_group_id END) AS unresolved_conflict_groups,
                   count(DISTINCT CASE WHEN conflict_live
                                        AND n.conflict_status = 'pending_llm_review'
                                        AND pending_since < datetime() - duration('{STALE_PENDING_CONFLICT_DURATION}')
                                       THEN n.conflict_group_id END) AS stale_pending_conflict_groups,
                   // When a group began needing attention: a member's confirmation (or detection,
                   // for a PROMOTED pair or a pre-stamp graph), or a pending member going stale.
                   // A new conflict needing attention moves this past an acknowledgement.
                   max(CASE
                         WHEN conflict_live AND n.conflict_status = 'unresolved'
                         THEN CASE WHEN n.conflict_confirmed_at IS NOT NULL
                                        AND (n.conflict_created_at IS NULL
                                             OR n.conflict_confirmed_at > n.conflict_created_at)
                                   THEN n.conflict_confirmed_at ELSE n.conflict_created_at END
                         WHEN conflict_live AND n.conflict_status = 'pending_llm_review'
                              AND pending_since < datetime() - duration('{STALE_PENDING_CONFLICT_DURATION}')
                         THEN pending_since + duration('{STALE_PENDING_CONFLICT_DURATION}')
                       END) AS latest_conflict_attention_at
            """,
            params or None,
        )
        # Separate statement: :TurnEvidence is neither :Entity nor :Episodic, so it cannot be
        # folded into the CASE aggregation above. Both counts come from label/type indexes.
        #
        # Scoped on `namespace`, NOT `group_id`: :TurnEvidence carries no group_id at all
        # (verified on the live graph -- 576 nodes, group_id absent on every one), so a group_id
        # predicate here would silently count zero and report a false `never_linked`.
        turn_spellings = namespace_spellings(namespace)
        admission_params: dict[str, Any] = {}
        turn_filter = edge_filter = ""
        if turn_spellings is not None:
            turn_filter = " WHERE t.namespace IN $ns"
            edge_filter = " WHERE t.namespace IN $ns"
            admission_params["ns"] = turn_spellings
        admission_rows = self.neo4j.execute(
            f"""
            CALL () {{ MATCH (t:TurnEvidence){turn_filter} RETURN count(t) AS turns }}
            CALL () {{ MATCH ()-[r:ADMITTED_ON]->(t:TurnEvidence){edge_filter} RETURN count(r) AS edges }}
            RETURN turns AS turn_evidence_count, edges AS admission_edge_count
            """,
            admission_params or None,
        )
        admission = admission_rows[0] if admission_rows else {}
        overview = dict(rows[0]) if rows else {
            "total_memories": 0,
            "entity_count": 0,
            "episode_count": 0,
            "flagged_count": 0,
            "session_count": 0,
            "persistent_count": 0,
            "promoted_count": 0,
            "pending_count": 0,
            "enriching_count": 0,
            "ready_count": 0,
            "failed_count": 0,
            "latest_failed_at": None,
            "pending_conflict_groups": 0,
            "oldest_pending_conflict_at": None,
            "unresolved_conflict_groups": 0,
            "stale_pending_conflict_groups": 0,
            "latest_conflict_attention_at": None,
        }
        overview["latest_failed_at"] = _iso_utc_or_none(overview.get("latest_failed_at"))
        overview["pending_conflict_groups"] = int(overview.get("pending_conflict_groups") or 0)
        overview["oldest_pending_conflict_at"] = _iso_utc_or_none(
            overview.get("oldest_pending_conflict_at")
        )
        overview["unresolved_conflict_groups"] = int(overview.get("unresolved_conflict_groups") or 0)
        overview["stale_pending_conflict_groups"] = int(
            overview.get("stale_pending_conflict_groups") or 0
        )
        overview["latest_conflict_attention_at"] = _iso_utc_or_none(
            overview.get("latest_conflict_attention_at")
        )
        overview["turn_evidence_count"] = int(admission.get("turn_evidence_count") or 0)
        overview["admission_edge_count"] = int(admission.get("admission_edge_count") or 0)
        overview["admission_provenance"] = admission_provenance_state(
            turn_evidence_count=overview["turn_evidence_count"],
            admission_edge_count=overview["admission_edge_count"],
        )
        return overview

    def fetch_recent_memories(
        self, limit: int = 10, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the most recently accessed or created memory nodes."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_recent_memories(
            limit=limit, namespace=namespace
        )

    def _fetch_recent_memories_impl(
        self, limit: int = 10, namespace: str | None = None, *, native: bool = False
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 50))
        where = [
            "(n:Entity OR n:Episodic)",
            non_structural_memory_cypher("n"),
            EPISODE_NOT_ERASED,
            startup_memory_effective_cypher("n", native=native),
            *([] if native else [default_recall_visibility_cypher("n", native=False)]),
            # Legacy raw-capture copies duplicate a source episode's text (#662).
            "NOT coalesce(n['raw_capture'], false)",
        ]
        params: dict[str, Any] = {"limit": safe_limit}
        if namespace is not None and str(namespace).strip():
            # S3.5.2/F02: the shared tenant predicate (group_id-only and legacy default-silo
            # rows resolve the same way as every other read), not a raw namespace compare.
            where.append(verified_memory_scope_cypher("n"))
        params.update(tenant_scope_params(namespace.strip() or None if namespace is not None else None))
        if native:
            params.update(FALKOR.now_params(STARTUP_READ_CLOCK))
        builder = Cypher().match("(n)").where(*where)
        if native:
            builder.with_clause(
                f"n, ({default_recall_visibility_cypher('n', native=True)}) AS _vis"
            ).where("_vis")
        builder.raw(entity_read_fence_cypher("n"))
        builder.raw(startup_queue_twin_erasure_cypher())
        builder.with_clause("n, max(CASE WHEN _qerased THEN 1 ELSE 0 END) AS _erased_twins")
        builder.where("_erased_twins = 0")
        query = (builder
            .with_clause(f"n, {memory_recency_cypher(native=native)} AS recency")
            .return_fields(MEMORY_RETURN_FIELDS)
            .order_by("recency IS NOT NULL DESC, recency DESC, n.uuid")
            .limit()
            .build())
        return self.neo4j.execute(query, params=params)
