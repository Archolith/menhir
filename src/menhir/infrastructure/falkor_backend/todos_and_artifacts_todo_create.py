"""Todo creation and location writes.

Part of FalkorTodoRepository; composed by menhir.infrastructure.falkor_backend.todos_and_artifacts.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.todo_location import code_ref_file_predicate, parse_code_ref
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.paths import default_workspace_marker
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import _VALID_PRIORITIES

class FalkorTodoCreateMixin:
    """Todo creation and location writes."""

    def _known_projects(self, namespace: str) -> frozenset[str]:
        rows = self._repo.execute(
            """
            MATCH (e:Entity)
            WHERE e.structure_project IS NOT NULL
              AND (e.namespace IS NULL OR e.namespace IN [$namespace, $default_namespace])
            RETURN DISTINCT e.structure_project AS p
            """,
            {"namespace": namespace, "default_namespace": DEFAULT_NAMESPACE},
        )
        return frozenset(str(r["p"]) for r in rows if r.get("p"))

    def _write_locations(
        self,
        todo_uuid: str,
        code_ref: str | None,
        structure_project: str | None,
        namespace: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not code_ref:
            return [], []
        locations = parse_code_ref(
            code_ref,
            structure_project=structure_project,
            known_projects=self._known_projects(namespace),
            workspace_marker=default_workspace_marker(),
        )
        if not locations:
            return [], []
        rows = [loc.as_properties() for loc in locations]
        results = self._repo.execute(
            f"""
            MATCH (t:Todo {{uuid: $uuid}})
            UNWIND $rows AS row
            OPTIONAL MATCH (f:Entity)
            WHERE row.resolution_status = 'resolved'
              AND f.structure_role IN ['file', 'entrypoint', 'config', 'test']
              AND {code_ref_file_predicate('f', 'row.path')}
              AND (row.project IS NULL OR f.structure_project = row.project)
              AND (f.namespace IS NULL OR f.namespace IN [$namespace, $default_namespace])
            WITH t, row, collect(DISTINCT f) AS candidates
            WITH t, row, candidates, size(candidates) AS candidate_count
            CREATE (t)-[:HAS_LOCATION]->(l:TodoLocation)
            SET l += row,
                l.project = CASE WHEN candidate_count = 1
                    THEN head(candidates).structure_project ELSE row.project END,
                l.path = CASE WHEN candidate_count = 1
                    THEN head(candidates).structure_path ELSE row.path END,
                l.resolution_status = CASE
                    WHEN row.resolution_status <> 'resolved' THEN row.resolution_status
                    WHEN candidate_count = 1 THEN 'resolved'
                    ELSE 'unresolved' END,
                l.unresolved_reason = CASE
                    WHEN row.resolution_status <> 'resolved' THEN row.unresolved_reason
                    WHEN candidate_count = 0 THEN 'file_not_found'
                    WHEN candidate_count > 1 THEN 'ambiguous_file'
                    ELSE row.unresolved_reason END
            FOREACH (chosen IN CASE WHEN candidate_count = 1 THEN candidates ELSE [] END |
                MERGE (t)-[:REFERENCES_FILE]->(chosen))
            RETURN row.ordinal AS ordinal,
                   l.project AS project,
                   l.path AS path,
                   l.resolution_status AS resolution_status,
                   l.unresolved_reason AS unresolved_reason,
                   candidate_count AS candidate_count,
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_path ELSE null END AS linked_path,
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_project ELSE null END AS linked_project
            ORDER BY ordinal
            """,
            {
                "uuid": todo_uuid,
                "rows": rows,
                "namespace": namespace,
                "default_namespace": DEFAULT_NAMESPACE,
            },
        )
        by_ordinal = {int(result["ordinal"]): result for result in results}
        links: list[dict[str, Any]] = []
        for row in rows:
            outcome = by_ordinal.get(int(row["ordinal"]))
            if outcome is None:
                row["resolution_status"] = "unresolved"
                row["unresolved_reason"] = "link_resolution_unavailable"
                continue
            row["resolution_status"] = outcome["resolution_status"]
            row["unresolved_reason"] = outcome.get("unresolved_reason")
            if "project" in outcome:
                row["project"] = outcome["project"]
            if "path" in outcome:
                row["path"] = outcome["path"]
            if outcome.get("linked_path"):
                links.append(
                    {
                        "ordinal": row["ordinal"],
                        "path": outcome["linked_path"],
                        "project": outcome.get("linked_project"),
                    }
                )
        return rows, links

    def create_todo(
        self,
        content: str,
        *,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        namespace: str | None = None,
        due_date: str | None = None,
        episode_uuid: str | None = None,
        structure_project: str | None = None,
    ) -> dict[str, Any]:
        clean = ensure_scrubbed((content or "").strip())
        code_ref = ensure_scrubbed(code_ref)
        source = str(ensure_scrubbed(source) or "claude-code")
        if not clean:
            raise ValueError("Todo content must be non-empty")
        prio = priority if priority in _VALID_PRIORITIES else "normal"
        ns = normalize_namespace(namespace)
        uid = str(uuid4())
        now = falkor_now()
        self._repo.execute(
            """
            MERGE (n:Todo {uuid: $uuid})
            ON CREATE SET
                n.content = $content,
                n.code_ref = $code_ref,
                n.priority = $priority,
                n.status = 'open',
                n.source = $source,
                n.created_at = $now,
                n.closed_at = null,
                n.due_date = $due_date,
                n.namespace = $namespace
            RETURN n.uuid AS uuid
            """,
            {
                "uuid": uid,
                "content": clean,
                "code_ref": code_ref,
                "priority": prio,
                "source": source,
                "namespace": stamped_namespace(ns),
                "due_date": due_date,
                "now": now,
            },
        )
        reminder_uuid: str | None = None
        if due_date:
            reminder_uuid = str(uuid4())
            self._repo.execute(
                """
                MATCH (t:Todo {uuid: $todo_uuid})
                MERGE (r:Entity {uuid: $r_uuid})
                ON CREATE SET
                    r.name          = $r_name,
                    r.summary       = '',
                    r.content       = $content,
                    r.group_id      = $r_group_id,
                    r.type          = 'TEMPORAL',
                    r.target_date   = $due_date,
                    r.status        = 'open',
                    r.source        = $source,
                    r.scope         = 'PERSISTENT',
                    r.namespace     = $r_namespace,
                    r.created_at    = $now,
                    r.last_accessed = $now,
                    r.freshness     = 'ACTIVE',
                    r.edge_count    = 0,
                    r.sharpness     = 1.0
                MERGE (t)-[:HAS_REMINDER]->(r)
                """,
                {
                    "todo_uuid": uid,
                    "r_uuid": reminder_uuid,
                    "r_name": clean[:60],
                    "content": clean,
                    "due_date": due_date,
                    "source": source,
                    "now": now,
                    "r_group_id": namespace_to_group_id(ns),
                    "r_namespace": stamped_namespace(ns),
                },
            )
        if episode_uuid:
            self._repo.execute(
                f"""
                MATCH (n:Todo {{uuid: $u}}), (ep:Episodic {{uuid: $ep}})
                WHERE {tenant_scope_cypher("ep")}
                MERGE (n)-[:CREATED_FROM]->(ep)
                """,
                {"u": uid, "ep": episode_uuid, **tenant_scope_params(ns)},
            )
        locations, linked_files = self._write_locations(uid, code_ref, structure_project, ns)
        return {
            "uuid": uid,
            "content": clean,
            "code_ref": code_ref,
            "priority": prio,
            "status": "open",
            "source": source,
            "created_at": now,
            "closed_at": None,
            "due_date": due_date,
            "namespace": ns,
            "reminder_uuid": reminder_uuid,
            "episode_uuid": episode_uuid,
            "structure_project": structure_project,
            "linked_file_path": linked_files[0]["path"] if linked_files else None,
            "linked_files": linked_files,
            "locations": locations,
        }
