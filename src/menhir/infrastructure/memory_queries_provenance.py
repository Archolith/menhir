"""Part of MemoryQueryRepository: Temporal facts, provenance, receipts, and adjacency reads for recall candidates.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from menhir.domain.namespace import (
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    marker_native_match_cypher,
)
from menhir.infrastructure.cypher import (
    Cypher,
    FACT_TEMPORAL_FIELDS,
    FACT_NOT_REDERIVE_PENDING,
    memory_timestamp_cypher,
    SHADOW_CANDIDATE_FACT_EDGE_FIELDS,
)
from menhir.infrastructure.memory_queries_core import MemoryQueryBase


class MemoryProvenanceMixin(MemoryQueryBase):
    """Temporal facts, provenance, receipts, and adjacency reads for recall candidates."""

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Fetch bi-temporal fact-edge state for candidate entity nodes."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_temporal_facts(
            node_uuids, namespace=namespace
        )

    def _fetch_temporal_facts_impl(
        self, node_uuids: list[str], *, namespace: str | None = None, native: bool = False,
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        if native:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND {tenant_scope_cypher('r')}"
                )
                .with_clause(
                    f"n, r, m, "
                    f"NOT {memory_retired_cypher('n', native=True)} AS _n_active, "
                    f"NOT {memory_retired_cypher('m', native=True)} AS _m_active"
                )
                .where("_n_active AND _m_active")
                .return_fields(FACT_TEMPORAL_FIELDS)
                .order_by("n.uuid, r.created_at IS NULL, r.created_at DESC, r.fact, r.valid_at, r.invalid_at, r.uuid")
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND NOT {memory_retired_cypher('n', native=False)} "
                    f"AND NOT {memory_retired_cypher('m', native=False)} "
                    f"AND {tenant_scope_cypher('r')}"
                )
                .return_fields(FACT_TEMPORAL_FIELDS)
                .order_by("n.uuid, r.created_at IS NULL, r.created_at DESC, r.fact, r.valid_at, r.invalid_at, r.uuid")
                .build())
        return self.neo4j.execute(
            query, params={"uuids": node_uuids, **tenant_scope_params(namespace)},
        )

    def fetch_candidate_fact_edges(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Fetch fact-EDGE identity (not just node state) for candidate entity nodes.

        Stage 1 of shadow-mode context composition
        (.agent/archive/plans/menhir-context-composition-production-integration.md) selects at
        fact-edge granularity, not entity granularity -- one entity can carry many
        competing fact-edges (e.g. "Rachel moved to Chicago" / "Rachel moved to Austin" /
        "Rachel moved to the suburbs" are three distinct RELATES_TO edges on the same
        Rachel node). fetch_temporal_facts() above returns only node_uuid + fact text +
        timestamps, which collapses those three into indistinguishable rows under one
        node_uuid. This returns the edge's own uuid plus both endpoints' uuid/name so a
        caller can tell which specific claim was selected.
        """
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_candidate_fact_edges(node_uuids)

    def _fetch_candidate_fact_edges_impl(
        self, node_uuids: list[str], *, native: bool = False
    ) -> list[dict[str, object]]:
        if not node_uuids:
            return []
        if native:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING}"
                )
                .with_clause(
                    f"n, r, m, "
                    f"NOT {memory_retired_cypher('n', native=True)} AS _n_active, "
                    f"NOT {memory_retired_cypher('m', native=True)} AS _m_active"
                )
                .where("_n_active AND _m_active")
                .return_fields(SHADOW_CANDIDATE_FACT_EDGE_FIELDS)
                .build())
        else:
            query = (Cypher()
                .match("(n:Entity)-[r:RELATES_TO]-(m:Entity)")
                .where(
                    f"n.uuid IN $uuids AND {self._fact_text_present} AND {FACT_NOT_REDERIVE_PENDING} "
                    f"AND NOT {memory_retired_cypher('n', native=False)} "
                    f"AND NOT {memory_retired_cypher('m', native=False)}"
                )
                .return_fields(SHADOW_CANDIDATE_FACT_EDGE_FIELDS)
                .build())
        return self.neo4j.execute(query, params={"uuids": node_uuids})

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope).

        Unions independent graph signals per node, each as a pattern comprehension so there is
        no cartesian blow-up across them:
          - first-class ``SUPPORTED_BY`` :Evidence kinds (the L4 provenance model),
          - the ``structure_project`` of every structural node the candidate is ``ANCHORED_TO``
            (drives both the ``file`` evidence anchor and the candidate's project scope),
          - the ``structure_path`` of every structural node the candidate is ``ANCHORED_TO``
            (provides the file path for each anchor),
          - the ``source`` of episodes that ``MENTIONS`` the node.
        Mapping source labels -> evidence kinds, the project pick, and the final union are
        applied in the service layer (domain policy), not here -- raw signals only."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_candidate_provenance(node_uuids, namespace=namespace)

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None
    ) -> list[dict[str, object]]:
        """Raw "who said it" signals for recall result ids, in ONE batched query.

        Each id resolves as exactly one of: an Entity (contributing episodes are the
        ``MENTIONS`` episodes), a RELATES_TO fact edge (episodes whose uuid is in
        ``r.episodes``), or a pending anchor (the anchor is itself the episode). Entities and
        edges are tenant-scoped to ``namespace`` (no filter when None);
        anchors are scoped the same way.

        Per contributing Graphiti episode the query joins Menhir's receipt anchor
        (``receipt.resolved_episode_uuid = epi.uuid``, indexed; see ``fetch_node_receipts``):
        source is ``coalesce(receipt.source, epi.source)`` (Graphiti stamps a placeholder
        ``'message'`` on ``epi`` until Menhir overwrites it, so the receipt wins), first-seen is
        ``coalesce(receipt.reference_time, epi.valid_at, epi.created_at)`` and the turn ids come
        from the receipt's ``ADMITTED_ON`` edges. Returns one row per matched id with
        ``uuid``, ``sources`` (distinct, may include null), ``first_seen_at`` (min, string) and
        ``turn_evidence_ids`` (distinct, at most 5). Ids matching nothing, and entities or edges
        with no contributing episode (Views, projection- or scan-built nodes), return no row, so
        they carry no provenance and no label. Raw signals only -- classification is in the
        domain (``derive_recall_provenance``)."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_result_provenance(uuids, namespace)

    def _fetch_result_provenance_impl(
        self, uuids: list[str], namespace: str | None, *, native: bool = False
    ) -> list[dict[str, object]]:
        if not uuids:
            return []
        query = f"""
            UNWIND $uuids AS id
            CALL {{
              WITH id
              MATCH (n:Entity {{uuid: id}}) WHERE {tenant_scope_cypher('n')}
              MATCH (epi:Episodic)-[:MENTIONS]->(n)
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH ()-[r:RELATES_TO {{uuid: id}}]->() WHERE {tenant_scope_cypher('r')}
              MATCH (epi:Episodic) WHERE epi.uuid IN r.episodes
              RETURN epi AS epi, null AS anchor
              UNION
              WITH id
              MATCH (a:Episodic {{uuid: id}}) WHERE {tenant_scope_cypher('a')}
              RETURN null AS epi, a AS anchor
            }}
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
            WITH id, epi, coalesce(receipt, anchor) AS rec
            WITH id, rec,
                 coalesce(rec.source, epi.source) AS source,
                 coalesce({memory_timestamp_cypher('rec.reference_time')},
                          {memory_timestamp_cypher('epi.valid_at')},
                          {memory_timestamp_cypher('epi.created_at')}) AS first_seen
            WITH id,
                 collect(DISTINCT source) AS sources,
                 min(first_seen) AS first_seen_dt,
                 collect({{rec: rec, fs: first_seen}}) AS eps
            UNWIND eps AS e
            WITH id, sources, first_seen_dt, e ORDER BY e.fs
            WITH id, sources, first_seen_dt, collect(e.rec)[0..5] AS earliest
            RETURN id AS uuid, sources, toString(first_seen_dt) AS first_seen_at,
                   reduce(acc = [], r IN earliest |
                          acc + [ (r)-[:ADMITTED_ON]->(t:TurnEvidence) | t.turn_id ])
                     AS all_turn_ids
        """
        if native:
            # Keep relationship joins inside each UNION branch: the native planner cannot
            # resolve node/property filters against aliases exported by a correlated UNION.
            episode_receipt = """
                OPTIONAL MATCH (receipt:Episodic {resolved_episode_uuid: epi.uuid})
                OPTIONAL MATCH (receipt)-[:ADMITTED_ON]->(t:TurnEvidence)
                RETURN epi.uuid AS episode_uuid, receipt.uuid AS receipt_uuid,
                       coalesce(receipt.source, epi.source) AS source,
                       toString(coalesce(receipt.reference_time, epi.valid_at, epi.created_at)) AS first_seen,
                       collect(DISTINCT t.turn_id) AS turn_ids
            """
            query = f"""
                UNWIND $uuids AS id
                CALL {{
                    WITH id
                    MATCH (n:Entity {{uuid:id}}) WHERE {tenant_scope_cypher('n')}
                    MATCH (epi:Episodic)-[:MENTIONS]->(n)
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH ()-[r:RELATES_TO {{uuid:id}}]->() WHERE {tenant_scope_cypher('r')}
                    UNWIND coalesce(r.episodes, []) AS episode_id
                    WITH DISTINCT id, episode_id
                    MATCH (epi:Episodic {{uuid:episode_id}})
                    {episode_receipt}
                    UNION
                    WITH id
                    MATCH (a:Episodic {{uuid:id}}) WHERE {tenant_scope_cypher('a')}
                    OPTIONAL MATCH (a)-[:ADMITTED_ON]->(t:TurnEvidence)
                    RETURN null AS episode_uuid, a.uuid AS receipt_uuid, a.source AS source,
                           toString(a.reference_time) AS first_seen, collect(DISTINCT t.turn_id) AS turn_ids
                }}
                WITH id, collect(DISTINCT source) AS sources, min(first_seen) AS first_seen_at,
                     collect({{fs:first_seen, turns:turn_ids, receipt:receipt_uuid}}) AS eps
                UNWIND eps AS e
                WITH id, sources, first_seen_at, e ORDER BY e.fs
                WITH id, sources, first_seen_at, collect(CASE WHEN e.receipt IS NOT NULL THEN e.turns END)[0..5] AS earliest
                RETURN id AS uuid, sources, first_seen_at,
                       reduce(acc=[], turns IN earliest | acc + turns) AS all_turn_ids
            """
        rows = self.neo4j.execute(
            query,
            params={"uuids": uuids, **tenant_scope_params(namespace)},
            timeout_s=10.0,
        )
        for row in rows:
            seen: list[object] = []
            for t in row.pop("all_turn_ids", None) or []:
                if t is not None and t not in seen:
                    seen.append(t)
            row["turn_evidence_ids"] = seen[:5]
        return rows

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node (the "show me the sources" read): the source episodes that
        ``MENTIONS`` it, its first-class ``SUPPORTED_BY`` :Evidence, and its ``ANCHORED_TO``
        structural paths. Returns None when no node has that uuid (or, with ``namespace``, none
        in that namespace; mentioning episodes of another namespace are not returned).

        Each episode also carries ``episode_id``: the uuid of Menhir's receipt node for that
        write (#92). The node that MENTIONS an entity is the one Graphiti mints inside
        ``add_episode``; the ``episode_id`` a caller was handed names Menhir's own anchor, which
        records the Graphiti uuid as ``resolved_episode_uuid`` when enrichment completes. Without
        the reverse lookup here, provenance names a uuid the caller has never seen and cannot
        match to its receipt. ``episode_id`` is null for episodes enriched before the anchor
        recorded it, or by a path that does not.

        The receipt lookup runs once per mentioning episode and is re-aggregated before the
        evidence/anchor comprehensions, so the three signals stay independent (no cartesian
        blow-up). ``episodic_resolved_episode_uuid_idx`` backs the lookup; without it this is a
        label scan per episode."""
        from menhir.infrastructure.graph_backend import build_graph_backend

        return (self._backend or build_graph_backend(self.neo4j)).fetch_node_receipts(
            node_uuid, namespace=namespace
        )

    def fetch_adjacency_pairs(
        self,
        candidate_uuids: list[str],
        context_uuids: list[str] | None = None,
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Read each eligible physical edge once; no write/reinforcement policy here.

        Explicitly scoped reads require known membership for both endpoints and the
        relationship. A legacy relationship with no stamp of its own counts when both
        endpoints are in the same silo. An omitted scope keeps the established unscoped
        traversal.
        """
        all_uuids = list(dict.fromkeys(candidate_uuids + (context_uuids or [])))
        if not candidate_uuids or len(all_uuids) < 2:
            return []
        # CF-247: retain the shared typed edge set used by the reinforcement writer.
        # Canonical orientation removes the reverse traversal without merging distinct
        # parallel relationships (DISTINCT retains the physical relationship variable).
        query = f"""
            MATCH (a)-[r:{adjacency_edge_pattern()}]-(b)
            WHERE a.uuid IN $all_uuids AND b.uuid IN $all_uuids
              AND (a.uuid IN $candidate_uuids OR b.uuid IN $candidate_uuids)
              AND a.uuid < b.uuid
              AND {verified_memory_scope_cypher("a")}
              AND {verified_memory_scope_cypher("b")}
              AND ({verified_memory_scope_cypher("r")}
                   OR (r.namespace IS NULL AND r.group_id IS NULL
                       AND {same_memory_scope_cypher("a", "b", dialect=self._dialect)}))
              AND {entity_not_withheld_cypher("a")}
              AND {entity_not_withheld_cypher("b")}
              AND {entity_not_withheld_cypher("r")}
            WITH a, b, r,
                 NOT {memory_retired_cypher("a", native=self._dialect.native)} AS a_active,
                 NOT {memory_retired_cypher("b", native=self._dialect.native)} AS b_active
            WHERE a_active AND b_active
              AND NOT {stored_memory_retired_cypher("r")}
              AND coalesce(a.scope, 'PERSISTENT') <> 'CANDIDATE'
              AND coalesce(b.scope, 'PERSISTENT') <> 'CANDIDATE'
              AND coalesce(a.freshness, 'ACTIVE') <> 'GONE'
              AND coalesce(b.freshness, 'ACTIVE') <> 'GONE'
            {marker_native_match_cypher("a", "_ema")}
            {marker_native_match_cypher("b", "_emb")}
            {marker_native_match_cypher("r", "_emr")}
            {fence_idle_match_cypher("a", fence_var="_efa")}
            {fence_idle_match_cypher("b", fence_var="_efb")}
            {fence_idle_match_cypher("r", fence_var="_efr")}
              AND (r.namespace IS NOT NULL OR r.group_id IS NOT NULL)
            WITH a, b, r, _ema, _emb, _emr, _efa, _efb, _efr
            WHERE _ema IS NULL AND _emb IS NULL AND _emr IS NULL
              AND {fence_idle_cypher("_efa")} AND {fence_idle_cypher("_efb")}
              AND {fence_idle_cypher("_efr")}
            WITH DISTINCT a, b, r
            RETURN a.uuid AS source, b.uuid AS target,
                   r.weight AS weight, r.uuid AS edge_uuid,
                   toString(r.valid_at) AS valid_at, toString(r.invalid_at) AS invalid_at,
                   toString(r.created_at) AS created_at, toString(r.expired_at) AS expired_at
            """
        params = {
            "all_uuids": all_uuids,
            "candidate_uuids": list(dict.fromkeys(candidate_uuids)),
            **tenant_scope_params(namespace),
            **same_memory_scope_params(),
        }
        return self.neo4j.execute(query, params=params)
