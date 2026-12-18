"""Pending/assertion/provenance reads and timeline resolution.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from typing import Any


class PendingReadMixin:
    """Pending/assertion/provenance reads and timeline resolution."""

    def count_pending_episodes(self, session_id: str | None = None) -> int:
        """Count SESSION-scoped episodes currently in PENDING or ENRICHING state."""
        from menhir.infrastructure.cypher import Cypher

        params: dict[str, Any] = {}
        if session_id is not None:
            params["session_id"] = session_id
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where("n.scope = 'SESSION'", "n.processing_state IN ['PENDING', 'ENRICHING']")
            .where_if(session_id is not None, "n.session_id = $session_id")
            .return_raw("count(n) AS pending")
            .build()
        )
        rows = self._store.execute(query, params=params)
        return int(rows[0].get("pending", 0)) if rows else 0

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate scoring/display fields for surfaced :TypedAssertion observations by id."""
        if not assertion_ids:
            return []
        return self._store.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id IN $ids
              AND NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
            RETURN a.assertion_id AS assertion_id, a.stated_span AS stated_span,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.namespace AS namespace, a.evidence_tier AS evidence_tier,
                   a.operation AS operation, a.value AS value, toString(a.valid_at) AS valid_at
            """,
            params={"ids": list(assertion_ids)},
        )

    def fetch_candidate_provenance(self, node_uuids: list[str]) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope)."""
        if not node_uuids:
            return []
        query = """
            MATCH (n:Entity) WHERE n.uuid IN $uuids
            OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
            OPTIONAL MATCH (q:Episodic)
              WHERE q.resolved_episode_uuid = epi.uuid
                AND q.evidence_projection_of IS NOT NULL
                AND (
                  (coalesce(q.namespace, q.group_id, '') IN ['', 'default']
                   AND coalesce(epi.namespace, epi.group_id, '') IN ['', 'default'])
                  OR coalesce(q.namespace, q.group_id, '') = coalesce(epi.namespace, epi.group_id, '')
                )
            WITH n, epi,
                 coalesce(epi.evidence_projection_of, q.evidence_projection_of) AS projection_turn_id
            OPTIONAL MATCH (t:TurnEvidence {turn_id: projection_turn_id})
            WITH n,
                 collect(CASE
                   WHEN projection_turn_id IS NOT NULL
                        AND (t IS NULL
                             OR replace(toLower(trim(coalesce(t.source_kind, ''))), '-', '_') = 'agent_quoted')
                   THEN 'agent_quoted'
                   ELSE epi.source
                 END) AS episode_sources
            WITH n, episode_sources,
                 [ (n)-[r]-()
                   WHERE type(r) = $relates_to_type
                     AND r[$fact_key] IS NOT NULL AND trim(toString(r[$fact_key])) <> ''
                     AND NOT coalesce(r[$rederive_pending_key], false)
                     AND (
                       (coalesce(r.namespace, r.group_id, '') IN ['', 'default']
                        AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                       OR coalesce(r.namespace, r.group_id, '') = coalesce(n.namespace, n.group_id, '')
                     )
                   | {
                       valid_at: toString(r[$valid_at_key]),
                       invalid_at: toString(r[$invalid_at_key]),
                       expired_at: toString(r[$expired_at_key])
                     } ] AS _fe
            WITH n, _fe, episode_sources,
                 [e IN _fe WHERE e.expired_at IS NULL] AS _active_fe
            RETURN n.uuid AS uuid,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | ev[$evidence_kind_key] ] AS evidence_node_kinds,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_project ] AS anchor_projects,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths,
                   episode_sources,
                   [ (wa)-[about_rel]->(n)
                     WHERE type(about_rel) = $about_type
                       AND $wa_label IN labels(wa)
                       AND (
                         (coalesce(wa[$wa_ns_key], '') IN ['', 'default']
                          AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                         OR coalesce(wa[$wa_ns_key], '') = coalesce(n.namespace, n.group_id, '')
                       )
                     | {
                         status: wa[$wa_status_key],
                         artifact_type: wa[$wa_type_key],
                         superseded_by: head([ (rep)-[sup_rel]->(wa)
                                               WHERE type(sup_rel) = $supersedes_type
                                                 AND $wa_label IN labels(rep)
                                               | rep[$wa_uuid_key] ])
                       } ] AS work_artifacts,
                   {
                     total: size(_fe),
                     active: size(_active_fe),
                     expired: size(_fe) - size(_active_fe),
                     valid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.valid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.valid_at]
                       ELSE []
                     END,
                     invalid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) <= 64
                            AND all(e IN _active_fe WHERE e.invalid_at IS NOT NULL)
                       THEN [e IN _active_fe | e.invalid_at]
                       ELSE []
                     END
                   } AS fact_temporal
        """
        return self._store.execute(
            query,
            params={
                "uuids": node_uuids,
                "relates_to_type": "RELATES_TO",
                "fact_key": "fact",
                "rederive_pending_key": "rederive_pending",
                "valid_at_key": "valid_at",
                "invalid_at_key": "invalid_at",
                "expired_at_key": "expired_at",
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "wa_label": "WorkArtifact",
                "about_type": "ABOUT",
                "supersedes_type": "SUPERSEDES",
                "wa_ns_key": "namespace",
                "wa_status_key": "status",
                "wa_type_key": "artifact_type",
                "wa_uuid_key": "artifact_uuid",
            },
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, Any]]:
        """Resolve a subject thread anchor among visible non-View :Entity nodes in scope."""
        from menhir.domain.namespace import (
            namespace_spellings,
            tenant_scope_params,
            tenant_scope_prefilter_cypher,
            verified_memory_scope_cypher,
        )
        from menhir.domain.recall_visibility import default_recall_visibility_cypher
        from menhir.infrastructure.cypher import non_derived_view_cypher
        from menhir.infrastructure.timeline_read_guards import (
            timeline_node_visible_cypher,
            timeline_read_fence_cypher,
        )

        where = [
            "(n.uuid = $subject OR (n.name IS NOT NULL AND toLower(n.name) = toLower($subject)))",
            non_derived_view_cypher("n"),
            timeline_node_visible_cypher("n"),
            default_recall_visibility_cypher("n", include_retired=True, native=False),
        ]
        params: dict[str, Any] = {"subject": str(subject).strip(), "limit": 5}
        params.update(tenant_scope_params(namespace))
        if namespace_spellings(namespace) is not None:
            where.insert(0, tenant_scope_prefilter_cypher("n"))
        where.append(verified_memory_scope_cypher("n"))
        query = f"""
            MATCH (n:Entity)
            WHERE {" AND ".join(where)}
            {timeline_read_fence_cypher("n", "n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name
            ORDER BY uuid
            LIMIT $limit
        """
        return self._store.execute(query, params=params)

    def list_pending_derived_rederive(self, limit: int) -> list[dict[str, Any]]:
        """Pending DerivedRederiveRepair nodes, oldest first; deferred items go behind the rest."""
        rows = self._store.execute(
            """
            MATCH (rr:DerivedRederiveRepair)
            WHERE rr.status = 'pending'
            RETURN rr.repair_key AS repair_key, rr.item_uuid AS item_uuid,
                   rr.item_kind AS item_kind, rr.namespace AS namespace,
                   coalesce(rr.attempts, 0) AS attempts
            ORDER BY coalesce(rr.deferred_at, rr.created_at) ASC, rr.repair_key ASC
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [dict(row) for row in rows]

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node: mentioning episodes, SUPPORTED_BY evidence, and ANCHORED_TO paths."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        query = f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE {tenant_scope_cypher("n")}
            OPTIONAL MATCH (epi:Episodic)-[:MENTIONS]->(n)
              WHERE {tenant_scope_cypher("epi")}
            OPTIONAL MATCH (receipt:Episodic)
              WHERE epi IS NOT NULL AND receipt.resolved_episode_uuid = epi.uuid
                AND {tenant_scope_cypher("receipt")}
            WITH n,
                 [ e IN collect(
                     CASE WHEN epi IS NULL THEN null ELSE
                       {{uuid: epi.uuid, source: epi.source, content: epi.content,
                        created_at: epi.created_at, episode_id: receipt.uuid}}
                     END
                   ) WHERE e IS NOT NULL ] AS episodes
            RETURN n.uuid AS uuid,
                   coalesce(n['view_name'], n.name) AS name,
                   n.view_kind AS view_kind,
                   episodes,
                   [ (n)-[supported_by]->(ev:Evidence)
                     WHERE type(supported_by) = $supported_by_type
                     | {{kind: ev[$evidence_kind_key], ref: ev[$evidence_ref_key]}} ] AS evidence,
                   [ (n)-[:ANCHORED_TO]->(st:Entity)
                     WHERE st.structure_role IS NOT NULL | st.structure_path ] AS anchor_paths
        """
        rows = self._store.execute(
            query,
            params={
                "uuid": node_uuid,
                "supported_by_type": "SUPPORTED_BY",
                "evidence_kind_key": "kind",
                "evidence_ref_key": "ref",
                **tenant_scope_params(namespace),
            },
        )
        return dict(rows[0]) if rows else None

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, Any]]]:
        """RELATES_TO facts attached to the page's episodes, grouped per episode."""
        from menhir.domain.namespace import (
            same_memory_scope_cypher,
            same_memory_scope_params,
            tenant_scope_cypher,
            tenant_scope_params,
            verified_memory_scope_cypher,
        )
        from menhir.infrastructure.cypher import FACT_NOT_REDERIVE_PENDING
        from menhir.infrastructure.timeline_read_guards import (
            timeline_eligible_twins_cypher,
            timeline_node_visible_cypher,
            timeline_read_fence_cypher,
        )

        safe_uuids = [u for u in episode_uuids if u][:50]
        if not safe_uuids:
            return {}
        query = f"""
            UNWIND $episode_uuids AS episode_uuid
            MATCH (ep:Episodic {{uuid: episode_uuid}})
            WHERE ep.valid_at IS NOT NULL AND coalesce(ep.processing_state, '') <> 'FAILED'
              AND {verified_memory_scope_cypher("ep")}
              AND {timeline_node_visible_cypher("ep")}
            {timeline_read_fence_cypher("ep", "ep, episode_uuid")}
            {timeline_eligible_twins_cypher(self.dialect, episode="ep", carrying="ep, episode_uuid")}
            WITH DISTINCT ep, episode_uuid
            MATCH (ep)-[:MENTIONS]->(:Entity)-[r:RELATES_TO]-(:Entity)
            WHERE episode_uuid IN coalesce(r.episodes, [])
              AND {FACT_NOT_REDERIVE_PENDING}
              AND {tenant_scope_cypher("r")} AND {same_memory_scope_cypher("ep", "r", dialect=self.dialect)}
            WITH DISTINCT episode_uuid, r
            ORDER BY r.valid_at
            WITH episode_uuid, collect({{
                fact: r.fact,
                valid_at: toString(r.valid_at),
                invalid_at: toString(r.invalid_at),
                expired_at: toString(r.expired_at)
            }})[0..20] AS facts
            RETURN episode_uuid, facts
        """
        params: dict[str, Any] = {
            "episode_uuids": safe_uuids,
            **tenant_scope_params(namespace),
            **same_memory_scope_params(),
        }
        rows = self._store.execute(query, params=params)
        return {str(row["episode_uuid"]): list(row.get("facts") or []) for row in rows}
