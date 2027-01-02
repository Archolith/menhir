"""Todo search and stale closing.

Part of TodoRepository; composed by menhir.infrastructure.todo_repository.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from menhir.domain.namespace import DEFAULT_NAMESPACE, normalize_namespace
from menhir.domain.todo_location import DEFAULT_TODO_NAMESPACE
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.todo_context_search import search_context_todos
from menhir.infrastructure.todo_repository_core import (
    TODO_AGE_DAYS_CYPHER, _SEARCH_SCAN_CAP, _query_words,
)

class TodoSearchMixin:
    """Todo search and stale closing."""

    @property
    def _keyword_search_executor(
        self,
    ) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
        """Share one graph execution boundary for both TODO keyword searches."""
        return self.neo4j.execute

    def search_context_todos(
        self, query: str, *, limit: int = 3, namespace: str
    ) -> list[dict[str, Any]]:
        return search_context_todos(
            self._keyword_search_executor, query, _query_words(query), limit=limit, namespace=namespace
        )

    def search_by_query(
        self,
        query: str,
        *,
        limit: int = 3,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find open todos whose content matches the query (keyword-based).

        Matches if the full query string appears in content, or if any
        significant word (>= 5 chars) from the query appears in content.
        Returns priority-sorted results.

        ``namespace`` follows ``list_todos``: a supplied namespace narrows to that
        silo plus ``DEFAULT_NAMESPACE``; ``None`` is unrestricted (#401). Unscoped = global
        BY DESIGN (CF-294), matching the other tools' empty-namespace behaviour; pinned
        clients always arrive with a namespace.

        The namespace filter runs in PYTHON, for the reason ``todo_supersession`` gives: the
        todo rule "own silo OR default bucket" is not ``tenant_scope_cypher``'s rule, and a
        hand-written Cypher predicate is what CF-127's ratchet stops. Scoped calls scan up to
        ``_SEARCH_SCAN_CAP`` matches before filtering, so a silo past that cap gets fewer
        todos, never another silo's.
        """
        safe_limit = max(1, min(limit, 50))
        words = _query_words(query)
        namespaces = (
            [normalize_namespace(namespace), DEFAULT_NAMESPACE] if namespace else None
        )
        # CF-299 (accepted): the scoped scan is capped at _SEARCH_SCAN_CAP across all silos
        # and filtered in Python, so a busy silo can crowd others out of the window. The
        # filter can only drop rows, never admit another silo's, so the failure is "fewer".
        rows = self._keyword_search_executor(
            """
            WITH toLower($query_text) AS q, $words AS words
            MATCH (t:Todo {status: 'open'})
            WHERE toLower(t.content) CONTAINS q
               OR any(word IN words WHERE toLower(t.content) CONTAINS word)
            """ + row_erasure_gate_cypher("t", "t") + """
            RETURN
                t.uuid      AS uuid,
                t.content   AS content,
                t.code_ref  AS code_ref,
                t.priority  AS priority,
                t.namespace AS ns
            ORDER BY
                CASE t.priority
                    WHEN 'high'   THEN 0
                    WHEN 'normal' THEN 1
                    ELSE               2
                END
            LIMIT $limit
            """,
            {
                # Not "query": Neo4jClient.execute spreads params into session.run(query, ...),
                # so that key raised TypeError and build_context silently dropped its todos.
                "query_text": query.lower(),
                "words": words,
                "limit": safe_limit if namespaces is None else _SEARCH_SCAN_CAP,
            },
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            ns = record.pop("ns", None)
            if namespaces is not None and (ns or DEFAULT_TODO_NAMESPACE) not in namespaces:
                continue
            out.append(record)
            if len(out) >= safe_limit:
                break
        return out

    def close_stale_todos(
        self, *, older_than_days: int = 60, dry_run: bool = True, namespace: str | None = None
    ) -> dict[str, Any]:
        """Close todos older than N days, optionally restricted to one namespace.

        Returns a dict with ``closed_count`` and ``preview`` (uuids that would
        be or were closed).  With ``dry_run=True`` (default), no todos are
        actually closed.

        Scoping deliberately differs from this file's READ idiom. ``list_todos`` and
        ``get_todo`` use the requested-plus-default rule
        (``[normalize_namespace(namespace), DEFAULT_NAMESPACE]``), which is a convenience: seeing
        the shared bucket alongside your own costs nothing. This is a BULK MUTATION, so it
        matches the requested namespace EXACTLY. A client scoped to one silo -- or pinned to
        it server-side -- must not close todos in the shared default bucket as a side effect
        of tidying its own.

        With no namespace supplied the behaviour is unchanged and unscoped, per the opt-in
        isolation contract in ``domain/namespace.py``.
        """
        now = datetime.now(timezone.utc).isoformat()
        safe_days = max(1, min(older_than_days, 365))

        scoped = bool((namespace or "").strip())
        ns_filter = "AND n.namespace = $namespace" if scoped else ""
        scope_params = {"namespace": normalize_namespace(namespace)} if scoped else {}

        # Find stale todos
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Todo {{status: 'open'}})
            WHERE {TODO_AGE_DAYS_CYPHER} >= $days
              {ns_filter}
            RETURN n.uuid AS uuid, n.content AS content, n.created_at AS created_at
            ORDER BY n.created_at ASC
            """,
            {"days": safe_days, **scope_params},
        )

        stale_uuids = [str(r.get("uuid")) for r in rows]

        if dry_run or not stale_uuids:
            return {
                "closed_count": 0,
                "preview_count": len(stale_uuids),
                "preview": stale_uuids,
                "older_than_days": safe_days,
                "dry_run": dry_run,
            }

        # Recheck scope at write time. The UUID index is not a uniqueness constraint.
        closed = self.neo4j.execute(
            f"""
            MATCH (n:Todo {{status: 'open'}})
            WHERE n.uuid IN $uuids {ns_filter}
            SET n.status = 'closed', n.closed_at = $now
            WITH n
            OPTIONAL MATCH (n)-[:HAS_REMINDER]->(r:Entity {{type: 'TEMPORAL', status: 'open'}})
            SET r.status = 'completed', r.last_accessed = datetime($now)
            RETURN count(DISTINCT n) AS closed
            """,
            {"uuids": stale_uuids, "now": now, **scope_params},
        )
        closed_count = int(closed[0].get("closed", 0)) if closed else 0

        return {
            "closed_count": closed_count,
            "preview_count": len(stale_uuids),
            "preview": stale_uuids,
            "older_than_days": safe_days,
            "dry_run": False,
        }
