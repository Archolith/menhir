"""Exact persisted-owner TODO search for the scoped context packer only."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from menhir.domain.namespace import (
    TenancyScheme,
    effective_memory_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher


def search_context_todos(
    execute: Callable[..., Iterable[Mapping[str, Any]]],
    query: str,
    words: list[str],
    *,
    limit: int,
    namespace: str,
) -> list[dict[str, Any]]:
    """Read one verified Todo namespace before limiting; never infer a missing owner."""
    scope = effective_memory_namespace(namespace)
    if scope is None:
        return []
    safe_limit = max(1, min(int(limit), 50))
    rows = execute(
        f"""
        WITH toLower($query_text) AS q, $words AS words
        MATCH (t:Todo {{status: 'open'}})
        WHERE {tenant_scope_cypher("t", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
          AND (toLower(t.content) CONTAINS q
               OR any(word IN words WHERE toLower(t.content) CONTAINS word))
        {row_erasure_gate_cypher("t", "t")}
        RETURN t.uuid AS uuid, t.content AS content, t.code_ref AS code_ref,
               t.priority AS priority, t.namespace AS ns
        ORDER BY CASE t.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END
        LIMIT $limit
        """,
        {
            "query_text": query.lower(),
            "words": words,
            "limit": safe_limit,
            **tenant_scope_params(scope),
        },
    )
    packed = []
    for row in rows:
        if effective_memory_namespace(row.get("ns")) == scope:
            packed.append({key: row.get(key) for key in ("uuid", "content", "code_ref", "priority")})
            if len(packed) >= safe_limit:
                break
    return packed
