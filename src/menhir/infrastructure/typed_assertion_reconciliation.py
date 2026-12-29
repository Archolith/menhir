"""Typed-assertion rebinding, reconciliation receipts, and activation operations."""

from __future__ import annotations

import json
import uuid as uuidlib
from typing import Any, Callable

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER
from menhir.domain.typed_assertion import (
    IDENTITY_VERSION, AssertionRebindFenced, TypedAssertion, normalize_scalar,
)
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_key_cypher,
)
from menhir.infrastructure.schema import get_scalar_state_activation_queries
from menhir.infrastructure.schema_ddl import (
    await_schema_online, execute_schema_statement, schema_rule_name,
)

from menhir.infrastructure.typed_assertion_models import (
    ScalarStateActivationError,
    _RECORD_CYPHER,
)

class TypedAssertionReconciliationMixin:
    #: Limits claims ``a0`` to one stored namespace spelling. Exact on purpose: reconciliation runs
    #: once per stored spelling and keys its receipts by it, so matching both spellings of the
    #: default silo (``tenant_scope_cypher``) would move claims another receipt answers for.
    _CLAIM_IN_NAMESPACE = " AND a0.namespace = $namespace"

    def rebind_assertions(
        self, *, absorbed_uuid: str, survivor_uuid: str, merge_op_id: str,
        namespace: str | None = None, operation_kind: str = "ENTITY_MERGE",
    ) -> dict[str, Any]:
        """Rebind the absorbed entity's :TypedAssertion nodes onto the survivor after an
        ENTITY_MERGE, journaling one :AssertionRebind per moved assertion (idempotent per op via the
        rebind_key unique constraint). The merge's DETACH DELETE removed the absorbed Entity + its
        HAS_ASSERTION edges, but the assertion NODES survive carrying the dead subject_uuid; move them
        by that surviving property. `namespace` (C.4.4) scopes the move to ONE silo so a tenant-A
        repair never drags a tenant-B assertion that happens to share the absorbed subject_uuid; None =
        all (unchanged). The rebind_key stays op+assertion_id (per assertion, so no namespace collision)
        and the record persists the moved assertion's namespace for a scoped restore. Head subject_uuid
        moves ONLY for the moved assertions' source_keys. Returns {rebound, source_keys}.

        FENCE-CLOSED RULE (P): no :AssertionRebind row is created — and NO assertion moves — while ANY
        namespace this call would touch has a non-empty ``EvidenceNamespaceFence.erasing_ops``. A
        retried namespace erase must never find a rebind node its first attempt did not list, or it
        refuses for good; so if any locked fence is closed the whole call refuses (``raise
        AssertionRebindFenced``) and NOTHING changes in ANY namespace. All-or-nothing spans the
        cross-namespace case (``namespace=None``): after the locks, an assertion whose namespace key
        was not locked/open is treated as refused too, so the whole call refuses. It is ONE
        statement: (1) collect the candidate fence keys; (2) lock them in SORTED order with
        ``fence_lock_cypher`` (``$rebind_nonce`` only forces the write lock, nothing reads it); (3)
        MATCH the assertions AGAIN, after the locks; (4) only if nothing is closed or unlocked, MERGE
        the journal rows and move. A check before the lock proves nothing. No assertion to move =>
        nothing is locked (no fence node is created), no row, ``{"rebound": 0, "source_keys": []}``.

        OLD RECEIPT: a move also sets this op's completed :ScalarReconcile receipt for this
        namespace (with ``namespace=None``: for every namespace) back to 'pending', in the same
        statement. A downstream op replayed after its receipt was written is
        unfinished again until the caller retires and rebuilds; otherwise a failure there would be
        skipped by the repair pass for good. The new :AssertionRebind rows keep the op discoverable.

        LIMITS: only each assertion's OWN namespace is locked, although a turn purge of X also
        selects assertions of other namespaces founded on X's turns. With ``namespace=None`` one
        closed silo refuses the whole call, so a legacy null-namespace assertion waits for it."""
        if not absorbed_uuid.strip() or not survivor_uuid.strip():
            raise ValueError("rebind_assertions requires non-blank absorbed and survivor uuids")
        if not merge_op_id.strip():
            raise ValueError("rebind_assertions requires a merge_op_id (lineage)")
        if operation_kind not in self.RECONCILE_KINDS:
            raise ValueError(
                f"rebind_assertions needs operation_kind in {self.RECONCILE_KINDS}")
        if absorbed_uuid.strip() == survivor_uuid.strip():
            return {"rebound": 0, "source_keys": []}
        ns_pred = self._CLAIM_IN_NAMESPACE if namespace is not None else ""
        ns_pred_again = ns_pred.replace("a0.", "a1.")  # the same scope, for the match after the locks
        rebind_nonce = uuidlib.uuid4().hex
        rebind_key = dialect_for(self._neo4j).join_text(["$op", "'::'", "a.assertion_id"])
        rows = self._execute(
            f"""
            MATCH (a0:TypedAssertion {{subject_uuid: $absorbed}})
            WHERE true{ns_pred}
            // lock every candidate fence in SORTED key order; no candidate => nothing is locked
            WITH collect(DISTINCT {fence_key_cypher("a0")}) AS chosen_keys
            UNWIND chosen_keys AS lock_key
            WITH lock_key ORDER BY lock_key
            {fence_lock_cypher("lock_key", nonce_param="rebind_nonce", now_expression=self._instant_expression(None))}
            WITH collect(f) AS locked_fences
            WHERE size(locked_fences) > 0
            // MATCH the assertions AGAIN, after the locks (no list is used as a grouping key)
            OPTIONAL MATCH (a1:TypedAssertion {{subject_uuid: $absorbed}})
            WHERE true{ns_pred_again}
            WITH collect(a1) AS fresh, collect(locked_fences) AS lock_sets
            WITH fresh, head(lock_sets) AS locked_fences
            WITH fresh,
                 [g IN locked_fences WHERE {fence_idle_cypher("g")} | g.namespace_key] AS open_keys,
                 size([g IN locked_fences WHERE NOT ({fence_idle_cypher("g")}) | g.namespace_key]) AS closed
            // an assertion whose key was not locked is refused too (all-or-nothing)
            WITH fresh, closed + size([c IN fresh
                 WHERE NOT ({fence_key_cypher("c")}) IN open_keys | c.assertion_id]) AS refused_keys
            // refused => one null row: nothing is written and the refusal still reaches the caller
            WITH refused_keys,
                 CASE WHEN refused_keys = 0 AND size(fresh) > 0 THEN fresh ELSE [null] END AS movable
            UNWIND movable AS a
            // journal the per-op lineage entry (DB-unique on rebind_key = op + assertion_id), persist
            // the assertion's namespace so an unmerge can restore this op's rebinds scoped by silo.
            FOREACH (_ IN CASE WHEN a IS NULL THEN [] ELSE [1] END |
                MERGE (r:AssertionRebind {{rebind_key: {rebind_key}}})
                  ON CREATE SET r.merge_op_id = $op, r.assertion_id = a.assertion_id,
                                r.from_uuid = $absorbed, r.to_uuid = $survivor,
                                r.source_key = a.source_key, r.namespace = a.namespace,
                                r.rebound_at = {self._instant_expression(None)}
                SET a.subject_uuid = $survivor, a.rebound_at = {self._instant_expression(None)})
            // CF-265: a moved decided occurrence is re-armed, a counted one is re-decided against the survivor's pool
            FOREACH (_ IN CASE WHEN a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER} AND a.count_status IS NOT NULL THEN [1] ELSE [] END |
                SET a.count_attempts = 0, a.count_decided_at = null, a.projection_pending = true,
                    a.count_merge_op_id = $op)
            FOREACH (_ IN CASE WHEN a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER} AND a.count_status = 'counted' THEN [1] ELSE [] END |
                SET a.count_status = 'uncertain', a.count_reason = 'merged', a.count_target_id = null)
            WITH refused_keys, collect(a) AS moved, collect(DISTINCT a.source_key) AS source_keys
            OPTIONAL MATCH (s:Entity {{uuid: $survivor}})
            FOREACH (m IN CASE WHEN s IS NULL THEN [] ELSE moved END |
                MERGE (s)-[:HAS_ASSERTION]->(m))
            // a move makes this op's completed receipt untrue until the survivor is rebuilt
            WITH refused_keys, moved, source_keys
            // (an unscoped move takes rows of every silo, so it reopens every silo's receipt)
            OPTIONAL MATCH (rc:ScalarReconcile {{operation_id: $op, operation_kind: $operation_kind}})
            WHERE $namespace IS NULL OR rc.receipt_key = $receipt_key
            FOREACH (_ IN CASE WHEN rc IS NULL OR size(moved) = 0 THEN [] ELSE [1] END |
                SET rc.status = 'pending', rc.reopened_at = {self._instant_expression(None)})
            // scope head moves to EXACTLY the moved assertions' source_keys (the head identity)
            WITH refused_keys, moved, source_keys
            UNWIND (CASE WHEN size(source_keys)=0 THEN [null] ELSE source_keys END) AS sk
            OPTIONAL MATCH (h:TypedAssertionHead {{source_key: sk}})
            FOREACH (_ IN CASE WHEN h IS NULL THEN [] ELSE [1] END | SET h.subject_uuid = $survivor)
            RETURN size(moved) AS rebound, source_keys, refused_keys
            """,
            params={"absorbed": absorbed_uuid.strip(), "survivor": survivor_uuid.strip(),
                    "op": merge_op_id.strip(), "namespace": namespace,
                    "operation_kind": operation_kind,
                    "rebind_nonce": rebind_nonce,
                    "receipt_key": self._receipt_key(merge_op_id, operation_kind, namespace)},
        )
        if not rows:
            return {"rebound": 0, "source_keys": []}
        row = rows[0]
        if int(row.get("refused_keys", 0) or 0) > 0:
            raise AssertionRebindFenced
        return {"rebound": int(row.get("rebound", 0) or 0),
                "source_keys": [str(c) for c in (row.get("source_keys") or [])]}

    def rebind_split_assertions(
        self, *, original_uuid: str, new_uuid: str, split_op_id: str,
        source_keys: list[str], namespace: str | None = None,
    ) -> dict[str, Any]:
        """After an ENTITY_SPLIT, move its journaled source-keyed claims from the original entity
        onto the new entity N, only while N still exists as the node THIS split made
        (`split_by_op`). The original entity need not exist (it may have been merged away) and its
        claims still carry its uuid. Under the same all-or-nothing erasure fence as
        `rebind_assertions`: collect candidate fence keys, lock them in sorted order, require the N
        write lock and its split_by_op, re-MATCH the claims after the locks, refuse all-or-nothing,
        then journal the op's :AssertionRebind rows, move subject_uuid on claims and heads, replace
        the old owner HAS_ASSERTION edge with N's, re-arm counted rows and repeats on another
        subject, and reopen this op's ENTITY_SPLIT receipt when anything moved. Returns
        {rebound, source_keys}; blank ids raise, empty source_keys is a no-op with no query."""
        if not original_uuid.strip() or not new_uuid.strip():
            raise ValueError("rebind_split_assertions requires non-blank original and new uuids")
        if not split_op_id.strip():
            raise ValueError("rebind_split_assertions requires a split_op_id")
        keys = [str(k).strip() for k in (source_keys or []) if str(k).strip()]
        if not keys:
            return {"rebound": 0, "source_keys": []}
        ns_pred = self._CLAIM_IN_NAMESPACE if namespace is not None else ""
        ns_pred_again = ns_pred.replace("a0.", "a1.")
        now_expr = self._instant_expression(None)
        rebind_key = dialect_for(self._neo4j).join_text(["$op", "'::'", "a.assertion_id"])
        rows = self._execute(
            f"""
            MATCH (a0:TypedAssertion {{subject_uuid: $original}})
            WHERE a0.source_key IN $source_keys{ns_pred}
            WITH collect(DISTINCT {fence_key_cypher("a0")}) AS chosen_keys
            UNWIND chosen_keys AS lock_key
            WITH lock_key ORDER BY lock_key
            {fence_lock_cypher("lock_key", nonce_param="rebind_nonce", now_expression=now_expr)}
            WITH collect(f) AS locked_fences
            WHERE size(locked_fences) > 0
            // N must still carry THIS split's op id; no N => no row => nothing written
            MATCH (n:Entity {{uuid: $new, split_by_op: $op}})
            SET n._merge_lock = true
            REMOVE n._merge_lock
            WITH n, locked_fences
            WHERE n.split_by_op = $op
            // MATCH the claims AGAIN, after the fence and target locks
            OPTIONAL MATCH (a1:TypedAssertion {{subject_uuid: $original}})
            WHERE a1.source_key IN $source_keys{ns_pred_again}
            WITH n, collect(a1) AS fresh, collect(locked_fences) AS lock_sets
            WITH n, fresh, head(lock_sets) AS locked_fences
            WITH n, fresh,
                 [g IN locked_fences WHERE {fence_idle_cypher("g")} | g.namespace_key] AS open_keys,
                 size([g IN locked_fences WHERE NOT ({fence_idle_cypher("g")}) | g.namespace_key]) AS closed
            WITH n, fresh, closed + size([c IN fresh
                 WHERE NOT ({fence_key_cypher("c")}) IN open_keys | c.assertion_id]) AS refused_keys
            WITH n, refused_keys,
                 CASE WHEN refused_keys = 0 AND size(fresh) > 0 THEN fresh ELSE [null] END AS movable
            UNWIND movable AS a
            FOREACH (_ IN CASE WHEN a IS NULL THEN [] ELSE [1] END |
                MERGE (r:AssertionRebind {{rebind_key: {rebind_key}}})
                  ON CREATE SET r.merge_op_id = $op, r.assertion_id = a.assertion_id,
                                r.from_uuid = $original, r.to_uuid = $new,
                                r.source_key = a.source_key, r.namespace = a.namespace,
                                r.rebound_at = {now_expr}
                SET a.subject_uuid = $new, a.rebound_at = {now_expr})
            // counted occurrences are re-armed, not demoted; their recorded status stays as-is
            FOREACH (_ IN CASE WHEN a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER} AND a.count_status IS NOT NULL THEN [1] ELSE [] END |
                SET a.count_attempts = 0, a.count_decided_at = null, a.projection_pending = true)
            WITH n, refused_keys, collect(a) AS moved, collect(DISTINCT a.source_key) AS source_keys
            OPTIONAL MATCH (o:Entity {{uuid: $original}})
            WITH n, o, refused_keys, moved, source_keys
            // drop O's owner edge to each moved claim (O may be gone), then merge N's below.
            // Every body imports the WHOLE outer row and carries all of it through its own WITH:
            // FalkorDB 6 narrows a body below the row around the CALL and then drops the outer
            // variables. Nodes stay plain variables and the numbers the CALLs return live in ONE
            // list, `counts` (a node and a number in one list is refused by Neo4j).
            CALL {{
                WITH n, o, refused_keys, moved, source_keys
                UNWIND (CASE WHEN o IS NULL THEN [] ELSE moved END) AS m
                OPTIONAL MATCH (o)-[old:HAS_ASSERTION]->(m)
                FOREACH (_ IN CASE WHEN old IS NULL THEN [] ELSE [1] END | DELETE old)
                RETURN count(m) AS unlinked
            }}
            FOREACH (m IN moved | MERGE (n)-[:HAS_ASSERTION]->(m))
            WITH n, refused_keys, moved, source_keys, [unlinked] AS counts
            // claims on another subject demoted to repeat/same_event of a moved claim are re-armed
            CALL {{
                WITH n, refused_keys, moved, source_keys, counts
                UNWIND moved AS m
                MATCH (t:TypedAssertion {{count_target_id: m.assertion_id}})
                WHERE t.count_status IN ['repeat', 'same_event'] AND t.subject_uuid <> m.subject_uuid
                  AND coalesce(t.namespace, '') = coalesce(m.namespace, '')
                SET t.count_attempts = 0, t.count_decided_at = null, t.projection_pending = true
            }}
            WITH n, refused_keys, moved, source_keys, counts
            OPTIONAL MATCH (rc:ScalarReconcile {{operation_id: $op, operation_kind: 'ENTITY_SPLIT'}})
            WHERE $namespace IS NULL OR rc.receipt_key = $receipt_key
            FOREACH (_ IN CASE WHEN rc IS NULL OR size(moved) = 0 THEN [] ELSE [1] END |
                SET rc.status = 'pending', rc.reopened_at = {now_expr})
            WITH refused_keys, moved, source_keys
            UNWIND (CASE WHEN size(source_keys)=0 THEN [null] ELSE source_keys END) AS sk
            OPTIONAL MATCH (h:TypedAssertionHead {{source_key: sk}})
            FOREACH (_ IN CASE WHEN h IS NULL THEN [] ELSE [1] END | SET h.subject_uuid = $new)
            RETURN size(moved) AS rebound, source_keys, refused_keys
            """,
            params={"original": original_uuid.strip(), "new": new_uuid.strip(),
                    "op": split_op_id.strip(), "source_keys": keys, "namespace": namespace,
                    "rebind_nonce": uuidlib.uuid4().hex,
                    "receipt_key": self._receipt_key(split_op_id, "ENTITY_SPLIT", namespace)},
        )
        if not rows:
            return {"rebound": 0, "source_keys": []}
        row = rows[0]
        if int(row.get("refused_keys", 0) or 0) > 0:
            raise AssertionRebindFenced
        return {"rebound": int(row.get("rebound", 0) or 0),
                "source_keys": [str(c) for c in (row.get("source_keys") or [])]}

    def restore_rebound_assertions(
        self, *, merge_op_id: str, namespace: str | None = None
    ) -> dict[str, Any]:
        """Inverse of `rebind_assertions` for an unmerge, scoped to ONE merge op. Move exactly the
        assertions this op moved back to their recorded from_uuid, re-point HAS_ASSERTION, restrict
        head moves to those source_keys, and delete the op's :AssertionRebind records. `namespace`
        (C.4.4) further restricts to the rebind records of ONE silo (the record persists its
        namespace); None = all of the op's records (unchanged). Idempotent (a replay finds no records).
        A record whose claim no longer exists (erased) is deleted too and counts as nothing restored.
        Returns {restored, source_keys, from_uuids}.

        FENCE-CLOSED RULE: nothing moves and no record is deleted while ANY namespace of a matched
        record or of its claim is under an erase; the call raises ``AssertionRebindFenced``. It is
        ONE statement, in the shape of `rebind_assertions`: (1) collect the fence keys of the records
        and their claims; (2) lock them in sorted order; (3) MATCH records and claims AGAIN, after
        the locks; (4) write only if every locked fence is idle and every fresh key was locked. No
        record => nothing is locked (no fence node is created)."""
        if not merge_op_id.strip():
            raise ValueError("restore_rebound_assertions requires a merge_op_id")
        ns_pred = " AND r0.namespace = $namespace" if namespace is not None else ""
        ns_pred_again = ns_pred.replace("r0.", "r.")  # the same scope, for the match after the locks
        now_expr = self._instant_expression(None)
        rows = self._execute(
            f"""
            MATCH (r0:AssertionRebind {{merge_op_id: $op}})
            WHERE true{ns_pred}
            OPTIONAL MATCH (a0:TypedAssertion {{assertion_id: r0.assertion_id}})
            // an erased claim adds no key (a null node would read as the default silo)
            WITH collect(DISTINCT {fence_key_cypher("r0")}) AS record_keys,
                 collect(DISTINCT CASE WHEN a0 IS NULL THEN null ELSE {fence_key_cypher("a0")} END) AS claim_keys
            // lock every candidate fence in SORTED key order; no record => nothing is locked
            UNWIND record_keys + claim_keys AS lock_key
            WITH DISTINCT lock_key ORDER BY lock_key
            {fence_lock_cypher("lock_key", nonce_param="rebind_nonce", now_expression=now_expr)}
            WITH collect(f) AS locked_fences
            WHERE size(locked_fences) > 0
            // MATCH records and claims AGAIN, after the locks
            OPTIONAL MATCH (r:AssertionRebind {{merge_op_id: $op}})
            WHERE true{ns_pred_again}
            OPTIONAL MATCH (a1:TypedAssertion {{assertion_id: r.assertion_id}})
            WITH collect(DISTINCT r) AS records, collect(DISTINCT a1) AS claims,
                 collect(locked_fences) AS lock_sets
            WITH records, claims, head(lock_sets) AS locked_fences
            WITH records, claims,
                 [g IN locked_fences WHERE {fence_idle_cypher("g")} | g.namespace_key] AS open_keys,
                 size([g IN locked_fences WHERE NOT ({fence_idle_cypher("g")}) | g.namespace_key]) AS closed
            // a record or claim whose key was not locked is refused too (all-or-nothing)
            WITH records, claims, closed
                 + size([x IN records WHERE NOT ({fence_key_cypher("x")}) IN open_keys | x.assertion_id])
                 + size([c IN claims WHERE NOT ({fence_key_cypher("c")}) IN open_keys | c.assertion_id])
                 AS refused_keys
            // refused => both lists are empty: nothing is written and the refusal reaches the caller
            WITH refused_keys,
                 CASE WHEN refused_keys = 0 THEN records ELSE [] END AS records,
                 CASE WHEN refused_keys = 0 THEN claims ELSE [] END AS claims
            // the ungrouped aggregate yields one row even when there is no claim to move. Both
            // bodies import the WHOLE outer row and carry all of it through their own WITH: a
            // FalkorDB 6 body narrower than the row around the CALL drops the outer variables.
            CALL {{
                WITH refused_keys, records, claims
                UNWIND claims AS a
                WITH refused_keys, records, claims, a,
                     head([x IN records WHERE x.assertion_id = a.assertion_id]) AS r
                WITH refused_keys, records, claims, a, r,
                     r.from_uuid AS from_uuid, r.to_uuid AS to_uuid, r.source_key AS sk
                // unlink the current (to) owner's HAS_ASSERTION, move back to from_uuid, re-link it
                OPTIONAL MATCH (:Entity {{uuid: to_uuid}})-[rel:HAS_ASSERTION]->(a)
                DELETE rel
                SET a.subject_uuid = from_uuid
                // CF-265: re-arm the moved-back occurrence so it is decided again under its original subject
                FOREACH (_ IN CASE WHEN a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER} AND a.count_status IS NOT NULL THEN [1] ELSE [] END |
                    SET a.count_attempts = 0, a.count_decided_at = null, a.projection_pending = true)
                WITH refused_keys, records, claims, a, from_uuid, sk
                OPTIONAL MATCH (b:Entity {{uuid: from_uuid}})
                FOREACH (_ IN CASE WHEN b IS NULL THEN [] ELSE [1] END |
                    MERGE (b)-[:HAS_ASSERTION]->(a))
                // move the head for this exact source_key back to from_uuid
                WITH refused_keys, records, claims, a, from_uuid, sk
                OPTIONAL MATCH (h:TypedAssertionHead {{source_key: sk}})
                FOREACH (_ IN CASE WHEN h IS NULL THEN [] ELSE [1] END | SET h.subject_uuid = from_uuid)
                RETURN collect(DISTINCT a) AS moved, collect(DISTINCT sk) AS source_keys,
                       collect(DISTINCT from_uuid) AS from_uuids
            }}
            // CF-265: re-arm survivor rows demoted to repeats of a moved row (now another subject)
            CALL {{
                WITH refused_keys, records, claims, moved, source_keys, from_uuids
                UNWIND moved AS m
                MATCH (t:TypedAssertion {{count_target_id: m.assertion_id}})
                WHERE t.count_status IN ['repeat', 'same_event'] AND t.subject_uuid <> m.subject_uuid
                  AND coalesce(t.namespace, '') = coalesce(m.namespace, '')
                SET t.count_attempts = 0, t.count_decided_at = null, t.projection_pending = true
            }}
            // every checked record is consumed, including those whose claim was erased
            FOREACH (r IN records | DELETE r)
            RETURN size(moved) AS restored, source_keys, from_uuids, refused_keys
            """,
            params={"op": merge_op_id.strip(), "namespace": namespace,
                    "rebind_nonce": uuidlib.uuid4().hex},
        )
        if not rows:
            return {"restored": 0, "source_keys": [], "from_uuids": []}
        row = rows[0]
        if int(row.get("refused_keys", 0) or 0) > 0:
            raise AssertionRebindFenced
        return {"restored": int(row.get("restored", 0) or 0),
                "source_keys": [str(c) for c in (row.get("source_keys") or [])],
                "from_uuids": [str(u) for u in (row.get("from_uuids") or [])]}

    #: reconciliation is receipted per-DIRECTION so a forward merge (marked REVERSED after an
    #: unmerge) and its inverse each carry their OWN completion proof. The receipt is keyed by the
    #: operation's OWN id (the merge op_id for a merge; the unmerge op_id for an unmerge).
    RECONCILE_KINDS = ("ENTITY_MERGE", "ENTITY_UNMERGE", "ENTITY_SPLIT", "ENTITY_SPLIT_UNDO")

    def record_reconcile_receipt(
        self, *, operation_id: str, operation_kind: str, merge_op_id: str | None = None,
        namespace: str | None = None,
    ) -> None:
        """Write a :ScalarReconcile receipt marking scalar reconciliation COMPLETE for a lifecycle op
        IN ONE NAMESPACE. Written ONLY after ALL stages succeed, so a committed op WITHOUT a matching
        receipt is exactly a partial/failed reconciliation the repair pass must redo — even when rebind
        succeeded and only rebuild failed (no dead subject_uuid for the orphan scan), and even for a
        committed UNMERGE (whose forward merge is marked REVERSED, so a merge-only scan would miss it).

        NAMESPACE-KEYED (C.4.4): identity is (operation_id, operation_kind, namespace). One merge op can
        span two assertion silos and is repaired INDEPENDENTLY per silo (orphan repair replays it with
        each row's namespace), so a global receipt would let a tenant-A success certify a tenant-B
        failure and permanently mask tenant-B's missing View. `namespace=None` keys the receipt to the
        null silo, which is exactly the scope such a repair covered. Idempotent."""
        if not operation_id.strip() or operation_kind not in self.RECONCILE_KINDS:
            raise ValueError(f"record_reconcile_receipt needs operation_id + kind in {self.RECONCILE_KINDS}")
        self._execute(
            f"""
            MERGE (rc:ScalarReconcile {{receipt_key: $receipt_key}})
            ON CREATE SET rc.operation_id = $op, rc.operation_kind = $kind,
                          rc.namespace = $namespace, rc.merge_op_id = $merge_op,
                          rc.completed_at = {self._instant_expression(None)}, rc.status = 'complete'
            ON MATCH SET rc.operation_id = $op, rc.operation_kind = $kind,
                         rc.namespace = $namespace, rc.merge_op_id = $merge_op,
                         rc.status = 'complete', rc.completed_at = {self._instant_expression(None)}
            """,
            params={"receipt_key": self._receipt_key(operation_id, operation_kind, namespace),
                    "op": operation_id.strip(), "kind": operation_kind, "namespace": namespace,
                    "merge_op": (merge_op_id or "").strip() or None},
        )

    def record_reconcile_intent(
        self, *, operation_id: str, operation_kind: str, merge_op_id: str | None = None,
        namespace: str | None = None,
    ) -> None:
        """Write a PENDING :ScalarReconcile marker BEFORE a reconciliation consumes its own namespace
        evidence, so that evidence outlives a mid-operation crash.

        The unmerge path is the reason this exists. `restore_rebound_assertions` DELETES the forward
        op's :AssertionRebind records — the only durable carrier of the unmerge's namespace. If restore
        succeeds and the subsequent rebuild raises, no completion receipt is written, yet later
        namespace discovery finds no rebind records and would silently skip the receiptless unmerge
        FOREVER. The invariant: namespace evidence must not be consumable before the namespace-keyed
        receipt is complete.

        Shares receipt identity (receipt_key) with `record_reconcile_receipt`, so the completion write
        simply promotes this same node to status='complete'. ON MATCH is deliberately a NO-OP: a
        replay must never downgrade a complete receipt back to pending. Idempotent."""
        if not operation_id.strip() or operation_kind not in self.RECONCILE_KINDS:
            raise ValueError(f"record_reconcile_intent needs operation_id + kind in {self.RECONCILE_KINDS}")
        self._execute(
            f"""
            MERGE (rc:ScalarReconcile {{receipt_key: $receipt_key}})
            ON CREATE SET rc.operation_id = $op, rc.operation_kind = $kind,
                          rc.namespace = $namespace, rc.merge_op_id = $merge_op,
                          rc.started_at = {self._instant_expression(None)}, rc.status = 'pending'
            """,
            params={"receipt_key": self._receipt_key(operation_id, operation_kind, namespace),
                    "op": operation_id.strip(), "kind": operation_kind, "namespace": namespace,
                    "merge_op": (merge_op_id or "").strip() or None},
        )

    def _receipt_key(self, operation_id: str, operation_kind: str, namespace: str | None) -> str:
        """Stable per-(op, kind, namespace) receipt identity. The null namespace gets an explicit
        sentinel so it can never collide with a real silo literally named 'null'."""
        from menhir.infrastructure.falkor import FalkorLiteRepository, repair_key

        if isinstance(self._neo4j, FalkorLiteRepository):
            return repair_key(operation_id.strip(), operation_kind, namespace)
        ns = "\x00null" if namespace is None else namespace
        return f"{operation_id.strip()}\x1f{operation_kind}\x1f{ns}"

    def reconcile_complete(
        self, operation_id: str, *, operation_kind: str | None = None,
        namespace: str | None = None, any_namespace: bool = False,
    ) -> bool:
        """True if a COMPLETE :ScalarReconcile receipt exists for this operation. By default the check
        is NAMESPACE-SCOPED (C.4.4): a receipt for tenant-A does NOT mark tenant-B complete. Pass
        `any_namespace=True` for the legacy "any silo finished it" question (observability only —
        never to decide whether a silo's repair may be skipped)."""
        where = "WHERE rc.status = 'complete'"
        params: dict[str, Any] = {"op": operation_id.strip()}
        if operation_kind is not None:
            where += " AND rc.operation_kind = $kind"
            params["kind"] = operation_kind
        if not any_namespace:
            where += (" AND (rc.namespace = $namespace OR "
                      "(rc.namespace IS NULL AND $namespace IS NULL))")
            params["namespace"] = namespace
        rows = self._execute(
            f"MATCH (rc:ScalarReconcile {{operation_id: $op}}) {where} RETURN 1 AS ok LIMIT 1", params)
        return bool(rows)

    # ---- fresh-only activation gate (ScalarStateView Piece C.3, migration) --------------------
    #
    # The source_key identity contract (head keyed by source_key; assertion_key built from
    # source_key) has no in-place migration to or from any other version. Rather than silently
    # create the source_key uniqueness constraint over an incompatible store — mixing identity
    # spaces — activation REFUSES to run while any node's identity_version != IDENTITY_VERSION. Every
    # node is stamped identity_version = IDENTITY_VERSION at write time (ON CREATE only), so the gate
    # is EXACT-MATCH: unstamped (v1), older, AND newer (a rolled-back binary meeting v3 nodes) all
    # fail closed. The operator's remedies are an explicit migration or, for a development store,
    # `purge_scalar_state_nodes()`.

    def incompatible_identity_nodes_exist(self) -> dict[str, int]:
        """Count :TypedAssertionHead and :TypedAssertion nodes whose identity_version is INCOMPATIBLE
        with this binary (IS NULL or <> IDENTITY_VERSION — i.e. unstamped, older, OR newer). Returns
        {incompatible_heads, incompatible_assertions}. Zero of both means every node matches this
        binary's contract exactly and the store is safe to activate."""
        rows = self._execute(
            """
            CALL {
                MATCH (h:TypedAssertionHead)
                WHERE h.identity_version IS NULL OR h.identity_version <> $v
                RETURN count(h) AS incompatible_heads
            }
            // counts carries every number the CALLs return, so the row around the next CALL stays
            // as narrow as its body (see "Subquery width" in cypher_dialect.py).
            WITH [incompatible_heads] AS counts
            CALL {
                WITH counts
                MATCH (a:TypedAssertion)
                WHERE a.identity_version IS NULL OR a.identity_version <> $v
                RETURN count(a) AS incompatible_assertions
            }
            WITH counts + [incompatible_assertions] AS counts
            RETURN counts[0] AS incompatible_heads, counts[1] AS incompatible_assertions
            """,
            params={"v": IDENTITY_VERSION},
        )
        row = rows[0] if rows else {}
        return {
            "incompatible_heads": int(row.get("incompatible_heads", 0) or 0),
            "incompatible_assertions": int(row.get("incompatible_assertions", 0) or 0),
        }

    def assert_scalar_state_activatable(self) -> None:
        """Fail closed unless every scalar-state node matches this binary's identity contract
        EXACTLY. Raises `ScalarStateActivationError` if ANY head or assertion is unstamped, older, or
        newer, so a deploy (including a rollback onto newer-stamped data) can never silently
        establish the source_key identity space over mixed identities. C.4's activation MUST call
        this before enabling scalar state or creating its DDL."""
        counts = self.incompatible_identity_nodes_exist()
        if counts["incompatible_heads"] or counts["incompatible_assertions"]:
            raise ScalarStateActivationError(
                counts["incompatible_heads"], counts["incompatible_assertions"])

    def activate_scalar_state(self) -> dict[str, Any]:
        """Gate, then bring the scalar-state DDL online. Refuses (raising
        `ScalarStateActivationError`) if the store holds any identity-incompatible node (unstamped,
        older, or newer); otherwise runs the gated activation queries
        (`get_scalar_state_activation_queries`), which create the source_key identity constraints and
        drop the superseded v1 head-claim_key constraint. Idempotent on an exact-match store (every
        DDL is IF (NOT) EXISTS). Returns {queries_executed}."""
        self.assert_scalar_state_activatable()
        from menhir.infrastructure.falkor import FalkorLiteRepository
        if isinstance(self._neo4j, FalkorLiteRepository):
            from menhir.infrastructure.falkor_schema import activate_scalar_state
            return activate_scalar_state(self._neo4j)
        queries = get_scalar_state_activation_queries()
        created: list[str] = []
        for query in queries:
            execute_schema_statement(self._neo4j, query)
            name = schema_rule_name(query)
            if name:
                created.append(name)
        await_schema_online(self._neo4j, created)
        return {"queries_executed": len(queries)}

    def purge_scalar_state_nodes(self) -> dict[str, Any]:
        """DEVELOPMENT/operator escape hatch: hard-delete the ENTIRE scalar-state footprint — the
        event-log/lifecycle nodes (:TypedAssertion, :TypedAssertionHead, :AssertionRebind,
        :ScalarReconcile, :ScalarProjectionRepair), every materialized `kind='scalar_state'` View
        (:Entity, ALL versions, not
        only current) plus every `view_kind='scalar_history'` View, the `scalar:`-keyed
        :TypedReadMarker rows (so purged episodes refold; `event:` markers are left alone), AND the
        scheduling state (:ScalarConsolidationWatermark). Deleting the log
        without its Views would leave stale projections recallable after their supporting assertions
        are gone; deleting only current Views would leave orphaned historical versions; and leaving
        the watermarks behind would make a purged namespace look already-consolidated so the fresh
        store never backfills. Destructive and irreversible — the caller (an operator action, never an
        automatic startup path) is responsible for confirming it is safe to discard the durable
        assertion log, its projections, and its scheduling cursors. Returns per-label deleted counts."""
        rows = self._execute(
            """
            // Every body imports the row around it and every number a CALL returns is appended to
            // ONE list, so the row stays as narrow as the bodies (see "Subquery width" in
            // cypher_dialect.py); a wider outer row would let FalkorDB 6 narrow a body below it.
            CALL { MATCH (a:TypedAssertion) DETACH DELETE a RETURN count(a) AS assertions }
            WITH [assertions] AS counts
            CALL { WITH counts MATCH (h:TypedAssertionHead) DETACH DELETE h
                   RETURN count(h) AS heads }
            WITH counts + [heads] AS counts
            CALL { WITH counts MATCH (r:AssertionRebind) DETACH DELETE r
                   RETURN count(r) AS rebinds }
            WITH counts + [rebinds] AS counts
            CALL { WITH counts MATCH (rc:ScalarReconcile) DETACH DELETE rc
                   RETURN count(rc) AS receipts }
            WITH counts + [receipts] AS counts
            CALL { WITH counts MATCH (rr:ScalarProjectionRepair) DETACH DELETE rr
                   RETURN count(rr) AS projection_repairs }
            WITH counts + [projection_repairs] AS counts
            CALL { WITH counts MATCH (v:Entity {view_kind: 'scalar_state'}) DETACH DELETE v
                   RETURN count(v) AS views }
            WITH counts + [views] AS counts
            CALL { WITH counts MATCH (hv:Entity {view_kind: 'scalar_history'}) DETACH DELETE hv
                   RETURN count(hv) AS history_views }
            WITH counts + [history_views] AS counts
            CALL { WITH counts MATCH (rm:TypedReadMarker) WHERE rm.marker_key STARTS WITH 'scalar:'
                   DETACH DELETE rm RETURN count(rm) AS read_markers }
            WITH counts + [read_markers] AS counts
            CALL { WITH counts MATCH (w:ScalarConsolidationWatermark) DETACH DELETE w
                   RETURN count(w) AS scalar_marks }
            WITH counts + [scalar_marks] AS counts
            CALL { WITH counts MATCH (cw:CountingConsolidationWatermark) DETACH DELETE cw
                   RETURN count(cw) AS counting_marks }
            WITH counts + [counting_marks] AS counts
            WITH counts[0] AS assertions, counts[1] AS heads, counts[2] AS rebinds,
                 counts[3] AS receipts, counts[4] AS projection_repairs,
                 counts[5] AS views, counts[6] AS history_views, counts[7] AS read_markers,
                 counts[8] AS scalar_marks, counts[9] AS counting_marks
            RETURN assertions, heads, rebinds, receipts, projection_repairs,
                   views + history_views AS views, read_markers,
                   scalar_marks + counting_marks AS watermarks
            """,
        )
        row = rows[0] if rows else {}
        return {
            "assertions": int(row.get("assertions", 0) or 0),
            "heads": int(row.get("heads", 0) or 0),
            "rebinds": int(row.get("rebinds", 0) or 0),
            "receipts": int(row.get("receipts", 0) or 0),
            "projection_repairs": int(row.get("projection_repairs", 0) or 0),
            "views": int(row.get("views", 0) or 0),
            "read_markers": int(row.get("read_markers", 0) or 0),
            "watermarks": int(row.get("watermarks", 0) or 0),
        }
