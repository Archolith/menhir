"""Self-contained FalkorDBLite repositories for typed repairs, view repairs, and project identity binding."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.namespace import TenancyScheme, normalize_namespace, tenant_scope_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_future, falkor_now
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.view_projection_repair import (
    INGEST_APPLY_SCALAR_REBUILD,
    OPERATION_SCOPED_KINDS,
    REPAIR_SCOPE,
    ScalarReceiptsFenced,
    ViewProjectionRepairClaim,
    scalar_rebuild_repair_key,
)

if TYPE_CHECKING:
    from menhir.infrastructure.project_identity_binding import BindingState


@graph_operations("typed_assertion_repairs")
class FalkorTypedAssertionRepairRepository:
    """Self-contained FalkorDBLite implementation of TypedAssertionRepairRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def orphaned_subject_uuids(self, *, limit: int = 200) -> list[str]:
        rows = self._repo.execute(
            """
            MATCH (a:TypedAssertion)
            WHERE NOT coalesce(a.superseded, false) AND NOT coalesce(a.binding_pending, false)
            WITH DISTINCT a.subject_uuid AS uuid
            WHERE uuid IS NOT NULL
            OPTIONAL MATCH (e:Entity {uuid: uuid})
            WITH uuid, e
            WHERE e IS NULL
            RETURN uuid LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [str(r["uuid"]) for r in rows if r.get("uuid")]

    def orphaned_assertions(
        self, *, namespaces: list[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        where = ["NOT coalesce(a.superseded, false)", "NOT coalesce(a.binding_pending, false)"]
        params: dict[str, Any] = {"limit": int(limit)}
        where.append(tenant_scope_cypher("a", scheme=TenancyScheme.NAMESPACE_PROPERTY))
        params["tenant_namespaces"] = namespaces
        rows = self._repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {' AND '.join(where)}
            WITH a.subject_uuid AS subject_uuid, a.namespace AS namespace,
                 min(a.orphan_repair_attempted_at) AS attempted
            WHERE subject_uuid IS NOT NULL
            OPTIONAL MATCH (e:Entity {{uuid: subject_uuid}})
            WITH subject_uuid, namespace, attempted, e
            WHERE e IS NULL
            RETURN subject_uuid, namespace,
                   CASE WHEN attempted IS NULL THEN 0 ELSE 1 END AS was_attempted, attempted
            ORDER BY was_attempted ASC, attempted ASC, subject_uuid ASC, namespace ASC
            LIMIT $limit
            """,
            params=params,
        )
        return [
            {"subject_uuid": str(r["subject_uuid"]), "namespace": r.get("namespace")}
            for r in rows
            if r.get("subject_uuid")
        ]


@graph_operations("view_projection_repairs")
class FalkorViewProjectionRepairRepository:
    """Self-contained FalkorDBLite implementation of ViewProjectionRepairRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def list_scalar_rebuild_subjects(self, namespaces: list[str]) -> list[dict[str, str]]:
        silo_a = "CASE WHEN trim(toString(coalesce(a.namespace, a.group_id, ''))) = '' THEN 'default' ELSE trim(toString(coalesce(a.namespace, a.group_id))) END"
        silo_v = "CASE WHEN trim(toString(coalesce(v.namespace, v.group_id, ''))) = '' THEN 'default' ELSE trim(toString(coalesce(v.namespace, v.group_id))) END"
        rows = self._repo.execute(
            f"""
            CALL {{
                MATCH (a:TypedAssertion)
                WHERE trim(coalesce(toString(a.subject_uuid), '')) <> ''
                  AND ({silo_a}) IN $namespaces
                RETURN {silo_a} AS namespace, a.subject_uuid AS subject_uuid
                UNION
                MATCH (v:Entity)
                WHERE v.view_kind IN ['scalar_state', 'scalar_history']
                  AND coalesce(v.view_current, v.qs_current, false)
                  AND NOT coalesce(v.retired, false)
                  AND trim(coalesce(toString(v.view_subject_uuid), '')) <> ''
                  AND ({silo_v}) IN $namespaces
                RETURN {silo_v} AS namespace, v.view_subject_uuid AS subject_uuid
            }}
            RETURN DISTINCT namespace, subject_uuid
            ORDER BY namespace, subject_uuid
            """,
            params={"namespaces": [normalize_namespace(n) for n in namespaces]},
        )
        return [
            {"namespace": str(r["namespace"]), "subject_uuid": str(r["subject_uuid"])}
            for r in rows
            if r.get("subject_uuid")
        ]

    def produce_scalar_rebuild_receipts(
        self, *, operation_id: str, targets: list[dict[str, Any]]
    ) -> int:
        if not operation_id:
            raise ValueError("operation_id must be non-blank")
        if not targets:
            return 0
        now = falkor_now()
        created = 0
        for t in targets:
            ns = normalize_namespace(t.get("namespace"))
            subj = str(t.get("subject_uuid") or "")
            kind = str(t.get("kind") or "scalar_state")
            target = {"kind": kind, "namespace": ns, "subject_uuid": subj}
            rkey = scalar_rebuild_repair_key(operation_id, target)
            # Fence rule (P): lock the target's fence, then create the row only if it lists no
            # erase, in the same statement. The row always comes back with ``closed``.
            rows = self._repo.execute(
                f"""
                {fence_lock_cypher("$fence_key", now_expression="$now")}
                WITH f, coalesce(size(f.erasing_ops), 0) > 0 AS closed
                FOREACH (_ IN CASE WHEN closed THEN [] ELSE [1] END |
                    MERGE (r:ViewProjectionRepair {{repair_key: $repair_key}})
                    ON CREATE SET
                        r.operation_id = $operation_id,
                        r.operation_kind = $operation_kind,
                        r.view_key = $view_key,
                        r.view_kind = $kind,
                        r.view_subtype = '',
                        r.namespace = $namespace,
                        r.namespace_key = $namespace,
                        r.subject_uuid = $subject_uuid,
                        r.predicate = '',
                        r.domain = '',
                        r.source_family = 'ingest_apply',
                        r.reconstructible = true,
                        r.status = 'pending',
                        r.started_at = $now,
                        r._created = true
                    ON MATCH SET r._created = false)
                WITH closed
                OPTIONAL MATCH (made:ViewProjectionRepair {{repair_key: $repair_key}})
                WITH closed, made, coalesce(made._created, false) AS created
                FOREACH (m IN CASE WHEN made IS NULL THEN [] ELSE [made] END | SET m._created = false)
                RETURN closed AS closed, created AS created
                """,
                {
                    "fence_nonce": uuid4().hex,
                    "fence_key": ns,
                    "repair_key": rkey,
                    "operation_id": operation_id,
                    "operation_kind": INGEST_APPLY_SCALAR_REBUILD,
                    "view_key": f"ingest-apply:{kind}:{subj}",
                    "kind": kind,
                    "namespace": ns,
                    "subject_uuid": subj,
                    "now": now,
                },
            )
            if rows and rows[0].get("closed"):
                raise ScalarReceiptsFenced
            if rows and rows[0].get("created"):
                created += 1
        return created

    def claim_pending(
        self, *, owner_id: str, limit: int = 25, lease_seconds: int = 300,
        namespaces: list[str] | None = None, operation_id: str | None = None,
    ) -> list[ViewProjectionRepairClaim]:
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
            "now": falkor_now(),
            "lease_expires_at": falkor_future(seconds=int(lease_seconds)),
            "claim_token_prefix": uuid4().hex,
        }
        extra: list[str] = []
        if namespaces is not None:
            extra.append(f"AND {REPAIR_SCOPE} IN $namespaces")
            params["namespaces"] = [normalize_namespace(n) for n in namespaces]
        if operation_id is not None:
            extra.append("AND r.operation_id = $operation_id")
            params["operation_id"] = str(operation_id)
        else:
            extra.append("AND NOT (coalesce(r.operation_kind, '') IN $operation_scoped_kinds)")
            params["operation_scoped_kinds"] = list(OPERATION_SCOPED_KINDS)
        extra_sql = (" " + " ".join(extra)) if extra else ""
        rows = self._repo.execute(
            f"""
            MATCH (r:ViewProjectionRepair)
            WHERE (r.status IN ['pending', 'failed', 'blocked']
                   OR (r.status = 'claimed'
                       AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= $now))){extra_sql}
            WITH r
            ORDER BY coalesce(r.last_attempt_at, r.started_at, $now), r.repair_key
            LIMIT $limit
            SET r.claim_lock_version = coalesce(r.claim_lock_version, 0) + 1
            WITH r
            WHERE r.status IN ['pending', 'failed', 'blocked']
               OR (r.status = 'claimed'
                   AND (r.lease_expires_at IS NULL OR r.lease_expires_at <= $now))
            OPTIONAL MATCH (source:Entity {{uuid: r.view_uuid}})
            WITH r, source,
                 CASE
                     WHEN trim(toString(coalesce(r.namespace, source.namespace,
                                                 source.group_id, ''))) = ''
                     THEN 'default'
                     ELSE trim(toString(coalesce(r.namespace, source.namespace,
                                                 source.group_id)))
                 END AS namespace_key
            MERGE (f:EvidenceNamespaceFence {{namespace_key: namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = $now
            SET r.subject_uuid = coalesce(r.subject_uuid, source.view_subject_uuid),
                r.predicate = coalesce(r.predicate, source.view_predicate),
                r.domain = coalesce(r.domain, source.view_domain),
                r.view_subtype = coalesce(r.view_subtype, source.view_subtype)
            WITH r, f, namespace_key
            SET r.status = 'claimed',
                r.claim_owner = $owner_id,
                r.claim_token = $claim_token_prefix + ':' + r.repair_key,
                r.lease_expires_at = $lease_expires_at,
                r.last_attempt_at = $now,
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
        return [ViewProjectionRepairClaim.from_row(dict(row)) for row in rows or []]

    @staticmethod
    def _claim_fields(claim: Any) -> tuple[str, str, str]:
        if isinstance(claim, dict):
            return str(claim["repair_key"]), str(claim["owner_id"]), str(claim["claim_token"])
        return str(claim.repair_key), str(claim.owner_id), str(claim.claim_token)

    def receipt_status_counts(self, operation_id: str) -> dict[str, int]:
        rows = self._repo.execute(
            """
            MATCH (r:ViewProjectionRepair {operation_id: $operation_id})
            RETURN coalesce(r.status, '') AS status, count(r) AS n
            """,
            params={"operation_id": operation_id},
        )
        return {str(r["status"]): int(r["n"]) for r in rows}

    def complete(self, claim: Any) -> bool:
        repair_key, owner_id, claim_token = self._claim_fields(claim)
        rows = self._repo.execute(
            """
            MATCH (r:ViewProjectionRepair {repair_key: $repair_key})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > $now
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
                r.completed_at = $now,
                r.last_error = null,
                r.claim_owner = null,
                r.claim_token = null,
                r.lease_expires_at = null
            RETURN count(r) AS completed
            """,
            params={
                "repair_key": repair_key,
                "owner_id": owner_id,
                "claim_token": claim_token,
                "now": falkor_now(),
            },
        )
        return bool(rows and int(rows[0].get("completed", 0) or 0) == 1)

    def fail(self, claim: Any, error: str, *, terminal: bool = False) -> bool:
        return self._finish_with_error(
            claim,
            status="terminal_failed" if terminal else "failed",
            error=error,
            terminal=bool(terminal),
        )

    def release(self, claim: ViewProjectionRepairClaim) -> bool:
        """Return a claimed receipt to pending without recording a failure (#1254).

        Mirrors the Neo4j repository: undoes the claim-time ``attempt_count``
        increment and clears the lease fields, conditional on the current claim.
        """
        repair_key, owner_id, claim_token = self._claim_fields(claim)
        rows = self._repo.execute(
            """
            MATCH (r:ViewProjectionRepair {repair_key: $repair_key})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > $now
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
            params={
                "repair_key": repair_key,
                "owner_id": owner_id,
                "claim_token": claim_token,
                "now": falkor_now(),
            },
        )
        return bool(rows and int(rows[0].get("released", 0) or 0) == 1)

    def terminal_not_rebuildable(self, claim: Any, reason: str) -> bool:
        return self._finish_with_error(
            claim,
            status="terminal_not_rebuildable",
            error=reason,
            terminal=True,
        )

    def _finish_with_error(
        self, claim: Any, *, status: str, error: str, terminal: bool
    ) -> bool:
        repair_key, owner_id, claim_token = self._claim_fields(claim)
        rows = self._repo.execute(
            """
            MATCH (r:ViewProjectionRepair {repair_key: $repair_key})
            WHERE r.status = 'claimed'
              AND r.claim_owner = $owner_id
              AND r.claim_token = $claim_token
              AND r.lease_expires_at > $now
            SET r.status = $status,
                r.last_error = $error,
                r.last_failed_at = $now,
                r.failure_count = coalesce(r.failure_count, 0) + 1,
                r.terminal_at = CASE WHEN $terminal THEN $now ELSE r.terminal_at END,
                r.claim_owner = null,
                r.claim_token = null,
                r.lease_expires_at = null
            RETURN count(r) AS updated
            """,
            params={
                "repair_key": repair_key,
                "owner_id": owner_id,
                "claim_token": claim_token,
                "status": status,
                "error": str(error or "unspecified repair failure").strip()[:4000],
                "terminal": bool(terminal),
                "now": falkor_now(),
            },
        )
        return bool(rows and int(rows[0].get("updated", 0) or 0) == 1)


@graph_operations("project_identity_bindings")
class FalkorProjectIdentityBindingRepository:
    """Self-contained FalkorDBLite implementation of project identity binding."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def _active_rivals(self, *, project_id: str, host: str, root_key: str) -> list[str]:
        from menhir.infrastructure.project_identity_binding import root_key_for

        rival_rows = self._repo.execute(
            """
            MATCH (r:ProjectIdentity)
            WHERE r.project_id <> $pid
              AND coalesce(r.state, 'bound') = 'bound'
              AND r.bound_host = $host
            RETURN r.project_id AS id,
                   r.root_key AS rk,
                   coalesce(r.canonical_root_path, r.root_path) AS root
            """,
            {"pid": project_id, "host": host},
        )
        rivals: list[str] = []
        for row in rival_rows:
            claimed = str(row.get("rk") or "")
            if not claimed and row.get("root"):
                claimed = root_key_for(str(row["root"]))
            if claimed == root_key:
                rivals.append(str(row["id"]))
        return rivals

    def _rebind_project_identity(
        self,
        *,
        project_id: str,
        root_path: str,
        host: str,
        root_key: str,
        now: str,
        resolve_conflict: bool,
        publication_pending: bool,
        repository: str | None,
    ) -> BindingState:
        from menhir.infrastructure.project_identity_binding import (
            BindingState,
            IdentityBindingConflict,
            IdentityRootContested,
        )
        from menhir.infrastructure.structure_write_fence import writers_holding_identities

        rival_ids = self._active_rivals(project_id=project_id, host=host, root_key=root_key)
        lock_ids = sorted({*rival_ids, project_id})
        # Execute rival discovery/revalidation, active-writer gate, conflict guard, and
        # target claim in ONE atomic native statement so a rival that moved to another root
        # concurrently is never superseded and a newly-arrived rival is never missed.
        rows = self._repo.execute(
            """
            OPTIONAL MATCH (n:ProjectIdentity)
            WHERE n.project_id IN $lock_ids
               OR (coalesce(n.state, 'bound') = 'bound'
                   AND n.bound_host = $host
                   AND n.root_key = $root_key)
            WITH collect(DISTINCT n) AS locked
            WITH locked,
                 [x IN locked WHERE x.project_id <> $project_id
                     AND coalesce(x.state, 'bound') = 'bound'
                     AND x.bound_host = $host
                     AND (x.root_key = $root_key
                          OR (x.root_key IS NULL AND x.project_id IN $rival_ids))] AS rivals,
                 any(x IN locked WHERE x.project_id = $project_id
                     AND coalesce(x.state, 'bound') = 'conflicted') AS target_conflicted
            WITH rivals, target_conflicted,
                 [x IN locked WHERE x.project_id = $project_id OR x IN rivals] AS affected
            WITH rivals, target_conflicted,
                 reduce(c = 0, x IN affected | c + size(coalesce(x.active_writers, []))) AS held
            WHERE held = 0 AND ($resolve_conflict OR NOT target_conflicted)
            CALL {
                WITH rivals
                UNWIND CASE WHEN size(rivals) = 0 THEN [null] ELSE rivals END AS o
                WITH o WHERE o IS NOT NULL
                SET o.previous_root_key = o.root_key,
                    o.root_key = null,
                    o.state = 'superseded',
                    o.superseded_by = $project_id,
                    o.superseded_at = $now,
                    o.publication_pending = null,
                    o.publication_pending_host = null,
                    o.publication_pending_root_key = null,
                    o.publication_pending_generation = null,
                    o.publication_pending_at = null,
                    o.updated_at = $now
                RETURN count(o) AS retired
            }
            MERGE (p:ProjectIdentity {project_id: $project_id})
              ON CREATE SET p.bound_at = $now, p.created_at = $now
            WITH retired, p, coalesce(p.claim_generation, 0) + 1 AS next_generation
            SET p.previous_root_path = coalesce(p.canonical_root_path, p.root_path),
                p.canonical_root_path = $root_path,
                p.root_path = $root_path,
                p.state = 'bound',
                p.bound_host = $host,
                p.root_key = $root_key,
                p.bound_repository = coalesce($repository, p.bound_repository),
                p.repository = coalesce($repository, p.repository),
                p.rebound_at = $now,
                p.updated_at = $now,
                p.claim_generation = next_generation,
                p.conflicting_root_path = CASE WHEN $resolve_conflict
                                              THEN null ELSE p.conflicting_root_path END,
                p.conflicting_bound_host = CASE WHEN $resolve_conflict
                                               THEN null ELSE p.conflicting_bound_host END,
                p.conflicted_at = CASE WHEN $resolve_conflict
                                       THEN null ELSE p.conflicted_at END,
                p.publication_pending = CASE WHEN $publication_pending
                                             THEN true ELSE null END,
                p.publication_pending_host = CASE WHEN $publication_pending
                                                  THEN $host ELSE null END,
                p.publication_pending_root_key = CASE WHEN $publication_pending
                                                      THEN $root_key ELSE null END,
                p.publication_pending_generation = CASE WHEN $publication_pending
                                                        THEN next_generation ELSE null END,
                p.publication_pending_at = CASE WHEN $publication_pending
                                                THEN $now ELSE null END
            RETURN retired, p.claim_generation AS claim_generation
            """,
            {
                "project_id": project_id,
                "root_path": root_path,
                "host": host,
                "root_key": root_key,
                "rival_ids": rival_ids,
                "lock_ids": lock_ids,
                "resolve_conflict": resolve_conflict,
                "publication_pending": publication_pending,
                "repository": repository,
                "now": now,
            },
        )
        if not rows:
            conflicted_now = self._repo.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $pid})
                WHERE coalesce(p.state, 'bound') = 'conflicted'
                RETURN p.project_id AS id
                """,
                {"pid": project_id},
            )
            if conflicted_now and not resolve_conflict:
                raise IdentityBindingConflict(
                    f"Project id {project_id} is marked CONFLICTED and cannot be "
                    f"transferred until an operator resolves it by naming the root to keep."
                )
            blockers = writers_holding_identities(self._repo, lock_ids)
            detail = (
                ", ".join(
                    f"{b['id']} on {b['identity']} ({b['label'] or 'unlabelled'}, {b['age_s']}s)"
                    for b in blockers
                )
                or "a writer that was released between the refusal and this diagnostic"
            )
            raise IdentityRootContested(
                f"Refusing to transfer {root_path} on {host!r} to {project_id}: a structure "
                f"writer is registered against an identity this transfer would invalidate. "
                f"Blocking writers: {detail}."
            )
        return BindingState(
            project_id=project_id,
            canonical_root_path=root_path,
            state="bound",
            claim_generation=int(rows[0].get("claim_generation") or 0),
        )

    def _bind_existing_identity(
        self,
        row: dict[str, object],
        *,
        project_id: str,
        root_path: str,
        host: str,
        root_key: str,
        now: str,
        publication_pending: bool,
        repository: str | None,
    ) -> BindingState:
        from menhir.infrastructure.project_identity_binding import (
            BindingState,
            IdentityBindingConflict,
            IdentityRootContested,
            root_key_for,
        )

        bound_root = str(row.get("bound_root") or "")
        state = str(row.get("state") or "bound")
        bound_host = row.get("bound_host")
        stamped_key = row.get("root_key")
        gen = int(row.get("claim_generation") or 0)

        if state == "conflicted":
            raise IdentityBindingConflict(
                f"Project id {project_id} is marked CONFLICTED. Recorded root: {bound_root}."
            )
        if state == "superseded":
            raise IdentityBindingConflict(f"Project id {project_id} was SUPERSEDED.")
        host_conflict = bool(bound_host) and bound_host != host
        root_conflict = bool(bound_root) and root_key_for(bound_root) != root_key
        if host_conflict or root_conflict:
            self._repo.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $pid})
                SET p.state = 'conflicted',
                    p.conflicting_root_path = $root_path,
                    p.conflicting_bound_host = $host,
                    p.conflicted_at = $now
                """,
                {"pid": project_id, "root_path": root_path, "host": host, "now": now},
            )
            raise IdentityBindingConflict(
                f"Project id {project_id} is bound to {bound_root} but was presented "
                f"from host {host!r}, root {root_path}."
            )
        rivals = self._active_rivals(project_id=project_id, host=host, root_key=root_key)
        if rivals:
            raise IdentityRootContested(
                f"{root_path} is already bound on {host!r} to project id {rivals[0]}, "
                f"but {project_id} was presented for it."
            )
        if not bound_host or stamped_key != root_key or publication_pending:
            self._repo.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $pid})
                WHERE coalesce(p.state, 'bound') = 'bound'
                SET p.bound_host = $host,
                    p.root_key = $root_key,
                    p.canonical_root_path = $root_path,
                    p.root_path = $root_path,
                    p.state = 'bound',
                    p.publication_pending = CASE WHEN $publication_pending
                                                 THEN true ELSE p.publication_pending END,
                    p.publication_pending_host = CASE WHEN $publication_pending
                                                      THEN $host
                                                      ELSE p.publication_pending_host END,
                    p.publication_pending_root_key = CASE WHEN $publication_pending
                                                          THEN $root_key
                                                          ELSE p.publication_pending_root_key END,
                    p.publication_pending_generation = CASE WHEN $publication_pending
                                                            THEN coalesce(p.claim_generation, 0)
                                                            ELSE p.publication_pending_generation END,
                    p.publication_pending_at = CASE WHEN $publication_pending
                                                    THEN $now
                                                    ELSE p.publication_pending_at END,
                    p.updated_at = $now
                """,
                {
                    "pid": project_id,
                    "host": host,
                    "root_key": root_key,
                    "root_path": root_path,
                    "publication_pending": publication_pending,
                    "now": now,
                },
            )
        if repository is not None and row.get("bound_repository") is None:
            self._repo.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $pid})
                WHERE coalesce(p.state, 'bound') = 'bound' AND p.bound_repository IS NULL
                SET p.bound_repository = $repository,
                    p.repository = $repository
                """,
                {"pid": project_id, "repository": repository},
            )
        return BindingState(
            project_id=project_id,
            canonical_root_path=root_path,
            state="bound",
            claim_generation=gen,
        )

    def bind_project_identity(
        self,
        *,
        project_id: str,
        root_path: str,
        rebind: bool = False,
        resolve_conflict: bool = False,
        publication_pending: bool = False,
        repository: str | None = None,
        host: str | None = None,
    ) -> BindingState:
        from menhir.infrastructure.project_identity_binding import (
            BindingState,
            IdentityRootContested,
            binding_host,
            root_key_for,
        )

        now = falkor_now()
        host = host or binding_host()
        root_key = root_key_for(root_path)
        lock_keys = [f"project_identity:{project_id}", f"project_root:{host}:{root_key}"]
        with self._repo.fence_locks.hold(lock_keys):
            if rebind:
                return self._rebind_project_identity(
                    project_id=project_id,
                    root_path=root_path,
                    host=host,
                    root_key=root_key,
                    now=now,
                    resolve_conflict=resolve_conflict,
                    publication_pending=publication_pending,
                    repository=repository,
                )

            existing = self._repo.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $pid})
                RETURN coalesce(p.canonical_root_path, p.root_path) AS bound_root,
                       coalesce(p.state, 'bound') AS state,
                       p.bound_host AS bound_host,
                       p.root_key AS root_key,
                       p.bound_repository AS bound_repository,
                       coalesce(p.claim_generation, 0) AS claim_generation
                """,
                {"pid": project_id},
            )
            if existing:
                return self._bind_existing_identity(
                    existing[0],
                    project_id=project_id,
                    root_path=root_path,
                    host=host,
                    root_key=root_key,
                    now=now,
                    publication_pending=publication_pending,
                    repository=repository,
                )

            rivals = self._active_rivals(project_id=project_id, host=host, root_key=root_key)
            if rivals:
                raise IdentityRootContested(
                    f"{root_path} is already bound on {host!r} to project id {rivals[0]}, "
                    f"but {project_id} was presented for it."
                )
            self._repo.execute(
                """
                CREATE (:ProjectIdentity {
                    project_id: $pid,
                    canonical_root_path: $root_path,
                    root_path: $root_path,
                    state: 'bound',
                    bound_host: $host,
                    root_key: $root_key,
                    bound_repository: $repository,
                    repository: $repository,
                    bound_at: $now,
                    claim_generation: 1,
                    publication_pending: CASE WHEN $publication_pending THEN true ELSE null END,
                    publication_pending_host: CASE WHEN $publication_pending THEN $host ELSE null END,
                    publication_pending_root_key: CASE WHEN $publication_pending THEN $root_key ELSE null END,
                    publication_pending_generation: CASE WHEN $publication_pending THEN 1 ELSE null END,
                    publication_pending_at: CASE WHEN $publication_pending THEN $now ELSE null END,
                    created_at: $now,
                    updated_at: $now
                })
                """,
                {
                    "pid": project_id,
                    "root_path": root_path,
                    "host": host,
                    "root_key": root_key,
                    "repository": repository,
                    "publication_pending": publication_pending,
                    "now": now,
                },
            )
            return BindingState(
                project_id=project_id,
                canonical_root_path=root_path,
                state="bound",
                claim_generation=1,
            )
