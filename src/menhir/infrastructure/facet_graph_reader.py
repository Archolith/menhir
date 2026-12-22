"""Neo4jFacetGraphReader — the bounded bulk prefetch supplying FacetInputs (R2, Phase 2b-real).

One Cypher over the candidate pool maps each memory to:
- its ANCHORED_TO **file** anchors (``structure_path``) + those files' ``structure_project``,
- the symbols those files ``DEFINES`` (``symbol_kind``),
- node scope/belief/time metadata (namespace, conflict_status, created_at, content).

Implements the domain ``FacetGraphReader`` protocol, so ``FacetCandidateSource`` stays
graph-agnostic. One round-trip for the whole pool (bounded), no per-candidate query.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Protocol

from menhir.domain.facet_candidate_source import FacetInputs
from menhir.domain.namespace import normalize_namespace, tenant_scope_params, verified_memory_scope_cypher
from menhir.domain.temporal import parse_iso8601, search_valid_at_allows
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.base.graph_reads import entity_not_withheld_cypher, entity_read_fence_cypher

# An optional ranking lane must not grow with every structural edge in
# a large project. Read 32 ordered anchors (plus one to detect truncation)
# and at most 64 ordered symbols per file / candidate. Native adapters
# already accept server-side timeouts; 2s per statement attempt bounds the
# expansion's remaining work, not socket time or retries.
_FACET_ANCHOR_LIMIT = 32
_FACET_SYMBOL_LIMIT = 64
_FACET_QUERY_TIMEOUT_S = 2.0

# conflict_status values that mean the memory is no longer current -> a stale belief bucket.
_STALE_CONFLICT = frozenset({"superseded", "historical", "outdated"})

_FACET_INPUTS_CYPHER = f"""
MATCH (n:Entity) WHERE n.uuid IN $uuids
  AND {verified_memory_scope_cypher("n")}
  AND {entity_not_withheld_cypher("n")}
  AND {non_structural_memory_cypher("n")}
{entity_read_fence_cypher("n")}
CALL {{
  WITH n
  MATCH (n)-[:ANCHORED_TO]->(f) WHERE f.structure_path IS NOT NULL
  WITH DISTINCT f
  ORDER BY f.structure_path, f.structure_project, f.uuid LIMIT $anchor_scan_limit
  RETURN collect(f) AS anchors
}}
CALL {{
  WITH anchors
  UNWIND anchors[0..$anchor_limit] AS anchor
  CALL {{
    WITH anchor
    MATCH (anchor)-[:DEFINES]->(s)
    WHERE s.symbol_kind IS NOT NULL AND s.name IS NOT NULL
    WITH DISTINCT s.name AS symbol ORDER BY symbol LIMIT $symbol_limit
    RETURN collect(symbol) AS anchor_symbols
  }}
  UNWIND anchor_symbols AS symbol
  WITH DISTINCT symbol ORDER BY symbol LIMIT $symbol_limit
  RETURN collect(symbol) AS symbols
}}
RETURN n.uuid AS uuid,
       coalesce(n.content, n.summary, n.name, '') AS content,
       coalesce(n.namespace, n.group_id) AS namespace,
       n.conflict_status AS conflict_status,
       toString(n.valid_at) AS valid_at,
       toString(n.invalid_at) AS invalid_at,
       toString(n.expired_at) AS expired_at,
       [anchor IN anchors[0..$anchor_limit] | anchor.structure_path] AS files,
       [anchor IN anchors[0..$anchor_limit] | anchor.structure_project] AS projects,
       size(anchors) > $anchor_limit AS anchors_truncated,
       symbols
"""


class _Executable(Protocol):
    def execute(
        self, query: str, params: dict[str, Any] | None = None, *, timeout_s: float | None = None,
    ) -> list[dict[str, Any]]:
        ...


class Neo4jFacetGraphReader:
    """Bounded bulk facet prefetch over a candidate pool (implements FacetGraphReader)."""

    def __init__(self, neo4j: _Executable, *, namespace: str | None = None) -> None:
        self._neo4j = neo4j
        self._scope = tenant_scope_params(namespace)

    def fetch_facet_inputs(self, uuids: list[str]) -> dict[str, FacetInputs]:
        pool = list(dict.fromkeys(u for u in uuids if u))
        if not pool:
            return {}
        now = datetime.now(UTC)
        rows = self._neo4j.execute(
            _FACET_INPUTS_CYPHER,
            {
                "uuids": pool,
                "anchor_limit": _FACET_ANCHOR_LIMIT,
                "anchor_scan_limit": _FACET_ANCHOR_LIMIT + 1,
                "symbol_limit": _FACET_SYMBOL_LIMIT,
                **self._scope,
            },
            timeout_s=_FACET_QUERY_TIMEOUT_S,
        )
        return {
            str(row["uuid"]): _row_to_inputs(row, now=now)
            for row in rows if row.get("uuid") and search_valid_at_allows(row.get("valid_at"))
        }


def _row_to_inputs(row: dict[str, Any], *, now: datetime) -> FacetInputs:
    files = tuple(dict.fromkeys(_clean(row.get("files"))))
    symbols = _clean(row.get("symbols"))
    projects = list(dict.fromkeys(_clean(row.get("projects"))))
    # Scope 'project' is a scalar: use it only when all anchors agree (unambiguous scope).
    project = projects[0] if len(projects) == 1 and not row.get("anchors_truncated") else None
    conflict = str(row.get("conflict_status") or "").lower()
    expired_at = parse_iso8601(row.get("expired_at"))
    belief_expired = expired_at is not None and expired_at <= now
    belief_bucket = "historical" if belief_expired or conflict in _STALE_CONFLICT else None
    owner = row.get("namespace")
    return FacetInputs(
        content=str(row.get("content") or ""),
        namespace=normalize_namespace(owner) if isinstance(owner, str) and owner == owner.strip() else None,
        project=project,
        belief_bucket=belief_bucket,
        valid_time=row.get("valid_at"),
        invalid_at=row.get("invalid_at"),
        expired_at=row.get("expired_at"),
        anchored_files=files,
        anchored_symbols=symbols,
    )


def _clean(values: Iterable[Any] | None) -> tuple[str, ...]:
    return tuple(str(v) for v in (values or []) if v)
