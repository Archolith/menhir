"""Reconcile Lean proof evidence in the structure writer's transaction.

The scanner can disprove freshness, but only a trusted compiler result can
establish it. Neither scanning nor observation decoding executes repository code.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_scanner_core import ProjectScanResult
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    lock_structure_project,
)

if TYPE_CHECKING:
    from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction


def changed_sources(tx: Neo4jTransaction, scan: ProjectScanResult) -> set[str]:
    """Catch same-mtime edits in the bounded single-transaction path."""
    files: dict[str, dict[str, str]] = {
        f.rel_path: {} for f in scan.files if f.rel_path.endswith(".lean")
    }
    for sym in scan.symbols:
        if sym.file_path in files:
            key = symbol_structure_path(sym.file_path, sym.name, sym.parent)
            files[sym.file_path][key] = sym.proof_hash
    rows = tx.execute(
        """
        UNWIND $files AS file
        MATCH (f:Entity {structure_project_id: $id, structure_path: file.path})
        OPTIONAL MATCH (f)-[:DEFINES]->(s:Entity {structure_role: 'symbol'})
        WITH file, count(s) AS stored,
             count(CASE WHEN s.proof_hash = file.hashes[s.structure_path] THEN 1 END) AS unchanged
        WHERE stored <> size(keys(file.hashes)) OR unchanged <> stored
        RETURN file.path AS changed_file
        """,
        {"files": [{"path": k, "hashes": v} for k, v in files.items()], "id": scan.project_id},
    )
    return {row["changed_file"] for row in rows}


def reconcile_sources(tx: Neo4jTransaction, rows: list[dict[str, Any]]) -> None:
    """Keep inbound links. Never carry a previous proof across a source edit."""
    sources = [
        {"id": row["structure_project_id"], "path": row["structure_path"],
         "digest": row.get("proof_hash") or ""}
        for row in rows if row.get("symbol_kind") in ("theorem", "lemma")
    ]
    if not sources:
        return
    tx.execute(
        """
        UNWIND $sources AS src
        MATCH (n:Entity {structure_project_id: src.id, structure_path: src.path})
        WHERE n.structure_role = 'symbol'
          AND (src.digest = '' OR n.proof_hash IS NULL OR n.proof_hash <> src.digest)
        SET n.proof_hash = src.digest, n.proof_state = 'pending',
            n.proof_artifact = null, n.proof_generation = null
        WITH n
        OPTIONAL MATCH (n)-[old:PROOF_USES|STATEMENT_USES]->()
        DELETE old
        """,
        {"sources": sources},
    )


@dataclass(frozen=True)
class CompiledProof:
    """Complete local direct proof references for one declaration."""
    path: str
    proof_hash: str
    targets: tuple[str, ...]


def publish_compiled_proofs(
    store: Neo4jRepository, claim: IdentityClaim, *, project: str, generation: int,
    artifact: str, proofs: list[CompiledProof],
) -> None:
    """Atomically refresh a trusted, complete batch of local-only proof rows.

    Callers supply the generation captured for compilation and a digest of
    the compiler artifact. A changed artifact requires a fresh generation.
    Missing, partial or superseded inputs must not clear the previous result.
    """
    if not proofs or len({p.path for p in proofs}) != len(proofs):
        raise ValueError("Expected unique proof sources")
    if not re.fullmatch("[0-9a-f]{64}", artifact) or any(
        not re.fullmatch("[0-9a-f]{64}", p.proof_hash) for p in proofs
    ):
        raise ValueError("Missing compiler or source digest")
    sources = [{"path": p.path, "digest": p.proof_hash} for p in proofs]
    links = [{"src": p.path, "dst": t} for p in proofs for t in sorted(set(p.targets))]

    # Bind an artifact to one immutable selection of source hashes and resolved targets.
    manifest = sorted((p.path, p.proof_hash, sorted(set(p.targets))) for p in proofs)
    batch = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()

    def publish(tx: Neo4jTransaction) -> None:
        lock_structure_project(tx, claim, scan_generation=generation, structure_name=project, record=False)
        scope = {"id": claim.project_id, "generation": generation, "artifact": artifact}
        updated = tx.execute(
            """
            MATCH (p:Entity {structure_project_id: $id, structure_path: '.'})
            WHERE p.proof_scan_generation = $generation AND p.partial_index = false AND p.proof_loading IS NULL
              AND (p.proof_artifact_generation IS NULL OR p.proof_artifact_generation <> $generation
                   OR p.proof_artifact = $artifact)
              AND (p.proof_artifact IS NULL OR p.proof_artifact <> $artifact OR p.proof_batch = $batch)
            SET p.proof_artifact_generation = $generation, p.proof_artifact = $artifact,
                p.proof_batch = $batch, p.proof_claim = $claim, p.proof_bulk = null
            WITH p
            UNWIND $sources AS src
            MATCH (n:Entity {structure_project_id: $id, structure_path: src.path})
            WHERE n.structure_role = 'symbol' AND n.proof_hash = src.digest
              AND n.symbol_kind IN ['theorem','lemma']
            OPTIONAL MATCH (n)-[e:PROOF_USES|STATEMENT_USES]->(other)
            WHERE type(e) = 'STATEMENT_USES' OR size(keys(e)) > 0
               OR coalesce(other.structure_project_id, '') <> $id
            WITH n, count(e) AS unsupported
            WHERE unsupported = 0
            SET n.proof_state = 'current', n.proof_artifact = $artifact, n.proof_generation = $generation
            WITH n
            OPTIONAL MATCH (n)-[old:PROOF_USES]->()
            DELETE old
            RETURN count(DISTINCT n) AS updated
            """, {**scope, "sources": sources, "batch": batch, "claim": claim.generation},
        )
        if updated != [{"updated": len(sources)}]:
            raise StaleStructureScan("Proof source or published generation changed")
        omitted = tx.execute(
            """
            MATCH (n:Entity {structure_project_id: $id})
            WHERE n.proof_state IN ['current','projected']
              AND (n.proof_artifact IS NULL OR n.proof_artifact <> $artifact OR n.proof_generation <> $generation)
            RETURN n.structure_path AS missing LIMIT 1
            """, scope,
        )
        if omitted:
            raise StaleStructureScan("Incomplete proof refresh across generations")
        if links:
            result = tx.execute(
                """
                UNWIND $links AS link
                MATCH (s:Entity {structure_project_id: $id, structure_path: link.src})
                MATCH (t:Entity {structure_project_id: $id, structure_path: link.dst})
                WHERE t.structure_role = 'symbol' AND t.symbol_kind IN ['theorem','lemma']
                CREATE (s)-[:PROOF_USES]->(t)
                RETURN count(*) AS written
                """, {"id": claim.project_id, "links": links},
            )
            if result != [{"written": len(links)}]:
                raise StaleStructureScan("Unresolved proof target")

    store.execute_write(publish)


@dataclass(frozen=True)
class ProofResult:
    state: str
    targets: tuple[str, ...] = ()


def read_compiled_proof(
    store: Neo4jRepository, claim: IdentityClaim, path: str, *, artifact: str | None = None,
) -> ProofResult:
    """Read direct, project-local proof targets only under the active worktree claim.

    Raw edges during a folder save are not an answer. A scan that has started
    but not completed makes the previous snapshot unavailable to this reader.
    """
    rows = store.execute(
        """
        MATCH (i:ProjectIdentity {project_id: $id})
        WHERE coalesce(i.state, 'bound') = 'bound' AND i.bound_host = $host
          AND i.root_key = $root AND coalesce(i.claim_generation, 0) = $claim
        MATCH (p:Entity {structure_project_id: $id, structure_path: '.'})
        MATCH (n:Entity {structure_project_id: $id, structure_path: $path})
        WHERE n.structure_role = 'symbol' AND n.proof_state IS NOT NULL
        WITH n, CASE
          WHEN p.proof_loading IS NOT NULL OR p.partial_index OR p.proof_scan_generation IS NULL
            OR p.proof_scan_generation <> i.structure_scan_generation THEN 'stale'
          WHEN n.proof_state = 'pending' THEN 'pending'
          WHEN n.proof_state IN ['current','projected'] AND p.proof_claim = $claim
            AND (p.proof_bulk = true OR n.proof_artifact = p.proof_artifact)
            AND n.proof_generation = p.proof_artifact_generation
            AND ($artifact IS NULL OR p.proof_artifact = $artifact)
            THEN CASE WHEN p.proof_bulk AND p.proof_revision <> p.proof_export_revision
                      THEN 'projected' ELSE 'current' END
          ELSE 'stale' END AS state
        OPTIONAL MATCH (n)-[:PROOF_USES]->(target:Entity {structure_project_id: $id})
        WHERE state = 'current' AND target.structure_role = 'symbol'
        RETURN state, collect(DISTINCT target.structure_path) AS targets
        """,
        {"id": claim.project_id, "root": claim.root_key, "host": claim.host,
         "claim": claim.generation, "path": path, "artifact": artifact},
    )
    if not rows:
        return ProofResult("absent")
    return ProofResult(rows[0]["state"], tuple(sorted(rows[0]["targets"])))
