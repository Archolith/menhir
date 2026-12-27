"""Falkor artifact repository.

Part of menhir.infrastructure.falkor_backend.todos_and_artifacts; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.artifacts import PROMOTABLE_EVIDENCE
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.publish_fence import NEW_TEXT, execute_copy_fenced
from menhir.infrastructure.base.artifact_create import (
    artifact_create_params, artifact_create_result,
)
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend.todos_and_artifacts_core import (
    _ARTIFACT_TRUSTED_CONFIDENCE,
)

@graph_operations("artifacts")
class FalkorArtifactRepository:
    """Self-contained FalkorDBLite implementation of the L4 institutional Artifact repository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def create_artifact(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        summary: str,
        body: str = "",
        status: str = "candidate",
        source: str = "agent",
        anchors: list[str] | None = None,
        evidence: list[dict[str, Any]] | None = None,
        source_confidence: float | None = 0.5,
    ) -> dict[str, Any]:
        params = artifact_create_params(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            summary=summary,
            source=source,
            status=status,
            body=body,
            evidence=evidence,
            anchors=anchors,
            source_confidence=0.5 if source_confidence is None else source_confidence,
            now=falkor_now(),
        )
        query = """
            MERGE (a:Entity {artifact_id: $artifact_id})
            ON CREATE SET
                a.uuid = $uuid,
                a.name = $name,
                a.summary = $summary,
                a.content = $body,
                a.group_id = '',
                a.type = 'SEMANTIC',
                a.scope = $scope,
                a.is_artifact = true,
                a.artifact_type = $artifact_type,
                a.artifact_status = $status,
                a.artifact_source = $source,
                a.artifact_anchors = $anchors,
                a.source_confidence = $source_confidence,
                a.user_flagged = false,
                a.created_at = $now,
                a.last_accessed = $now,
                a.freshness = 'ACTIVE',
                a.edge_count = 0,
                a.sharpness = 0.0
            ON MATCH SET
                a.summary = $summary,
                a.artifact_anchors = $anchors,
                a.last_accessed = $now
            FOREACH (ev IN $evidence |
                MERGE (e:Evidence {artifact_id: $artifact_id, kind: ev.kind, ref: ev.ref})
                ON CREATE SET
                    e.uuid = ev.uuid,
                    e.directness = ev.directness,
                    e.note = ev.note,
                    e.is_structural = ev.is_structural,
                    e.created_at = $now
                MERGE (a)-[:SUPPORTED_BY]->(e)
            )
            WITH a
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            RETURN
                a.uuid AS uuid,
                a.scope AS scope,
                a.artifact_status AS status,
                a.created_at AS created_at,
                count(e) AS evidence_count
            """

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            # ``work`` may run again after a rollback: it reads nothing the transaction wrote.
            return tx.execute(query, params=params)

        # ADR 0028: the artifact is written with group_id '' and no namespace, so the fence key
        # is the default namespace's. No retry keys, no anchors: the write copies no erased text.
        with refusing_erased_writes():
            rows = execute_copy_fenced(
                self._repo,
                normalize_namespace(None),
                NEW_TEXT,
                (),
                work,
            )
        return artifact_create_result(rows, params)

    def promote_artifact(
        self, artifact_id: str, *, trusted_confidence: float = _ARTIFACT_TRUSTED_CONFIDENCE
    ) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (a:Entity {artifact_id: $artifact_id})
            WHERE a.scope = 'CANDIDATE'
              AND a.artifact_status = 'candidate'
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WHERE toLower(trim(e.kind)) IN $promotable_kinds
            WITH a, count(e) AS promotable_ev
            WHERE promotable_ev > 0
            SET a.scope = 'PERSISTENT',
                a.artifact_status = 'trusted',
                a.freshness = 'ACTIVE',
                a.source_confidence = $trusted_confidence,
                a.promoted_at = $now,
                a.last_accessed = $now
            RETURN count(a) AS promoted
            """,
            {
                "artifact_id": artifact_id,
                "now": now,
                "trusted_confidence": float(trusted_confidence),
                "promotable_kinds": sorted(PROMOTABLE_EVIDENCE),
            },
        )
        return bool(rows and int(rows[0].get("promoted", 0)) > 0)

    def supersede_artifact(self, old_id: str, new_id: str) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (old:Entity {artifact_id: $old_id}), (new:Entity {artifact_id: $new_id})
            WHERE old.artifact_id <> new.artifact_id
            OPTIONAL MATCH (x:Entity)
            WHERE x.artifact_id IN [$old_id, $new_id]
              AND (x.artifact_status = 'historical' OR x.superseded_by IS NOT NULL)
            WITH old, new, count(x) AS historical_cnt
            WHERE historical_cnt = 0
              AND coalesce(old.artifact_status, '') <> 'historical' AND old.superseded_by IS NULL
              AND coalesce(new.artifact_status, '') <> 'historical' AND new.superseded_by IS NULL
            SET old.artifact_status = 'historical',
                old.superseded_by = $new_id,
                old.last_accessed = $now,
                new.supersedes = $old_id
            MERGE (new)-[:SUPERSEDES]->(old)
            RETURN count(old) AS superseded
            """,
            {"old_id": old_id, "new_id": new_id, "now": now},
        )
        return bool(rows and int(rows[0].get("superseded", 0)) > 0)

    def find_artifacts(
        self,
        *,
        tokens: list[str] | None = None,
        anchors: list[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))
        rows = self._repo.execute(
            """
            MATCH (a:Entity)
            WHERE a.is_artifact = true
              AND (
                any(x IN $anchors WHERE x IN coalesce(a.artifact_anchors, []))
                OR any(tok IN $tokens WHERE toLower(coalesce(a.summary, '')) CONTAINS tok)
              )
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WITH a, collect(CASE WHEN e IS NULL THEN NULL
                                 ELSE {kind: e.kind, ref: e.ref, directness: e.directness,
                                       is_structural: e.is_structural} END) AS evidence
            RETURN
                a.artifact_id AS artifact_id,
                a.artifact_type AS type,
                a.summary AS summary,
                a.content AS body,
                a.artifact_status AS status,
                a.artifact_source AS source,
                a.artifact_anchors AS anchors,
                a.superseded_by AS superseded_by,
                [ev IN evidence WHERE ev IS NOT NULL] AS evidence
            ORDER BY a.artifact_id
            LIMIT $limit
            """,
            {"tokens": list(tokens or []), "anchors": list(anchors or []), "limit": safe_limit},
        )
        return [dict(r) for r in rows]

    def fetch_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (a:Entity {artifact_id: $artifact_id})
            WHERE a.is_artifact = true
            OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
            WITH a, collect(CASE WHEN e IS NULL THEN NULL
                                 ELSE {kind: e.kind, ref: e.ref} END) AS evidence
            RETURN
                a.artifact_id AS artifact_id,
                a.artifact_type AS type,
                a.summary AS summary,
                a.artifact_status AS status,
                a.artifact_source AS source,
                a.artifact_anchors AS anchors,
                a.superseded_by AS superseded_by,
                [ev IN evidence WHERE ev IS NOT NULL] AS evidence
            """,
            {"artifact_id": artifact_id},
        )
        return dict(rows[0]) if rows else None
