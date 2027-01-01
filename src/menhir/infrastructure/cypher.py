"""Lightweight Cypher query builder and shared field constants.

Eliminates duplication of RETURN-field lists and SET blocks across
repository modules without pulling in a full OGM.
"""

from __future__ import annotations

from menhir.domain.namespace import effective_memory_namespace_cypher
from menhir.domain.recall_visibility import memory_retired_cypher, view_live_provenance_cypher
from menhir.infrastructure.erasure_fence_cypher import marker_absent_cypher

__all__ = [
    "EPISODE_NOT_MARKED",
    "Cypher",
    "MEMORY_RETURN_FIELDS",
    "ENTITY_METADATA_FIELDS",
    "EPISODE_CLAIM_FIELDS",
    "EPISODE_PROCESSING_FIELDS",
    "EPISODE_RETRY_FIELDS",
    "FACT_TEMPORAL_FIELDS",
    "FACT_TEXT_PRESENT",
    "SHADOW_CANDIDATE_FACT_EDGE_FIELDS",
    "LLM_RESET_SET",
    "RETRY_STATE_RESET_SET",
    "build_reset_or_fail_query",
    "non_derived_view_cypher",
    "memory_timestamp_cypher",
    "memory_recency_cypher",
    "target_day_cypher",
    "target_date_passed_cypher",
]


def memory_timestamp_cypher(value: str) -> str:
    """Normalize a memory instant without throwing on malformed legacy properties.

    Native zoned/local datetimes and dates plus extended ISO calendar strings are supported.
    Legacy naive values mean UTC. Calendar validation precedes datetime(): regex alone admits
    impossible days such as February 30. Unsupported types/text return null, never today's date.
    ``value`` is an internal Cypher expression, not caller-supplied input. toStringOrNull() supports
    older Neo4j 5 releases and rejects arrays without throwing. Numeric UTC offsets are authoritative;
    a well-formed terminal native zone annotation is removed before parsing. No APOC is required.
    """
    raw = "_memory_ts"
    base = f"head(split({raw}, '['))"
    year = f"toInteger(substring({raw}, 0, 4))"
    month = f"toInteger(substring({raw}, 5, 2))"
    day = f"toInteger(substring({raw}, 8, 2))"
    days_in_month = (
        f"CASE WHEN {month} IN [4, 6, 9, 11] THEN 30 "
        f"WHEN {month} = 2 THEN CASE WHEN {year} % 400 = 0 "
        f"OR ({year} % 4 = 0 AND {year} % 100 <> 0) THEN 29 ELSE 28 END ELSE 31 END"
    )
    pattern = (
        "[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
        "([T ]([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,9})?"
        # Bracket suffixes are accepted only with an explicit, validated offset.
        "((Z|[+-]((0[0-9]|1[0-7]):[0-5][0-9]|18:00))"
        r"(\\[[A-Za-z0-9_+./-]+\\])?)?)?"
    )
    text = (
        f"CASE WHEN size({base}) = 10 THEN {base} + 'T00:00:00Z' "
        f"WHEN {base} =~ '.*(Z|[+-][0-9]{{2}}:[0-9]{{2}})' THEN replace({base}, ' ', 'T') "
        f"ELSE replace({base}, ' ', 'T') + 'Z' END"
    )
    return (
        f"head([{raw} IN [toStringOrNull({value})] | CASE WHEN {raw} =~ '{pattern}' "
        f"AND {year} >= 1 AND {day} <= ({days_in_month}) "
        f"THEN datetime({{datetime: datetime({text}), timezone: 'UTC'}}) ELSE null END])"
    )


def memory_recency_cypher(variable: str = "n", *, native: bool) -> str:
    """Use a valid access instant, then creation; unknown values remain null."""
    if native:
        return f"coalesce({variable}.last_accessed, {variable}.created_at)"
    return (
        f"coalesce({memory_timestamp_cypher(variable + '.last_accessed')}, "
        f"{memory_timestamp_cypher(variable + '.created_at')})"
    )


def target_day_cypher(variable: str = "n") -> str:
    """The day of a stored ``target_date`` as ``YYYY-MM-DD`` text, or null when it names no day.

    Writers refuse anything else, but a to-do's ``due_date`` used to be stored unchecked (#1979),
    so a reader can still meet "next friday", an ISO datetime or "20270105". Neo4j's ``date()``
    raises on text it cannot parse and fails the whole query, for every namespace. This never
    raises, and the same text runs on both engines. The days it returns sort as dates do. A
    well-formed but impossible day ("2027-02-30") is kept, because it still sorts where it was meant.
    """
    raw = f"toStringOrNull({variable}.target_date)"
    day = "_target_day"
    return (
        f"head([{day} IN [CASE WHEN size({raw}) = 8 "
        f"THEN left({raw}, 4) + '-' + substring({raw}, 4, 2) + '-' + substring({raw}, 6, 2) "
        f"ELSE left({raw}, 10) END] | CASE WHEN size({day}) = 10 "
        f"AND substring({day}, 4, 1) = '-' AND substring({day}, 7, 1) = '-' "
        # Digits are checked one by one: toInteger(' 9') may be 9, and a space sorts below "0".
        f"AND all(_target_at IN [0, 1, 2, 3, 5, 6, 8, 9] WHERE substring({day}, _target_at, 1) >= '0' "
        f"AND substring({day}, _target_at, 1) <= '9') AND left({day}, 4) >= '0001' "
        f"AND substring({day}, 5, 2) >= '01' AND substring({day}, 5, 2) <= '12' "
        f"AND substring({day}, 8, 2) >= '01' AND substring({day}, 8, 2) <= '31' "
        f"THEN {day} ELSE null END])"
    )


def target_date_passed_cypher(variable: str = "n", *, native: bool) -> str:
    """Whether the target day is over, in UTC. False when there is none.

    A stored text that names no day is over only once the reminder is completed: an open one must
    not be deleted on a guess, and a closed one must not outlive every other closed reminder.
    ``native`` (FalkorDB) reads today from the caller's ``$today`` parameter.
    """
    today = "$today" if native else "toString(date())"
    return (
        f"coalesce({target_day_cypher(variable)} < {today}, "
        f"{variable}.target_date IS NOT NULL AND coalesce({variable}.status, '') = 'completed')"
    )


class Cypher:
    """Declarative Cypher query builder.

    Methods collect clause data; ``build()`` assembles the final query,
    merging consecutive WHERE conditions into a single block, consecutive
    SET assignments into a single block, etc.

    Usage::

        query = (Cypher()
            .match("(n:Entity)")
            .where("n.scope = 'SESSION'")
            .where_if(session_id is not None, "n.session_id = $session_id")
            .return_fields(ENTITY_METADATA_FIELDS)
            .order_by("n.name")
            .limit()
            .build())
    """

    # Consecutive ops of these types are merged into one clause.
    _MERGEABLE = frozenset({
        "WHERE", "SET", "ON_CREATE_SET", "ON_MATCH_SET", "RETURN",
    })

    def __init__(self) -> None:
        self._ops: list[tuple[str, str | list[str]]] = []

    # -- Read clauses --

    def match(self, pattern: str) -> Cypher:
        self._ops.append(("MATCH", pattern))
        return self

    def optional_match(self, pattern: str) -> Cypher:
        self._ops.append(("OPTIONAL_MATCH", pattern))
        return self

    def where(self, *conditions: str) -> Cypher:
        if conditions:
            self._ops.append(("WHERE", list(conditions)))
        return self

    def where_if(self, condition: bool, clause: str) -> Cypher:
        """Add a WHERE condition only when *condition* is truthy."""
        if condition:
            self._ops.append(("WHERE", [clause]))
        return self

    def with_clause(self, expr: str) -> Cypher:
        self._ops.append(("WITH", expr))
        return self

    # -- Write clauses --

    def create(self, pattern: str) -> Cypher:
        self._ops.append(("CREATE", pattern))
        return self

    def merge(self, pattern: str) -> Cypher:
        self._ops.append(("MERGE", pattern))
        return self

    def on_create_set(self, fields: tuple[str, ...] | list[str] | str) -> Cypher:
        if isinstance(fields, str):
            self._ops.append(("ON_CREATE_SET", [fields]))
        else:
            self._ops.append(("ON_CREATE_SET", list(fields)))
        return self

    def on_match_set(self, fields: tuple[str, ...] | list[str] | str) -> Cypher:
        if isinstance(fields, str):
            self._ops.append(("ON_MATCH_SET", [fields]))
        else:
            self._ops.append(("ON_MATCH_SET", list(fields)))
        return self

    def set(self, fields: tuple[str, ...] | list[str] | str) -> Cypher:
        if isinstance(fields, str):
            self._ops.append(("SET", [fields]))
        else:
            self._ops.append(("SET", list(fields)))
        return self

    def delete(self, expr: str) -> Cypher:
        self._ops.append(("DELETE", expr))
        return self

    def detach_delete(self, expr: str) -> Cypher:
        self._ops.append(("DETACH_DELETE", expr))
        return self

    # -- Result clauses --

    def return_fields(self, fields: tuple[str, ...], *extra: str) -> Cypher:
        self._ops.append(("RETURN", list(fields) + list(extra)))
        return self

    def return_raw(self, expr: str) -> Cypher:
        self._ops.append(("RETURN", [expr]))
        return self

    def order_by(self, expr: str) -> Cypher:
        self._ops.append(("ORDER_BY", expr))
        return self

    def skip(self, param: str = "$skip") -> Cypher:
        self._ops.append(("SKIP", param))
        return self

    def limit(self, param: str = "$limit") -> Cypher:
        self._ops.append(("LIMIT", param))
        return self

    # -- Structural --

    def unwind(self, expr: str) -> Cypher:
        self._ops.append(("UNWIND", expr))
        return self

    def raw(self, cypher: str) -> Cypher:
        """Append raw Cypher for complex blocks (CASE, CALL, etc.)."""
        self._ops.append(("RAW", cypher))
        return self

    # -- Assembly --

    def build(self) -> str:
        """Assemble the final Cypher query string.

        Consecutive mergeable ops (WHERE, SET, ON CREATE/MATCH SET, RETURN)
        are combined into a single clause.
        """
        merged = self._merge_consecutive_ops()

        parts: list[str] = []
        for op_type, value in merged:
            rendered = self._render_op(op_type, value)
            if rendered is not None:
                parts.append(rendered)
        return "\n".join(parts)

    def _merge_consecutive_ops(self) -> list[tuple[str, str | list[str]]]:
        merged: list[tuple[str, str | list[str]]] = []
        for op_type, value in self._ops:
            if (merged
                    and merged[-1][0] == op_type
                    and op_type in self._MERGEABLE):
                prev = merged[-1][1]
                if not isinstance(prev, list) or not isinstance(value, list):
                    raise TypeError(f"Mergeable op {op_type!r} requires list values")
                merged[-1] = (op_type, prev + value)
            else:
                merged.append((op_type, value))
        return merged

    @staticmethod
    def _render_op(op_type: str, value: str | list[str]) -> str | None:
        if op_type == "MATCH":
            return f"MATCH {value}"
        if op_type == "OPTIONAL_MATCH":
            return f"OPTIONAL MATCH {value}"
        if op_type == "WHERE":
            if not isinstance(value, list):
                raise TypeError("WHERE clause requires a list of conditions")
            return ("WHERE " + "\n  AND ".join(value)) if value else None
        if op_type == "WITH":
            return f"WITH {value}"
        if op_type == "CREATE":
            return f"CREATE {value}"
        if op_type == "MERGE":
            return f"MERGE {value}"
        if op_type == "ON_CREATE_SET":
            if not isinstance(value, list):
                raise TypeError("ON_CREATE_SET clause requires a list of assignments")
            return ("ON CREATE SET " + ",\n    ".join(value)) if value else None
        if op_type == "ON_MATCH_SET":
            if not isinstance(value, list):
                raise TypeError("ON_MATCH_SET clause requires a list of assignments")
            return ("ON MATCH SET " + ",\n    ".join(value)) if value else None
        if op_type == "SET":
            if not isinstance(value, list):
                raise TypeError("SET clause requires a list of assignments")
            return ("SET " + ",\n    ".join(value)) if value else None
        if op_type == "DELETE":
            return f"DELETE {value}"
        if op_type == "DETACH_DELETE":
            return f"DETACH DELETE {value}"
        if op_type == "UNWIND":
            return f"UNWIND {value}"
        if op_type == "RETURN":
            if not isinstance(value, list):
                raise TypeError("RETURN clause requires a list of expressions")
            return ("RETURN " + ",\n       ".join(value)) if value else None
        if op_type == "ORDER_BY":
            return f"ORDER BY {value}"
        if op_type == "SKIP":
            return f"SKIP {value}"
        if op_type == "LIMIT":
            return f"LIMIT {value}"
        if op_type == "RAW":
            return str(value)
        return None


# ---------------------------------------------------------------------------
# Shared RETURN field sets
# ---------------------------------------------------------------------------

# Processing-detail fields shared by every view that reports episode/memory
# processing state (SSOT-11: MEMORY_RETURN_FIELDS used to omit
# processing_substage/processing_substage_started_at and the active LLM
# task/kind/model/endpoint fields that EPISODE_PROCESSING_FIELDS already had,
# so the two projections silently drifted). `processing_attempts` is
# deliberately excluded here -- MEMORY_RETURN_FIELDS returns it raw while
# EPISODE_PROCESSING_FIELDS coalesces it to an int default of 0; that's an
# existing, intentional per-view difference, not drift, so each tuple below
# still declares its own `processing_attempts` field.
_PROCESSING_DETAIL_FIELDS = (
    "n.processing_state AS processing_state",
    "n.processing_stage AS processing_stage",
    "n.processing_substage AS processing_substage",
    "n.processing_substage_started_at AS processing_substage_started_at",
    "n.processing_progress AS processing_progress",
    "n.processing_steps_total AS processing_steps_total",
    "n.processing_steps_completed AS processing_steps_completed",
    "n.processing_llm_tasks_attempt AS processing_llm_tasks_attempt",
    "n.processing_llm_tasks_total AS processing_llm_tasks_total",
    "n.processing_llm_last_task_at AS processing_llm_last_task_at",
    "n.processing_llm_active_task AS processing_llm_active_task",
    "n.processing_llm_active_kind AS processing_llm_active_kind",
    "n.processing_llm_active_model AS processing_llm_active_model",
    "n.processing_llm_active_endpoint AS processing_llm_active_endpoint",
    "n.queued_at AS queued_at",
    "n.reference_time AS reference_time",
    "n.processing_owner AS processing_owner",
    "n.processing_lease_expires_at AS processing_lease_expires_at",
    "n.processing_heartbeat_at AS processing_heartbeat_at",
    "n.processing_started_at AS processing_started_at",
    "n.processing_completed_at AS processing_completed_at",
    "n.processing_error AS processing_error",
)

# Full memory node fields — used by fetch_recent, fetch_flagged,
# fetch_by_scope, fetch_by_type, fetch_by_uuid.
MEMORY_RETURN_FIELDS = (
    "labels(n) AS labels",
    "n.uuid AS uuid",
    # Scalar Views keep their text in view_name/view_summary, out of the full-text index.
    "coalesce(n['view_name'], n.name) AS name",
    "n.type AS type",
    "n.scope AS scope",
    "CASE WHEN coalesce(n['rederive_pending'], false) THEN null ELSE n.content END AS content",
    "CASE WHEN coalesce(n['rederive_pending'], false) THEN null "
    "ELSE coalesce(n['view_summary'], n.summary) END AS summary",
    "n.status AS status",
    "n.artifact_status AS artifact_status",
    "n.superseded_by AS superseded_by",
    "n.source AS source",
    # The contributor list, not just the primary `source`. A merged node's `source` holds only the
    # LOWEST-tier contributor, so `project-scan` can be present in provenance while absent from that
    # single field -- and `structural_memory.infer_legacy_structure_role` reads these rows to decide
    # whether one is legacy structure. Without `sources` the Python boundary check disagrees with the
    # Cypher predicate that already reads the list, and a merged structure row surfaces in recall as
    # if it were a memory.
    "n.sources AS sources",
    "n.source_confidence AS source_confidence",
    "n.user_flagged AS user_flagged",
    "n.bootstrap_scope AS bootstrap_scope",
    "n.session_id AS session_id",
    "n.user_id AS user_id",
    "n.created_at AS created_at",
    "n.last_accessed AS last_accessed",
    "n.freshness AS freshness",
    *_PROCESSING_DETAIL_FIELDS,
    "n.processing_attempts AS processing_attempts",
    "n.resolved_episode_uuid AS resolved_episode_uuid",
    "n.enriched_nodes_touched AS enriched_nodes_touched",
    "n.enriched_edges_touched AS enriched_edges_touched",
)

# An erased in-flight queue node is kept as a content-less tombstone (FAILED/deleted_by_user) so
# its worker can compensate. No claim, retry or reset may ever requeue it. Over variable `n`.
EPISODE_NOT_ERASED = (
    "n['erased_at'] IS NULL AND coalesce(n.processing_substage, '') <> 'deleted_by_user'"
)

# G-q: no ErasureMarker exists for the queue node. Over variable `n`. Added next to
# EPISODE_NOT_ERASED (P4 does not replace it).
EPISODE_NOT_MARKED = marker_absent_cypher("n")


def non_derived_view_cypher(variable: str = "n") -> str:
    """Return a Cypher predicate that is true only for nodes that are NOT derived Views.

    Derived Views are stored as ``:Entity``: recallable Views carry ``is_view``/``view_kind``, and
    counter Views additionally ``is_quantstate``. The predicate is true when NONE of the three is
    present, i.e. the node is an ordinary, bindable, recallable memory -- the inverse of what a
    bind/merge/flag gate must exclude.

    Shared here rather than at each call site because the rule previously existed as five
    hand-written spellings across four modules (`episode_lifecycle`, `correlation_queries`,
    `verifier_repository`). Two of them tested only ``is_view`` and thereby admitted legacy
    counters (`is_view=false`, `is_quantstate=true`, `view_kind=null`), and one even inverted the
    form (`coalesce(x.is_view, false) = false`). One shared predicate means a gate that forgets
    ``is_quantstate`` or ``view_kind`` is the failure mode designed out.
    """
    return (
        f"NOT coalesce({variable}.is_view, false) "
        f"AND NOT coalesce({variable}.is_quantstate, false) "
        f"AND {variable}.view_kind IS NULL"
    )


def view_provenance_live_field(
    variable: str = "n", *, incoming_evidence: str | None = None, native: bool
) -> str:
    """One metadata field for both native and Neo4j provenance queries."""
    return (
        f"CASE WHEN NOT coalesce({variable}.is_view, false) THEN true "
        f"ELSE {view_live_provenance_cypher(variable, incoming_evidence=incoming_evidence, native=native)} "
        "END AS view_provenance_live"
    )


# Entity metadata for scoring/recall. Must stay below non_derived_view_cypher: building it calls
# memory_retired_cypher, which imports that helper from this (partially loaded) module.
ENTITY_METADATA_FIELDS = (
    "n.uuid AS uuid",
    "coalesce(n['view_name'], n.name) AS name",
    "n.scope AS scope",
    "n.type AS type",
    # Erasure fail-closed: a flagged entity (rederive_pending) is shown by name only until the
    # re-derive job rewrites its summary from the remaining sources.
    "CASE WHEN coalesce(n['rederive_pending'], false) THEN null ELSE n.content END AS content",
    "CASE WHEN coalesce(n['rederive_pending'], false) THEN null "
    "ELSE coalesce(n['view_summary'], n.summary) END AS summary",
    "coalesce(n['rederive_pending'], false) AS rederive_pending",
    "n.status AS status",
    "n.artifact_status AS artifact_status",
    "n.superseded_by AS superseded_by",
    # Read by derive_content_role (IntentOracle); stored as artifact_anchors.
    "n['artifact_type'] AS artifact_type",
    "n['artifact_anchors'] AS anchors",
    "n.last_accessed AS last_accessed",
    "n['needs_review'] AS needs_review",
    "n['review_reason'] AS review_reason",
    "toString(n['review_flagged_at']) AS review_flagged_at",
    "n.created_at AS created_at",
    "n.belief_commit AS belief_commit",
    "n.edge_count AS edge_count",
    "n.sharpness AS sharpness",
    "n.freshness AS freshness",
    # Legacy raw-capture copies of failed episodes are not recalled (#662); the episode is.
    "coalesce(n['raw_capture'], false) AS raw_capture",
    "n.user_flagged AS user_flagged",
    "n.bootstrap_scope AS bootstrap_scope",
    # SESSION visibility is caller-relative. The recall boundary needs this owner stamp
    # alongside scope so it can reject otherwise relevant nodes from another session.
    "n.session_id AS session_id",
    "coalesce(toInteger(n.rehydration_count), 0) AS rehydration_count",
    "n.conflict_group_id AS conflict_group_id",
    "n.conflict_status AS conflict_status",
    f"{target_date_passed_cypher('n', native=False)} AS target_date_passed",
    f"{effective_memory_namespace_cypher('n')} AS namespace",
    # View(kind) supersession: view_current is false only on superseded View versions; unset on
    # every normal memory. Recall uses it to keep stale Views from competing with current state.
    "n.view_current AS view_current",
    "n.view_kind AS view_kind",
    "n.view_class AS view_class",
    "n.view_subtype AS view_subtype",
    "n.view_audience AS view_audience",
    # Counted scalar Views are hidden from recall when the counting flag is off.
    "n['scalar_basis'] AS scalar_basis",
    "n['sh_op_counts'] AS sh_op_counts",
    "coalesce(n.retired, false) AS retired",
    # Memory-level RETIRED marker (retire_memory); distinct from the View `retired` flag above.
    # Neo4j rendering (EXISTS {}). The one FalkorDB reader (memory_queries.fetch_candidate_metadata)
    # rewrites this field and view_provenance_live to their native forms before running.
    f"{memory_retired_cypher('n', native=False)} AS memory_retired",
    "coalesce(n.is_view, false) AS is_view",
    "coalesce(n['is_quantstate'], false) AS is_quantstate",
    "n.episode_uuids AS episode_uuids",
    view_provenance_live_field(native=False),
    # Structural graph role (directory/file/project) on project-scan nodes; unset (null) on
    # every semantic memory. Recall uses it to drop structural nodes that leak in via BM25 token
    # collisions, mirroring fetch_recent_memories' structural exclusion.
    "n.structure_role AS structure_role",
)

# Bi-temporal fact-edge fields for recall enrichment.
FACT_TEMPORAL_FIELDS = (
    "n.uuid AS node_uuid",
    "r.fact AS fact",
    "toString(r.valid_at) AS valid_at",
    "toString(r.invalid_at) AS invalid_at",
    "toString(r.created_at) AS created_at",
    "toString(r.expired_at) AS expired_at",
    # Why the fact was ended; absent on older facts and on FalkorDB.
    "r['ended_by_reason'] AS ended_by_reason",
    # Statement time (the episode's reference time); read by the fact-said-time knob.
    "toString(r.reference_time) AS said_at",
    # The episodes that stated the fact; recall labels a value they gave that has changed since.
    "r.episodes AS episodes",
)

# Menhir's own similarity/bridge links are RELATES_TO edges with no fact text. Queries that read
# edges as facts need this, or those links take fact slots meant for real facts.
# CASE so a non-string fact is skipped instead of trim() failing the whole query.
# `IS :: STRING NOT NULL` requires Neo4j >= 5.10; Menhir as a whole needs 2026.11 (README prerequisites).
FACT_TEXT_PRESENT = (
    "CASE WHEN r.fact IS :: STRING NOT NULL THEN trim(r.fact) <> '' ELSE false END"
)

# Recall-only: a fact edge flagged by erasure (rederive_pending) is withheld entirely until the
# re-derive job rewrites or deletes it. Dynamic access avoids warnings on legacy graphs.
FACT_NOT_REDERIVE_PENDING = "NOT coalesce(r['rederive_pending'], false)"

# Fact-edge IDENTITY + both endpoints, for shadow-mode context composition (Stage 1,
# .agent/archive/plans/menhir-context-composition-production-integration.md). FACT_TEMPORAL_FIELDS
# above deliberately omits edge/endpoint identity (it was built for recall enrichment, where
# the caller already knows which node it asked about); shadow composition must select at
# fact-edge granularity -- one entity can carry many competing fact-edges -- so it needs
# r.uuid and both endpoint uuids/names, not just the fact text and timestamps.
SHADOW_CANDIDATE_FACT_EDGE_FIELDS = (
    "r.uuid AS fact_uuid",
    "r.fact AS fact_text",
    "n.uuid AS source_uuid",
    "n.name AS source_name",
    "m.uuid AS target_uuid",
    "m.name AS target_name",
    "toString(r.valid_at) AS valid_at",
    "toString(r.invalid_at) AS invalid_at",
    "toString(r.created_at) AS created_at",
    "toString(r.expired_at) AS expired_at",
)

# Episode fields returned after a successful claim.
EPISODE_CLAIM_FIELDS = (
    "n.uuid AS uuid",
    "n.name AS name",
    "n.content AS content",
    "n.source AS source",
    "n.session_id AS session_id",
    "n.user_id AS user_id",
    "coalesce(n.namespace, 'default') AS namespace",
    "n.queued_at AS queued_at",
    "n.reference_time AS reference_time",
    "n.processing_attempts AS processing_attempts",
    "n.processing_owner AS processing_owner",
    "n.processing_lease_expires_at AS processing_lease_expires_at",
)

# Full processing detail for episode monitoring.
EPISODE_PROCESSING_FIELDS = (
    "n.uuid AS uuid",
    "n.name AS name",
    *_PROCESSING_DETAIL_FIELDS,
    "coalesce(toInteger(n.processing_attempts), 0) AS processing_attempts",
    "coalesce(n.namespace, 'default') AS namespace",
)

# Failed episode retry candidates.
EPISODE_RETRY_FIELDS = (
    "n.uuid AS uuid",
    "n.name AS name",
    "n.session_id AS session_id",
    "n.user_id AS user_id",
    "n.source AS source",
    "n.user_flagged AS user_flagged",
    "n.bootstrap_scope AS bootstrap_scope",
    "n.processing_attempts AS processing_attempts",
    "coalesce(toInteger(n.transient_retries), 0) AS transient_retries",
    "n.processing_error AS processing_error",
    "toString(coalesce(n.processing_completed_at, n.processing_started_at, n.queued_at, n.created_at)) AS processing_completed_at",
)

# ---------------------------------------------------------------------------
# Shared SET fragments
# ---------------------------------------------------------------------------

# Reset LLM tracking fields — used in multiple reset/release methods.
LLM_RESET_SET = (
    "n.processing_llm_tasks_attempt = 0",
    "n.processing_llm_active_task = null",
    "n.processing_llm_active_kind = null",
    "n.processing_llm_active_model = null",
    "n.processing_llm_active_endpoint = null",
)

#: Every retry/backoff/park field a forced reset must clear, derived from the writers that set
#: them (retry_after, transient_retries, fenced_requeues, retry_parked_*, processing_substage and
#: its start time, the active LLM task fields, the attempt counters). One list so no reset site
#: hand-lists a subset. Every assignment is a literal, valid on Neo4j and FalkorDB.
RETRY_STATE_RESET_SET: tuple[str, ...] = (
    *LLM_RESET_SET,
    "n.processing_attempts = 0",
    "n.processing_substage = null",
    "n.processing_substage_started_at = null",
    "n.retry_after = null",
    "n.transient_retries = null",
    "n.fenced_requeues = null",
    "n.retry_parked_at = null",
    "n.retry_parked_for = null",
    "n.retry_parked_reason = null",
)


# ---------------------------------------------------------------------------
# Reset-or-fail query template
# ---------------------------------------------------------------------------

def build_reset_or_fail_query(
    *,
    match: str = "(n:Episodic)",
    where: list[str],
    exhausted_substage: str,
    reset_substage: str,
    exhausted_error: str,
    reset_error: str,
    return_alias: str = "reset",
    now_expression: str = "datetime()",
) -> str:
    """Build a reset-or-fail query that bifurcates on attempt exhaustion.

    Computes ``exhausted`` once via WITH, then uses compact CASE expressions
    for each field that differs between the FAILED and PENDING paths.

    Substage and error parameters accept raw Cypher expressions.
    For simple literals, wrap in single quotes: ``"'my_substage'"``.
    For complex expressions, pass the full Cypher: ``"CASE WHEN ... END"``.
    """
    return (Cypher()
        .match(match)
        .where(*where, EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
        .with_clause(
            "n, coalesce(toInteger(n.processing_attempts), 0)"
            " >= $max_attempts AS exhausted"
        )
        .set((
            "n.processing_state = CASE WHEN exhausted THEN 'FAILED' ELSE 'PENDING' END",
            "n.processing_stage = CASE WHEN exhausted THEN 'failed' ELSE 'queued' END",
            f"n.processing_substage = CASE WHEN exhausted"
            f" THEN {exhausted_substage} ELSE {reset_substage} END",
            f"n.processing_substage_started_at = {now_expression}",
            "n.processing_progress = CASE WHEN exhausted"
            " THEN coalesce(n.processing_progress, 100.0) ELSE 0.0 END",
            "n.processing_steps_completed = CASE WHEN exhausted"
            " THEN coalesce(toInteger(n.processing_steps_completed),"
            " coalesce(toInteger(n.processing_steps_total), 5))"
            " ELSE 0 END",
            *LLM_RESET_SET,
            "n.processing_owner = null",
            "n.processing_lease_expires_at = null",
            f"n.processing_heartbeat_at = {now_expression}",
            "n.processing_started_at = null",
            f"n.processing_completed_at = CASE WHEN exhausted THEN {now_expression} ELSE null END",
            f"n.processing_error = CASE WHEN exhausted"
            f" THEN {exhausted_error} ELSE {reset_error} END",
        ))
        .return_raw(f"count(n) AS {return_alias}")
        .build())


#: ``force_reenrich``'s PENDING reset, as SET clauses over ``n``. Shared by
#: ``EpisodeMaintenanceRepository.force_reset_failed_episode`` and the in-place re-extraction
#: rebuild erase (#469, ``namespace_rebuild_erase``), so the two resets cannot drift apart.
FORCE_RESET_SET: tuple[str, ...] = (
    *RETRY_STATE_RESET_SET,
    "n.processing_state = 'PENDING'",
    "n.processing_stage = 'queued'",
    "n.processing_progress = 0.0",
    "n.processing_steps_completed = 0",
    "n.processing_owner = null",
    "n.processing_lease_expires_at = null",
    "n.processing_heartbeat_at = datetime()",
    "n.processing_started_at = null",
    "n.processing_completed_at = null",
    "n.processing_error = null",
)
