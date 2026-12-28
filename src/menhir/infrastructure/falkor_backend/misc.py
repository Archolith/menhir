"""Self-contained FalkorDBLite implementations for PersonalMemoryRepository and structural anchoring."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.namespace import (
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
    turn_evidence_cursor_keys,
)
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import FALKOR_NUL_REPLACEMENT
from menhir.infrastructure.falkor_backend.clock import falkor_now

_TE_IN_KEYS = tenant_scope_cypher("t")


def _sanitize_keys(keys: list[str]) -> list[str]:
    return [k.replace("\x00", FALKOR_NUL_REPLACEMENT) if "\x00" in k else k for k in keys]


@graph_operations("personal_memory")
class FalkorPersonalMemoryRepository:
    """Self-contained FalkorDBLite watermark repository for personal-memory consolidation."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def mark_consolidated(self, namespace: str, *, at: str) -> None:
        self._repo.execute(
            """
            MERGE (w:ConsolidationWatermark {group_id: $ns})
            SET w.last_run_at = $at
            """,
            params={"ns": namespace, "at": at},
        )

    def advance_scalar_cursor(
        self,
        namespace: str,
        *,
        cursor_at: str,
        cursor_uuid: str,
        perceiver_version: str,
        at: str,
        evaluated: list[dict[str, str]] | None = None,
    ) -> None:
        query = """
            UNWIND $keys AS k
            MERGE (w:ScalarConsolidationWatermark {group_id: k})
            WITH w, $cursor_at AS pos
            WITH w, pos, (w.cursor_at IS NULL OR w.perceiver_version IS NULL
                          OR w.perceiver_version <> $pv OR pos > toString(w.cursor_at)
                          OR (pos = w.cursor_at AND $cu > coalesce(w.cursor_uuid, ''))) AS forward
            SET w.cursor_at = CASE WHEN forward THEN pos ELSE w.cursor_at END,
                w.cursor_uuid = CASE WHEN forward THEN $cu ELSE w.cursor_uuid END,
                w.perceiver_version = $pv, w.last_run_at = $at
        """
        params: dict[str, Any] = {
            "keys": _sanitize_keys(turn_evidence_cursor_keys(namespace)),
            "cursor_at": cursor_at,
            "cu": cursor_uuid,
            "pv": str(perceiver_version),
            "at": at,
        }
        if evaluated:
            query += f"""
            WITH count(*) AS _advanced
            CALL {{
                WITH _advanced
                UNWIND $evaluated AS e
                MATCH (t:TurnEvidence {{turn_id: e.turn_id}})
                WHERE {_TE_IN_KEYS} AND t.recorded_at = e.recorded_at
                SET t.scalar_evaluated_perceiver_version = $pv,
                    t.scalar_evaluated_inputs_sha256 = e.inputs_sha256,
                    t.scalar_evaluated_receipt_version = 1,
                    t.scalar_evaluated_at = $at
                RETURN count(t) AS _stamped
            }}
            """
            params["evaluated"] = evaluated
            params.update(tenant_scope_params(stamped_namespace(namespace)))
        self._repo.execute(query, params=params)


def resolve_structural_entities_falkor(
    repo: Any,
    project: str | list[str] | None,
    file_paths: list[str],
    *,
    limit: int | None = 50,
) -> list[dict[str, str]]:
    """Self-contained FalkorDBLite structural reference resolution."""
    if not file_paths or project == []:
        return []
    projects = [project] if isinstance(project, str) else project
    project_clause = "AND n.structure_project IN $projects" if projects is not None else ""
    limit_clause = "LIMIT $limit" if limit is not None else ""
    suffix = FALKOR.join_text(["'/'", "candidate"])
    rows = repo.execute(
        f"""
        UNWIND $paths AS reference
        WITH reference, CASE WHEN reference STARTS WITH './' THEN substring(reference, 2)
                             ELSE reference END AS candidate
        CALL {{
            WITH reference, candidate
            MATCH (n:Entity)
            WHERE n.structure_role IN ['file', 'File', 'entrypoint', 'config', 'test']
              AND n.uuid IS NOT NULL
              AND (n.structure_path = candidate
                   OR (NOT (reference CONTAINS '/') AND n.structure_path ENDS WITH ({suffix})))
              {project_clause}
            WITH n LIMIT 2
            RETURN collect(n) AS matches
        }}
        WITH matches WHERE size(matches) = 1
        WITH matches[0] AS n
        RETURN DISTINCT n.uuid AS uuid,
               n.structure_project AS project,
               n.structure_path AS path
        ORDER BY project, path, uuid
        {limit_clause}
        """,
        params={
            "paths": list(dict.fromkeys(file_paths)),
            **({"limit": int(limit)} if limit is not None else {}),
            **({"projects": projects} if projects is not None else {}),
        },
    )
    return [
        {"uuid": str(r["uuid"]), "project": str(r["project"]), "path": str(r["path"])}
        for r in rows
        if r.get("uuid")
    ]


def create_anchor_edges_falkor(
    repo: Any,
    memory_uuid: str | list[str],
    structural_uuids: list[str],
    *,
    confidence: float = 0.9,
    source: str = "structural_anchoring",
    max_edges: int = 256,
) -> int:
    """Self-contained FalkorDBLite anchor edge creation."""
    from itertools import islice, product

    semantic = (
        [memory_uuid]
        if isinstance(memory_uuid, str)
        else list(dict.fromkeys(str(u) for u in memory_uuid if u))
    )
    structural = list(dict.fromkeys(str(u) for u in structural_uuids if u))
    if not semantic or not structural or max_edges <= 0:
        return 0
    pairs = [
        {
            "sem": sem_uuid,
            "struct": struct_uuid,
            "edge_uuid": uuid4().hex,
            "anchor_source": source,
            "weight": float(confidence),
        }
        for struct_uuid, sem_uuid in islice(product(structural, semantic), max_edges)
    ]
    if not pairs:
        return 0
    fact = FALKOR.join_text(["'Memory linked to code file: '", "struct.structure_path"])
    rows = repo.execute(
        f"""
        UNWIND $pairs AS pair
        MATCH (sem:Entity {{uuid: pair.sem}}), (struct:Entity {{uuid: pair.struct}})
        WHERE sem.structure_role IS NULL AND struct.structure_role IS NOT NULL
        MERGE (sem)-[r:ANCHORED_TO]->(struct)
        ON CREATE SET
            r.uuid = pair.edge_uuid,
            r.source = 'structural-anchor',
            r.anchor_source = pair.anchor_source,
            r.weight = pair.weight,
            r.created_at = $now,
            r.fact = {fact}
        RETURN count(r) AS created
        """,
        params={"pairs": pairs, "now": falkor_now()},
    )
    return int(rows[0].get("created", 0)) if rows else 0
