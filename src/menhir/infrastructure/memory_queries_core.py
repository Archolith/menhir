"""Shared constants, helpers, and base class for the memory-query repositories.

Split from memory_queries.py: the per-topic repositories live in the
memory_queries_<topic> modules and are composed by MemoryQueryRepository in
memory_queries.py, which preserves the original public surface.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from menhir.infrastructure.graph_backend import GraphBackend

import logging
import re
from typing import Any

from menhir.domain.namespace import silo_key_cypher
from menhir.infrastructure.vector_indexes import VectorIndexCatalog
from menhir.infrastructure.cypher import FACT_TEXT_PRESENT
from menhir.infrastructure.cypher_dialect import (
    CypherDialect,
    dialect_for,
)
from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    run_checked,
)
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.falkor import repair_key_expression
from menhir.infrastructure.neo4j import Neo4jRepository


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.memory_queries")

#: A conflict pending LLM review longer than this counts as stuck (the review runs hourly).
#: Matches the queue-health warning threshold in ``scheduler_tasks``.
STALE_PENDING_CONFLICT_SECONDS = 24 * 3600
STALE_PENDING_CONFLICT_DURATION = f"PT{STALE_PENDING_CONFLICT_SECONDS}S"


#: Turn capture is running and the admission join has NEVER been drawn (CF-229).
ADMISSION_NEVER_LINKED = "never_linked"
#: Turns captured and at least one join drawn -- the wiring works.
ADMISSION_LINKED = "linked"
#: No turns captured, so there is nothing to pair and nothing to report.
ADMISSION_NO_TURNS = "no_turns"

_OPAQUE_DIGEST_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_DIGEST_KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
# Single source of truth for what a namespace erase removes directly (over variable `n`, params
# $group_id and $namespace_key). Delete, count and uuid capture all use it so they cannot drift.
# Membership is the normalized silo key (``silo_key_cypher``: coalesce(namespace, group_id, ''),
# trimmed, '' -> 'default'), so legacy rows with namespace NULL/''/'default' belong to the
# default scope exactly as ``tenant_scope_cypher`` spells them, and a NULL namespace never
# compares UNKNOWN against the erased key. $namespace_key is None only for an unscoped count,
# where the namespace terms must contribute nothing (only the $group_id partition counts).
_NAMESPACE_SILO = silo_key_cypher("n")
_NAMESPACE_ERASE_START = f"""n.group_id = $group_id
               OR (n:Episodic AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedAssertion AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedAssertionHead AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:ScalarConsolidationWatermark AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TurnEvidence AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:EventConsolidationWatermark AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedEventAssertion AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:DerivedRederiveRepair AND {_NAMESPACE_SILO} = $namespace_key)"""
_NAMESPACE_ERASE_END = f"""
               OR (n:Todo AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:WorkArtifact AND {_NAMESPACE_SILO} = $namespace_key)"""

def namespace_erase_predicate(head_membership: str) -> str:
    """Build the namespace-erase closure with the engine's event-head membership expression."""
    return (
        f"{_NAMESPACE_ERASE_START}\n"
        f"OR (n:TypedEventAssertionHead {head_membership})"
        f"{_NAMESPACE_ERASE_END}"
    )


NAMESPACE_ERASE_PREDICATE = (
    _NAMESPACE_ERASE_START
    + f"""
               OR (n:TypedEventAssertionHead AND EXISTS {{ MATCH (n)-[:HAS_VERSION]->(ev:TypedEventAssertion) WHERE {silo_key_cypher('ev')} = $namespace_key }}
                   AND NOT EXISTS {{ MATCH (n)-[:HAS_VERSION]->(ev2:TypedEventAssertion)
                                    WHERE {silo_key_cypher('ev2')} <> $namespace_key }})"""
    + _NAMESPACE_ERASE_END
)





# Subordinate expansion. Input: `direct` (list of directly doomed nodes). Output column: `subs`,
# the Todo/WorkArtifact children that carry no namespace/group_id themselves and have no
# incoming owner edge from a node outside `direct`. Use as: WITH ..., direct <this> then
# WITH ..., direct + subs AS doomed.
NAMESPACE_SUBORDINATES_CALL = """
            CALL {
                WITH direct
                UNWIND direct AS d
                OPTIONAL MATCH (d)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                WHERE (
                        (d:Todo AND s:TodoLocation)
                        OR (d:WorkArtifact AND (s:ArtifactSource OR s:ArtifactLocation
                                                OR s:OpenQuestion OR s:ArtifactDeclaration))
                      )
                  AND NOT s IN direct
                  AND NOT EXISTS {
                      MATCH (o)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES]->(s)
                      WHERE NOT o IN direct
                  }
                RETURN collect(DISTINCT s) AS subs
            }
"""


# Primary label per node for by_label reporting: first match in this order, else head(labels).
NAMESPACE_PRIMARY_LABEL_CASE = """CASE
                WHEN n:Todo THEN 'Todo'
                WHEN n:WorkArtifact THEN 'WorkArtifact'
                WHEN n:TodoLocation THEN 'TodoLocation'
                WHEN n:ArtifactSource THEN 'ArtifactSource'
                WHEN n:ArtifactLocation THEN 'ArtifactLocation'
                WHEN n:OpenQuestion THEN 'OpenQuestion'
                WHEN n:ArtifactDeclaration THEN 'ArtifactDeclaration'
                WHEN n:TurnEvidence THEN 'TurnEvidence'
                WHEN n:Episodic THEN 'Episodic'
                WHEN n:Entity THEN 'Entity'
                WHEN n:TypedAssertionHead THEN 'TypedAssertionHead'
                WHEN n:TypedAssertion THEN 'TypedAssertion'
                WHEN n:TypedEventAssertionHead THEN 'TypedEventAssertionHead'
                WHEN n:TypedEventAssertion THEN 'TypedEventAssertion'
                WHEN n:ScalarConsolidationWatermark THEN 'ScalarConsolidationWatermark'
                WHEN n:EventConsolidationWatermark THEN 'EventConsolidationWatermark'
                ELSE coalesce(head(labels(n)), 'unlabeled')
            END"""


def _validated_evidence_tombstone_params(
    *, evidence_digest: str | None, digest_key_id: str | None
) -> dict[str, str] | None:
    """Validate an already-keyed opaque erasure identity without deriving one locally.

    These repositories currently receive only the raw evidence identifier and have no HMAC
    material or caller-supplied digest/key-id fields.  Returning ``None`` when both values are
    absent keeps current public signatures compatible; supplying only one value, or a value that
    is not an opaque token, fails closed.  A future service boundary may call this helper after it
    computes the digest with managed key material.  This helper intentionally never accepts or
    hashes the raw erased identifier.
    """
    digest = str(evidence_digest or "").strip()
    key_id = str(digest_key_id or "").strip()
    if not digest and not key_id:
        return None
    if not digest or not key_id:
        raise ValueError("evidence tombstones require both an opaque digest and digest key id")
    if _OPAQUE_DIGEST_PATTERN.fullmatch(digest) is None:
        raise ValueError("evidence tombstone digest must be an opaque base64url/hex-like token")
    if _DIGEST_KEY_ID_PATTERN.fullmatch(key_id) is None:
        raise ValueError("evidence tombstone digest key id is invalid")
    return {"evidence_digest": digest, "digest_key_id": key_id}


def admission_provenance_state(*, turn_evidence_count: int, admission_edge_count: int) -> str:
    """Classify the `:TurnEvidence` -> `ADMITTED_ON` wiring from two counts (CF-229).

    Deliberately narrow. The only state asserted as broken is `never_linked`: turns exist and NOT
    ONE edge does. That is unambiguous -- a producer captures turns and no caller ever reports the
    pairing -- and it is the state this deployment sat in unnoticed while every test was green.

    A partial ratio is NOT flagged. Not every memory is admitted on a turn, so "fewer edges than
    turns" is the normal, healthy shape and a threshold on it would be a guess dressed as a
    diagnosis. Zero-of-many is the only signal that carries its own proof.
    """
    if turn_evidence_count <= 0:
        return ADMISSION_NO_TURNS
    return ADMISSION_LINKED if admission_edge_count > 0 else ADMISSION_NEVER_LINKED

validated_evidence_tombstone_params = _validated_evidence_tombstone_params

class MemoryQueryBase:
    """Shared setup for the memory-query repositories: backend handle and dialect helpers."""

    def __init__(self, neo4j: Neo4jRepository, *, vector_catalog: VectorIndexCatalog | None = None, backend: GraphBackend | None = None) -> None:
        self.neo4j = neo4j
        self._backend = backend
        #: #574: with a catalog, the embedding lanes use an ONLINE vector index; without, they scan.
        self._vector_catalog = vector_catalog

    def _scalar_repair_key_expression(self, kind: str) -> str:
        if self._dialect.native:
            return repair_key_expression("$operation_id", f"'{kind}'", "repair.namespace", "repair.subject_uuid")
        return (f"$operation_id + '\u001f{kind}\u001f'"
                " + coalesce(repair.namespace, '\u0000null') + '\u001f' + repair.subject_uuid")

    @property
    def _dialect(self) -> CypherDialect:
        return dialect_for(self.neo4j)

    @property
    def _erasure_clock_expression(self) -> str:
        return self._dialect.now("erasure_now")

    def _execute_erasure(
        self,
        query: str,
        *args: Any,
        attempt: ErasureAttempt | None = None,
        require_listed: bool = False,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        dialect = self._dialect
        if not dialect.native:
            if attempt is None:
                return self.neo4j.execute(query, *args, **kwargs)
            params = dict((args[0] if args else kwargs.get("params")) or {})
            return run_checked(
                self.neo4j, attempt, self._erasure_work(query, params, args, kwargs),
                require_listed=require_listed,
            )
        params = dict((args[0] if args else kwargs.get("params")) or {})
        params.update(dialect.now_params("erasure_now"))
        ns_key = params.get("namespace_key") or params.get("namespace") or "default"
        if attempt is not None:
            # The guard holds the fence itself (extra_keys carries today's hold key), so the
            # statement runs inside that hold and no nested hold is taken (locks are not
            # re-entrant). The query text and parameters are unchanged.
            return run_checked(
                self.neo4j, attempt, self._erasure_work(query, params, args, kwargs),
                extra_keys=[str(ns_key)], require_listed=require_listed,
            )
        with self.neo4j.fence_locks.hold([str(ns_key)]):
            if args:
                return self.neo4j.execute(query, params, *args[1:], **kwargs)
            return self.neo4j.execute(query, **{**kwargs, "params": params})

    def _erasure_work(
        self,
        query: str,
        params: dict[str, Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Callable[[FenceExecutor], list[dict[str, Any]]]:
        """Build the guarded write body shared by the Neo4j and Falkor guarded paths."""

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            if args:
                return tx.execute(query, params, *args[1:], **kwargs)
            return tx.execute(query, **{**kwargs, "params": params})

        return work

    @property
    def _fact_text_present(self) -> str:
        if self._dialect.native:
            return "CASE WHEN typeOf(r.fact) = 'String' THEN trim(r.fact) <> '' ELSE false END"
        return FACT_TEXT_PRESENT
