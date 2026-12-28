"""Find the Graphiti copies an earlier erase missed, and mark them for the twin sweep (#883).

An erased queue node links one copy. Copies written by earlier attempts have no link, and once the
linked copy is erased the queue node is gone too, so the search starts from the copy: Menhir names
it ``episode-<session>-<queue uuid>``, and that uuid must be proven erased.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from menhir.domain.episode_nodes import graphiti_episode_cypher, menhir_queue_episode_cypher
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence_cypher import ERASURE_MARKER_LABEL, fence_key_cypher
from menhir.infrastructure.graph_tx_types import GraphExecutor

_MARK_BATCH = 50


def _proven_copies_cypher(dialect: CypherDialect, *, only_listed: bool) -> str:
    """Bind ``e`` (the copy) and ``owner_id`` (the erased memory) for every proven copy.

    Proof is the erased queue node itself, or its erase marker once the node is gone. A marker is
    written when an erase starts, so it proves nothing while the node is still there.

    Without ``only_listed`` the live-namesake check is left out, so the rows are candidates only:
    names have no index, and one scan per candidate would hold up FalkorDB's writers.
    """
    cutoff = dialect.instant_parameter("cutoff")
    erased_at = dialect.range_operand("n['erased_at']")
    sealed_at = dialect.range_operand("m.sealed_at")
    listed = "e.uuid IN $uuids AND " if only_listed else ""
    namesakes = f"""
        // A caller can choose a name, so a live memory with the same one may own this copy.
        OPTIONAL MATCH (s:Episodic)
        WHERE s.name = e.name
          AND {menhir_queue_episode_cypher("s")}
          AND s['erased_at'] IS NULL
          AND coalesce(s.processing_substage, '') <> 'deleted_by_user'
        WITH e, owner_id, count(s) AS live_namesakes
        WHERE live_namesakes = 0
        """ if only_listed else ""
    return f"""
        MATCH (e:Episodic)
        WHERE {listed}{graphiti_episode_cypher("e")}
          AND e['erasure_leftover_of'] IS NULL
          AND e.name STARTS WITH 'episode-'
        WITH e, right(e.name, 36) AS owner_id
        WHERE e.name ENDS WITH ({dialect.join_text(["'-'", "owner_id"])}) AND e.uuid <> owner_id
        OPTIONAL MATCH (n:Episodic)
        WHERE n.uuid = owner_id
        WITH e, owner_id, n,
             (n IS NOT NULL
              AND (n['erased_at'] IS NOT NULL
                   OR coalesce(n.processing_substage, '') = 'deleted_by_user')
              AND (n['erased_at'] IS NULL OR {erased_at} < {cutoff})
              AND {fence_key_cypher("n")} = {fence_key_cypher("e")}) AS owner_erased
        WITH e, owner_id, count(n) AS owners,
             sum(CASE WHEN owner_erased THEN 1 ELSE 0 END) AS erased_owners
        WHERE owners = erased_owners
        OPTIONAL MATCH (m:{ERASURE_MARKER_LABEL})
        WHERE m.subject_uuid = owner_id
        WITH e, owner_id, owners,
             (m IS NOT NULL
              AND m.namespace_key = {fence_key_cypher("e")}
              AND {sealed_at} < {cutoff}) AS marker_proves
        WITH e, owner_id, owners, sum(CASE WHEN marker_proves THEN 1 ELSE 0 END) AS markers
        WHERE owners > 0 OR markers > 0
        OPTIONAL MATCH (q:Episodic)
        WHERE q.resolved_episode_uuid = e.uuid
        WITH e, owner_id, count(q) AS links
        WHERE links = 0
        {namesakes}"""


def mark_old_erasure_copies(repo: GraphExecutor, limit: int) -> int:
    """Mark up to ``limit`` unlinked copies whose name carries a proven-erased memory's uuid.

    The whole-graph search only reads, so it does not hold FalkorDB's write lock. Each write then
    repeats the whole proof for a small batch, because a copy can be linked in between. Batches go
    on past copies that fail it, so those never keep later ones waiting. The one-hour cutoff
    leaves a worker that is still writing time to finish its own cleanup.
    """
    dialect = dialect_for(repo)
    cutoff = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    found = repo.execute(
        _proven_copies_cypher(dialect, only_listed=False) + "RETURN e.uuid AS uuid ORDER BY uuid",
        params={"cutoff": cutoff},
    )
    uuids = [str(row["uuid"]) for row in found if row.get("uuid")]
    marked = 0
    while uuids and marked < int(limit):
        size = min(_MARK_BATCH, int(limit) - marked)
        batch, uuids = uuids[:size], uuids[size:]
        rows = repo.execute(
            _proven_copies_cypher(dialect, only_listed=True)
            + "SET e.erasure_leftover_of = owner_id RETURN count(e) AS c",
            params={"cutoff": cutoff, "uuids": batch},
        )
        marked += int(rows[0].get("c") or 0) if rows else 0
    return marked
