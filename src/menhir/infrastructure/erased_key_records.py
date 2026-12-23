"""Erased-key records, written before an erase deletes (ADR 0028 decision 2).

One ``ErasedRetryKey`` node per turn or episode retry key the erase removes. The node has no
``namespace``, ``group_id`` or ``uuid``, so no namespace erase, reset or export selects it, and it
holds no memory text and no stored key. Called through ``ErasureFenceRepository``.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.erased_keys import INGEST_KEY, TURN_KEY, erased_record_key
from menhir.domain.namespace import (
    normalize_namespace,
    silo_key_cypher,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    ErasureUnsealedTargetError,
    run_checked,
)
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor, FenceStore
from menhir.infrastructure.erasure_fence_cypher import ERASED_RETRY_KEY_LABEL
from menhir.infrastructure.namespace_erase_members import check_rows, identity_cypher
from menhir.infrastructure.namespace_erase_scope import _NAMESPACE_ERASE_START

#: Keys selected, checked and recorded per ``run_checked`` round of a namespace erase.
BATCH_SIZE = 1000

#: (label, key property, memory-delete id property, key type)
_KEYED = (
    ("Episodic", "ingest_key", "uuid", INGEST_KEY),
    ("TurnEvidence", "turn_key", "turn_id", TURN_KEY),
)

_RETURN = (
    f"{identity_cypher('n')} AS identity, {silo_key_cypher('n')} AS silo_key, null AS op"
)

_MERGE = (
    f"UNWIND $rows AS row MERGE (k:{ERASED_RETRY_KEY_LABEL} {{record_key: row.record_key}}) "
    "ON CREATE SET k.key_type = row.key_type, k.namespace_key = row.namespace_key, "
    "k.op_id = $op_id"
)


def _record(key_type: str, row: dict[str, Any], namespace_key: str) -> dict[str, str]:
    return {
        "record_key": erased_record_key(key_type, row["key"]),
        "key_type": key_type,
        "namespace_key": namespace_key,
    }


def record_namespace_keys(
    store: FenceStore, attempt: ErasureAttempt, group_id: str, namespace: str | None
) -> int:
    """Record every retry key the namespace delete and the turn purge would remove.

    Keyset pages, each selected, held to ``attempt.members`` and merged in one checked write.
    Returns the number of keyed nodes seen.
    """
    logical_namespace = str(namespace or group_id).strip()
    namespace_key = normalize_namespace(logical_namespace)
    params: dict[str, Any] = {"group_id": group_id, "namespace_key": namespace_key}
    total = 0
    for label, key_property, _, key_type in _KEYED:
        scope = _NAMESPACE_ERASE_START
        # The turn purge is a second delete with its own scope. A blank logical namespace skips
        # it, and its unbound parameter would match every turn.
        if label == "TurnEvidence" and logical_namespace:
            scope = f"{scope}\n               OR {tenant_scope_cypher('n')}"
            params.update(tenant_scope_params(logical_namespace))
        select = (
            f"MATCH (n:{label}) WHERE ({scope}) AND n.{key_property} > $after "
            f"RETURN n.{key_property} AS key, {_RETURN} ORDER BY key LIMIT $limit"
        )
        after = ""
        while True:

            def work(
                tx: FenceExecutor,
                select: str = select,
                after: str = after,
                key_type: str = key_type,
            ) -> tuple[int, str]:
                rows = tx.execute(
                    select, params={**params, "after": after, "limit": BATCH_SIZE}
                )
                if not rows:
                    return 0, after
                if attempt.members is not None:
                    check_rows(attempt.members, rows, [], attempt.op_id)
                tx.execute(
                    _MERGE,
                    params={
                        "rows": [_record(key_type, row, namespace_key) for row in rows],
                        "op_id": attempt.op_id,
                    },
                )
                return len(rows), rows[-1]["key"]

            count, after = run_checked(
                store, attempt, work, extra_keys=[namespace_key], require_listed=True
            )
            total += count
            if count < BATCH_SIZE:
                break
    return total


def record_memory_keys(
    store: FenceStore,
    attempt: ErasureAttempt,
    uuids: list[str],
    caller_namespace: str | None,
) -> int:
    """Record the retry keys of the nodes a memory delete of ``uuids`` would remove.

    Refuses, before writing, what the delete refuses: an unsealed target and a node outside the
    caller's namespace. Returns the number of keyed nodes seen.
    """
    scope = None if caller_namespace is None else normalize_namespace(caller_namespace)

    def work(tx: FenceExecutor) -> int:
        found = [
            (key_type, row)
            for label, key_property, id_property, key_type in _KEYED
            for row in tx.execute(
                f"MATCH (n:{label}) WHERE n.{id_property} IN $uuids "
                f"AND n.{key_property} IS NOT NULL RETURN n.{key_property} AS key, {_RETURN}",
                params={"uuids": uuids},
            )
        ]
        if not found:
            return 0
        if not attempt.sealed:
            raise ErasureUnsealedTargetError(
                "the target exists but this attempt sealed no fence to delete under"
            )
        if scope is not None and any(row["silo_key"] != scope for _, row in found):
            raise PermissionError(
                "erase target is outside the caller's namespace; refusing a cross-namespace cascade"
            )
        tx.execute(
            _MERGE,
            params={
                "rows": [_record(key_type, row, row["silo_key"]) for key_type, row in found],
                "op_id": attempt.op_id,
            },
        )
        return len(found)

    return run_checked(store, attempt, work)
