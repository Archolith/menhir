"""Shared constants and helpers for the todo repository modules.

Part of menhir.infrastructure.todo_repository; re-exported by that facade.
"""

from __future__ import annotations

import re
from menhir.domain.todo_location import TODO_LINK_RELATIONS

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


_TODO_SUPERSESSION_EDGE = "SUPERSEDED_BY"


_STOPWORDS = frozenset({
    "about", "above", "after", "again", "against", "before", "being",
    "between", "could", "doing", "during", "having", "needs", "other",
    "their", "there", "these", "those", "under", "until", "using",
    "where", "which", "while", "would", "should", "shall", "might",
})


def _query_words(text: str) -> list[str]:
    """Extract meaningful words (>= 5 chars, not stopwords) for keyword search."""
    return [
        w for w in re.findall(r"\b[a-zA-Z]{5,}\b", text.lower())
        if w not in _STOPWORDS
    ]
