"""Entity/memory fetches, project listings, and symbol queries.

Part of Neo4jBackend; composed by menhir.infrastructure.neo4j_backend.
"""

from __future__ import annotations

from typing import Any


class EntityReadMixin:
    """Entity/memory fetches, project listings, and symbol queries."""

    def fetch_memory_by_uuid(
        self, node_uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None:
        """Find one entity or episode, optionally scoped to a namespace."""
        from menhir.infrastructure.withheld_memory import fetch_memory_row

        return fetch_memory_row(self._store, node_uuid, namespace)

    def fetch_linked_entities_for_episode(self, episode_uuid: str) -> list[dict[str, str]]:
        """Find real entities linked to an episode or its admission turn, including its twin."""
        rows = self._fetch_linked_entity_rows(episode_uuid)
        return [
            {"uuid": str(row["uuid"]), "name": str(row.get("name") or "")}
            for row in rows
            if row.get("uuid") and not (row.get("is_view") or row.get("is_quantstate") or row.get("view_kind"))
        ]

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
                "spellings": [s.strip().lower() for s in safe_spellings],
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

    def query_symbols(self, project: str, path: str = "") -> dict[str, Any]:
        """Return symbols for a normalized file path, directory prefix (trailing /), or whole project."""
        if not path:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line, sym.name
                """,
                {"p": project},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project},
            )
        elif path.endswith("/"):
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.structure_path, sym.symbol_line, sym.name
                """,
                {"p": project, "prefix": path},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, symbols_truncated: true})
                WHERE f.structure_path STARTS WITH $prefix
                RETURN count(f) > 0 AS any_truncated
                """,
                {"p": project, "prefix": path},
            )
        else:
            sym_rows = self._store.execute(
                """
                MATCH (sym:Entity {structure_project: $p, structure_role: 'symbol'})
                WHERE sym.structure_path STARTS WITH $prefix
                RETURN sym.name AS name, sym.symbol_kind AS kind,
                       sym.symbol_signature AS sig, sym.content AS doc,
                       sym.symbol_line AS line, sym.symbol_parent AS parent,
                       sym.symbol_decorator AS decorator,
                       sym.structure_path AS fqpath
                ORDER BY sym.symbol_line, sym.name, sym.structure_path
                """,
                {"p": project, "prefix": path + "::"},
            )
            trunc_rows = self._store.execute(
                """
                MATCH (f:Entity {structure_project: $p, structure_path: $file_path})
                RETURN coalesce(f.symbols_truncated, false) AS any_truncated
                """,
                {"p": project, "file_path": path},
            )

        symbols = [
            {
                "name": str(r.get("name", "")),
                "kind": str(r.get("kind", "")),
                "sig": str(r.get("sig", "")),
                "doc": str(r.get("doc", "")),
                "line": int(r["line"]) if r.get("line") is not None else 0,
                "parent": str(r.get("parent", "")),
                "decorator": str(r.get("decorator", "")),
            }
            for r in sym_rows
        ]
        any_truncated = (
            bool(trunc_rows[0].get("any_truncated", False)) if trunc_rows else False
        )
        return {"symbols": symbols, "truncated": any_truncated}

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
