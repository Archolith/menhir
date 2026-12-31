"""Memory-by-uuid, structure listings, candidate provenance, and timeline facts.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

class ReadsProvenanceMixin:
    """Memory-by-uuid, structure listings, candidate provenance, and timeline facts."""

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Find one entity or episode, optionally scoped to a namespace."""
        from menhir.infrastructure.withheld_memory import fetch_memory_row

        return fetch_memory_row(self._store, node_uuid, namespace)

    def get_project_root_path(self, project_name: str) -> str | None:
        """Read the last scanned root. A cross-project reference alone has no root."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_project: $name, structure_role: 'project'})
            RETURN n.root_path AS root_path
            """,
            {"name": project_name},
        )
        return str(rows[0]["root_path"]) if rows and rows[0].get("root_path") else None

    def get_structure_existing_names(self, project_name: str, project_id: str) -> list[str]:
        """Other structure names *project_id* already owns, for the pre-scan rename refusal."""
        from menhir.infrastructure.structure_write_fence import structure_existing_names

        return structure_existing_names(self._store, project_name, project_id)

    def list_structure_projects(self) -> list[dict[str, Any]]:
        """Return all ingested structural project entities."""
        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            OPTIONAL MATCH (pi:ProjectIdentity {project_id: n.structure_project_id})
            RETURN n.structure_project AS name, n.content AS description,
                   pi.last_write_by AS lw_by, pi.last_write_source AS lw_source,
                   pi.last_write_auth AS lw_auth, pi.last_write_at AS lw_at,
                   coalesce(properties(n)['stack'], '') AS stack,
                   coalesce(properties(n)['root_path'], '') AS root_path,
                   properties(n)['files_eligible'] AS files_eligible,
                   properties(n)['files_indexed'] AS files_indexed,
                   coalesce(properties(n)['partial_index'], false) AS partial_index,
                   properties(n)['files_unfollowed_imports'] AS files_unfollowed_imports,
                   coalesce(pi.bound_host, '') AS bound_host,
                   coalesce(properties(n)['indexed_commit'], '') AS indexed_commit,
                   coalesce(properties(n)['indexed_dirty'], false) AS indexed_dirty,
                   properties(n)['folders_total'] AS folders_total,
                   properties(n)['folders_pending'] AS folders_pending,
                   properties(n)['structure_revision'] AS structure_revision,
                   properties(n)['scanner_schema'] AS scanner_schema
            ORDER BY name
            """,
        )
        return [
            {
                "name": str(r["name"]),
                "description": str(r.get("description", "")),
                "stack": str(r.get("stack", "")),
                "root_path": str(r.get("root_path", "")),
                "files_eligible": r.get("files_eligible"),
                "files_indexed": r.get("files_indexed"),
                "partial_index": bool(r.get("partial_index")),
                "files_unfollowed_imports": r.get("files_unfollowed_imports"),
                "bound_host": str(r.get("bound_host") or ""),
                "indexed_commit": str(r.get("indexed_commit") or ""),
                "indexed_dirty": bool(r.get("indexed_dirty")),
                "folders_total": int(r.get("folders_total") or 0),
                "folders_pending": int(r.get("folders_pending") or 0),
                "structure_revision": r.get("structure_revision"),
                "first_scan": bool(r.get("folders_pending")) and r.get("scanner_schema") is None,
                "last_write": (
                    {
                        "by": r.get("lw_by"),
                        "source": r.get("lw_source"),
                        "auth": r.get("lw_auth"),
                        "at": r.get("lw_at"),
                    }
                    if r.get("lw_by") is not None
                    else None
                ),
            }
            for r in rows
            if r.get("name")
        ]

    def remote_structure_project_names(self) -> set[str]:
        """Names of structure projects whose identity is bound to a remote host (any state)."""
        from menhir.infrastructure.project_identity_binding import REMOTE_HOST_PREFIX

        rows = self._store.execute(
            """
            MATCH (n:Entity {structure_role: 'project'})
            MATCH (p:ProjectIdentity {project_id: n.structure_project_id})
            WHERE p.bound_host STARTS WITH $remote_prefix
            RETURN DISTINCT n.structure_project AS name
            """,
            {"remote_prefix": REMOTE_HOST_PREFIX},
        )
        return {str(r["name"]) for r in rows if r.get("name")}

    def list_orphan_structure_projects(self) -> list[dict[str, Any]]:
        """Return structure_project values that have entities but no project entity."""
        rows = self._store.execute(
            """
            MATCH (n:Entity)
            WHERE n.structure_project IS NOT NULL
            WITH n.structure_project AS name,
                 collect(DISTINCT n.structure_role) AS roles,
                 count(*) AS entities
            WHERE NOT ('project' IN roles)
            RETURN name, entities
            ORDER BY entities DESC, name
            """,
        )
        return [
            {"name": str(r["name"]), "entities": int(r.get("entities", 0))}
            for r in rows
        ]

    def list_dirty_files(
        self, *, project: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Files currently marked dirty by a filesystem/tool event."""
        rows = self._store.execute(
            """
            MATCH (f:Entity {structure_role: 'file'})
            WHERE f.structure_dirty = true
              AND ($project IS NULL OR f.structure_project = $project)
            RETURN f.structure_project AS project, f.structure_path AS path,
                   toString(f.dirty_at) AS dirty_at, f.last_event_op AS operation,
                   f.last_event_source_client AS source_client
            ORDER BY f.dirty_at DESC
            LIMIT $limit
            """,
            params={"project": project, "limit": int(limit)},
        )
        return [dict(r) for r in rows]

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

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance for the frontier oracle/warden path (evidence + scope)."""
        if not node_uuids:
            return []
        from menhir.domain.namespace import same_memory_scope_params, tenant_scope_params
        from menhir.infrastructure.base.candidate_provenance import (
            candidate_provenance_admission_cypher,
            ends_later_from_day,
        )
        from menhir.infrastructure.cypher_dialect import FALKOR

        query = candidate_provenance_admission_cypher(FALKOR) + """
            WITH n, episode_sources, evidence_node_kinds,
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
                       expired_at: toString(r[$expired_at_key]),
                       ended_by_reason: r[$ended_by_reason_key]
                     } ] AS _fe
            WITH n, _fe, episode_sources, evidence_node_kinds,
                 [e IN _fe WHERE e.expired_at IS NULL] AS _active_fe
            WITH n, _fe, _active_fe, episode_sources, evidence_node_kinds,
                 [ (n)-[:ANCHORED_TO]->(st_proj:Entity)
                   WHERE st_proj.structure_role IS NOT NULL | st_proj.structure_project ] AS anchor_projects,
                 [ (n)-[:ANCHORED_TO]->(st_path:Entity)
                   WHERE st_path.structure_role IS NOT NULL | st_path.structure_path ] AS anchor_paths
            WITH n, _fe, _active_fe, episode_sources, evidence_node_kinds,
                 anchor_projects, anchor_paths,
                 [ (wa)-[about_rel]->(n)
                   WHERE type(about_rel) = $about_type
                     AND $wa_label IN labels(wa)
                     AND (
                       (coalesce(wa[$wa_ns_key], '') IN ['', 'default']
                        AND coalesce(n.namespace, n.group_id, '') IN ['', 'default'])
                       OR coalesce(wa[$wa_ns_key], '') = coalesce(n.namespace, n.group_id, '')
                     )
                   | wa ] AS _about_wa
            WITH n, _fe, _active_fe, episode_sources, evidence_node_kinds,
                 anchor_projects, anchor_paths,
                 [ wa IN _about_wa
                   | {
                       status: wa[$wa_status_key],
                       artifact_type: wa[$wa_type_key],
                       superseded_by: head([ (rep)-[sup_rel]->(wa)
                                             WHERE type(sup_rel) = $supersedes_type
                                               AND $wa_label IN labels(rep)
                                             | rep[$wa_uuid_key] ])
                     } ] AS work_artifacts
            RETURN n.uuid AS uuid,
                   evidence_node_kinds,
                   anchor_projects,
                   anchor_paths,
                   episode_sources,
                   work_artifacts,
                   {
                     total: size(_fe),
                     active: size(_active_fe),
                     expired: size(_fe) - size(_active_fe),
                     ends_later: [e IN _fe
                       WHERE e.expired_at IS NOT NULL AND e.valid_at IS NOT NULL
                         AND left(e.invalid_at, 10) >= $ends_later_from
                       | {valid_at: e.valid_at, invalid_at: e.invalid_at,
                          ended_by_reason: e.ended_by_reason}],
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
                     END,
                     all_valid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) < size(_fe) AND size(_fe) <= 64
                            AND all(e IN _fe WHERE e.valid_at IS NOT NULL)
                       THEN [e IN _fe | e.valid_at]
                       ELSE []
                     END,
                     all_invalid_ats: CASE
                       WHEN size(_active_fe) > 0 AND size(_active_fe) < size(_fe) AND size(_fe) <= 64
                            AND all(e IN _fe WHERE e.invalid_at IS NOT NULL)
                       THEN [e IN _fe | e.invalid_at]
                       ELSE []
                     END
                   } AS fact_temporal
        """
        return self._store.execute(
            query,
            params={
                "uuids": node_uuids,
                **tenant_scope_params(namespace),
                **same_memory_scope_params(),
                "relates_to_type": "RELATES_TO",
                "fact_key": "fact",
                "rederive_pending_key": "rederive_pending",
                "valid_at_key": "valid_at",
                "invalid_at_key": "invalid_at",
                "expired_at_key": "expired_at",
                "ended_by_reason_key": "ended_by_reason",
                "ends_later_from": ends_later_from_day(),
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

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node: mentioning episodes, SUPPORTED_BY evidence, and ANCHORED_TO paths."""
        from menhir.infrastructure.withheld_memory import fetch_receipts_row

        return fetch_receipts_row(self._store, node_uuid, namespace)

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

    def lookup_entities_by_normalized_names(
        self, namespace: str, spellings: list[str],
    ) -> list[dict[str, str]]:
        """Exact same-namespace :Entity lookup by bounded normalized name spellings."""
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.infrastructure.cypher import non_derived_view_cypher

        safe_spellings = [s for s in (spellings or []) if isinstance(s, str) and s.strip()]
        if not (namespace and namespace.strip()) or not safe_spellings:
            return []
        rows = self._store.execute(
            f"""
            MATCH (n:Entity)
            WHERE {tenant_scope_cypher("n")}
              AND toLower(trim(n.name)) IN $spellings
              AND n.uuid IS NOT NULL AND trim(toString(n.uuid)) <> ''
              AND {non_derived_view_cypher("n")}
            RETURN DISTINCT n.uuid AS uuid, n.name AS name,
                   coalesce(n.is_view, false) AS is_view,
                   coalesce(n.is_quantstate, false) AS is_quantstate,
                   n.view_kind AS view_kind
            """,
            params={
                **tenant_scope_params(namespace),
                "spellings": [s.strip() for s in safe_spellings],
            },
        )
        out: list[dict[str, str]] = []
        for row in rows:
            if not row.get("uuid"):
                continue
            if row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"):
                continue
            out.append({"uuid": str(row["uuid"]), "name": str(row.get("name") or "")})
        return out

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        return self.typed_assertions().suppressible_provenance(
            namespace=namespace, candidate_uuids=candidate_uuids
        )

    def changed_values(
        self, *, namespace: str, episode_uuids: Collection[str] = (),
        memory_uuids: Collection[str] = (), assertion_ids: Collection[str] = (),
    ) -> dict[str, list[dict[str, Any]]]:
        return self.typed_assertions().changed_values(
            namespace=namespace, episode_uuids=episode_uuids, memory_uuids=memory_uuids,
            assertion_ids=assertion_ids,
        )

    def extraction_candidate_names(self, namespace: str) -> list[str]:
        from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher

        rows = self._store.execute(
            f"MATCH (n:Entity) WHERE {tenant_scope_cypher('n', scheme=TenancyScheme.GRAPHITI_GROUP)} "
            "AND n.scope = 'PERSISTENT' RETURN DISTINCT n.name AS name",
            params={"tenant_namespaces": [namespace]},
        )
        return [str(row["name"]) for row in rows if row.get("name")]

    def secret_scan_page(self, namespace: str, *, after: str, limit: int) -> list[dict[str, Any]]:
        from menhir.infrastructure.cypher_dialect import FALKOR
        from menhir.infrastructure.secret_scan_queries import secret_scan_page

        return secret_scan_page(
            self._store.execute, namespace, after=after, limit=limit, dialect=FALKOR
        )
