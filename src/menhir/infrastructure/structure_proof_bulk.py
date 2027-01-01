"""Bounded, fenced replacement of a complete Lean local proof projection on Neo4j.

The reader suppresses all answers during replacement. Transactions commit whole
sources. An interrupted import is replayed from the beginning with the same
manifest, or superseded by a new completed scan and complete replacement.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from menhir.infrastructure import structure_write_fence as fence
from menhir.infrastructure.structure_write_fence import (
    IdentityClaim,
    StaleStructureScan,
    lock_structure_project,
)

if TYPE_CHECKING:
    from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction


@dataclass(frozen=True, slots=True)
class ProofRow:
    path: str
    proof_hash: str
    targets: tuple[tuple[str, bool], ...]


@dataclass(frozen=True)
class Manifest:
    digest: str
    sources: int
    links: int
    shared: int


Rows = Callable[[], Iterable[ProofRow]]


def batches(rows: Rows, budget: int) -> Iterator[list[list[Any]]]:
    """Require strict order so duplicates cannot straddle two commits."""
    previous = ""
    batch = []
    cost = 0
    for row in rows():
        if row.path <= previous or not re.fullmatch("[a-f0-9]{64}", row.proof_hash):
            raise ValueError(
                "Expected strictly increasing source paths and SHA-256 hashes"
            )
        previous = row.path
        targets = sorted(row.targets)
        if any(
            not t or type(flag) is not bool or (i and targets[i - 1][0] == t)
            for i, (t, flag) in enumerate(targets)
        ):
            raise ValueError(
                "Expected unique target paths and explicit statement flags"
            )
        weight = 1 + len(targets)
        if weight > budget:
            raise ValueError("Increase batch budget to fit a whole source")
        if cost + weight > budget:
            yield batch
            batch, cost = [], 0
        batch.append([row.path, row.proof_hash, targets])
        cost += weight
    if batch:
        yield batch


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...


def _feed(h: _Digest, batch: list[list[Any]]) -> None:
    for row in batch:
        h.update(
            json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
        )


def inspect_manifest(
    rows: Rows, budget: int = 12000, *, _chunks: list[bytes] | None = None
) -> Manifest:
    h = hashlib.sha256()
    sources = links = shared = 0
    for batch in batches(rows, budget):
        _feed(h, batch)
        if _chunks is not None:
            _chunks.append(h.digest())
        sources += len(batch)
        links += sum(len(r[2]) for r in batch)
        shared += sum(flag for r in batch for _, flag in r[2])
    if not sources:
        raise ValueError("Empty proof replacement")
    return Manifest(h.hexdigest(), sources, links, shared)


_OPEN = """
MATCH (p:Entity {structure_project_id:$id,structure_path:'.'})
WHERE p.proof_scan_generation=$gen AND p.partial_index=false
 AND (coalesce(p.indexed_commit,'')='' OR p.indexed_commit=$revision)
 AND (p.proof_artifact_generation IS NULL OR p.proof_artifact_generation <> $gen
      OR (p.proof_artifact=$artifact AND p.proof_batch=$digest))
 AND (p.proof_loading_gen IS NULL OR p.proof_loading_gen <> $gen
      OR (p.proof_loading_batch=$digest AND p.proof_loading_artifact=$artifact))
 AND (p.proof_artifact IS NULL OR p.proof_artifact<>$artifact OR p.proof_batch=$digest)
SET p.proof_loading=$token, p.proof_loading_gen=$gen,
    p.proof_loading_batch=$digest, p.proof_loading_artifact=$artifact
RETURN count(p) AS n
"""
_CHECK = """
MATCH (p:Entity {structure_project_id:$id,structure_path:'.'})
WHERE p.proof_scan_generation=$gen AND p.partial_index=false AND p.proof_loading=$token
"""
_REPLACE = """
UNWIND $rows AS row
MATCH (s:Entity {structure_project_id:$id,structure_path:row[0]})
WHERE s.structure_role='symbol' AND s.symbol_kind IN ['lemma','theorem'] AND s.proof_hash=row[1]
OPTIONAL MATCH (s)-[existing:PROOF_USES]->(u)
WHERE coalesce(u.structure_project_id,'')<>$id OR any(k IN keys(existing) WHERE k<>'in_statement')
WITH s, row, evidence_generation, count(existing) AS unsupported
WHERE unsupported=0
SET s.proof_generation=evidence_generation, s.proof_state=CASE WHEN $revision=$export THEN 'current' ELSE 'projected' END, s.proof_artifact=null
WITH s,row
OPTIONAL MATCH (s)-[old:PROOF_USES]->(u)
WHERE NOT u.structure_path IN [item IN row[2] | item[0]]
DELETE old
RETURN count(DISTINCT s) AS sources
"""
_LINKS = """
UNWIND $rows AS row
MATCH (s:Entity {structure_project_id:$id,structure_path:row[0]})
UNWIND row[2] AS item
MATCH (t:Entity {structure_project_id:$id,structure_path:item[0]})
WHERE t.structure_role='symbol' AND t.symbol_kind IN ['lemma','theorem']
MERGE (s)-[e:PROOF_USES]->(t)
SET e.in_statement=CASE WHEN item[1] THEN true ELSE null END
RETURN count(e) AS links
"""
_WRITE = _CHECK + "WITH $gen AS evidence_generation\n" + _REPLACE
_REPAIR = (
    """
MATCH (p:Entity {structure_project_id:$id,structure_path:'.'})
WHERE p.proof_scan_generation=$gen AND p.partial_index=false
  AND p.proof_loading IS NULL AND p.proof_bulk=true AND p.proof_claim=$claim
  AND p.proof_artifact=$artifact AND p.proof_batch=$digest
  AND p.proof_revision=$revision AND p.proof_export_revision=$export
  AND p.proof_artifact_generation IS NOT NULL
  AND (coalesce(p.indexed_commit,'')='' OR p.indexed_commit=$revision)
WITH p.proof_artifact_generation AS evidence_generation
"""
    + _REPLACE
)
_FINISH = (
    _CHECK
    + """
OPTIONAL MATCH (s:Entity {structure_project_id:$id})
WHERE s.proof_state IN ['current','projected'] AND
      (s.proof_generation IS NULL OR s.proof_generation<>$gen OR s.proof_artifact IS NOT NULL)
WITH p, count(s) AS omitted
WHERE omitted=0
SET p.proof_artifact_generation=$gen, p.proof_artifact=$artifact,
    p.proof_claim=$claim, p.proof_batch=$digest, p.proof_bulk=true,
    p.proof_revision=$revision, p.proof_export_revision=$export,
    p.proof_loading=null,p.proof_loading_gen=null,p.proof_loading_batch=null,p.proof_loading_artifact=null
RETURN count(p) AS n
"""
)


def _replace_rows(
    tx: Neo4jTransaction, query: str, params: dict[str, Any], links: int
) -> None:
    """Validate every source before creating links in the same fenced transaction."""
    if tx.execute(query, params) != [{"sources": len(params["rows"])}]:
        raise StaleStructureScan("Ineligible source or stale proof publication")
    if links and tx.execute(_LINKS, {"id": params["id"], "rows": params["rows"]}) != [
        {"links": links}
    ]:
        raise StaleStructureScan("Unresolved or duplicate proof target")


def _preflight(
    artifact: str,
    revision: str,
    export_revision: str,
    rows: Rows,
    expected: Manifest,
    budget: int,
    chunks: list[bytes] | None = None,
) -> str:
    if (
        not re.fullmatch("[a-f0-9]{64}", artifact)
        or not revision
        or not export_revision
    ):
        raise ValueError("Missing proof artifact or revision")
    if inspect_manifest(rows, budget, _chunks=chunks) != expected:
        raise ValueError("Incomplete or changed evidence")
    digest = hashlib.sha256(
        json.dumps([expected.digest, revision, export_revision]).encode()
    ).hexdigest()
    return digest


def refresh_bulk(
    store: Neo4jRepository,
    claim: IdentityClaim,
    *,
    project: str,
    generation: int,
    artifact: str,
    revision: str,
    export_revision: str,
    rows: Rows,
    expected: Manifest,
    budget: int = 12000,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    """Import trusted local rows, including zero-degree sources. Different revisions stay projected."""
    chunks: list[bytes] = []
    digest = _preflight(
        artifact, revision, export_revision, rows, expected, budget, chunks
    )
    scope = dict(
        id=claim.project_id,
        gen=generation,
        claim=claim.generation,
        artifact=artifact,
        revision=revision,
        export=export_revision,
        token=uuid.uuid4().hex,
        digest=digest,
    )

    def commit(query: str, answer: dict[str, int], **params: object) -> None:
        def run(tx: Neo4jTransaction) -> None:
            lock_structure_project(
                tx,
                claim,
                scan_generation=generation,
                structure_name=project,
                record=False,
            )
            if query == _WRITE:
                _replace_rows(tx, query, {**scope, **params}, answer["links"])
            elif tx.execute(query, {**scope, **params}) != [answer]:
                raise StaleStructureScan("Stale or incomplete proof replacement")

        store.execute_write(run, timeout_s=600)

    handle = fence.admit_structure_writer(store, label=project, claim=claim)
    renewed = time.monotonic()
    try:
        commit(_OPEN, {"n": 1})
        h = hashlib.sha256()
        sources = links = 0
        for i, batch in enumerate(batches(rows, budget)):
            _feed(h, batch)
            if i >= len(chunks) or chunks[i] != h.digest():
                raise StaleStructureScan("Evidence changed before commit")
            if time.monotonic() - renewed > fence.WRITER_RENEW_SECONDS:
                handle = fence.renew_structure_writer(
                    store, handle, label=project, claim=claim
                )
                renewed = time.monotonic()
            count = sum(len(row[2]) for row in batch)
            commit(_WRITE, {"sources": len(batch), "links": count}, rows=batch)
            sources += len(batch)
            links += count
            if progress:
                progress(sources, links)
        if (h.hexdigest(), sources, links) != (
            expected.digest,
            expected.sources,
            expected.links,
        ):
            raise StaleStructureScan("Evidence changed during publication")
        commit(_FINISH, {"n": 1})
    finally:
        fence.release_structure_writer(store, handle)


def repair_sources(
    store: Neo4jRepository,
    claim: IdentityClaim,
    *,
    project: str,
    generation: int,
    artifact: str,
    revision: str,
    export_revision: str,
    rows: Rows,
    expected: Manifest,
    paths: frozenset[str],
    budget: int = 12000,
) -> tuple[int, int]:
    """Replay selected sources from the active manifest in one atomic transaction.

    Hash the complete stream once and retain only the requested immutable rows.
    Never advance the artifact generation or mark an unselected source current.
    Return the number of sources and target pairs submitted, including unchanged pairs.
    """
    wanted = frozenset(paths)
    if not wanted or len(wanted) > budget:
        raise ValueError("Choose a nonempty selection within the repair budget")
    selected: list[ProofRow] = []

    def capture() -> Iterator[ProofRow]:
        weight = 0
        for row in rows():
            if row.path in wanted:
                weight += 1 + len(row.targets)
                if weight > budget:
                    raise ValueError(
                        "Selection exceeds one transaction. Split the repair"
                    )
                row = ProofRow(
                    row.path, row.proof_hash, tuple((t, f) for t, f in row.targets)
                )
                selected.append(row)
            yield row

    # A small transaction limit must not exclude a larger, unselected proof.
    digest = _preflight(
        artifact, revision, export_revision, capture, expected, max(12000, budget)
    )
    if len(selected) != len(wanted):
        raise ValueError("Requested source missing from the published manifest")
    batch = next(batches(lambda: selected, budget))
    count = sum(len(row.targets) for row in selected)

    def run(tx: Neo4jTransaction) -> None:
        lock_structure_project(
            tx, claim, scan_generation=generation, structure_name=project, record=False
        )
        _replace_rows(
            tx,
            _REPAIR,
            dict(
                id=claim.project_id,
                gen=generation,
                claim=claim.generation,
                artifact=artifact,
                revision=revision,
                export=export_revision,
                digest=digest,
                rows=batch,
            ),
            count,
        )

    handle = fence.admit_structure_writer(store, label=project, claim=claim)
    try:
        store.execute_write(run, timeout_s=600)
    finally:
        fence.release_structure_writer(store, handle)
    return len(selected), count
