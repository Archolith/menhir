"""Erased-key records, written before an erase deletes (ADR 0028 decision 2).

One ``ErasedRetryKey`` node per retry key the erase removes: an episode ingest key, a turn key,
or the composite key of a candidate memory node (normalized namespace, source, cluster id). The
record has no ``namespace``, ``group_id`` or ``uuid``, so no namespace erase, reset or export
selects it, and it holds no memory text and no stored key. Called through
``ErasureFenceRepository``.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.erased_keys import (
    CANDIDATE_KEY,
    INGEST_KEY,
    TURN_KEY,
    candidate_stored_key,
    erased_record_key,
)
from menhir.domain.namespace import (
    normalize_namespace,
    silo_key_cypher,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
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

def _return_cypher(dialect: CypherDialect) -> str:
    """The identity columns of one selected node, rendered for the engine that runs the select."""
    return (
        f"{identity_cypher('n', dialect=dialect)} AS identity, "
        f"{silo_key_cypher('n')} AS silo_key, null AS op"
    )


#: Columns a candidate record is built from: the cluster id and the source its key starts with.
_CANDIDATE_COLUMNS = (
    "n.candidate_cluster_id AS cluster_id, coalesce(n.candidate_source, n.source) AS source"
)


def _candidate_namespace_select(dialect: CypherDialect) -> str:
    """Candidate members of the namespace erase, paged by uuid: the key is composite, so one
    record per node is built in Python. Only the group_id term of the predicate can match an
    ``:Entity``."""
    return (
        f"MATCH (n:Entity) WHERE ({_NAMESPACE_ERASE_START}) AND n.candidate_cluster_id IS NOT NULL "
        f"AND toString(n.uuid) > $after RETURN n.uuid AS cursor, {_CANDIDATE_COLUMNS}, "
        f"{_return_cypher(dialect)} ORDER BY cursor LIMIT $limit"
    )


def _candidate_memory_select(dialect: CypherDialect) -> str:
    """Candidate targets of a memory erase."""
    return (
        "MATCH (n:Entity) WHERE n.uuid IN $uuids AND n.candidate_cluster_id IS NOT NULL "
        f"RETURN {_CANDIDATE_COLUMNS}, {_return_cypher(dialect)}"
    )

#: (label, key property, memory-delete id property, key type)
_KEYED = (
    ("Episodic", "ingest_key", "uuid", INGEST_KEY),
    ("TurnEvidence", "turn_key", "turn_id", TURN_KEY),
)

_MERGE = (
    f"UNWIND $rows AS row MERGE (k:{ERASED_RETRY_KEY_LABEL} {{record_key: row.record_key}}) "
    "ON CREATE SET k.key_type = row.key_type, k.namespace_key = row.namespace_key, "
    "k.op_id = $op_id"
)


def _record(key_type: str, stored_key: str, namespace_key: str) -> dict[str, str]:
    return {
        "record_key": erased_record_key(key_type, stored_key),
        "key_type": key_type,
        "namespace_key": namespace_key,
    }


def _stored_key(key_type: str, row: dict[str, Any]) -> str | None:
    """The key text of one selected node, or None when it cannot be keyed (no source)."""
    if key_type != CANDIDATE_KEY:
        return row["key"]
    source = row["source"]
    if source is None:
        return None
    return candidate_stored_key(row["silo_key"], source, row["cluster_id"])


def _write_rows(
    found: list[tuple[str, dict[str, Any]]], namespace_key: str | None = None
) -> list[dict[str, str]]:
    """The records of the selected nodes, leaving out a node that cannot be keyed.

    A candidate with no source is left out here only: it was selected, checked and counted.
    ``namespace_key`` stamps every record; None stamps each node's own silo key.
    """
    rows: list[dict[str, str]] = []
    for key_type, row in found:
        stored = _stored_key(key_type, row)
        if stored is None:
            continue
        stamped = row["silo_key"] if namespace_key is None else namespace_key
        rows.append(_record(key_type, stored, stamped))
    return rows


def _record_candidate_namespace_keys(
    store: FenceStore, attempt: ErasureAttempt, group_id: str, namespace_key: str
) -> int:
    """Record the candidates the namespace erase removes, paged by uuid.

    A candidate's key is composite, so one checked page writes one record per node. A page of
    rows with no source writes nothing, but still counts toward the page size and moves the
    cursor on, or that page would end the paging early.
    """
    scope = {"group_id": group_id, "namespace_key": namespace_key}
    dialect = dialect_for(store)
    total = 0
    after = ""
    while True:

        def work(tx: FenceExecutor, after: str = after) -> tuple[int, str]:
            rows = tx.execute(
                _candidate_namespace_select(dialect),
                params={**scope, "after": after, "limit": BATCH_SIZE},
            )
            if not rows:
                return 0, after
            if attempt.members is not None:
                check_rows(attempt.members, rows, [], attempt.op_id)
            records = _write_rows([(CANDIDATE_KEY, row) for row in rows], namespace_key)
            if records:
                tx.execute(_MERGE, params={"rows": records, "op_id": attempt.op_id})
            return len(rows), str(rows[-1]["cursor"])

        count, after = run_checked(
            store, attempt, work, extra_keys=[namespace_key], require_listed=True
        )
        total += count
        if count < BATCH_SIZE:
            break
    return total


def record_namespace_keys(
    store: FenceStore, attempt: ErasureAttempt, group_id: str, namespace: str | None
) -> int:
    """Record every retry key the namespace delete and the turn purge would remove.

    Keyset pages, each selected, held to ``attempt.members`` and merged in one checked write.
    Candidates with a cluster id are recorded too, whatever their scope. Returns the number of
    keyed nodes seen.
    """
    logical_namespace = str(namespace or group_id).strip()
    namespace_key = normalize_namespace(logical_namespace)
    params: dict[str, Any] = {"group_id": group_id, "namespace_key": namespace_key}
    dialect = dialect_for(store)
    total = _record_candidate_namespace_keys(store, attempt, group_id, namespace_key)
    for label, key_property, _, key_type in _KEYED:
        scope = _NAMESPACE_ERASE_START
        # The turn purge is a second delete with its own scope. A blank logical namespace skips
        # it, and its unbound parameter would match every turn.
        if label == "TurnEvidence" and logical_namespace:
            scope = f"{scope}\n               OR {tenant_scope_cypher('n')}"
            params.update(tenant_scope_params(logical_namespace))
        select = (
            f"MATCH (n:{label}) WHERE ({scope}) AND toString(n.{key_property}) > $after "
            f"RETURN n.{key_property} AS key, {_return_cypher(dialect)} ORDER BY key LIMIT $limit"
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
                        "rows": [
                            _record(key_type, row["key"], namespace_key) for row in rows
                        ],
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
    caller's namespace. Candidates with a cluster id are recorded too, whatever their scope; a
    null-source row is checked but not recorded. Returns the number of keyed nodes seen.
    """
    scope = None if caller_namespace is None else normalize_namespace(caller_namespace)
    dialect = dialect_for(store)

    def work(tx: FenceExecutor) -> int:
        found = [
            (key_type, row)
            for label, key_property, id_property, key_type in _KEYED
            for row in tx.execute(
                f"MATCH (n:{label}) WHERE n.{id_property} IN $uuids "
                f"AND n.{key_property} IS NOT NULL RETURN n.{key_property} AS key, {_return_cypher(dialect)}",
                params={"uuids": uuids},
            )
        ]
        found += [
            (CANDIDATE_KEY, row)
            for row in tx.execute(_candidate_memory_select(dialect), params={"uuids": uuids})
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
        records = _write_rows(found)
        if records:
            tx.execute(_MERGE, params={"rows": records, "op_id": attempt.op_id})
        return len(found)

    return run_checked(store, attempt, work)
