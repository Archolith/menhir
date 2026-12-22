"""Durable claim/lease boundary for generic View projection repair receipts.

The repository is intentionally not registered in the always-on runtime yet.  A repair pass may
take longer than one scheduler tick and the existing bootstrap has no independently leased hook
whose ownership can be proven here.  Callers may construct this repository explicitly and invoke
``ViewProjectionRepairService.run_pending``; wiring an always-on job is a separate activation step.

Claims are compare-and-set operations at the graph boundary.  The dummy ``claim_lock_version``
increment forces Neo4j to acquire the row write lock before the eligibility predicate is evaluated
again.  Completion/failure transitions then require the current owner, opaque token, and unexpired
lease.  Completion additionally checks the namespace fence generation and the immutable projection
identity captured by the claim.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.erasure_fence_cypher import fence_idle_cypher
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.namespace import silo_key_cypher

from menhir.infrastructure.neo4j import Neo4jRepository


REPAIR_SCOPE = "coalesce(r.namespace_key, r.namespace, 'default')"


PENDING = "pending"
CLAIMED = "claimed"
COMPLETE = "complete"
FAILED = "failed"
TERMINAL_NOT_REBUILDABLE = "terminal_not_rebuildable"


@dataclass(frozen=True)
class ViewProjectionRepairClaim:
    """One leased repair receipt plus the projection identity fenced by the claim."""

    repair_key: str
    owner_id: str
    claim_token: str
    view_uuid: str
    view_key: str
    view_kind: str
    view_subtype: str
    source_family: str
    namespace: str
    namespace_key: str
    fence_generation: int
    subject_uuid: str
    predicate: str
    domain: str
    attempt_count: int

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ViewProjectionRepairClaim":
        return cls(
            repair_key=str(row.get("repair_key") or ""),
            owner_id=str(row.get("owner_id") or ""),
            claim_token=str(row.get("claim_token") or ""),
            view_uuid=str(row.get("view_uuid") or ""),
            view_key=str(row.get("view_key") or ""),
            view_kind=str(row.get("view_kind") or ""),
            view_subtype=str(row.get("view_subtype") or ""),
            source_family=str(row.get("source_family") or ""),
            namespace=str(row.get("namespace") or "default"),
            namespace_key=str(row.get("namespace_key") or "default"),
            fence_generation=int(row.get("fence_generation", 0) or 0),
            subject_uuid=str(row.get("subject_uuid") or ""),
            predicate=str(row.get("predicate") or ""),
            domain=str(row.get("domain") or ""),
            attempt_count=int(row.get("attempt_count", 0) or 0),
        )


#: Receipts only their own operation may claim. The consolidation scheduler claims without an
#: operation id; it must not rebuild an ingest-apply target at its own time and settings, which
#: a resume would then count as done at the approved ``as_of``.
INGEST_APPLY_SCALAR_REBUILD = "INGEST_APPLY_SCALAR_REBUILD"
OPERATION_SCOPED_KINDS = (INGEST_APPLY_SCALAR_REBUILD,)


class ScalarReceiptsFenced(RuntimeError):
    """A receipt was not created because a target namespace is being erased.

    Nothing was written by the refused statement. Run the same call again once the erase has
    finished. The message names no namespace: a key can describe erased content.
    """

    def __init__(self) -> None:
        super().__init__("a target namespace is being erased; receipt not created")


def target_fence_keys(namespaces: Iterable[str]) -> list[str]:
    """Distinct fence keys of target namespaces, sorted (the lock order); blank is ``default``."""
    return sorted({str(ns).strip() or "default" for ns in namespaces})


@graph_operations("view_projection_repairs")
class ViewProjectionRepairRepository:
    """Atomic graph operations for ``:ViewProjectionRepair`` work items."""

    def __init__(self, neo4j: Neo4jRepository) -> None:
        self._neo4j = neo4j

    def claim_pending(
        self,
        *,
        owner_id: str,
        limit: int = 25,
        lease_seconds: int = 300,
        namespaces: list[str] | None = None,
        operation_id: str | None = None,
    ) -> list[ViewProjectionRepairClaim]:
        """Atomically lease retryable receipts and return their fenced projection identities.

        ``blocked`` is accepted as a legacy producer status.  It is not treated as terminal: an
        empty deterministic rebuild is meaningful because it confirms that the retired View must
        remain absent.  The first claim migrates such a row into the approved state machine.

        ``namespaces`` limits the claim to receipts of those namespaces, so a consolidation pass
        rebuilds only the Views of the namespaces it owns for that pass. ``operation_id`` limits
        it to one producer's receipts (``menhir ingest-apply`` claims only its own). Without it,
        receipts of ``OPERATION_SCOPED_KINDS`` are never claimed.
        """
        clean_owner = str(owner_id or "").strip()
        if not clean_owner:
            raise ValueError("owner_id must be non-blank")
        if limit < 1:
            raise ValueError("limit must be positive")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")

        params: dict[str, Any] = {
            "owner_id": clean_owner,
            "limit": int(limit),
            "lease_seconds": int(lease_seconds),
        }
        namespace_filter = ""
        if namespaces is not None:
            namespace_filter = f"\n              AND {REPAIR_SCOPE} IN $namespaces"
            params["namespaces"] = [str(n).strip() or "default" for n in namespaces]
        if operation_id is not None:
            namespace_filter += "\n              AND r.operation_id = $operation_id"
            params["operation_id"] = str(operation_id)
        else:
            namespace_filter += (
                "\n              AND NOT coalesce(r.operation_kind, '') IN $operation_scoped_kinds"
            )
            params["operation_scoped_kinds"] = list(OPERATION_SCOPED_KINDS)
        rows = self._neo4j.execute(
            """
            // view_projection_repair:claim
            MATCH (r:ViewProjectionRepair)
            WHERE (r.status IN ['pending', 'failed', 'blocked']
                   OR (r.status = 'claimed'
                       AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= datetime())))"""
            + namespace_filter
            + """
            WITH r
            ORDER BY coalesce(r.last_attempt_at, r.started_at, datetime({epochMillis: 0})),
                     r.repair_key
            LIMIT $limit
            // A write lock is acquired here.  Eligibility is deliberately re-read only after it.
            SET r.claim_lock_version = coalesce(r.claim_lock_version, 0) + 1
            WITH r
            WHERE r.status IN ['pending', 'failed', 'blocked']
               OR (r.status = 'claimed'
                   AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= datetime()))
            OPTIONAL MATCH (source:Entity {uuid: r.view_uuid})
            WITH r, source,
                 CASE
                     WHEN trim(toString(coalesce(r.namespace, source.namespace,
                                                 source.group_id, ''))) = ''
                     THEN 'default'
                     ELSE trim(toString(coalesce(r.namespace, source.namespace,
                                                 source.group_id)))
                 END AS namespace_key
            MERGE (f:EvidenceNamespaceFence {namespace_key: namespace_key})
            ON CREATE SET f.generation = 0, f.created_at = datetime()
            SET r.subject_uuid = coalesce(r.subject_uuid, source.view_subject_uuid),
                r.predicate = coalesce(r.predicate, source.view_predicate),
                r.domain = coalesce(r.domain, source.view_domain),
                r.view_subtype = coalesce(r.view_subtype, source.view_subtype)
            WITH r, f, namespace_key
            SET r.status = 'claimed',
                r.claim_owner = $owner_id,
                r.claim_token = randomUUID(),
                r.lease_expires_at = datetime() + duration({seconds: $lease_seconds}),
                r.last_attempt_at = datetime(),
                r.attempt_count = coalesce(r.attempt_count, 0) + 1,
                r.namespace_key = namespace_key,
                r.claimed_fence_generation = coalesce(f.generation, 0),
                r.claimed_view_key = coalesce(toString(r.view_key), ''),
                r.claimed_view_kind = coalesce(toString(r.view_kind), ''),
                r.claimed_view_subtype = coalesce(toString(r.view_subtype), ''),
                r.claimed_source_family = coalesce(toString(r.source_family), ''),
                r.claimed_namespace = coalesce(toString(r.namespace), 'default'),
                r.claimed_subject_uuid = coalesce(toString(r.subject_uuid), ''),
                r.claimed_predicate = coalesce(toString(r.predicate), ''),
                r.claimed_domain = coalesce(toString(r.domain), '')
            RETURN r.repair_key AS repair_key,
                   r.claim_owner AS owner_id,
                   r.claim_token AS claim_token,
                   r.view_uuid AS view_uuid,
                   r.view_key AS view_key,
                   r.view_kind AS view_kind,
                   r.view_subtype AS view_subtype,
                   r.source_family AS source_family,
                   coalesce(r.namespace, 'default') AS namespace,
                   namespace_key,
                   r.claimed_fence_generation AS fence_generation,
                   r.subject_uuid AS subject_uuid,
                   r.predicate AS predicate,
                   r.domain AS domain,
                   r.attempt_count AS attempt_count
            ORDER BY repair_key
            """,
            params=params,
        )
        return [ViewProjectionRepairClaim.from_row(dict(row)) for row in rows]

    def list_scalar_rebuild_subjects(self, namespaces: list[str]) -> list[dict[str, str]]:
        """(namespace, subject_uuid) pairs in scope with a typed assertion or a current scalar View.

        Over-inclusion is harmless (a rebuild with nothing to fold changes nothing); a subject
        missing here would never be rebuilt, so both sources are read.
        """
        rows = self._neo4j.execute(
            f"""
            // view_projection_repair:list_scalar_subjects
            CALL () {{
                MATCH (a:TypedAssertion)
                WHERE trim(coalesce(toString(a.subject_uuid), '')) <> ''
                  AND {silo_key_cypher("a")} IN $namespaces
                RETURN {silo_key_cypher("a")} AS namespace, a.subject_uuid AS subject_uuid
                UNION
                MATCH (v:Entity)
                WHERE v.view_kind IN ['scalar_state', 'scalar_history']
                  AND coalesce(v.view_current, v.qs_current, false)
                  AND NOT coalesce(v.retired, false)
                  AND trim(coalesce(toString(v.view_subject_uuid), '')) <> ''
                  AND {silo_key_cypher("v")} IN $namespaces
                RETURN {silo_key_cypher("v")} AS namespace, v.view_subject_uuid AS subject_uuid
            }}
            RETURN DISTINCT namespace, toString(subject_uuid) AS subject_uuid
            ORDER BY namespace, subject_uuid
            """,
            params={"namespaces": [str(n).strip() or "default" for n in namespaces]},
            timeout_s=120.0,
        )
        return [
            {"namespace": str(r["namespace"]), "subject_uuid": str(r["subject_uuid"])}
            for r in rows
        ]

    def produce_scalar_rebuild_receipts(
        self, *, operation_id: str, targets: list[dict[str, str]]
    ) -> int:
        """Create one pending receipt per (kind, namespace, subject); existing ones are untouched.

        The key embeds ``operation_id``, so a resumed run never re-opens a completed receipt and
        never touches another producer's. ``view_key`` is synthetic: no real View carries it, so
        ``complete`` checks only lease, token and fence generation for these receipts.

        Fence rule (P): the statement locks the fence of every namespace in the batch (sorted key
        order) and creates nothing if any of them lists an erase. The check and the MERGE are one
        statement, after the locks. It always returns one row with ``closed``; a closed batch
        raises ``ScalarReceiptsFenced`` and a re-run once the erase is over is idempotent.
        """
        if not operation_id:
            raise ValueError("operation_id must be non-blank")
        created = 0
        for start in range(0, len(targets), 500):
            batch = targets[start:start + 500]
            fence_keys = target_fence_keys(t["namespace"] for t in batch)
            rows = self._neo4j.execute(
                f"""
                // view_projection_repair:produce_ingest_apply
                UNWIND $fence_keys AS fence_key
                {fence_lock_cypher("fence_key")}
                WITH collect(f) AS locked_fences
                WITH any(g IN locked_fences WHERE NOT ({fence_idle_cypher("g")})) AS closed
                UNWIND range(0, size($rows)) AS idx
                WITH closed, CASE WHEN idx < size($rows) THEN $rows[idx] END AS row
                FOREACH (_ IN CASE WHEN NOT closed AND row IS NOT NULL THEN [1] ELSE [] END |
                    MERGE (rr:ViewProjectionRepair {{repair_key: row.repair_key}})
                    ON CREATE SET rr.operation_id = $operation_id,
                                  rr.operation_kind = $operation_kind,
                                  rr.view_key = row.view_key,
                                  rr.view_kind = row.kind,
                                  rr.view_subtype = '',
                                  rr.namespace = row.namespace,
                                  rr.namespace_key = row.namespace,
                                  rr.subject_uuid = row.subject_uuid,
                                  rr.predicate = '',
                                  rr.domain = '',
                                  rr.source_family = 'ingest_apply',
                                  rr.reconstructible = true,
                                  rr.status = 'pending',
                                  rr.started_at = datetime(),
                                  rr.created_now = true)
                WITH closed, row
                OPTIONAL MATCH (rr:ViewProjectionRepair {{repair_key: row.repair_key}})
                WITH closed, rr, rr.repair_key AS made_key, coalesce(rr.created_now, false) AS created
                FOREACH (r IN CASE WHEN rr IS NULL THEN [] ELSE [rr] END | REMOVE r.created_now)
                RETURN closed AS closed,
                       count(DISTINCT CASE WHEN created THEN made_key END) AS created
                """,
                params={
                    "fence_nonce": uuid.uuid4().hex,
                    "fence_keys": fence_keys,
                    "operation_id": operation_id,
                    "operation_kind": INGEST_APPLY_SCALAR_REBUILD,
                    "rows": [
                        {
                            "repair_key": scalar_rebuild_repair_key(operation_id, t),
                            "view_key": f"ingest-apply:{t['kind']}:{t['subject_uuid']}",
                            "kind": t["kind"],
                            "namespace": t["namespace"],
                            "subject_uuid": t["subject_uuid"],
                        }
                        for t in batch
                    ],
                },
            )
            if rows and rows[0].get("closed"):
                raise ScalarReceiptsFenced
            created += int(rows[0]["created"]) if rows else 0
        return created

    def receipt_status_counts(self, operation_id: str) -> dict[str, int]:
        rows = self._neo4j.execute(
            """
            // view_projection_repair:status_counts
            MATCH (r:ViewProjectionRepair {operation_id: $operation_id})
            RETURN coalesce(r.status, '') AS status, count(r) AS n
            """,
            params={"operation_id": operation_id},
        )
        return {str(r["status"]): int(r["n"]) for r in rows}

    def complete(self, claim: ViewProjectionRepairClaim) -> bool:
        """Complete a claim only while its lease, namespace fence, and identity remain current.

        Absence of a current projection is valid: a successful empty rebuild deliberately leaves
        the erased projection retired.  If a current projection with this key does exist, every
        identity component must still match the claimed receipt.
        """
        rows = self._neo4j.execute(
            """
            // view_projection_repair:complete
            MATCH (r:ViewProjectionRepair {repair_key: $repair_key})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > datetime()
              AND coalesce(toString(r.view_key), '') = r.claimed_view_key
              AND coalesce(toString(r.view_kind), '') = r.claimed_view_kind
              AND coalesce(toString(r.view_subtype), '') = r.claimed_view_subtype
              AND coalesce(toString(r.source_family), '') = r.claimed_source_family
              AND coalesce(toString(r.namespace), 'default') = r.claimed_namespace
              AND coalesce(toString(r.subject_uuid), '') = r.claimed_subject_uuid
              AND coalesce(toString(r.predicate), '') = r.claimed_predicate
              AND coalesce(toString(r.domain), '') = r.claimed_domain
            MATCH (f:EvidenceNamespaceFence {namespace_key: r.namespace_key})
            WHERE coalesce(f.generation, 0) = r.claimed_fence_generation
            OPTIONAL MATCH (current:Entity)
            WHERE coalesce(current.view_current, current.qs_current, false)
              AND NOT coalesce(current.retired, false)
              AND coalesce(current.view_key, current.qs_key, '') = r.claimed_view_key
            WITH r, [v IN collect(current) WHERE v IS NOT NULL] AS current_versions
            WHERE all(v IN current_versions WHERE
                coalesce(toString(v.view_kind), '') = r.claimed_view_kind
                AND coalesce(toString(v.view_subtype), '') = r.claimed_view_subtype
                AND CASE
                        WHEN trim(toString(coalesce(v.namespace, v.group_id, ''))) = ''
                        THEN 'default'
                        ELSE trim(toString(coalesce(v.namespace, v.group_id)))
                    END = CASE
                        WHEN trim(r.claimed_namespace) = '' THEN 'default'
                        ELSE trim(r.claimed_namespace)
                    END
                AND coalesce(toString(v.view_subject_uuid), '') = r.claimed_subject_uuid
                AND coalesce(toString(v.view_predicate), '') = r.claimed_predicate
                AND coalesce(toString(v.view_domain), '') = r.claimed_domain)
            SET r.status = 'complete',
                r.completed_at = datetime(),
                r.last_error = null,
                r.claim_owner = null,
                r.claim_token = null,
                r.lease_expires_at = null
            RETURN count(r) AS completed
            """,
            params=self._claim_params(claim),
        )
        return bool(rows and int(rows[0].get("completed", 0) or 0) == 1)

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool:
        """Record a retryable failure, conditional on the still-current claim lease."""
        return self._finish_with_error(claim, status=FAILED, error=error, terminal=False)

    def release(self, claim: ViewProjectionRepairClaim) -> bool:
        """Return a claimed receipt to pending without recording a failure (#1254).

        Undoes the claim-time ``attempt_count`` increment: a pass aborted before
        dispatch (e.g. a missing-operation error) must not burn retry budget, and
        the receipt is immediately reclaimable instead of leased until expiry.
        Conditional on the still-current claim lease, like every transition here.
        """
        rows = self._neo4j.execute(
            f"""
            // view_projection_repair:release
            MATCH (r:ViewProjectionRepair {{repair_key: $repair_key}})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > {dialect_for(self._neo4j).now()}
            SET r.status = 'pending',
                r.claim_owner = null,
                r.claim_token = null,
                r.lease_expires_at = null,
                r.attempt_count = CASE
                    WHEN coalesce(r.attempt_count, 0) > 0 THEN r.attempt_count - 1
                    ELSE 0
                END
            RETURN count(r) AS released
            """,
            params=self._claim_params(claim),
        )
        return bool(rows and int(rows[0].get("released", 0) or 0) == 1)

    def terminal_not_rebuildable(self, claim: ViewProjectionRepairClaim, reason: str) -> bool:
        """Record that a claimed legacy/unsupported projection has no lawful rebuild path."""
        return self._finish_with_error(
            claim,
            status=TERMINAL_NOT_REBUILDABLE,
            error=reason,
            terminal=True,
        )

    def _finish_with_error(
        self,
        claim: ViewProjectionRepairClaim,
        *,
        status: str,
        error: str,
        terminal: bool,
    ) -> bool:
        message = str(error or "unspecified repair failure").strip()[:4000]
        rows = self._neo4j.execute(
            """
            // view_projection_repair:error
            MATCH (r:ViewProjectionRepair {repair_key: $repair_key})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > datetime()
            SET r.status = $status,
                r.last_error = $error,
                r.last_failed_at = datetime(),
                r.failure_count = coalesce(r.failure_count, 0) + 1,
                r.terminal_at = CASE WHEN $terminal THEN datetime() ELSE r.terminal_at END,
                r.claim_owner = null,
                r.claim_token = null,
                r.lease_expires_at = null
            RETURN count(r) AS updated
            """,
            params={
                **self._claim_params(claim),
                "status": status,
                "error": message,
                "terminal": terminal,
            },
        )
        return bool(rows and int(rows[0].get("updated", 0) or 0) == 1)

    @staticmethod
    def _claim_params(claim: ViewProjectionRepairClaim) -> dict[str, str]:
        return {
            "repair_key": claim.repair_key,
            "owner_id": claim.owner_id,
            "claim_token": claim.claim_token,
        }


def scalar_rebuild_repair_key(operation_id: str, target: dict[str, str]) -> str:
    """Receipt key for one ingest-apply scalar rebuild target."""
    return "\x1f".join(
        (operation_id, target["kind"], target["namespace"], target["subject_uuid"])
    )
