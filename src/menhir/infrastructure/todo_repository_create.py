"""Todo creation and location writes.

Part of TodoRepository; composed by menhir.infrastructure.todo_repository.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE, namespace_to_group_id, normalize_namespace, stamped_namespace,
    tenant_scope_cypher, tenant_scope_params,
)
from menhir.domain.reminder_date import normalize_due_date
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.paths import default_workspace_marker
from menhir.infrastructure.publish_fence import NEW_TEXT, execute_copy_fenced
from menhir.domain.todo_location import code_ref_file_predicate, parse_code_ref
from menhir.infrastructure.todo_repository_core import _VALID_PRIORITIES

class TodoCreateMixin:
    """Todo creation and location writes."""

    def _known_projects(self, namespace: str) -> frozenset[str]:
        """Project names the structure graph knows, for bare `<project>/<path>` refs.

        Look up once per TODO, not per segment. A long-lived repository must see projects
        indexed after it was constructed, or a valid project-qualified ref stays unresolved.
        """
        rows = self.neo4j.execute(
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
        executor: FenceExecutor,
        todo_uuid: str,
        parsed_rows: list[dict[str, Any]],
        namespace: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Write the parsed location rows and link only individually unambiguous visible files.

        :TodoLocation carries its own label and never :Entity or :Episodic --
        the same containment the :TurnEvidence node uses -- so a location can
        never surface in semantic recall. It holds no namespace: visibility is
        inherited through the owning :Todo, so there is no copy to drift.

        ``parsed_rows`` is left untouched: ``work`` may run again after a rollback, so every
        run writes and updates its own fresh copies.
        """
        if not parsed_rows:
            return [], []
        rows = [dict(row) for row in parsed_rows]
        results = executor.execute(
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
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_path END AS linked_path,
                   CASE WHEN candidate_count = 1 THEN head(candidates).structure_project END AS linked_project
            ORDER BY ordinal
            """,
            params={"uuid": todo_uuid, "rows": rows, "namespace": namespace,
                    "default_namespace": DEFAULT_NAMESPACE},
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
                links.append({
                    "ordinal": row["ordinal"], "path": outcome["linked_path"],
                    "project": outcome.get("linked_project"),
                })
        return rows, links

    def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Create an open :Todo node and wire graph edges.

        Edges created:
          - REFERENCES_FILE → one visible structural file per unambiguous location
          - CREATED_FROM    → :Episodic matching episode_uuid in the todo's own namespace

        ``episode_linked`` in the result says whether the CREATED_FROM edge was made.

        Raises ValueError, with nothing stored, when ``content`` is empty or only whitespace, or when
        ``due_date`` is not an ISO date (#1979).
        """
        content = ensure_scrubbed((content or "").strip())
        if not content:
            raise ValueError("Todo content must be non-empty")
        due_date = normalize_due_date(due_date)
        code_ref = ensure_scrubbed(code_ref)
        source = str(ensure_scrubbed(source) or "claude-code")
        safe_priority = priority if priority in _VALID_PRIORITIES else "normal"
        safe_namespace = normalize_namespace(namespace)
        todo_uuid = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()

        # Everything work reads is settled before the admission: work may run again after a
        # rollback.
        reminder_uuid: str | None = str(uuid4()) if due_date else None
        reminder_name = content[:60]
        location_rows: list[dict[str, Any]] = []
        if code_ref:
            location_rows = [
                loc.as_properties()
                for loc in parse_code_ref(
                    code_ref,
                    structure_project=structure_project,
                    known_projects=self._known_projects(safe_namespace),
                    workspace_marker=default_workspace_marker(),
                )
            ]

        def work(tx: FenceExecutor) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
            tx.execute(
                """
                // CF-158 criterion 1. `:Todo.uuid` carries no uniqueness constraint either
                // (verified against the disposable instance: 13 constraints, none on this
                // label), so this is the same hazard as the :Entity and :Episodic writes. It also
                // matters to the reminder statement below: that one MERGEs its HAS_REMINDER edge,
                // and an edge MERGE cannot stay single if the :Todo it hangs off duplicates
                // first.
                MERGE (n:Todo {uuid: $uuid})
                ON CREATE SET
                    n.content    = $content,
                    n.code_ref   = $code_ref,
                    n.priority   = $priority,
                    n.status     = 'open',
                    n.source     = $source,
                    n.created_at = $now,
                    n.closed_at  = null,
                    n.due_date   = $due_date,
                    n.namespace  = $namespace
                """,
                params={
                    "uuid": todo_uuid,
                    "content": content,
                    "code_ref": code_ref,
                    "priority": safe_priority,
                    "source": source,
                    "now": now,
                    "due_date": due_date,
                    "namespace": stamped_namespace(safe_namespace),
                },
            )

            # --- HAS_REMINDER edge → TEMPORAL :Entity (if due_date provided) ---
            if reminder_uuid is not None:
                tx.execute(
                    """
                    MATCH (t:Todo {uuid: $todo_uuid})
                    // CF-158 criterion 1: see `temporal_repository.create_temporal_memory`.
                    // This reminder is the same TEMPORAL :Entity shape and inherits the same
                    // hazard -- a re-executed CREATE would leave two nodes under one uuid, on a
                    // property that cannot carry a uniqueness constraint. The edge MERGEs for the
                    // same reason: re-execution must not leave a second HAS_REMINDER between the
                    // same two nodes.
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
                        r.created_at    = datetime($now),
                        r.last_accessed = datetime($now),
                        r.freshness     = 'ACTIVE',
                        r.edge_count    = 0,
                        r.sharpness     = 1.0
                    MERGE (t)-[:HAS_REMINDER]->(r)
                    """,
                    params={
                        "todo_uuid": todo_uuid,
                        "r_uuid": reminder_uuid,
                        "r_name": reminder_name,
                        "content": content,
                        "due_date": due_date,
                        "source": source,
                        "now": now,
                        "r_group_id": namespace_to_group_id(safe_namespace),
                        "r_namespace": stamped_namespace(safe_namespace),
                    },
                )

            # --- CREATED_FROM edge ---
            episode_linked = False
            if episode_uuid:
                episode_linked = bool(tx.execute(
                    f"""
                    MATCH (todo:Todo {{uuid: $todo_uuid}}), (ep:Episodic {{uuid: $episode_uuid}})
                    WHERE {tenant_scope_cypher("ep")}
                    CREATE (todo)-[:CREATED_FROM]->(ep)
                    RETURN ep.uuid AS uuid
                    """,
                    params={
                        "todo_uuid": todo_uuid,
                        "episode_uuid": episode_uuid,
                        **tenant_scope_params(safe_namespace),
                    },
                ))

            # --- HAS_LOCATION nodes (normalized from the author's code_ref) ---
            return *self._write_locations(tx, todo_uuid, location_rows, safe_namespace), episode_linked

        # ADR 0028: one erase write admission for the todo, its reminder, CREATED_FROM and the
        # location writes. The anchor is the episode the todo is created from.
        anchors = [episode_uuid] if episode_uuid else []
        with refusing_erased_writes():
            locations, linked_files, episode_linked = execute_copy_fenced(
                self.neo4j,
                safe_namespace,
                NEW_TEXT,
                (),
                work,
                anchor_uuids=anchors,
            )

        return {
            "uuid": todo_uuid,
            "content": content,
            "code_ref": code_ref,
            "priority": safe_priority,
            "status": "open",
            "source": source,
            "created_at": now,
            "closed_at": None,
            "due_date": due_date,
            "namespace": safe_namespace,
            "reminder_uuid": reminder_uuid,
            "episode_uuid": episode_uuid,
            "episode_linked": episode_linked,
            "structure_project": structure_project,
            "linked_file_path": linked_files[0]["path"] if linked_files else None,
            "linked_files": linked_files,
            "locations": locations,
        }
