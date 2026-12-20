"""Shared constants and helpers for the Falkor todo/artifact modules.

Part of menhir.infrastructure.falkor_backend.todos_and_artifacts; re-exported by that facade.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from menhir.domain.namespace import TenancyScheme, tenant_scope_cypher
from menhir.domain.todo_location import TODO_LINK_RELATIONS
from menhir.infrastructure.falkor import decode_instant
from menhir.infrastructure.schema import ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS

_TODO_NAMESPACE = tenant_scope_cypher("n", scheme=TenancyScheme.NAMESPACE_PROPERTY)


RESOLUTION_RESOLVED = "resolved"


RESOLUTION_UNRESOLVED = "unresolved"


_TODO_LINK_RELATIONS = TODO_LINK_RELATIONS


_TODO_LIFECYCLE_RELATIONS: dict[str, str] = {
    "resolves": "RESOLVES_TODO",
    "reopens": "REOPENS_TODO",
}


_ALL_TODO_INBOUND_EDGES: list[str] = [
    *_TODO_LINK_RELATIONS.values(),
    *_TODO_LIFECYCLE_RELATIONS.values(),
    # Older Falkor stores may contain these edges. Allow reads only.
    "BLOCKS_TODO", "INFORMS_TODO", "RELATED_TO_TODO",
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


_TODO_STALE_DAYS = 30


_SUPERSESSION_EDGE = "SUPERSEDED_BY"


_VALID_PRIORITIES = frozenset({"high", "normal", "low"})


_ARTIFACT_TRUSTED_CONFIDENCE = 0.9


#: Canonical constraint name -> FalkorDBLite UNIQUE node tuple it must enforce (#1256).
#: Names come from ``schema.ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS`` so the two
#: engines report readiness under the same names; Falkor constraints are unnamed, so
#: readiness is decided by inspecting ``CALL db.constraints()`` for these tuples.
_ARTIFACT_RECONCILIATION_CONSTRAINTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "work_artifact_uuid_unique": ("WorkArtifact", ("artifact_uuid",)),
    "artifact_source_uuid_unique": ("ArtifactSource", ("source_uuid",)),
    "artifact_source_locator_unique": ("ArtifactSource", ("current_locator_key",)),
    "artifact_reconcile_cursor_repository_unique": (
        "ArtifactReconciliationCursor",
        ("repository",),
    ),
}
assert set(_ARTIFACT_RECONCILIATION_CONSTRAINTS) == set(
    ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS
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
