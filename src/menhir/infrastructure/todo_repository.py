"""TodoRepository — direct Neo4j reads/writes for :Todo nodes.

:Todo nodes bypass the Graphiti enrichment pipeline entirely. They are
created and managed directly via Cypher, never queued for LLM processing.

Graph edges created at write time:
  (:Todo)-[:REFERENCES_FILE]->(:Entity)   — structural file node for code_ref
  (:Todo)-[:CREATED_FROM]->(:Episodic)    — episode that triggered the TODO
  (:Todo)-[:SUPERSEDED_BY]->(:Todo)       — refile lineage, see `supersede_todo`
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.paths import default_workspace_marker
from menhir.domain.todo_location import (
    DEFAULT_TODO_NAMESPACE,
    TODO_LINK_RELATIONS,
    code_ref_file_predicate,
    parse_code_ref,
)

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.todo_repository.
from menhir.infrastructure.todo_repository_core import (
    _VALID_PRIORITIES, _VALID_STATUSES, TODO_AGE_DAYS_CYPHER, TODO_STALE_AFTER_DAYS, _SEARCH_SCAN_CAP, _TODO_LINK_RELATIONS, _TODO_LIFECYCLE_RELATIONS, _ALL_TODO_INBOUND_EDGES, _TODO_SUPERSESSION_EDGE, _STOPWORDS, _query_words,
)
from menhir.infrastructure.todo_repository_create import TodoCreateMixin
from menhir.infrastructure.todo_repository_links import TodoLinksMixin
from menhir.infrastructure.todo_repository_lifecycle import TodoLifecycleMixin
from menhir.infrastructure.todo_repository_read import TodoReadMixin
from menhir.infrastructure.todo_repository_search import TodoSearchMixin

__all__ = [
    '_VALID_PRIORITIES',
    '_VALID_STATUSES',
    'TODO_AGE_DAYS_CYPHER',
    'TODO_STALE_AFTER_DAYS',
    '_SEARCH_SCAN_CAP',
    '_TODO_LINK_RELATIONS',
    '_TODO_LIFECYCLE_RELATIONS',
    '_ALL_TODO_INBOUND_EDGES',
    '_TODO_SUPERSESSION_EDGE',
    '_STOPWORDS',
    '_query_words',
    'TodoRepository',
    'annotations',
    're',
    'datetime',
    'timezone',
    'Any',
    'uuid4',
    'DEFAULT_NAMESPACE',
    'namespace_to_group_id',
    'normalize_namespace',
    'stamped_namespace',
    'ensure_scrubbed',
    'default_workspace_marker',
    'DEFAULT_TODO_NAMESPACE',
    'TODO_LINK_RELATIONS',
    'code_ref_file_predicate',
    'parse_code_ref',
]


@graph_operations("todos")
class TodoRepository(
    TodoCreateMixin,
    TodoLinksMixin,
    TodoLifecycleMixin,
    TodoReadMixin,
    TodoSearchMixin,
):
    """Direct Neo4j CRUD for :Todo nodes."""

    neo4j: Any  # Neo4jRepository

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j
