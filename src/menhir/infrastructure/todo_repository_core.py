"""Shared constants and helpers for the todo repository modules.

Part of menhir.infrastructure.todo_repository; re-exported by that facade.
"""

from __future__ import annotations

import re
from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher, verified_memory_scope_cypher
from menhir.domain.todo_location import TODO_LINK_RELATIONS
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher

_VALID_PRIORITIES = frozenset({"low", "normal", "high"})


_VALID_STATUSES = frozenset({"open", "closed"})


TODO_AGE_DAYS_CYPHER = "duration.inDays(datetime(n.created_at), datetime()).days"


TODO_STALE_AFTER_DAYS = 30


_SEARCH_SCAN_CAP = 200


_TODO_LINK_RELATIONS = TODO_LINK_RELATIONS


_TODO_LIFECYCLE_RELATIONS: dict[str, str] = {
    "resolves": "RESOLVES_TODO",
    "reopens": "REOPENS_TODO",
}


_ALL_TODO_INBOUND_EDGES: list[str] = [
    *_TODO_LINK_RELATIONS.values(),
    *_TODO_LIFECYCLE_RELATIONS.values(),
]

# A shared TODO can have private sources. Recheck both endpoints because
# the second lookup by UUID can also match another silo's TODO.
TODO_INBOUND_LINKS_CYPHER = f"""
    MATCH (m:Entity)-[r]->(t:Todo {{uuid: $uuid}})
    WHERE type(r) IN $edge_types
      AND {tenant_scope_cypher("t", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
      AND {verified_memory_scope_cypher("m")}
    {row_erasure_gate_cypher("m", "m, r, t")}
    RETURN type(r) AS relation, m.uuid AS memory_uuid,
           m.name AS memory_name, m.created_at AS created_at
    ORDER BY m.created_at DESC
"""


#: What a todo fetched by uuid still says while an erase covers it: which todo it is, not its text.
TODO_WITHHELD_KEEP = frozenset({
    "uuid", "priority", "status", "created_at", "closed_at", "namespace", "age_days", "stale",
})


_TODO_SUPERSESSION_EDGE = "SUPERSEDED_BY"


# Both graph engines use this list, so a search looks for the same words on either.
_STOPWORDS = frozenset({
    "about", "above", "after", "again", "against", "before", "being",
    "between", "could", "doing", "during", "having", "needs", "other",
    "their", "there", "these", "those", "under", "until", "using",
    "where", "which", "while", "would", "should", "shall", "might",
})


def _query_words(text: str) -> list[str]:
    """Extract meaningful words (>= 5 chars, not stopwords) for keyword search."""
    return [
        w for w in re.findall(r"\b[a-zA-Z]{5,}\b", (text or "").lower())
        if w not in _STOPWORDS
    ]
