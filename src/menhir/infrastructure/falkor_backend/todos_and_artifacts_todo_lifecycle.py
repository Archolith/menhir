"""Todo lifecycle transitions, supersession, and search.

Part of FalkorTodoRepository; composed by menhir.infrastructure.falkor_backend.todos_and_artifacts.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import (
    _TODO_LIFECYCLE_RELATIONS, _SEARCH_SCAN_CAP, _query_words, _SUPERSESSION_EDGE,
)
from menhir.infrastructure.todo_context_search import search_context_todos

class FalkorTodoLifecycleMixin:
    """Todo lifecycle transitions, supersession, and search."""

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

    def search_context_todos(
        self, query: str, *, limit: int = 3, namespace: str
    ) -> list[dict[str, Any]]:
        return search_context_todos(
            self._repo.execute, query, _query_words(query), limit=limit, namespace=namespace
        )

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
            """ + row_erasure_gate_cypher("t", "t") + """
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
