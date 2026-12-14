"""Memory-to-todo linking and inbound links.

Part of TodoRepository; composed by menhir.infrastructure.todo_repository.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.todo_location import DEFAULT_TODO_NAMESPACE
from menhir.infrastructure.todo_repository_core import _TODO_LINK_RELATIONS, _ALL_TODO_INBOUND_EDGES

class TodoLinksMixin:
    """Memory-to-todo linking and inbound links."""

    def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]:
        """Point a durable semantic entity at a todo.

        Direction is always inward: a memory references the todo. The todo stays
        an operational object -- knowledge lives in memories and semantic
        objects, never accumulating inside the todo itself.

        The single exception is SUPERSEDED_BY (see ``supersede_todo``), which is
        todo-to-todo because it states an identity fact rather than a knowledge
        claim. It is not reachable from here: this method only ever writes the
        relations in ``_TODO_LINK_RELATIONS``.

        Eligibility is deliberately narrow. Only PERSISTENT, non-structural
        entities may link. A file does not "address" a todo, and admitting
        structural nodes would recreate the CONCERNS noise problem in a typed
        costume.

        Returns a dict with ``linked`` and, when refused, a ``reason``. Refusing
        is not an error: callers get a reason rather than an exception, because
        a rejected link is a data-quality signal, not a crash.
        """
        edge_type = _TODO_LINK_RELATIONS.get(relation)
        if edge_type is None:
            return {"linked": False, "reason": "unsupported_relation", "relation": relation}

        rows = self.neo4j.execute(
            f"""
            MATCH (t:Todo {{uuid: $todo_uuid}})
            MATCH (m:Entity {{uuid: $memory_uuid}})
            WHERE m.scope = 'PERSISTENT'
              AND m.structure_role IS NULL
              // Visibility mirrors the read rule: a memory may link to a todo in
              // its own silo or in the shared default bucket, never across silos.
              AND t.namespace IN [coalesce(m.namespace, $default_ns), $default_ns]
            MERGE (m)-[r:{edge_type}]->(t)
            RETURN count(r) AS linked
            """,
            {
                "todo_uuid": todo_uuid,
                "memory_uuid": memory_uuid,
                "default_ns": DEFAULT_TODO_NAMESPACE,
            },
        )
        if rows and int(rows[0].get("linked", 0)) > 0:
            return {"linked": True, "relation": relation, "edge_type": edge_type}
        return {"linked": False, "reason": "ineligible_or_not_found", "relation": relation}

    def todo_inbound_links(self, todo_uuid: str) -> list[dict[str, Any]]:
        """Semantic entities referencing this todo, newest first."""
        return self.neo4j.execute(
            """
            MATCH (m:Entity)-[r]->(t:Todo {uuid: $uuid})
            WHERE type(r) IN $edge_types
            RETURN type(r)  AS relation,
                   m.uuid   AS memory_uuid,
                   m.name   AS memory_name,
                   m.created_at AS created_at
            ORDER BY m.created_at DESC
            """,
            {"uuid": todo_uuid, "edge_types": _ALL_TODO_INBOUND_EDGES},
        )
