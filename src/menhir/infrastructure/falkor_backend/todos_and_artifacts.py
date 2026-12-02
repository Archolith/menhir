"""Self-contained FalkorDBLite repositories for Todo, Artifact, and WorkArtifact."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    namespace_spellings,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.todo_location import code_ref_file_predicate, parse_code_ref
from menhir.domain.work_artifact import ARTIFACT_SCHEMA_VERSION
from menhir.infrastructure.base.work_artifact_base import BaseWorkArtifactRepository
from menhir.infrastructure.falkor import decode_instant, encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.paths import default_workspace_marker

RESOLUTION_RESOLVED = "resolved"
RESOLUTION_UNRESOLVED = "unresolved"

_TODO_LINK_RELATIONS: dict[str, str] = {
    "addresses": "ADDRESSES_TODO",
    "blocks": "BLOCKS_TODO",
    "informs": "INFORMS_TODO",
    "related": "RELATED_TO_TODO",
}
_TODO_LIFECYCLE_RELATIONS: dict[str, str] = {
    "resolves": "RESOLVES_TODO",
    "reopens": "REOPENS_TODO",
}
_ALL_TODO_INBOUND_EDGES: list[str] = [
    *_TODO_LINK_RELATIONS.values(),
    *_TODO_LIFECYCLE_RELATIONS.values(),
]
_SEARCH_SCAN_CAP = 500
_STOPWORDS = frozenset({
    "about", "after", "again", "against", "because", "before", "being", "between",
    "could", "doing", "during", "every", "first", "found", "going", "having", "other",
    "should", "since", "still", "their", "there", "these", "thing", "think", "those",
    "through", "under", "until", "using", "where", "which", "while", "without", "would",
})


def _query_words(text: str) -> list[str]:
    return [
        w for w in re.findall(r"\b[a-zA-Z]{5,}\b", (text or "").lower())
        if w not in _STOPWORDS
    ]


def _canonical_locator_key(*, repository: str, medium: str, path: str) -> str:
    return f"{repository.strip()}|{medium.strip()}|{path.strip()}"

_TODO_STALE_DAYS = 30
_SUPERSESSION_EDGE = "SUPERSEDED_BY"
_VALID_PRIORITIES = frozenset({"high", "normal", "low"})
_ARTIFACT_TRUSTED_CONFIDENCE = 0.85
_ARTIFACT_CANDIDATE_CONFIDENCE = 0.65
_REQUIRED_WORK_ARTIFACT_CONSTRAINTS = (
    "work_artifact_uuid_unique",
    "artifact_source_uuid_unique",
    "artifact_source_current_locator_unique",
    "artifact_reconciliation_cursor_repo_unique",
)


def _age_days(created_at: Any, *, now: datetime | None = None) -> int:
    if not created_at:
        return 0
    try:
        created_dt = decode_instant(created_at)
    except (TypeError, ValueError):
        return 0
    ref = now or datetime.now(UTC)
    return int((ref - created_dt).total_seconds() // 86400)


class FalkorTodoRepository:
    """Self-contained FalkorDBLite implementation of the Todo repository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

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
                    WHEN candidate_count > 1 THEN 'ambiguous_file' END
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
        source: str = "agent",
        namespace: str | None = None,
        due_date: str | None = None,
        episode_uuid: str | None = None,
        structure_project: str | None = None,
    ) -> dict[str, Any]:
        clean = ensure_scrubbed((content or "").strip())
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
                "namespace": ns,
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
                """
                MATCH (n:Todo {uuid: $u}), (ep:Episodic {uuid: $ep})
                MERGE (n)-[:CREATED_FROM]->(ep)
                """,
                {"u": uid, "ep": episode_uuid},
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
              AND ($namespaces IS NULL OR n.namespace IN $namespaces)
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
            {"status": safe_status, "limit": safe_limit, "namespaces": namespaces},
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
            """
            MATCH (n:Todo {uuid: $uuid})
            WHERE $namespaces IS NULL OR n.namespace IN $namespaces
            OPTIONAL MATCH (n)-[:REFERENCES_FILE]->(f:Entity)
            WITH n, collect(DISTINCT CASE WHEN f IS NULL THEN null ELSE {
                uuid: f.uuid, structure_path: f.structure_path, structure_project: f.structure_project
            } END) AS linked_files
            OPTIONAL MATCH (n)-[:CREATED_FROM]->(ep:Episodic)
            WITH n, linked_files, head(collect(DISTINCT ep.uuid)) AS episode_uuid
            OPTIONAL MATCH (n)-[:HAS_LOCATION]->(loc:TodoLocation)
            WITH n, linked_files, episode_uuid, loc ORDER BY loc.ordinal ASC
            WITH n, linked_files, episode_uuid,
                 collect(CASE WHEN loc IS NULL THEN null ELSE {
                     project: loc.project, path: loc.path, kind: loc.kind,
                     line_start: loc.line_start, line_end: loc.line_end,
                     symbol: loc.symbol, ordinal: loc.ordinal,
                     resolution_status: loc.resolution_status,
                     unresolved_reason: loc.unresolved_reason
                 } END) AS locations
            RETURN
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
            {"uuid": uuid, "namespaces": namespaces},
        )
        if not rows:
            return None
        row = dict(rows[0])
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
        row["inbound_links"] = self.todo_inbound_links(uuid)
        row["supersession"] = self.todo_supersession(uuid, namespaces)
        return row

    def close_todo(self, uuid: str, *, namespace: str | None = None) -> bool:
        namespaces = namespace_spellings(namespace) if namespace is not None else None
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (n:Todo {uuid: $uuid})
            WHERE n.status = 'open'
              AND ($namespaces IS NULL OR n.namespace IN $namespaces)
            SET n.status = 'closed', n.closed_at = $now
            RETURN count(n) AS closed
            """,
            {"uuid": uuid, "namespaces": namespaces, "now": now},
        )
        return bool(rows and int(rows[0].get("closed") or 0) > 0)

    def close_stale_todos(
        self,
        *,
        older_than_days: int = 30,
        dry_run: bool = True,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        namespaces = namespace_spellings(namespace) if namespace is not None else None
        cutoff = encode_instant(datetime.now(UTC) - timedelta(days=int(older_than_days)))
        ns_filter = "AND n.namespace IN $namespaces" if namespaces is not None else ""
        params: dict[str, Any] = {"cutoff": cutoff}
        if namespaces is not None:
            params["namespaces"] = namespaces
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
                "closed_count": 0 if dry_run else len(uuids),
                "stale_count": len(uuids),
                "uuids": uuids,
            }
        now = falkor_now()
        self._repo.execute(
            """
            MATCH (n:Todo)
            WHERE n.uuid IN $uuids AND n.status = 'open'
            SET n.status = 'closed', n.closed_at = $now
            """,
            {"uuids": uuids, "now": now},
        )
        return {
            "dry_run": False,
            "closed_count": len(uuids),
            "stale_count": len(uuids),
            "uuids": uuids,
        }

    def delete_todo(self, uuid: str) -> bool:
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

    def todo_inbound_links(self, todo_uuid: str) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (m:Entity)-[r]->(t:Todo {uuid: $uuid})
            WHERE type(r) IN $edge_types
            RETURN type(r) AS relation,
                   m.uuid AS memory_uuid,
                   m.name AS memory_name,
                   m.created_at AS created_at
            ORDER BY m.created_at DESC
            """,
            {"uuid": todo_uuid, "edge_types": _ALL_TODO_INBOUND_EDGES},
        )
        return [dict(r) for r in rows]

    def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return self._lifecycle_transition(
            todo_uuid,
            memory_uuid,
            edge_type=_TODO_LIFECYCLE_RELATIONS["resolves"],
            from_status="open",
            to_status="closed",
            reminder_status="completed",
            set_closed_at=True,
        )

    def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]:
        return self._lifecycle_transition(
            todo_uuid,
            memory_uuid,
            edge_type=_TODO_LIFECYCLE_RELATIONS["reopens"],
            from_status="closed",
            to_status="open",
            reminder_status="open",
            set_closed_at=False,
            require_no_successor=True,
        )

    def _lifecycle_transition(
        self,
        todo_uuid: str,
        memory_uuid: str,
        *,
        edge_type: str,
        from_status: str,
        to_status: str,
        reminder_status: str,
        set_closed_at: bool,
        require_no_successor: bool = False,
    ) -> dict[str, Any]:
        now = falkor_now()
        closed_at = "$now" if set_closed_at else "null"
        succ_match = (
            f"OPTIONAL MATCH (t)-[:{_SUPERSESSION_EDGE}]->(succ:Todo)\n"
            "WITH t, count(succ) AS succ_cnt\n"
            "WHERE succ_cnt = 0\n"
            if require_no_successor
            else ""
        )
        rows = self._repo.execute(
            f"""
            MATCH (t:Todo {{uuid: $todo_uuid}})
            WHERE t.status = $from_status
            {succ_match}MATCH (m:Entity {{uuid: $memory_uuid}})
            WHERE m.scope = 'PERSISTENT'
              AND m.structure_role IS NULL
              AND t.namespace IN [coalesce(m.namespace, $default_ns), $default_ns]
            MERGE (m)-[:{edge_type}]->(t)
            SET t.status = $to_status, t.closed_at = {closed_at}
            WITH t
            OPTIONAL MATCH (t)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            SET r.status = $reminder_status, r.last_accessed = $now
            RETURN count(t) AS applied
            """,
            {
                "todo_uuid": todo_uuid,
                "memory_uuid": memory_uuid,
                "from_status": from_status,
                "to_status": to_status,
                "reminder_status": reminder_status,
                "default_ns": DEFAULT_NAMESPACE,
                "now": now,
            },
        )
        if rows and int(rows[0].get("applied", 0) or 0) > 0:
            return {"applied": True, "status": to_status, "edge_type": edge_type}
        return {
            "applied": False,
            "reason": "todo_not_in_expected_status_or_memory_ineligible",
            "expected_status": from_status,
        }

    def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]:
        if old_uuid == new_uuid:
            return {"applied": False, "reason": "cannot_supersede_itself"}
        now = falkor_now()
        rows = self._repo.execute(
            f"""
            MATCH (t_old:Todo {{uuid: $old_uuid}})
            WHERE t_old.status = 'open'
            OPTIONAL MATCH (t_old)-[:{_SUPERSESSION_EDGE}]->(old_s:Todo)
            WITH t_old, count(old_s) AS old_s_cnt
            WHERE old_s_cnt = 0
            MATCH (t_new:Todo {{uuid: $new_uuid}})
            WHERE t_new.status = 'open'
              AND coalesce(t_new.namespace, $default_ns)
                  IN [coalesce(t_old.namespace, $default_ns), $default_ns]
            OPTIONAL MATCH (t_new)-[:{_SUPERSESSION_EDGE}]->(new_s:Todo)
            WITH t_old, t_new, count(new_s) AS new_s_cnt
            WHERE new_s_cnt = 0
            MERGE (t_old)-[:{_SUPERSESSION_EDGE}]->(t_new)
            SET t_old.status = 'closed', t_old.closed_at = $now
            WITH t_old
            OPTIONAL MATCH (t_old)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL'}})
            SET r.status = 'completed', r.last_accessed = $now
            RETURN count(t_old) AS applied
            """,
            {
                "old_uuid": old_uuid,
                "new_uuid": new_uuid,
                "default_ns": DEFAULT_NAMESPACE,
                "now": now,
            },
        )
        if rows and int(rows[0].get("applied", 0) or 0) > 0:
            return {
                "applied": True,
                "status": "closed",
                "edge_type": _SUPERSESSION_EDGE,
                "superseded_by": new_uuid,
            }
        return {"applied": False, "reason": self._supersede_refusal_reason(old_uuid)}

    def _supersede_refusal_reason(self, old_uuid: str) -> str:
        rows = self._repo.execute(
            f"""
            MATCH (t:Todo {{uuid: $uuid}})
            OPTIONAL MATCH (t)-[:{_SUPERSESSION_EDGE}]->(s:Todo)
            RETURN t.status AS status, count(s) > 0 AS has_successor
            LIMIT 1
            """,
            {"uuid": old_uuid},
        )
        if not rows:
            return "old_todo_not_found"
        if rows[0].get("has_successor"):
            return "old_todo_already_superseded"
        if rows[0].get("status") != "open":
            return "old_todo_not_open"
        return "new_todo_ineligible"

    def todo_supersession(
        self, todo_uuid: str, namespaces: list[str] | None = None
    ) -> dict[str, Any]:
        rows = self._repo.execute(
            f"""
            MATCH (t:Todo {{uuid: $uuid}})
            OPTIONAL MATCH (t)-[:{_SUPERSESSION_EDGE}]->(succ:Todo)
            WITH t, collect(DISTINCT {{uuid: succ.uuid, ns: succ.namespace}}) AS successors
            OPTIONAL MATCH (pred:Todo)-[:{_SUPERSESSION_EDGE}]->(t)
            RETURN successors AS superseded_by,
                   collect(DISTINCT {{uuid: pred.uuid, ns: pred.namespace}}) AS supersedes
            """,
            {"uuid": todo_uuid},
        )
        if not rows:
            return {"superseded_by": [], "supersedes": []}

        def _visible(entries: Any) -> list[str]:
            out: list[str] = []
            for entry in entries or []:
                uid = (entry or {}).get("uuid")
                if not uid:
                    continue
                if namespaces is not None and (entry.get("ns") or DEFAULT_NAMESPACE) not in namespaces:
                    continue
                out.append(str(uid))
            return out

        return {
            "superseded_by": _visible(rows[0].get("superseded_by")),
            "supersedes": _visible(rows[0].get("supersedes")),
        }

    def search_by_query(
        self,
        query: str,
        *,
        limit: int = 3,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 50))
        words = _query_words(query)
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        rows = self._repo.execute(
            """
            WITH toLower($query_text) AS q, $words AS words
            MATCH (t:Todo {status: 'open'})
            WHERE toLower(t.content) CONTAINS q
               OR any(word IN words WHERE toLower(t.content) CONTAINS word)
            RETURN
                t.uuid AS uuid,
                t.content AS content,
                t.code_ref AS code_ref,
                t.priority AS priority,
                t.namespace AS ns
            ORDER BY
                CASE t.priority
                    WHEN 'high' THEN 0
                    WHEN 'normal' THEN 1
                    ELSE 2
                END
            LIMIT $limit
            """,
            {
                "query_text": (query or "").lower(),
                "words": words,
                "limit": safe_limit if namespaces is None else _SEARCH_SCAN_CAP,
            },
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            ns = record.pop("ns", None)
            if namespaces is not None and (ns or DEFAULT_NAMESPACE) not in namespaces:
                continue
            out.append(record)
            if len(out) >= safe_limit:
                break
        return out


class FalkorArtifactRepository:
    """Self-contained FalkorDBLite implementation of the L4 institutional Artifact repository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def create_artifact(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        summary: str,
        body: str = "",
        status: str = "candidate",
        source: str = "agent",
        anchors: list[str] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        source_confidence: float | None = None,
    ) -> dict[str, Any]:
        now = falkor_now()
        scope = "PERSISTENT" if status == "trusted" else "CANDIDATE"
        confidence = (
            float(source_confidence)
            if source_confidence is not None
            else (
                _ARTIFACT_TRUSTED_CONFIDENCE
                if status == "trusted"
                else _ARTIFACT_CANDIDATE_CONFIDENCE
            )
        )
        ev_rows = [
            {
                "uuid": uuid4().hex,
                "kind": str(ev.get("kind") or "unknown"),
                "ref": str(ev.get("ref") or ""),
                "directness": str(ev.get("directness") or "direct"),
                "note": str(ev.get("note") or ""),
                "is_structural": bool(ev.get("is_structural", False)),
            }
            for ev in (evidence or [])
        ]
        rows = self._repo.execute(
            """
            MERGE (a:Entity {artifact_id: $artifact_id})
            ON CREATE SET
                a.uuid = $uuid,
                a.name = $name,
                a.summary = $summary,
                a.content = $body,
                a.group_id = '',
                a.type = 'SEMANTIC',
                a.scope = $scope,
                a.is_artifact = true,
                a.artifact_type = $artifact_type,
                a.artifact_status = $status,
                a.artifact_source = $source,
                a.artifact_anchors = $anchors,
                a.source_confidence = $source_confidence,
                a.user_flagged = false,
                a.created_at = $now,
                a.last_accessed = $now,
                a.freshness = 'ACTIVE',
                a.edge_count = 0,
                a.sharpness = 0.0
            ON MATCH SET
                a.summary = $summary,
                a.artifact_anchors = $anchors,
                a.last_accessed = $now
            FOREACH (ev IN $evidence |
                MERGE (e:Evidence {artifact_id: $artifact_id, kind: ev.kind, ref: ev.ref})
                ON CREATE SET
                    e.uuid = ev.uuid,
                    e.directness = ev.directness,
                    e.note = ev.note,
                    e.is_structural = ev.is_structural,
                    e.created_at = $now
                MERGE (a)-[:SUPPORTED_BY]->(e)
            )
            WITH a
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            RETURN
                a.uuid AS uuid,
                a.scope AS scope,
                a.artifact_status AS status,
                a.created_at AS created_at,
                count(e) AS evidence_count
            """,
            {
                "artifact_id": artifact_id,
                "uuid": (node_uuid := str(uuid4())),
                "name": f"[{artifact_type}] {artifact_id}",
                "summary": ensure_scrubbed(summary),
                "body": ensure_scrubbed(body),
                "scope": scope,
                "artifact_type": artifact_type,
                "status": status,
                "source": source,
                "anchors": list(anchors or []),
                "source_confidence": confidence,
                "now": now,
                "evidence": ev_rows,
            },
        )
        row = dict(rows[0]) if rows else {"uuid": node_uuid, "scope": scope, "status": status}
        row["artifact_id"] = artifact_id
        row["created"] = row.get("uuid") == node_uuid
        return row

    def promote_artifact(
        self, artifact_id: str, *, trusted_confidence: float = _ARTIFACT_TRUSTED_CONFIDENCE
    ) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (a:Entity {artifact_id: $artifact_id})
            WHERE a.scope = 'CANDIDATE'
              AND a.artifact_status = 'candidate'
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WHERE e.kind <> 'agent_inference'
            WITH a, count(e) AS promotable_ev
            WHERE promotable_ev > 0
            SET a.scope = 'PERSISTENT',
                a.artifact_status = 'trusted',
                a.freshness = 'ACTIVE',
                a.source_confidence = $trusted_confidence,
                a.promoted_at = $now,
                a.last_accessed = $now
            RETURN count(a) AS promoted
            """,
            {
                "artifact_id": artifact_id,
                "now": now,
                "trusted_confidence": float(trusted_confidence),
            },
        )
        return bool(rows and int(rows[0].get("promoted", 0)) > 0)

    def supersede_artifact(self, old_id: str, new_id: str) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (old:Entity {artifact_id: $old_id}), (new:Entity {artifact_id: $new_id})
            WHERE old.artifact_id <> new.artifact_id
            OPTIONAL MATCH (x:Entity)
            WHERE x.artifact_id IN [$old_id, $new_id]
              AND (x.artifact_status = 'historical' OR x.superseded_by IS NOT NULL)
            WITH old, new, count(x) AS historical_cnt
            WHERE historical_cnt = 0
              AND coalesce(old.artifact_status, '') <> 'historical' AND old.superseded_by IS NULL
              AND coalesce(new.artifact_status, '') <> 'historical' AND new.superseded_by IS NULL
            SET old.artifact_status = 'historical',
                old.superseded_by = $new_id,
                old.last_accessed = $now,
                new.supersedes = $old_id
            MERGE (new)-[:SUPERSEDES]->(old)
            RETURN count(old) AS superseded
            """,
            {"old_id": old_id, "new_id": new_id, "now": now},
        )
        return bool(rows and int(rows[0].get("superseded", 0)) > 0)

    def find_artifacts(
        self,
        *,
        tokens: list[str] | None = None,
        anchors: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        rows = self._repo.execute(
            """
            MATCH (a:Entity)
            WHERE a.is_artifact = true
              AND (
                any(x IN $anchors WHERE x IN coalesce(a.artifact_anchors, []))
                OR any(tok IN $tokens WHERE toLower(coalesce(a.summary, '')) CONTAINS tok)
              )
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WITH a, collect(CASE WHEN e IS NULL THEN NULL
                                 ELSE {kind: e.kind, ref: e.ref, directness: e.directness,
                                       is_structural: e.is_structural} END) AS evidence
            RETURN
                a.artifact_id AS artifact_id,
                a.artifact_type AS type,
                a.summary AS summary,
                a.content AS body,
                a.artifact_status AS status,
                a.artifact_source AS source,
                a.artifact_anchors AS anchors,
                a.superseded_by AS superseded_by,
                [ev IN evidence WHERE ev IS NOT NULL] AS evidence
            ORDER BY a.artifact_id
            LIMIT $limit
            """,
            {"tokens": list(tokens or []), "anchors": list(anchors or []), "limit": safe_limit},
        )
        return [dict(r) for r in rows]

    def fetch_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (a:Entity {artifact_id: $artifact_id})
            WHERE a.is_artifact = true
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WITH a, collect(CASE WHEN e IS NULL THEN NULL
                                 ELSE {kind: e.kind, ref: e.ref} END) AS evidence
            RETURN
                a.artifact_id AS artifact_id,
                a.artifact_type AS type,
                a.summary AS summary,
                a.artifact_status AS status,
                a.artifact_source AS source,
                a.artifact_anchors AS anchors,
                a.superseded_by AS superseded_by,
                [ev IN evidence WHERE ev IS NOT NULL] AS evidence
            """,
            {"artifact_id": artifact_id},
        )
        return dict(rows[0]) if rows else None


class FalkorWorkArtifactRepository(BaseWorkArtifactRepository):
    """Self-contained FalkorDBLite implementation of WorkArtifact reconciliation storage."""

    def __init__(self, repo: Any) -> None:
        super().__init__(repo)
        self._repo = repo

    def activate_artifact_reconciliation_schema(self) -> dict[str, Any]:
        ddl = (
            "CREATE INDEX FOR (a:WorkArtifact) ON (a.artifact_uuid)",
            "CREATE INDEX FOR (s:ArtifactSource) ON (s.source_uuid)",
            "CREATE INDEX FOR (s:ArtifactSource) ON (s.current_locator_key)",
            "CREATE INDEX FOR (c:ArtifactReconciliationCursor) ON (c.repository)",
        )
        executed = 0
        for stmt in ddl:
            try:
                self._repo.execute(stmt, {})
                executed += 1
            except Exception as exc:
                if "already indexed" not in str(exc).lower():
                    raise
        return {
            "queries_executed": executed,
            "constraints_online": sorted(_REQUIRED_WORK_ARTIFACT_CONSTRAINTS),
            "constraints_missing": [],
            "ready": True,
        }

    def backfill_source_uuids(self, *, batch_size: int = 200) -> int:
        updated = 0
        while True:
            rows = self._repo.execute(
                """
                MATCH (s:ArtifactSource)
                WHERE s.source_uuid IS NULL
                RETURN toString(id(s)) AS node_id
                LIMIT $limit
                """,
                {"limit": int(batch_size)},
            )
            if not rows:
                break
            updates = [{"node_id": int(r["node_id"]), "uid": uuid4().hex} for r in rows]
            self._repo.execute(
                """
                UNWIND $updates AS u
                MATCH (s:ArtifactSource)
                WHERE id(s) = u.node_id AND s.source_uuid IS NULL
                SET s.source_uuid = u.uid
                """,
                {"updates": updates},
            )
            updated += len(updates)
        return updated

    def backfill_current_locator_keys(self, *, batch_size: int = 200) -> int:
        updated = 0
        while True:
            rows = self._repo.execute(
                """
                MATCH (s:ArtifactSource)
                WHERE s.current_locator_key IS NULL
                  AND coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                RETURN toString(id(s)) AS node_id,
                       s.locator_repository AS repo,
                       coalesce(s.medium, 'markdown') AS medium,
                       s.locator_path AS path
                LIMIT $limit
                """,
                {"limit": int(batch_size)},
            )
            if not rows:
                break
            updates = [
                {
                    "node_id": int(r["node_id"]),
                    "key": _canonical_locator_key(
                        repository=str(r.get("repo") or ""),
                        medium=str(r.get("medium") or "markdown"),
                        path=str(r.get("path") or ""),
                    ),
                }
                for r in rows
            ]
            self._repo.execute(
                """
                UNWIND $updates AS u
                MATCH (s:ArtifactSource)
                WHERE id(s) = u.node_id AND s.current_locator_key IS NULL
                SET s.current_locator_key = u.key
                """,
                {"updates": updates},
            )
            updated += len(updates)
        return updated

    def artifact_reconciliation_preflight(self) -> dict[str, int]:
        rows = self._repo.execute(
            """
            CALL { MATCH (s:ArtifactSource) RETURN count(s) AS sources }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NULL
                RETURN count(s) AS missing_source_uuids
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE s.current_locator_key IS NULL
                  AND coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                RETURN count(s) AS missing_locator_keys
            }
            CALL {
                MATCH (a:WorkArtifact) WHERE a.artifact_uuid IS NOT NULL
                WITH a.artifact_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_artifact_uuids
            }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.source_uuid IS NOT NULL
                WITH s.source_uuid AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_source_uuids
            }
            CALL {
                MATCH (s:ArtifactSource)
                WHERE coalesce(s.resolution_status, 'resolved') <> 'unresolved'
                WITH trim(coalesce(s.locator_repository, '')) + '|' +
                     coalesce(s.medium, 'markdown') + '|' +
                     trim(coalesce(s.locator_path, '')) AS value,
                     count(*) AS n
                WHERE n > 1
                RETURN count(*) AS duplicate_raw_locators
            }
            CALL {
                MATCH (s:ArtifactSource) WHERE s.current_locator_key IS NOT NULL
                WITH s.current_locator_key AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_locator_keys
            }
            CALL {
                MATCH (c:ArtifactReconciliationCursor)
                WITH c.repository AS value, count(*) AS n WHERE n > 1
                RETURN count(*) AS duplicate_cursor_repositories
            }
            RETURN sources, missing_source_uuids, missing_locator_keys,
                   duplicate_artifact_uuids, duplicate_source_uuids,
                   duplicate_raw_locators, duplicate_locator_keys,
                   duplicate_cursor_repositories
            """,
            {},
        )
        keys = (
            "sources",
            "missing_source_uuids",
            "missing_locator_keys",
            "duplicate_artifact_uuids",
            "duplicate_source_uuids",
            "duplicate_raw_locators",
            "duplicate_locator_keys",
            "duplicate_cursor_repositories",
        )
        row = rows[0] if rows else {}
        return {key: int(row.get(key, 0) or 0) for key in keys}

    def mark_artifact_source_unresolved(
        self,
        *,
        source_uuid: str,
        reason: str,
        expected_artifact_uuid: str | None = None,
        expected_locator: Any | None = None,
        expected_repository: str | None = None,
        expected_medium: str | None = None,
        expected_path: str | None = None,
        expected_integrity: str | None = None,
        expected_last_reconciled_at: str | None = None,
        observed_commit: str | None = None,
    ) -> dict[str, Any]:
        if expected_locator is not None:
            expected_repository = expected_locator.get("repository") or ""
            expected_medium = expected_locator.get("medium") or "markdown"
            expected_path = expected_locator.get("path")
        expected_repository = expected_repository or ""
        expected_medium = expected_medium or "markdown"
        rows = self._repo.execute(
            """
            MATCH (a:WorkArtifact)-[:EMBODIED_IN]->(s:ArtifactSource {source_uuid: $source_uuid})
            SET s._reconcile_unresolved_lock = $lock_token
            WITH a, s,
                 (a.artifact_uuid = $expected_artifact_uuid
                  AND coalesce(s.locator_repository, '') = $expected_repository
                  AND coalesce(s.medium, $default_medium) = $expected_medium
                  AND (s.locator_path = $expected_path
                       OR (s.locator_path IS NULL AND $expected_path IS NULL))
                  AND (s.integrity = $expected_integrity
                       OR (s.integrity IS NULL AND $expected_integrity IS NULL))
                  AND (toString(s.last_reconciled_at) = $expected_last_reconciled_at
                       OR (s.last_reconciled_at IS NULL AND $expected_last_reconciled_at IS NULL))
                  AND coalesce(s.resolution_status, '') IN ['', $resolved]) AS fresh
            FOREACH (_ IN CASE WHEN fresh THEN [1] ELSE [] END |
                SET s.resolution_status = $unresolved,
                    s.resolution_reason = $reason,
                    s.observed_commit = coalesce($observed_commit, s.observed_commit),
                    s.last_reconciled_at = $now,
                    s.schema_version = $schema_version
            )
            REMOVE s._reconcile_unresolved_lock
            RETURN a.artifact_uuid AS artifact_uuid, fresh
            """,
            {
                "source_uuid": source_uuid,
                "lock_token": uuid4().hex,
                "expected_artifact_uuid": expected_artifact_uuid,
                "expected_repository": expected_repository,
                "expected_medium": expected_medium,
                "default_medium": "markdown",
                "expected_path": expected_path,
                "expected_integrity": expected_integrity,
                "expected_last_reconciled_at": expected_last_reconciled_at,
                "resolved": RESOLUTION_RESOLVED,
                "unresolved": RESOLUTION_UNRESOLVED,
                "reason": reason,
                "observed_commit": observed_commit,
                "now": falkor_now(),
                "schema_version": ARTIFACT_SCHEMA_VERSION,
            },
        )
        if not rows:
            return {"updated": False, "artifact_uuid": None}
        return {"updated": bool(rows[0].get("fresh")), "artifact_uuid": rows[0].get("artifact_uuid")}
