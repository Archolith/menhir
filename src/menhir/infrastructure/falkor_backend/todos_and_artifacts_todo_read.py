"""Todo reads, closing, deletion, and inbound links.

Part of FalkorTodoRepository; composed by menhir.infrastructure.falkor_backend.todos_and_artifacts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE, graphiti_search_scope_params, namespace_spellings, normalize_namespace,
)
from menhir.infrastructure.todo_repository_core import TODO_INBOUND_LINKS_CYPHER, TODO_WITHHELD_KEEP
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    departures_for_todo_rows,
    record_departures,
)
from menhir.infrastructure.erasure_fence_cypher import (
    WITHHELD_REASON, episode_erasure_lookup_cypher, fence_key_cypher, row_erasure_gate_cypher,
)
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.withheld_memory import withhold_row
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import (
    _TODO_NAMESPACE, _TODO_LINK_RELATIONS, _ALL_TODO_INBOUND_EDGES, _TODO_STALE_DAYS, _SUPERSESSION_EDGE, _age_days,
)

class FalkorTodoReadMixin:
    """Todo reads, closing, deletion, and inbound links."""

    def list_todos(
        self,
        *,
        status: str = "open",
        limit: int = 50,
        namespace: str | None = None,
        stale_after: int = _TODO_STALE_DAYS,
    ) -> list[dict[str, Any]]:
        safe_status = status if status in ("open", "closed", "superseded") else "open"
        safe_limit = max(1, min(int(limit), 500))
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        rows = self._repo.execute(
            f"""
            MATCH (n:Todo)
            WHERE n.status = $status
              AND {_TODO_NAMESPACE}
            {row_erasure_gate_cypher("n", "n")}
            OPTIONAL MATCH (pred:Todo)-[:{_SUPERSESSION_EDGE}]->(n)
            WITH n, collect(pred.namespace) AS pred_namespaces
            RETURN
                pred_namespaces AS pred_namespaces,
                n.uuid       AS uuid,
                n.content    AS content,
                n.code_ref   AS code_ref,
                n.priority   AS priority,
                n.status     AS status,
                n.source     AS source,
                n.created_at AS created_at,
                n.closed_at  AS closed_at,
                n.due_date   AS due_date,
                n.namespace  AS namespace
            ORDER BY
                CASE n.priority
                    WHEN 'high'   THEN 0
                    WHEN 'normal' THEN 1
                    ELSE               2
                END,
                n.created_at ASC
            LIMIT $limit
            """,
            {"status": safe_status, "limit": safe_limit, "tenant_namespaces": namespaces},
        )
        now = datetime.now(UTC)
        out: list[dict[str, Any]] = []
        for r in rows:
            row = dict(r)
            pred_namespaces = row.pop("pred_namespaces", None) or []
            row["supersedes_count"] = sum(
                1
                for ns in pred_namespaces
                if namespaces is None or (ns or DEFAULT_NAMESPACE) in namespaces
            )
            age = _age_days(row.get("created_at"), now=now)
            row["age_days"] = age
            row["stale"] = age > stale_after
            out.append(row)
        return out

    def get_todo(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        stale_after: int = _TODO_STALE_DAYS,
    ) -> dict[str, Any] | None:
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        rows = self._repo.execute(
            f"""
            MATCH (n:Todo {{uuid: $uuid}})
            WHERE {_TODO_NAMESPACE}
            {episode_erasure_lookup_cypher("n")}
            WITH n, {WITHHELD_REASON} AS withheld
            OPTIONAL MATCH (n)-[:REFERENCES_FILE]->(f:Entity)
            WITH n, withheld, collect(DISTINCT CASE WHEN f IS NULL THEN null ELSE {{
                uuid: f.uuid, structure_path: f.structure_path, structure_project: f.structure_project
            }} END) AS linked_files
            OPTIONAL MATCH (n)-[:CREATED_FROM]->(ep:Episodic)
            WITH n, withheld, linked_files, head(collect(DISTINCT ep.uuid)) AS episode_uuid
            OPTIONAL MATCH (n)-[:HAS_LOCATION]->(loc:TodoLocation)
            WITH n, withheld, linked_files, episode_uuid, loc ORDER BY loc.ordinal ASC
            WITH n, withheld, linked_files, episode_uuid,
                 collect(CASE WHEN loc IS NULL THEN null ELSE {{
                     project: loc.project, path: loc.path, kind: loc.kind,
                     line_start: loc.line_start, line_end: loc.line_end,
                     symbol: loc.symbol, ordinal: loc.ordinal,
                     resolution_status: loc.resolution_status,
                     unresolved_reason: loc.unresolved_reason
                 }} END) AS locations
            RETURN
                withheld     AS withheld,
                n.uuid       AS uuid,
                n.content    AS content,
                n.code_ref   AS code_ref,
                n.priority   AS priority,
                n.status     AS status,
                n.source     AS source,
                n.created_at AS created_at,
                n.closed_at  AS closed_at,
                n.due_date   AS due_date,
                n.namespace  AS namespace,
                CASE WHEN size(linked_files) > 0 THEN head(linked_files).structure_path ELSE null END
                    AS linked_file_path,
                CASE WHEN size(linked_files) > 0 THEN head(linked_files).structure_project ELSE null END
                    AS linked_file_project,
                linked_files        AS linked_files,
                episode_uuid        AS episode_uuid,
                locations           AS locations
            LIMIT 1
            """,
            {"uuid": uuid, "tenant_namespaces": namespaces},
        )
        if not rows:
            return None
        row = withhold_row(rows[0], TODO_WITHHELD_KEEP)
        linked_files = sorted(
            [item for item in (row.get("linked_files") or []) if isinstance(item, dict) and item.get("uuid")],
            key=lambda item: (
                str(item.get("structure_project") or ""),
                str(item.get("structure_path") or ""),
                str(item.get("uuid") or ""),
            ),
        )
        row["linked_files"] = linked_files
        row["linked_file_path"] = linked_files[0].get("structure_path") if linked_files else None
        row["linked_file_project"] = linked_files[0].get("structure_project") if linked_files else None
        row["locations"] = [
            loc for loc in (row.get("locations") or []) if isinstance(loc, dict) and loc.get("path") is not None
        ]
        age = _age_days(row.get("created_at"))
        row["age_days"] = age
        row["stale"] = age > stale_after
        row["inbound_links"] = self.todo_inbound_links(uuid, namespaces=namespaces)
        row["supersession"] = self.todo_supersession(uuid, namespaces)
        return row

    def close_todo(self, uuid: str, *, namespace: str | None = None) -> bool:
        """Mark an open todo as closed and complete its linked open reminder.

        The status change and the reminder completion are one statement, so a closed
        todo never leaves a linked TEMPORAL reminder open behind it. Returns True only
        when an open todo passing the namespace filter was actually closed.
        """
        namespaces = namespace_spellings(namespace) if namespace is not None else None
        now = falkor_now()
        rows = self._repo.execute(
            f"""
            MATCH (n:Todo {{uuid: $uuid}})
            WHERE n.status = 'open'
              AND {_TODO_NAMESPACE}
            SET n.status = 'closed', n.closed_at = $now
            WITH n
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            WHERE r.status = 'open'
            SET r.status = 'completed', r.last_accessed = $now
            RETURN count(n) AS closed
            """,
            {"uuid": uuid, "tenant_namespaces": namespaces, "now": now},
        )
        return bool(rows and int(rows[0].get("closed", 0) or 0) > 0)
    def close_stale_todos(
        self,
        *,
        older_than_days: int = 60,
        dry_run: bool = True,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Close open todos older than N days, optionally restricted to one namespace.

        Mirrors the Neo4j repository's preview shape: ``preview`` lists the stale
        uuids, ``preview_count`` is its length, and ``closed_count`` is the count
        returned by the closing statement itself -- not the number of stale uuids
        selected. With ``dry_run=True`` nothing is closed and ``closed_count`` is 0.

        Match only the requested silo (including its legacy spellings) or all
        silos when ``namespace`` is None.
        """
        namespaces = namespace_spellings(namespace) if namespace is not None else None
        safe_days = max(1, min(int(older_than_days), 365))
        cutoff = encode_instant(datetime.now(UTC) - timedelta(days=safe_days))
        ns_filter = f"AND {_TODO_NAMESPACE}"
        params: dict[str, Any] = {"cutoff": cutoff, "tenant_namespaces": namespaces}
        rows = self._repo.execute(
            f"""
            MATCH (n:Todo {{status: 'open'}})
            WHERE n.created_at IS NOT NULL AND n.created_at <= $cutoff
              {ns_filter}
            RETURN n.uuid AS uuid, n.content AS content, n.created_at AS created_at
            ORDER BY n.created_at ASC
            """,
            params,
        )
        uuids = [str(r["uuid"]) for r in rows if r.get("uuid")]
        if dry_run or not uuids:
            return {
                "dry_run": dry_run,
                "closed_count": 0,
                "preview_count": len(uuids),
                "preview": uuids,
                "older_than_days": safe_days,
            }
        now = falkor_now()
        close_rows = self._repo.execute(
            f"""
            MATCH (n:Todo)
            WHERE n.uuid IN $uuids AND n.status = 'open'
              {ns_filter}
            SET n.status = 'closed', n.closed_at = $now
            WITH n
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            WHERE r.status = 'open'
            SET r.status = 'completed', r.last_accessed = $now
            RETURN count(DISTINCT n) AS closed
            """,
            {"uuids": uuids, "now": now, "tenant_namespaces": namespaces},
        )
        closed_count = int(close_rows[0].get("closed", 0) or 0) if close_rows else 0
        return {
            "dry_run": False,
            "closed_count": closed_count,
            "preview_count": len(uuids),
            "preview": uuids,
            "older_than_days": safe_days,
        }


    def delete_todo(self, uuid: str) -> bool:
        """Hard-delete a Todo with its TEMPORAL reminders and locations.

        Each departing node is recorded under ITS OWN fence key before the delete; a missing
        Todo deletes nothing and a recording failure propagates.
        """
        read_rows = self._repo.execute(
            f"""
            MATCH (n:Todo {{uuid: $uuid}})
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            RETURN n.uuid AS todo_uuid, {fence_key_cypher("n")} AS todo_namespace,
                   r.uuid AS reminder_uuid, {fence_key_cypher("r")} AS reminder_namespace
            """,
            {"uuid": uuid},
        )
        departures = departures_for_todo_rows(read_rows or [])
        if not any(d.kind == KIND_NODE for d in departures):
            return False
        record_departures(departures)
        rows = self._repo.execute(
            """
            MATCH (n:Todo {uuid: $uuid})
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {type: 'TEMPORAL'})
            OPTIONAL MATCH (n)-[:HAS_LOCATION]->(l:TodoLocation)
            WITH n, r, l, count(n) AS found
            DETACH DELETE n, r, l
            RETURN found
            """,
            {"uuid": uuid},
        )
        return bool(rows and int(rows[0].get("found", 0) or 0) > 0)

    def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]:
        edge_type = _TODO_LINK_RELATIONS.get(relation)
        if edge_type is None:
            return {"linked": False, "reason": "unsupported_relation", "relation": relation}
        rows = self._repo.execute(
            f"""
            MATCH (t:Todo {{uuid: $todo_uuid}})
            MATCH (m:Entity {{uuid: $memory_uuid}})
            WHERE m.scope = 'PERSISTENT'
              AND m.structure_role IS NULL
              AND t.namespace IN [coalesce(m.namespace, $default_ns), $default_ns]
            MERGE (m)-[r:{edge_type}]->(t)
            RETURN count(r) AS linked
            """,
            {
                "todo_uuid": todo_uuid,
                "memory_uuid": memory_uuid,
                "default_ns": DEFAULT_NAMESPACE,
            },
        )
        if rows and int(rows[0].get("linked", 0) or 0) > 0:
            return {"linked": True, "relation": relation, "edge_type": edge_type}
        return {"linked": False, "reason": "ineligible_or_not_found", "relation": relation}

    def todo_inbound_links(
        self, todo_uuid: str, *, namespaces: list[str] | None = None
    ) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            TODO_INBOUND_LINKS_CYPHER,
            {"uuid": todo_uuid, "edge_types": _ALL_TODO_INBOUND_EDGES,
             **graphiti_search_scope_params(namespaces)},
        )
        return [dict(r) for r in rows]
