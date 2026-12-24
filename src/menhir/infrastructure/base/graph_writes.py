"""Cypher writes with the same graph semantics in both engines."""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from menhir.domain.erased_keys import TURN_KEY
from menhir.domain.erased_write import erased_write_refusal
from menhir.infrastructure.cypher import FACT_NOT_REDERIVE_PENDING
from menhir.infrastructure.erasure_fence_cypher import marker_native_match_cypher
from menhir.infrastructure.publish_fence import (
    NEW_TEXT,
    ClaimFence,
    CopyFenced,
    GateFence,
    execute_copy_fenced,
    run_fenced,
)

if TYPE_CHECKING:
    from menhir.infrastructure.erasure_fence_attempts import FenceExecutor, FenceStore
    from menhir.infrastructure.graph_backend import GraphBackend


# These are the instant fields in a captured replay seed. Fields such as content and turn text
# can look like an ISO timestamp without being a timestamp.
REPLAY_SEED_INSTANTS = frozenset({
    "queued_at", "reference_time", "content_embedding_at", "ingest_embedding_input_at",
})
REPLAY_TURN_INSTANTS = frozenset({"recorded_at", "occurred_at", "scalar_evaluated_at"})


def map_replay_instants(
    properties: Mapping[str, Any], fields: frozenset[str], convert: Callable[[Any], Any]
) -> dict[str, Any]:
    return {
        key: convert(value) if key in fields and value is not None else value
        for key, value in properties.items()
    }


def write_edge_facts(
    store: "FenceStore",
    updates: list[dict[str, str]],
    *,
    claim: ClaimFence | None = None,
    gate: GateFence | None = None,
) -> int:
    """Write facts the caller holds in memory. Returns the number of edges written.

    With ``claim`` the write shares one fenced step with the claim and epoch check, and raises
    ``FenceLost`` without writing when either moved. ``gate`` must have been read before the facts
    were. A fact an erase flagged ``rederive_pending`` is skipped: its text is rebuilt elsewhere.
    ``claim`` is None only for callers that predate publish protocol 2.
    """
    if not updates:
        return 0
    # Typed so the uuid index serves it (#1244): this runs while the namespace fence is held.
    query = f"""
        UNWIND $updates AS update
        MATCH ()-[r:RELATES_TO]->()
        WHERE r.uuid = update.uuid AND {FACT_NOT_REDERIVE_PENDING}
        SET r.fact = update.fact, r.fact_source = update.fact_source
        RETURN count(r) AS updated
        """
    params = {"updates": updates}
    if claim is None:
        rows = store.execute(query, params=params)
    else:
        (rows,) = run_fenced(store, claim, gate, [(query, params)])
    return int(rows[0].get("updated", 0)) if rows else 0


def write_turn_evidence(
    store: "FenceStore",
    *,
    now_expression: str,
    turn_id_expression: str,
    occurred_at_expression: str,
    params: dict[str, Any],
    stamp: Callable[[], dict[str, Any]] = dict,
) -> list[dict[str, Any]]:
    """Write one TurnEvidence node under the write admission (ADR 0028 decision 1).

    ``stamp`` returns the parameters that must be read while the fence lock is held.

    Refused with ``ErasedWriteRefusedError``, writing no turn, while an erase is listed on the
    namespace fence (retryable), and for good when an erase recorded ``params["turn_key"]`` (the
    stored key, also after that erase finished) or an ErasureMarker exists for the turn already
    stored under it."""
    # One statement: FalkorDB has no rollback. The fence MERGE stays because the FalkorDB
    # admission never creates the fence and evidence_generation is read from it.
    query = f"""
        MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
        ON CREATE SET f.generation = 0, f.created_at = {now_expression}
        SET f.lock_nonce = $operation_id, f.locked_at = {now_expression}
        WITH f
        OPTIONAL MATCH (t0:TurnEvidence {{turn_key: $turn_key}})
        WITH f, t0
        {marker_native_match_cypher("t0", "_em", id_prop="turn_id")}
        WITH f, _em WHERE _em IS NULL
        MERGE (t:TurnEvidence {{turn_key: $turn_key}})
        ON CREATE SET
            t.turn_id = {turn_id_expression},
            t.recorded_at = {now_expression},
            t.occurred_at = {occurred_at_expression},
            t.role = $role,
            t.declarant = $declarant,
            t.text = $text,
            t.session_id = $session_id,
            t.namespace = $namespace,
            t.source_kind = $source_kind,
            t.source_id = $source_id,
            t.source_client = $source_client,
            t.hook_version = $hook_version,
            t.cwd = $cwd,
            t.transcript_path = $transcript_path,
            t.triage_reason = $triage_reason,
            t.triage_version = $triage_version,
            t.prompt_length = $prompt_length,
            t.prompt_hash = $prompt_hash,
            t.prompt_id = $prompt_id,
            t.metadata = $metadata_json,
            t.evidence_finalized = true,
            t.evidence_generation = f.generation,
            t._created = true
        ON MATCH SET
            t._created = false,
            t.occurred_at = coalesce(
                t.occurred_at,
                {occurred_at_expression}
            ),
            t.evidence_finalized = true
        RETURN t.turn_id AS turn_id, coalesce(t._created, false) AS created,
               toString(t.recorded_at) AS recorded_at,
               toString(t.occurred_at) AS occurred_at
        """

    def work(tx: "FenceExecutor") -> list[dict[str, Any]]:
        # The clock is read under the lock: consolidation moves a (recorded_at, turn_id) cursor, so
        # a turn stamped before a wait could commit behind it and never be read.
        rows = tx.execute(query, {**params, **stamp()})
        if not rows:
            # The admission passed, so only the marker check can have filtered the row. It reads
            # the stored turn's id, which is only trustworthy under this lock.
            raise CopyFenced("source_marked")
        return rows

    try:
        return execute_copy_fenced(
            store,
            params["namespace_key"],
            NEW_TEXT,
            (),
            work,
            retry_keys=[(TURN_KEY, params["turn_key"])],
        )
    except CopyFenced as fenced:
        refusal = erased_write_refusal(fenced.reason)
        if refusal is None:
            raise
        raise refusal from None


def write_replay_loose_turns(
    execute: Callable[..., list[dict[str, Any]]], turns: list[dict[str, Any]]
) -> None:
    execute(
        "UNWIND $turns AS turn MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn",
        params={"turns": turns},
    )


def write_replay_verbatim_episodes(
    execute: Callable[..., list[dict[str, Any]]], batch: list[dict[str, Any]]
) -> None:
    execute(
        "UNWIND $rows AS row MERGE (n:Episodic {uuid: row.node.uuid}) SET n = row.node "
        "WITH n, row UNWIND row.turns AS turn "
        "MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn "
        "MERGE (n)-[:ADMITTED_ON]->(t)",
        params={"rows": batch},
    )


def carry_replay_evidence(
    target: "GraphBackend",
    loose: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    episode_properties: Callable[[dict[str, Any]], dict[str, Any]] = dict,
    turn_properties: Callable[[dict[str, Any]], dict[str, Any]] = dict,
) -> int:
    """Prepare the carry before writing, and copy skipped episodes only after their projection."""
    projection_ids = sorted({row["node"]["extraction_skipped_for"] for row in rows})
    ready = target.ready_replay_projections(projection_ids) if projection_ids else set()
    batch = [
        {
            "node": episode_properties(row["node"]),
            "turns": [turn_properties(turn) for turn in row["turns"] if turn.get("turn_id")],
        }
        for row in rows
        if row["node"]["extraction_skipped_for"] in ready
    ]
    turns = [turn_properties(turn) for turn in loose]

    if turns:
        target.write_replay_loose_turns(turns)
    if batch:
        target.write_replay_verbatim_episodes(batch)
    return len(batch) + len(turns)
