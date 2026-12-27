"""ArtifactRepository — direct Neo4j reads/writes for L4 institutional artifacts.

The menhir-side store for the L4 slice (bench spec: archolith_bench/l4; plan:
.agent/archive/plans/l4-artifact-loop-v0.md). An artifact is an :Entity node carrying
artifact_* fields, written directly via Cypher exactly like the CANDIDATE review tier
and TEMPORAL nodes — bypassing the Graphiti enrichment pipeline. It reuses the existing
scope machinery rather than inventing a parallel one:

    artifact_status=trusted    -> scope PERSISTENT   (recallable as fact)
    artifact_status=candidate  -> scope CANDIDATE    (review tier)
    artifact_status=historical -> scope PERSISTENT, superseded (kept, never deleted)

The one genuinely new structure is FIRST-CLASS Evidence: each artifact is linked to
:Evidence nodes by a SUPPORTED_BY edge, so evidence is a node you can query and audit,
not a loose note string. Supersession adds a (new)-[:SUPERSEDES]->(old) edge and flips
the old artifact to historical; it never deletes (invariant 7).

The shared create policy validates requested trust before writing. This repository also
checks evidence in the promotion query so an evidence-less artifact cannot be promoted.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from menhir.domain.artifacts import PROMOTABLE_EVIDENCE
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.publish_fence import NEW_TEXT, execute_copy_fenced
from menhir.infrastructure.base.artifact_create import (
    artifact_create_params,
    artifact_create_result,
)


@graph_operations("artifacts")
class ArtifactRepository:
    """Direct Neo4j CRUD for L4 artifact :Entity nodes + first-class :Evidence."""

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def create_artifact(
        self,
        *,
        artifact_id: str,
        artifact_type: str,
        summary: str,
        source: str,
        status: str,
        body: str = "",
        evidence: list[dict[str, Any]] | None = None,
        anchors: list[str] | None = None,
        source_confidence: float = 0.5,
    ) -> dict[str, Any]:
        """Create or refresh an artifact :Entity (idempotent on artifact_id) and link its
        first-class :Evidence nodes via SUPPORTED_BY.

        `status` is the policy decision (domain.artifacts.decide_status) — one of
        'candidate' or 'trusted'; the node scope is derived from it. Evidence is matched
        on (artifact_id, kind, ref) so re-emitting the same artifact does not duplicate
        evidence. FOREACH is used so an evidence-less artifact still writes cleanly.

        ON MATCH deliberately does NOT touch artifact_status or scope: a re-capture refreshes
        provenance only, so it can neither resurrect a HISTORICAL artifact nor silently
        re-trust one (invariant 7). Status transitions go through promote/supersede alone.
        """
        params = artifact_create_params(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            summary=summary,
            source=source,
            status=status,
            body=body,
            evidence=evidence,
            anchors=anchors,
            source_confidence=source_confidence,
            now=datetime.now(timezone.utc).isoformat(),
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
                a.created_at = datetime($now),
                a.last_accessed = datetime($now),
                a.freshness = 'ACTIVE',
                a.edge_count = 0,
                a.sharpness = 0.0
            ON MATCH SET
                a.summary = $summary,
                a.artifact_anchors = $anchors,
                a.last_accessed = datetime($now)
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
                self.neo4j,
                normalize_namespace(None),
                NEW_TEXT,
                (),
                work,
            )
        return artifact_create_result(rows, params)

    def promote_artifact(self, artifact_id: str, *, trusted_confidence: float = 0.9) -> bool:
        """Flip a CANDIDATE artifact to TRUSTED (scope PERSISTENT). Fail-closed: refuses
        unless the artifact has at least one PROMOTABLE SUPPORTED_BY :Evidence — an
        agent_inference-only artifact (LLM self-evidence) can NOT be trusted (invariant 3
        + 4). The caller (ArtifactService) checks this too; the Cypher guard is defense-in-
        depth. Promotion also lifts source_confidence off the neutral candidate default."""
        now = datetime.now(timezone.utc).isoformat()
        rows = self.neo4j.execute(
            """
            MATCH (a:Entity {artifact_id: $artifact_id})
            WHERE a.scope = 'CANDIDATE'
              AND a.artifact_status = 'candidate'
              AND EXISTS { MATCH (a)-[:SUPPORTED_BY]->(e:Evidence)
                            WHERE toLower(trim(e.kind)) IN $promotable_kinds }
            SET a.scope = 'PERSISTENT',
                a.artifact_status = 'trusted',
                a.freshness = 'ACTIVE',
                a.source_confidence = $trusted_confidence,
                a.promoted_at = datetime(),
                a.last_accessed = datetime($now)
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
        """Mark `old_id` historical, link (new)-[:SUPERSEDES]->(old). Never deletes
        (invariant 7). Returns True if the old artifact was found and superseded."""
        now = datetime.now(timezone.utc).isoformat()
        # #741: write-lock every node carrying either id (sorted id order, as WorkArtifact
        # supersession does) before reading status, then refuse when ANY copy of either id is
        # historical. A historical replacement would let b->a follow a->b (a cycle); a historical
        # old would overwrite the recorded replacement. The lock token is set and removed, so
        # nothing is stored. The MERGE takes further locks and two opposite calls can still
        # deadlock there; Neo4jRepository.execute retries deadlocks.
        first_id, second_id = sorted((old_id, new_id))
        rows = self.neo4j.execute(
            """
            MATCH (first:Entity {artifact_id: $first_id})
            SET first._artifact_supersede_lock = true
            REMOVE first._artifact_supersede_lock
            WITH collect(first) AS firsts
            MATCH (second:Entity {artifact_id: $second_id})
            SET second._artifact_supersede_lock = true
            REMOVE second._artifact_supersede_lock
            WITH firsts, collect(second) AS seconds
            WHERE size(firsts) > 0 AND size(seconds) > 0
              AND NOT EXISTS {
                MATCH (x:Entity) WHERE x.artifact_id IN [$old_id, $new_id]
                  AND (x.artifact_status = 'historical' OR x.superseded_by IS NOT NULL)
              }
            MATCH (old:Entity {artifact_id: $old_id}), (new:Entity {artifact_id: $new_id})
            WHERE old.artifact_id <> new.artifact_id
              AND coalesce(old.artifact_status, '') <> 'historical' AND old.superseded_by IS NULL
              AND coalesce(new.artifact_status, '') <> 'historical' AND new.superseded_by IS NULL
            SET old.artifact_status = 'historical',
                old.superseded_by = $new_id,
                old.last_accessed = datetime($now),
                new.supersedes = $old_id
            MERGE (new)-[:SUPERSEDES]->(old)
            RETURN count(old) AS superseded
            """,
            {"old_id": old_id, "new_id": new_id, "first_id": first_id, "second_id": second_id, "now": now},
        )
        return bool(rows and int(rows[0].get("superseded", 0)) > 0)

    # ------------------------------------------------------------------
    # Read (the MemoryOracle's data source)
    # ------------------------------------------------------------------

    def find_artifacts(
        self, *, tokens: list[str] | None = None, anchors: list[str] | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Return artifacts matching any structural anchor or any topic token, with their
        evidence collected. Returns historical/candidate too (status intact) — bucketing
        them into fact/hypothesis/stale is the ColdStartBrief's job, not the store's."""
        safe_limit = max(1, min(int(limit), 200))
        rows = self.neo4j.execute(
            """
            MATCH (a:Entity)
            WHERE a.is_artifact = true
              AND (
                any(x IN $anchors WHERE x IN a.artifact_anchors)
                OR any(tok IN $tokens WHERE toLower(a.summary) CONTAINS tok)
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
        """Return one artifact by id (with evidence), or None if it is not an artifact."""
        rows = self.neo4j.execute(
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
