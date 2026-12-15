"""Cypher writes with the same graph semantics in both engines."""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from menhir.infrastructure.erasure_fence_cypher import fence_idle_cypher, marker_native_match_cypher

if TYPE_CHECKING:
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
    execute: Callable[..., list[dict[str, Any]]], updates: list[dict[str, str]]
) -> int:
    """Update facts and provenance on RELATES_TO edges by uuid.

    Typed on ``:RELATES_TO`` so Neo4j uses the ``relation_uuid`` range index instead of a full
    ``AllRelationshipsScan`` per update row (#1244).
    """
    if not updates:
        return 0
    rows = execute(
        """
        UNWIND $updates AS update
        MATCH ()-[r:RELATES_TO]->()
        WHERE r.uuid = update.uuid
        SET r.fact = update.fact, r.fact_source = update.fact_source
        RETURN count(r) AS updated
        """,
        params={"updates": updates},
    )
    return int(rows[0].get("updated", 0)) if rows else 0


def write_turn_evidence(
    execute: Callable[..., list[dict[str, Any]]],
    *,
    now_expression: str,
    turn_id_expression: str,
    occurred_at_expression: str,
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Write one TurnEvidence node, refusing (zero rows) while an erase is in flight on the
    namespace fence or when an ErasureMarker exists for the turn already stored under this key.

    Not refused: a retry with the same turn_key AFTER an erase finished. The erased turn node is
    gone and erasing_ops is empty, so nothing is left to match; the turn is recreated. Closing that
    needs a turn_key tombstone recorded by the erase saga (not built yet)."""
    return execute(
        f"""
        MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
        ON CREATE SET f.generation = 0, f.created_at = {now_expression}
        SET f.lock_nonce = $operation_id, f.locked_at = {now_expression}
        WITH f
        WHERE {fence_idle_cypher("f")}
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
        """,
        params=params,
    )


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
