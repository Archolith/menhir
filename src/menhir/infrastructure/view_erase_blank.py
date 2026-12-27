"""The shared keep-list fragment that blanks every erased View version (#901, ADR 0028 step 4).

An erase keeps a dependent View node and its identity, classification, provenance pointer and
lifecycle stamps, but the version must hold no text and no value. One keep-list drives the
write, so any property no list names -- including one an extension kind wrote -- is dropped.
``name``, ``summary`` and ``content`` stay as empty strings and the two current flags are
written explicit false, because readers coalesce ``view_current, qs_current, true``.
"""

from __future__ import annotations

#: Fields of ``view_models_core._SHARED_STAMPS`` kept on a blanked version.
SHARED_STAMP_PROPERTIES: tuple[str, ...] = (
    "type", "scope", "freshness", "user_flagged", "edge_count", "sharpness",
)

#: Identity, classification, provenance pointers and lifecycle stamps kept on a blanked version.
KEPT_VIEW_PROPERTIES: tuple[str, ...] = (
    "uuid", "group_id", "namespace",
    *SHARED_STAMP_PROPERTIES,
    "is_view", "is_quantstate", "view_kind", "view_class", "view_subtype", "view_audience",
    "view_subject_uuid", "view_fence_generation", "source", "source_confidence", "valid_at",
    "created_at", "last_accessed", "expired_at", "retired", "retired_reason", "supersedes",
    "superseded_by", "episode_uuids", "supporting_event_count", "turn_evidence_uuid",
)

#: Kinds whose ``view_key`` is identity only: namespace, entity uuid and slot hash, no text.
SCALAR_VIEW_KINDS: tuple[str, ...] = ("scalar_state", "scalar_history")

#: Text rewritten to an empty string rather than dropped.
EMPTIED_TEXT_PROPERTIES: tuple[str, ...] = ("name", "summary", "content")

#: Flags written explicit false on every blanked version.
FORCED_FALSE_PROPERTIES: tuple[str, ...] = ("view_current", "qs_current")

#: Properties every write path stores that a blanked version drops (never kept, never rewritten).
DROPPED_VIEW_PROPERTIES: frozenset[str] = frozenset({
    # shared write-core surface and provenance state
    "view_subject", "view_sig", "name_embedding", "view_name", "view_summary",
    "ss_view_key_current",
    # legacy/id mirrors a blanked version does not need
    "qs_key", "qs_subject", "qs_counter", "qs_value", "view_predicate", "view_domain",
    # value slots of every kind
    "view_value", "view_payload", "ss_value", "ss_display", "ss_attribute", "ss_scope",
    "ss_kind", "ss_unit", "sh_entry_count", "sh_payload_entry_count",
    "sh_omitted_entry_count", "sh_signature", "sh_op_counts", "sh_first_valid_at",
    "sh_last_valid_at", "requested_source", "effective_source", "reason",
    "admission_verdict_id",
})


def scalar_view_kind_predicate(expression: str) -> str:
    """Cypher test for the two scalar kinds: the only identities built without subject text."""
    kinds = ", ".join(f"'{kind}'" for kind in SCALAR_VIEW_KINDS)
    return f"{expression} IN [{kinds}]"


def view_anchored_on_erased_assertion(predicate: str, *, events: bool = False) -> str:
    """Cypher predicate for ``(v)`` carrying a provenance edge to an erased ``:TypedAssertion``.

    ``predicate`` is written over the variable ``anchor``; ``events`` also follows a timeline's
    edges to its ``:TypedEventAssertion`` entries. FalkorDB rejects a pattern comprehension inside
    ``WHERE``, so this always uses the ``any(...)`` projection shape, which both engines accept.
    """
    edges = "CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY" + ("|EVENT_HISTORY_ENTRY" if events else "")
    target = "anchor" if events else "anchor:TypedAssertion"
    return f"any(anchor IN [(v)-[:{edges}]->({target}) | anchor] WHERE {predicate})"


def erased_assertion_slot_reads(carry: str, claim_list: str = "claim_assertions") -> str:
    """Reads for ``view_on_erased_slot``: the erased claim's direct matches and their siblings.

    ``claim_list`` names the list of the direct matches and their siblings (an older version can
    sit in a different attribute/unit slot; an episode erase has none). Binds ``erased_slots``
    (those assertions, or empty) and ``slot_evidence`` (their evidence id in both forms a View can
    store: the turn, or the episode admitted on it). ``carry`` names the variables the statement
    carries along.

    Each later read filters on a collected list, never on a possibly-null optional variable
    itself: with an index on the looked-up property, FalkorDB fails the statement when that
    optional node is absent, which is every erase of a memory that is not an assertion.
    """
    return f"""WITH {carry}, {claim_list} AS erased_claims
                WITH {carry}, [slot IN erased_claims WHERE slot IS NOT NULL] AS erased_slots
                WITH {carry}, erased_slots,
                     [slot IN erased_slots WHERE slot.episode_uuid IS NOT NULL
                      | slot.episode_uuid] AS slot_ids
                OPTIONAL MATCH (slot_admitted:Episodic)-[:ADMITTED_ON]->(slot_turn:TurnEvidence)
                WHERE slot_admitted.uuid IN slot_ids
                WITH {carry}, erased_slots, slot_ids,
                     collect(DISTINCT slot_turn.turn_id) AS slot_turns
                OPTIONAL MATCH (slot_episode:Episodic)-[:ADMITTED_ON]->(slot_on:TurnEvidence)
                WHERE slot_on.turn_id IN slot_ids
                WITH {carry}, erased_slots, slot_ids, slot_turns,
                     collect(DISTINCT slot_episode.uuid) AS slot_episodes
                WITH {carry}, erased_slots,
                     slot_ids + slot_turns + slot_episodes AS slot_evidence"""


def view_on_erased_slot() -> str:
    """Cypher predicate for a scalar ``(v)`` of the erased assertion's slot that shares its evidence.

    A counted View draws no edge to an occurrence it only lists as uncertain, and a failed edge
    draw leaves none at all, so the edges alone do not find every View built from an assertion.
    """
    return (
        f"({scalar_view_kind_predicate('v.view_kind')} AND any(slot IN erased_slots WHERE "
        "v.view_subject_uuid = slot.subject_uuid AND v.ss_attribute = slot.attribute "
        "AND coalesce(v.ss_scope, '') = coalesce(slot.scope, '') "
        "AND v.ss_kind = slot.value_kind "
        "AND coalesce(v.ss_unit, '') = coalesce(slot.unit, '')) "
        "AND any(eid IN coalesce(v.episode_uuids, []) WHERE eid IN slot_evidence))"
    )


def blanked_property_names() -> frozenset[str]:
    """Every View property the blanking write keeps, empties or forces false."""
    return frozenset(KEPT_VIEW_PROPERTIES) | frozenset(EMPTIED_TEXT_PROPERTIES) | frozenset(
        FORCED_FALSE_PROPERTIES
    ) | frozenset(("view_key",))


def view_needs_erase_work(variable: str = "v") -> str:
    """A parenthesised Cypher test for a View version this erase still has to blank or retire.

    True when ``variable`` still names ``$node_uuid`` as evidence or turn, is still current, holds
    any property no name in ``$blanked_properties`` covers, still carries text in an emptied field,
    or keeps a subject-built ``view_key`` on a kind that is not scalar.
    """
    emptied = " OR ".join(
        f"coalesce({variable}.{name}, '') <> ''" for name in EMPTIED_TEXT_PROPERTIES
    )
    scalar_kind = scalar_view_kind_predicate(f"coalesce({variable}.view_kind, '')")
    return (
        f"($node_uuid IN coalesce({variable}.episode_uuids, []) "
        f"OR {variable}.turn_evidence_uuid = $node_uuid "
        f"OR (coalesce({variable}.view_current, {variable}.qs_current, true) "
        f"AND NOT coalesce({variable}.retired, false)) "
        f"OR any(k IN keys({variable}) WHERE NOT k IN $blanked_properties) "
        f"OR {emptied} "
        f"OR ({variable}.view_key IS NOT NULL AND NOT ({scalar_kind})))"
    )


def blank_view_text(variable: str = "v") -> str:
    """A ``SET`` replacing every property of ``variable`` with the keep-list.

    ``view_key`` survives only on the scalar kinds; every other kind's key is built from the
    subject text. Null values in the map set nothing (Neo4j drops them, FalkorDB sets nothing).
    """
    entries = [f"{name}: {variable}.{name}" for name in KEPT_VIEW_PROPERTIES]
    entries.append(
        f"view_key: CASE WHEN {scalar_view_kind_predicate(f'{variable}.view_kind')} "
        f"THEN {variable}.view_key ELSE null END"
    )
    entries.extend(f"{name}: false" for name in FORCED_FALSE_PROPERTIES)
    entries.extend(f"{name}: ''" for name in EMPTIED_TEXT_PROPERTIES)
    return f"SET {variable} = {{{', '.join(entries)}}}"
