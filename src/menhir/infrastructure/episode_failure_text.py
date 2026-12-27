"""The error text a failed message keeps in the graph, and clearing it when a memory is erased (#895).

A failed message stores its error in ``processing_error``. The model may have been shown other
messages of the namespace, so that text can quote a memory erased later. Two writers meet here:

* an erase, after it raised the namespace's epoch, rewrites the errors already stored;
* a worker that fails later compares the epoch it read before loading any text, under the message's
  node lock, and stores only the reduced text when the epoch has moved.

``services.enrichment_failures.content_free_failure_text`` makes the reduced text.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from menhir.infrastructure.cypher import EPISODE_NOT_ERASED, Cypher
from menhir.infrastructure.erasure_fence_cypher import FENCE_LABEL, fence_key_cypher
from menhir.infrastructure.erasure_receipts import Store

_BATCH = 500
_LOCK = "SET n.fence_lock = true REMOVE n.fence_lock"


@dataclass(frozen=True)
class FailureTextGuard:
    """What a worker needs to store its error in full only if nothing was erased since it began."""

    reduced: str
    namespace_key: str | None = None
    epoch: int | None = None


def guard_error_text(query: Cypher) -> Cypher:
    """Lock ``n``, then read its namespace's epoch into ``text_epoch``.

    Required because the erase can commit while this write waits for the lock; an epoch read before
    the lock would then be stale.
    """
    return (
        query.raw(_LOCK)
        .with_clause(f"n, coalesce($text_namespace_key, {fence_key_cypher('n')}) AS text_key")
        .optional_match(f"(text_fence:{FENCE_LABEL} {{namespace_key: text_key}})")
        .with_clause("n, max(coalesce(text_fence.erasure_epoch, 0)) AS text_epoch")
    )


GUARDED_ERROR_CYPHER = (
    "CASE WHEN text_epoch = coalesce($text_read_epoch, 0) THEN $error ELSE $reduced_error END"
)


def guard_params(guard: FailureTextGuard) -> dict[str, Any]:
    return {
        "text_namespace_key": guard.namespace_key,
        "text_read_epoch": guard.epoch,
        "reduced_error": guard.reduced,
    }


#: ENRICHING messages are included because a failure still being written is not visible yet.
_CANDIDATES_CYPHER = (
    "MATCH (n:Episodic) WHERE (n.processing_error IS NOT NULL OR n.processing_state = 'ENRICHING') "
    f"AND {fence_key_cypher('n')} IN $keys AND {EPISODE_NOT_ERASED} "
    "RETURN n.uuid AS uuid ORDER BY uuid"
)

#: The lock waits for a failure write in flight; the error is read only after it.
_LOCKED_ERRORS_CYPHER = (
    f"UNWIND $uuids AS u MATCH (n:Episodic {{uuid: u}}) {_LOCK} "
    "WITH n WHERE n.processing_error IS NOT NULL "
    "RETURN n.uuid AS uuid, n.processing_error AS error"
)

#: This version's writers already reduced an error that changed since; an older one's stays raw.
_REPLACE_ERRORS_CYPHER = (
    f"UNWIND $changes AS c MATCH (n:Episodic {{uuid: c.uuid}}) {_LOCK} "
    "WITH n, c WHERE n.processing_error = c.old SET n.processing_error = c.new "
    "RETURN count(n) AS updated"
)


def clear_error_text(store: Store, keys: Iterable[str], reduce: Callable[[str], str]) -> int:
    """Reduce every message error stored in the namespaces *keys*; return how many changed.

    Call it after the namespaces' epochs were raised. Repeating it changes nothing.
    """
    found = store.execute(_CANDIDATES_CYPHER, params={"keys": sorted(keys)})
    uuids = [str(row["uuid"]) for row in found if row.get("uuid")]
    updated = 0
    for start in range(0, len(uuids), _BATCH):
        rows = store.execute(
            _LOCKED_ERRORS_CYPHER, params={"uuids": uuids[start : start + _BATCH]}
        )
        changes = [
            {"uuid": row["uuid"], "old": row["error"], "new": new}
            for row in rows
            if (new := reduce(str(row["error"]))) != row["error"]
        ]
        if changes:
            result = list(store.execute(_REPLACE_ERRORS_CYPHER, params={"changes": changes}))
            updated += int(result[0]["updated"]) if result else 0
    return updated


__all__ = [
    "GUARDED_ERROR_CYPHER",
    "FailureTextGuard",
    "clear_error_text",
    "guard_error_text",
    "guard_params",
]
