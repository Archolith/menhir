"""Cypher fragments for erasing every version of a typed claim and blocking source re-reads.

Part of the single-memory erasure cascade. Kept out of ``memory_queries_erasure`` (already
large) and free of any ``falkor_backend`` import, which would close an import cycle.
"""

from __future__ import annotations

from menhir.infrastructure.erasure_fence_cypher import fence_key_cypher


def erased_assertion_set_block(condition: str) -> str:
    """Cypher computing ``erased_assertions`` and ``claim_assertions`` once, after ``fences``.

    ``condition`` is written over the variable ``matched_assertion``. ``erased_assertions`` is
    every matched assertion plus the sibling versions eligible for deletion; ``claim_assertions``
    is only the direct matches and those siblings (empty for an episode erase), which drive slot
    reads, source blocking and the sibling receipt ids.
    """
    # FalkorDB rejects a pattern comprehension inside a WHERE, so ``condition`` is evaluated as a
    # projection here; ``collect`` ignores the nulls of unmatched and non-matching rows.
    return f"""OPTIONAL MATCH (matched_assertion:TypedAssertion)
            WITH fences,
                 collect(DISTINCT CASE WHEN ({condition})
                                      THEN matched_assertion ELSE null END) AS matched_raw
            WITH fences, [a IN matched_raw WHERE a IS NOT NULL] AS matched_assertions
            WITH fences, matched_assertions,
                 [m IN matched_assertions
                  WHERE m.assertion_id = $node_uuid OR m.subject_uuid = $node_uuid]
                     AS direct_assertions
            OPTIONAL MATCH (by_id_head:TypedAssertionHead)
                  -[:HAS_VERSION]->(by_id_assertion:TypedAssertion)
            WHERE by_id_assertion IN direct_assertions
              AND by_id_assertion.assertion_id = $node_uuid
            WITH fences, matched_assertions, direct_assertions,
                 collect(DISTINCT by_id_head) AS by_id_heads_raw
            WITH fences, matched_assertions, direct_assertions,
                 [h IN by_id_heads_raw WHERE h IS NOT NULL] AS by_id_heads
            OPTIONAL MATCH (conditional_head:TypedAssertionHead)
                  -[:HAS_VERSION]->(by_subject_assertion:TypedAssertion)
            WHERE by_subject_assertion IN direct_assertions
              AND by_subject_assertion.subject_uuid = $node_uuid
              AND (by_subject_assertion.assertion_id IS NULL
                   OR by_subject_assertion.assertion_id <> $node_uuid)
            WITH fences, matched_assertions, direct_assertions, by_id_heads,
                 collect(DISTINCT conditional_head) AS conditional_heads_raw
            WITH fences, matched_assertions, direct_assertions, by_id_heads,
                 [h IN conditional_heads_raw WHERE h IS NOT NULL] AS conditional_heads
            OPTIONAL MATCH (disqualified_head:TypedAssertionHead)
                  -[:CURRENT]->(disqualified_current:TypedAssertion)
            WHERE disqualified_head IN conditional_heads
              AND (disqualified_current.subject_uuid IS NULL
                   OR disqualified_current.subject_uuid <> $node_uuid)
            WITH fences, matched_assertions, direct_assertions, by_id_heads,
                 conditional_heads,
                 collect(DISTINCT disqualified_head) AS disqualified_heads_raw
            WITH fences, matched_assertions, direct_assertions,
                 by_id_heads
                 + [h IN conditional_heads
                    WHERE NOT (h IN disqualified_heads_raw)] AS sibling_heads
            OPTIONAL MATCH (sibling_head:TypedAssertionHead)
                  -[:HAS_VERSION]->(sibling_assertion:TypedAssertion)
            WHERE sibling_head IN sibling_heads
              AND ({fence_key_cypher("sibling_assertion")}) = $namespace_key
            WITH fences, matched_assertions, direct_assertions,
                 collect(DISTINCT sibling_assertion) AS sibling_raw
            WITH fences, matched_assertions, direct_assertions,
                 [s IN sibling_raw
                  WHERE s IS NOT NULL AND NOT (s IN direct_assertions)]
                     AS sibling_assertions
            WITH fences, matched_assertions, sibling_assertions,
                 direct_assertions + sibling_assertions AS claim_assertions
            WITH fences, claim_assertions,
                 matched_assertions
                 + [s IN sibling_assertions WHERE NOT (s IN matched_assertions)]
                     AS erased_assertions
            """


def claim_reread_mark_block(carry: str, *, claim_list: str = "claim_assertions") -> str:
    """Cypher marking the source messages of ``claim_list`` never to be read again.

    ``claim_list`` holds the direct matches and their siblings, so the sources of an episode
    erase are never marked. Every resolved one-hop turn or episode in ``$namespace_key`` that is
    not in ``$erased_uuids`` gets ``claim_reread_blocked = true`` and
    ``claim_reread_blocked_op = $receipt_op``. Binds ``reread_blocked_sources`` to the distinct
    source ``episode_uuid`` values that resolved to a marked node.
    """
    c = f"{carry}, " if carry else ""
    return f"""WITH {c}[c_claim IN {claim_list}
                                WHERE c_claim IS NOT NULL
                                  AND c_claim.episode_uuid IS NOT NULL
                                | c_claim.episode_uuid] AS reread_source_ids
            // '' keeps the lookups indexed and safe when no claim names a source.
            WITH {c}reread_source_ids,
                 CASE WHEN size(reread_source_ids) = 0 THEN [''] ELSE reread_source_ids
                 END AS reread_lookup_ids
            OPTIONAL MATCH (reread_direct_turn:TurnEvidence)
            WHERE reread_direct_turn.turn_id IN reread_lookup_ids
            WITH {c}reread_source_ids, reread_lookup_ids,
                 collect(DISTINCT reread_direct_turn) AS reread_direct_turns_raw
            OPTIONAL MATCH (reread_direct_episode:Episodic)
            WHERE reread_direct_episode.uuid IN reread_lookup_ids
            WITH {c}reread_source_ids, reread_lookup_ids,
                 [t IN reread_direct_turns_raw WHERE t IS NOT NULL] AS reread_direct_turns,
                 collect(DISTINCT reread_direct_episode) AS reread_direct_episodes_raw
            OPTIONAL MATCH (reread_admitted_episode:Episodic)
                  -[:ADMITTED_ON]->(reread_admitted_turn:TurnEvidence)
            WHERE reread_admitted_episode.uuid IN reread_lookup_ids
            WITH {c}reread_source_ids, reread_lookup_ids, reread_direct_turns,
                 [e IN reread_direct_episodes_raw WHERE e IS NOT NULL]
                     AS reread_direct_episodes,
                 collect(DISTINCT reread_admitted_turn) AS reread_admitted_turns_raw
            OPTIONAL MATCH (reread_projection_episode:Episodic)
            WHERE reread_projection_episode.uuid IN reread_lookup_ids
              AND reread_projection_episode.evidence_projection_of IS NOT NULL
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 [t IN reread_admitted_turns_raw WHERE t IS NOT NULL]
                     AS reread_admitted_turns,
                 collect(DISTINCT reread_projection_episode)
                     AS reread_projection_episodes_raw
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns,
                 [e IN reread_projection_episodes_raw
                  WHERE e IS NOT NULL | e.evidence_projection_of]
                     AS reread_projection_ids_raw
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns,
                 CASE WHEN size(reread_projection_ids_raw) = 0
                      THEN [''] ELSE reread_projection_ids_raw
                 END AS reread_projection_turn_ids
            OPTIONAL MATCH (reread_projection_turn:TurnEvidence)
            WHERE reread_projection_turn.turn_id IN reread_projection_turn_ids
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns,
                 collect(DISTINCT reread_projection_turn)
                     AS reread_projection_turns_raw
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns,
                 [t IN reread_projection_turns_raw WHERE t IS NOT NULL]
                     AS reread_projection_turns
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns, reread_projection_turns,
                 [t IN (reread_direct_turns + reread_admitted_turns
                        + reread_projection_turns) | t.turn_id]
                     AS reread_turn_ids_raw
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns, reread_projection_turns,
                 CASE WHEN size(reread_turn_ids_raw) = 0
                      THEN [''] ELSE reread_turn_ids_raw
                 END AS reread_turn_ids
            OPTIONAL MATCH (reread_turn_episode:Episodic)
                  -[:ADMITTED_ON]->(reread_turn_episode_turn:TurnEvidence)
            WHERE reread_turn_episode_turn.turn_id IN reread_turn_ids
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns, reread_projection_turns, reread_turn_ids,
                 collect(DISTINCT reread_turn_episode) AS reread_turn_episodes_raw
            OPTIONAL MATCH (reread_turn_projection_episode:Episodic)
            WHERE reread_turn_projection_episode.evidence_projection_of IN reread_turn_ids
            WITH {c}reread_source_ids, reread_direct_turns, reread_direct_episodes,
                 reread_admitted_turns, reread_projection_turns,
                 [e IN reread_turn_episodes_raw WHERE e IS NOT NULL]
                     AS reread_turn_episodes,
                 collect(DISTINCT reread_turn_projection_episode)
                     AS reread_turn_projection_episodes_raw
            WITH {c}reread_source_ids,
                 [t IN (reread_direct_turns + reread_admitted_turns
                        + reread_projection_turns)
                  WHERE NOT (t.turn_id IN $erased_uuids)
                    AND ({fence_key_cypher("t")}) = $namespace_key]
                     AS reread_blocked_turns,
                 [e IN (reread_direct_episodes + reread_turn_episodes
                        + reread_turn_projection_episodes_raw)
                  WHERE e IS NOT NULL
                    AND NOT (e.uuid IN $erased_uuids)
                    AND ({fence_key_cypher("e")}) = $namespace_key]
                     AS reread_blocked_episodes
            UNWIND CASE WHEN size(reread_source_ids) = 0
                        THEN [null] ELSE reread_source_ids END AS reread_source_id
            WITH {c}reread_blocked_turns, reread_blocked_episodes,
                 collect(DISTINCT CASE
                     WHEN reread_source_id IS NOT NULL
                      AND (reread_source_id IN [t IN reread_blocked_turns | t.turn_id]
                           OR reread_source_id IN [e IN reread_blocked_episodes | e.uuid])
                     THEN reread_source_id ELSE null END) AS reread_blocked_raw
            WITH {c}reread_blocked_turns, reread_blocked_episodes,
                 [u IN reread_blocked_raw WHERE u IS NOT NULL] AS reread_blocked_sources
            FOREACH (reread_turn IN reread_blocked_turns |
                SET reread_turn.claim_reread_blocked = true,
                    reread_turn.claim_reread_blocked_op = $receipt_op)
            FOREACH (reread_episode IN reread_blocked_episodes |
                SET reread_episode.claim_reread_blocked = true,
                    reread_episode.claim_reread_blocked_op = $receipt_op)
            WITH {c}reread_blocked_sources
            """


def reread_blocked_sources_statement(*, scoped: bool) -> str:
    """Read back ``reread_blocked_sources`` for an erase receipt whose claim is already gone.

    The id is ``turn_id`` for a :TurnEvidence and ``uuid`` for a :Episodic. ``scoped`` limits the
    read to the caller's namespace fence.
    """
    def scope(var: str) -> str:
        return f" AND ({fence_key_cypher(var)}) = $namespace_key" if scoped else ""

    return f"""OPTIONAL MATCH (t:TurnEvidence)
            WHERE t.claim_reread_blocked_op = $receipt_op{scope("t")}
            WITH collect(DISTINCT t.turn_id) AS turn_ids
            OPTIONAL MATCH (e:Episodic)
            WHERE e.claim_reread_blocked_op = $receipt_op{scope("e")}
            WITH turn_ids, collect(DISTINCT e.uuid) AS episode_ids
            RETURN turn_ids + episode_ids AS reread_blocked_sources
            """


def claim_reread_blocked_gate(carry: str) -> str:
    """Cypher refusing to create a NEW claim from a source whose re-read is blocked.

    The source is the statement's grounding anchor, ``$episode_uuid``: a ``:TurnEvidence`` with
    ``turn_id = $episode_uuid`` or an ``:Episodic`` with ``uuid = $episode_uuid``. Either one
    carrying ``claim_reread_blocked = true`` leaves the statement's MERGEs nothing to write,
    UNLESS a ``:TypedAssertion`` with ``assertion_key = $assertion_key`` already exists — an
    idempotent re-write of the same claim stays allowed. FalkorDB has no existential subquery, so
    both lookups are ``OPTIONAL MATCH`` steps counted in a ``WITH``, with the
    ``claim_reread_blocked`` test in the OPTIONAL MATCH's WHERE; each step yields exactly one row
    when nothing matches. ``carry`` names the variables kept across the WITHs and must not be empty:
    a ``count()`` with no grouping key turns the zero rows of an earlier refusal back into one. The
    fragment goes before the first MERGE, after the fence lock, so it needs no lock of its own.
    """
    c = f"{carry}, "
    return (
        "OPTIONAL MATCH (_rb_turn:TurnEvidence)\n"
        "WHERE _rb_turn.turn_id = $episode_uuid\n"
        "  AND coalesce(_rb_turn.claim_reread_blocked, false) = true\n"
        f"WITH {c}count(_rb_turn) AS _rb_turn_cnt\n"
        "OPTIONAL MATCH (_rb_episode:Episodic)\n"
        "WHERE _rb_episode.uuid = $episode_uuid\n"
        "  AND coalesce(_rb_episode.claim_reread_blocked, false) = true\n"
        f"WITH {c}_rb_turn_cnt, count(_rb_episode) AS _rb_episode_cnt\n"
        "OPTIONAL MATCH (_rb_existing:TypedAssertion {assertion_key: $assertion_key})\n"
        f"WITH {c}_rb_turn_cnt, _rb_episode_cnt, count(_rb_existing) AS _rb_existing_cnt\n"
        f"WITH {c}_rb_turn_cnt + _rb_episode_cnt AS _rb_marked_cnt, _rb_existing_cnt\n"
        "WHERE _rb_marked_cnt = 0 OR _rb_existing_cnt > 0\n"
    )


def claim_reread_allowed_cypher(var: str) -> str:
    """Cypher predicate admitting ``var`` only while its re-read is not blocked.

    ``var`` is a ``:TurnEvidence`` or ``:Episodic`` binding. A message carrying
    ``claim_reread_blocked = true`` must never be read as the source of a claim again.
    """
    return f"NOT coalesce({var}.claim_reread_blocked, false)"


def claim_reread_blocked_turns_block(carry: str) -> str:
    """Cypher binding ``blocked_turns`` to the ids among ``$turn_ids`` marked never to be read.

    A :TurnEvidence with ``claim_reread_blocked = true`` keeps its surviving claims: no retirement
    may touch them. ``carry`` names the variables kept across the WITH and must not be empty, since
    a grouping key is what keeps the one row an ``OPTIONAL MATCH`` always yields. ``collect`` of
    the unmatched nulls is the empty list, so a statement with no marked turn is unaffected.
    """
    return (
        "OPTIONAL MATCH (bt:TurnEvidence)\n"
        "WHERE bt.turn_id IN $turn_ids AND bt.claim_reread_blocked = true\n"
        f"WITH {carry}, collect(bt.turn_id) AS blocked_turns\n"
    )


def claim_reread_blocked_turn_filter(var: str) -> str:
    """Cypher predicate excluding ``var``'s turn when that :TurnEvidence is re-read blocked.

    Needs ``blocked_turns`` from :func:`claim_reread_blocked_turns_block` in scope.
    """
    return f"NOT ({var}.episode_uuid IN blocked_turns)"
