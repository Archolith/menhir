"""Phase-1 schema and bootstrap queries for memory graph metadata.

Milestone 1 requires the Graphiti-backed store to include policy fields for node and
edge scoring, lifecycle, and conflict governance. This module keeps those migration
queries centralised for easier reuse and testability.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class PhaseOneSchemaResult:
    """Result shape for phase-1 schema bootstrap."""

    success: bool
    queries_executed: int
    failures: list[str]

    @property
    def query_failures(self) -> list[str]:
        """Compatibility alias for callers that expect a descriptive failure list."""
        return self.failures


# View text limits. These MUST equal the truncation in view_write_repository.py (name[:300],
# summary[:1000]), which still uses literals; the migration below applies the same limits.
VIEW_NAME_MAX_CHARS = 300
VIEW_SUMMARY_MAX_CHARS = 1000

MEMORY_NODE_LABELS = ("Entity", "Episodic")
EDGE_LABELS = ("RELATES_TO", "NEXT_EPISODE", "HAS_MEMBER", "HAS_EPISODE", "MENTIONS")

# L4 institutional artifacts (domain/artifacts.py; plan .agent/archive/plans/l4-artifact-loop-v0.md).
# Artifacts are :Entity nodes carrying artifact_* fields; Evidence is a FIRST-CLASS node
# linked by SUPPORTED_BY. Evidence is deliberately NOT in MEMORY_NODE_LABELS — it must not
# inherit the full Entity backfill (type/scope/freshness/...); it only needs its own indexes.
ARTIFACT_NODE_LABELS = ("Evidence",)
ARTIFACT_EDGE_LABELS = ("SUPPORTED_BY", "SUPERSEDES")

# Bump this when adding new fields to _node_defaults_queries or _edge_defaults_queries.
# Nodes/edges stamped with an older version will be re-backfilled on next startup.
_SCHEMA_V = 1

ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS = (
    "work_artifact_uuid_unique",
    "artifact_source_uuid_unique",
    "artifact_source_locator_unique",
    "artifact_reconcile_cursor_repository_unique",
)


def get_artifact_reconciliation_schema_queries() -> list[str]:
    """Artifact reconciliation DDL. Phase one runs it at every bootstrap (and startup requires
    these constraints, #742); `activate_artifact_reconciliation_schema` runs it again after the
    source-v2 preparation preflight."""
    return [
        "DROP INDEX work_artifact_uuid_idx IF EXISTS",
        "CREATE CONSTRAINT work_artifact_uuid_unique IF NOT EXISTS "
        "FOR (n:WorkArtifact) REQUIRE n.artifact_uuid IS UNIQUE",
        "CREATE CONSTRAINT artifact_source_uuid_unique IF NOT EXISTS "
        "FOR (n:ArtifactSource) REQUIRE n.source_uuid IS UNIQUE",
        "CREATE CONSTRAINT artifact_source_locator_unique IF NOT EXISTS "
        "FOR (n:ArtifactSource) REQUIRE n.current_locator_key IS UNIQUE",
        "CREATE CONSTRAINT artifact_reconcile_cursor_repository_unique IF NOT EXISTS "
        "FOR (n:ArtifactReconciliationCursor) REQUIRE n.repository IS UNIQUE",
    ]

#: Indexes Menhir once created and now drops. `episodic_content_idx` was a RANGE index on
#: :Episodic(content); Neo4j cannot index a value over ~8 KB, so it made every longer episode
#: unwritable. Nothing seeks it: the content prefix scan it was added for is gone, and text search
#: uses Graphiti's FULLTEXT `episode_content`.
RETIRED_INDEXES = ("episodic_content_idx",)


def get_retired_index_queries() -> list[str]:
    return [f"DROP INDEX {name} IF EXISTS" for name in RETIRED_INDEXES]


#: The three phase-one indexes GRAPHITI creates, not Menhir. Nothing in
#: `get_phase1_bootstrap_queries` emits them -- they come from
#: `graphiti_client.build_indices_and_constraints`, which `prepare_memory_runtime` skips when
#: there is no usable LLM/embedder.
#:
#: Named separately because requiring them unconditionally made the documented "start against
#: Neo4j alone" path impossible: the call that creates them was skipped, the readiness check
#: demanded them anyway, and startup was refused. A fresh install with no AI provider could not
#: start. They remain required whenever Graphiti IS available -- see
#: `phase_one_schema_ready(require_graphiti=...)`.
GRAPHITI_OWNED_INDEXES = frozenset({"episode_uuid", "episode_group_id", "episode_content"})

PHASE_ONE_REQUIRED_INDEXES = (
    "entity_type_idx",
    "entity_scope_idx",
    "episodic_type_idx",
    "episodic_scope_idx",
    "episodic_processing_state_idx",
    # Recall labels, provenance and pins look the queue twin up by it; FalkorDB scanned every episode.
    "episodic_resolved_episode_uuid_idx",
    # Every recall counts the skipped clients of waiting projections through it.
    "episodic_extraction_skipped_for_idx",
    "entity_bootstrap_scope_idx",
    "episodic_bootstrap_scope_idx",
    "episode_uuid",
    "episode_group_id",
    "episode_content",
    # L4 artifact indexes — included so an existing install (core indexes already online)
    # still reports schema_not_ready until these exist and gets them bootstrapped.
    "entity_artifact_id_idx",
    "entity_is_artifact_idx",
    "entity_artifact_status_idx",
    "evidence_artifact_id_idx",
    "evidence_uuid_idx",
    # View primitive indexes — supersession lookup + current-version filters.
    "entity_view_key_idx",
    # CF-112: the supersession lookup is a DISJUNCTION over (view_key OR qs_key). A
    # disjunction needs EVERY branch indexed or the planner unions the seek with a full
    # label scan -- measured at 61,005 dbHits vs 4 on 20,500 :Entity nodes, with no early
    # exit from LIMIT 1. Required, not merely created, so an existing install reports
    # schema_not_ready until the index that makes the write path cheap actually exists.
    "entity_qs_key_idx",
    "entity_view_kind_idx",
    "entity_view_current_idx",
    # Entity-anchored scalar_state identity (ScalarStateView Piece B) — required so an existing
    # install (older view indexes already online) still reports schema_not_ready until it exists.
    "entity_view_subject_uuid_idx",
    # Metric class indexes — instrumentation Views under the :Metric label (Metric plan A5).
    "metric_view_key_idx",
    "metric_qs_key_idx",
    "metric_view_kind_idx",
    "metric_view_current_idx",
    "metric_source_idx",
    "metric_receipt_op_idx",
    # Erased retry keys (ADR 0028) are merged and looked up on record_key. Required so an existing
    # install gets the indexes; without them every lookup scans all records.
    "erased_retry_key_record_key_idx",
    "erased_retry_key_op_id_idx",
    # Recall labels (#1672) look turns up by id on every recall; without the index FalkorDB scans them all.
    "turn_evidence_turn_id_idx",
    # CF-257: SHOW INDEXES also reports the backing RANGE indexes for uniqueness
    # constraints under the constraint names. Keep all three constraints in the
    # readiness set, otherwise an upgraded installation with every legacy index online
    # skips bootstrap_phase_one() and never executes the new identity/structure DDL.
    "project_identity_id_unique",
    "project_identity_root_unique",
    "structure_project_path_unique",
    "episodic_ingest_key_unique",
    # #742: every constraint phase one creates is required, so a CREATE that fails (e.g. over
    # duplicate values) refuses writers instead of being swallowed in bootstrap failures.
    "work_artifact_uuid_unique",
    "artifact_source_uuid_unique",
    "artifact_source_locator_unique",
    "artifact_reconcile_cursor_repository_unique",
    "metric_uuid_unique",
    "turn_evidence_key_unique",
    # Hosted-repository registry (P3a): repository id and the alias (kind, key) composite.
    "repository_id_unique",
    "repository_alias_kind_key_unique",
    # Structure-name serialisation lock node (see structure_write_fence.lock_structure_project).
    "structure_name_lock_unique",
)

def reported_constraint_type(value: object) -> str:
    """A ``SHOW CONSTRAINTS`` type under one name, whichever Cypher version the database defaults to.

    A new Neo4j 2026 database defaults to Cypher 25, which reports ``NODE_PROPERTY_UNIQUENESS``;
    Cypher 5 reports the same constraint as ``UNIQUENESS``.
    """
    name = str(value or "")
    return "UNIQUENESS" if name == "NODE_PROPERTY_UNIQUENESS" else name


# Name, constraint type, entity type, labels/types, ordered properties. Index names alone are not
# sufficient readiness evidence: Neo4j permits an ordinary RANGE index to use the prospective
# constraint name, and SHOW INDEXES would then make startup skip the uniqueness DDL.
PHASE_ONE_REQUIRED_CONSTRAINTS = (
    (
        "project_identity_id_unique",
        "UNIQUENESS",
        "NODE",
        ("ProjectIdentity",),
        ("project_id",),
    ),
    (
        "project_identity_root_unique",
        "UNIQUENESS",
        "NODE",
        ("ProjectIdentity",),
        ("bound_host", "root_key"),
    ),
    (
        "structure_project_path_unique",
        "UNIQUENESS",
        "NODE",
        ("Entity",),
        ("structure_project_id", "structure_path"),
    ),
    (
        "episodic_ingest_key_unique",
        "UNIQUENESS",
        "NODE",
        ("Episodic",),
        ("ingest_key",),
    ),
    ("work_artifact_uuid_unique", "UNIQUENESS", "NODE", ("WorkArtifact",), ("artifact_uuid",)),
    ("artifact_source_uuid_unique", "UNIQUENESS", "NODE", ("ArtifactSource",), ("source_uuid",)),
    ("artifact_source_locator_unique", "UNIQUENESS", "NODE", ("ArtifactSource",), ("current_locator_key",)),
    (
        "artifact_reconcile_cursor_repository_unique",
        "UNIQUENESS",
        "NODE",
        ("ArtifactReconciliationCursor",),
        ("repository",),
    ),
    ("metric_uuid_unique", "UNIQUENESS", "NODE", ("Metric",), ("uuid",)),
    ("turn_evidence_key_unique", "UNIQUENESS", "NODE", ("TurnEvidence",), ("turn_key",)),
    ("repository_id_unique", "UNIQUENESS", "NODE", ("Repository",), ("repository_id",)),
    (
        "repository_alias_kind_key_unique",
        "UNIQUENESS",
        "NODE",
        ("RepositoryAlias",),
        ("kind", "key"),
    ),
    ("structure_name_lock_unique", "UNIQUENESS", "NODE", ("StructureNameLock",), ("name",)),
)

#: Hosted-repository registry constraints (P3a). Composite `(kind, key)` uniqueness is used
#: directly on both backends (Falkor derives its native constraints from the list above).
HOSTED_REPOSITORY_CONSTRAINTS = (
    "CREATE CONSTRAINT repository_id_unique IF NOT EXISTS "
    "FOR (r:Repository) REQUIRE r.repository_id IS UNIQUE",
    "CREATE CONSTRAINT repository_alias_kind_key_unique IF NOT EXISTS "
    "FOR (a:RepositoryAlias) REQUIRE (a.kind, a.key) IS UNIQUE",
    # Without this, two concurrent MERGEs of the same name lock could create two lock nodes.
    "CREATE CONSTRAINT structure_name_lock_unique IF NOT EXISTS "
    "FOR (l:StructureNameLock) REQUIRE l.name IS UNIQUE",
)


def _node_index_queries() -> list[str]:
    queries: list[str] = []
    for node_label in MEMORY_NODE_LABELS:
        label_suffix = node_label.lower()
        queries.extend(
            [
                f"CREATE INDEX {label_suffix}_type_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.type)",
                f"CREATE INDEX {label_suffix}_scope_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.scope)",
                f"CREATE INDEX {label_suffix}_namespace_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.namespace)",
                f"CREATE INDEX {label_suffix}_freshness_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.freshness)",
                f"CREATE INDEX {label_suffix}_source_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.source)",
                f"CREATE INDEX {label_suffix}_source_conf_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.source_confidence)",
                f"CREATE INDEX {label_suffix}_user_flagged_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.user_flagged)",
                f"CREATE INDEX {label_suffix}_bootstrap_scope_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.bootstrap_scope)",
                f"CREATE INDEX {label_suffix}_created_at_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.created_at)",
                f"CREATE INDEX {label_suffix}_last_accessed_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.last_accessed)",
                f"CREATE INDEX {label_suffix}_user_id_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.user_id)",
                f"CREATE INDEX {label_suffix}_session_id_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.session_id)",
                f"CREATE INDEX {label_suffix}_sharpness_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.sharpness)",
                f"CREATE INDEX {label_suffix}_edge_count_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.edge_count)",
                f"CREATE INDEX {label_suffix}_conflict_group_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.conflict_group_id)",
                f"CREATE INDEX {label_suffix}_conflict_status_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.conflict_status)",
                f"CREATE INDEX {label_suffix}_conflict_created_idx IF NOT EXISTS FOR (n:{node_label}) ON (n.conflict_created_at)",
                f"CREATE INDEX {label_suffix}_menhir_schema_v_idx IF NOT EXISTS FOR (n:{node_label}) ON (n._menhir_schema_v)",
            ]
        )
    queries.extend(
        [
            "CREATE INDEX episodic_processing_state_idx IF NOT EXISTS FOR (n:Episodic) ON (n.processing_state)",
            "CREATE INDEX episodic_processing_owner_idx IF NOT EXISTS FOR (n:Episodic) ON (n.processing_owner)",
            "CREATE INDEX episodic_processing_lease_expires_idx IF NOT EXISTS FOR (n:Episodic) ON (n.processing_lease_expires_at)",
            "CREATE INDEX episodic_queued_at_idx IF NOT EXISTS FOR (n:Episodic) ON (n.queued_at)",
            "CREATE INDEX episodic_resolved_episode_uuid_idx IF NOT EXISTS FOR (n:Episodic) ON (n.resolved_episode_uuid)",
            # Two-tier self Phase 3: the re-enable sweep runs on every lease-recovery pass.
            "CREATE INDEX episodic_extraction_skipped_for_idx IF NOT EXISTS FOR (n:Episodic) ON (n.extraction_skipped_for)",
            # Raw captures are MERGEd by this property once per exhausted episode during the
            # terminal-failure sweep. Without the index that MERGE is a full :Entity label scan
            # per episode.
            "CREATE INDEX entity_raw_capture_for_idx IF NOT EXISTS FOR (n:Entity) ON (n.raw_capture_for)",
            # Hook Center stale-anchor labelling runs on EVERY recall and file edit, filtering
            # :Entity by role/path/project. Without these each is a full :Entity label scan.
            # The composite matches project AND path together and is the one structural lookups use.
            "CREATE INDEX entity_structure_role_idx IF NOT EXISTS FOR (n:Entity) ON (n.structure_role)",
            "CREATE INDEX entity_structure_path_idx IF NOT EXISTS FOR (n:Entity) ON (n.structure_path)",
            "CREATE INDEX entity_structure_project_path_idx IF NOT EXISTS FOR (n:Entity) ON (n.structure_project, n.structure_path)",
            # CF-176(a): `resolve_structural_entities` matches structure_path as a DISJUNCTION --
            # `= candidate` OR `ENDS WITH '/' + candidate`. The RANGE index above serves only the
            # equality branch; a disjunction needs EVERY branch indexed or the planner falls back to
            # pulling every structural node and filtering. ENDS WITH needs a TEXT index, so both
            # index kinds coexist on this one property and the planner picks per branch.
            # Measured: 4,006 -> 5 dbHits (2,000 structural nodes among 22,003 :Entity).
            "CREATE TEXT INDEX entity_structure_path_text_idx IF NOT EXISTS FOR (n:Entity) ON (n.structure_path)",
            # CF-176(b): `list_verifiers` is `MATCH (v:Entity {is_verifier: true})` with no LIMIT.
            # Unindexed that is a full :Entity label scan on the highest-cardinality label to find a
            # handful of verifiers. Measured: 44,013 -> 7 dbHits for 3 verifiers among 22,003.
            "CREATE INDEX entity_is_verifier_idx IF NOT EXISTS FOR (n:Entity) ON (n.is_verifier)",
            # Erase markers (G-q) are probed by uuid on every guarded write and by op_id on release.
            "CREATE INDEX erasure_marker_subject_uuid_idx IF NOT EXISTS FOR (n:ErasureMarker) ON (n.subject_uuid)",
            "CREATE INDEX erasure_marker_op_id_idx IF NOT EXISTS FOR (n:ErasureMarker) ON (n.op_id)",
            # Erased retry keys are merged on record_key (ADR 0028 decision 2).
            "CREATE INDEX erased_retry_key_record_key_idx IF NOT EXISTS FOR (n:ErasedRetryKey) ON (n.record_key)",
            "CREATE INDEX erased_retry_key_op_id_idx IF NOT EXISTS FOR (n:ErasedRetryKey) ON (n.op_id)",
        ]
    )
    # :Todo and its owned :TodoLocation value objects. Before these, :Todo had no
    # index at all and every todo read was a label scan. The path index is the one
    # blast radius depends on: PROFILE shows NodeIndexSeek on TodoLocation(path)
    # rather than a scan. The composite (project, path) is kept for project-scoped
    # lookups, but the planner prefers the single-property index for the
    # blast-radius shape -- measured, not assumed.
    queries.extend(
        [
            "CREATE INDEX todo_namespace_status_idx IF NOT EXISTS FOR (n:Todo) ON (n.namespace, n.status)",
            "CREATE INDEX todo_uuid_idx IF NOT EXISTS FOR (n:Todo) ON (n.uuid)",
        # CF-106: the read is now namespace-scoped, and the label carried no index at all,
        # so every listing was a full label scan before the predicate could narrow it.
        "CREATE INDEX stale_anchor_verification_namespace_idx IF NOT EXISTS FOR (n:StaleAnchorVerification) ON (n.namespace)",
            "CREATE INDEX todo_location_path_idx IF NOT EXISTS FOR (n:TodoLocation) ON (n.path)",
            "CREATE INDEX todo_location_project_path_idx IF NOT EXISTS FOR (n:TodoLocation) ON (n.project, n.path)",
        ]
    )
    # :WorkArtifact and its owned subordinates. Same reasoning as :Todo above --
    # without these every artifact read is a label scan.
    queries.extend(
        [
            "CREATE INDEX work_artifact_type_status_idx IF NOT EXISTS FOR (n:WorkArtifact) ON (n.artifact_type, n.status)",
            "CREATE INDEX work_artifact_namespace_idx IF NOT EXISTS FOR (n:WorkArtifact) ON (n.namespace)",
            "CREATE INDEX artifact_location_path_idx IF NOT EXISTS FOR (n:ArtifactLocation) ON (n.path)",
            "CREATE INDEX artifact_source_medium_idx IF NOT EXISTS FOR (n:ArtifactSource) ON (n.medium)",
            # Reconciliation identity. artifact_uuid and source_uuid are unique
            # because a duplicate of either would let one document wear two
            # identities; current_locator_key is unique because two artifacts
            # claiming one path is the state that makes "which plan lives here?"
            # unanswerable. The key is nullable by design -- an unresolved source
            # keeps its last known locator and does not block the destination.
            # The UUID uniqueness constraint owns the range index for artifact_uuid.
            # Retire the pre-reconciliation plain index first so existing installs
            # can migrate; Neo4j will not create a constraint over the same schema.
            *get_artifact_reconciliation_schema_queries(),
            "CREATE INDEX artifact_source_lane_idx IF NOT EXISTS FOR (n:ArtifactSource) ON (n.corpus_lane)",
            "CREATE INDEX artifact_source_resolution_idx IF NOT EXISTS "
            "FOR (n:ArtifactSource) ON (n.resolution_status)",
            "CREATE INDEX open_question_uuid_idx IF NOT EXISTS FOR (n:OpenQuestion) ON (n.question_uuid)",
            "CREATE INDEX artifact_declaration_uuid_idx IF NOT EXISTS FOR (n:ArtifactDeclaration) ON (n.declaration_uuid)",
            # Resolution sweeps filter on status across every declaration in the
            # graph, so this one carries the retry pass rather than a point read.
            "CREATE INDEX artifact_declaration_status_idx IF NOT EXISTS FOR (n:ArtifactDeclaration) ON (n.resolution_status)",
        ]
    )
    return queries


def _artifact_index_queries() -> list[str]:
    """Indexes backing the L4 artifact loop: the artifact_id idempotency/lookup key, the
    is_artifact filter used by find_artifacts, the status filter, and the first-class
    :Evidence node keys (artifact_id is the SUPPORTED_BY dedup key, uuid the identity)."""
    # The :Entity indexes are NOT artifact-node indexes and must not be derived from the registry:
    # they index artifact FIELDS carried on ordinary :Entity nodes, which is what `find_artifacts`
    # filters on. Generating this whole list from ARTIFACT_NODE_LABELS deletes them -- silently,
    # because an existing deployment already has the indexes and only a fresh one would notice.
    queries: list[str] = [
        "CREATE INDEX entity_artifact_id_idx IF NOT EXISTS FOR (n:Entity) ON (n.artifact_id)",
        "CREATE INDEX entity_is_artifact_idx IF NOT EXISTS FOR (n:Entity) ON (n.is_artifact)",
        "CREATE INDEX entity_artifact_status_idx IF NOT EXISTS FOR (n:Entity) ON (n.artifact_status)",
    ]
    # Only the first-class artifact NODE labels come from the registry (CF-163). The generated
    # names must keep matching the hand-written ones -- an index is identified by its name, so a
    # renamed statement creates a second index rather than reusing the existing one.
    for artifact_label in ARTIFACT_NODE_LABELS:
        label_suffix = artifact_label.lower()
        queries.extend(
            [
                f"CREATE INDEX {label_suffix}_artifact_id_idx IF NOT EXISTS FOR (n:{artifact_label}) ON (n.artifact_id)",
                f"CREATE INDEX {label_suffix}_uuid_idx IF NOT EXISTS FOR (n:{artifact_label}) ON (n.uuid)",
            ]
        )
    return queries


def _view_index_queries() -> list[str]:
    """Indexes backing the View primitives (Event -> Fold -> View). view_key is the
    supersession lookup in ViewRepository._current_by_key; view_kind + view_current back
    the _fetch_current / list_views current-version filters. Indexes only — View nodes
    already carry these props, so no node backfill (no _SCHEMA_V bump)."""
    return [
        "CREATE INDEX entity_view_key_idx IF NOT EXISTS FOR (n:Entity) ON (n.view_key)",
        # CF-112: qs_key is the backward-compatibility branch of the supersession
        # disjunction in ViewRepository._current_by_key. Unindexed, it forced a full
        # :Entity scan on EVERY View write.
        "CREATE INDEX entity_qs_key_idx IF NOT EXISTS FOR (n:Entity) ON (n.qs_key)",
        "CREATE INDEX entity_view_kind_idx IF NOT EXISTS FOR (n:Entity) ON (n.view_kind)",
        "CREATE INDEX entity_view_current_idx IF NOT EXISTS FOR (n:Entity) ON (n.view_current)",
        # entity-anchored scalar_state Views key on the resolved UUID; index it so per-entity
        # lookups and the recall overlap proof are not scans (ScalarStateView plan, Piece B).
        "CREATE INDEX entity_view_subject_uuid_idx IF NOT EXISTS FOR (n:Entity) ON (n.view_subject_uuid)",
    ]


def _metric_index_queries() -> list[str]:
    """Indexes/constraint backing the :Metric class (instrumentation Views, Metric plan A5).

    Metrics share the View machinery but live under a distinct label so they are excluded from
    semantic recall by construction. These mirror the :Entity view indexes plus a source index
    (operator filtering) and a receipt-op index (join to metric_receipts). Additive: :Metric
    nodes are new, so no backfill and no _SCHEMA_V bump."""
    return [
        "CREATE CONSTRAINT metric_uuid_unique IF NOT EXISTS FOR (n:Metric) REQUIRE n.uuid IS UNIQUE",
        "CREATE INDEX metric_view_key_idx IF NOT EXISTS FOR (n:Metric) ON (n.view_key)",
        "CREATE INDEX metric_qs_key_idx IF NOT EXISTS FOR (n:Metric) ON (n.qs_key)",
        "CREATE INDEX metric_view_kind_idx IF NOT EXISTS FOR (n:Metric) ON (n.view_kind)",
        "CREATE INDEX metric_view_current_idx IF NOT EXISTS FOR (n:Metric) ON (n.view_current)",
        "CREATE INDEX metric_source_idx IF NOT EXISTS FOR (n:Metric) ON (n.source)",
        "CREATE INDEX metric_receipt_op_idx IF NOT EXISTS FOR (n:Metric) ON (n.metric_last_receipt_op_id)",
    ]


def _turn_evidence_index_queries() -> list[str]:
    """Indexes/constraint backing selective :TurnEvidence capture (ADR 0001). turn_key is the
    idempotency merge key; namespace/role/recorded_at back the Phase 3 dirty query and loader; turn_id
    backs the G14 grounding anchor lookup (every assertion write OPTIONAL MATCHes a :TurnEvidence by
    turn_id, so it must not label-scan).
    Additive — TurnEvidence nodes are new, so no backfill and no _SCHEMA_V bump."""
    return [
        "CREATE CONSTRAINT turn_evidence_key_unique IF NOT EXISTS FOR (t:TurnEvidence) REQUIRE t.turn_key IS UNIQUE",
        "CREATE CONSTRAINT episodic_ingest_key_unique IF NOT EXISTS FOR (n:Episodic) REQUIRE n.ingest_key IS UNIQUE",
        "CREATE INDEX turn_evidence_turn_id_idx IF NOT EXISTS FOR (t:TurnEvidence) ON (t.turn_id)",
        "CREATE INDEX turn_evidence_namespace_idx IF NOT EXISTS FOR (t:TurnEvidence) ON (t.namespace)",
        "CREATE INDEX turn_evidence_role_idx IF NOT EXISTS FOR (t:TurnEvidence) ON (t.role)",
        "CREATE INDEX turn_evidence_recorded_at_idx IF NOT EXISTS FOR (t:TurnEvidence) ON (t.recorded_at)",
        "CREATE INDEX turn_evidence_session_idx IF NOT EXISTS FOR (t:TurnEvidence) ON (t.session_id)",
    ]


#: constraint/index names backing the ScalarStateView typed-assertion store. Feature-scoped: these
#: are created ONLY by the gated scalar-state activation path (get_scalar_state_activation_queries,
#: run behind `assert_scalar_state_activatable`) — NOT by the unconditional bootstrap and NOT in
#: PHASE_ONE_REQUIRED_INDEXES. These constraints define the source_key-anchored identity space, so
#: creating them silently over a legacy (v1, claim_key-anchored) store would mix identity spaces;
#: activation therefore refuses any legacy node first. `scalar_state_schema_ready()` checks them when
#: the feature is enabled, so a scalar-state deploy still gates on its own DDL being online.
SCALAR_STATE_REQUIRED_INDEXES: tuple[str, ...] = (
    "typed_assertion_key_unique",
    "typed_assertion_id_unique",
    "typed_assertion_subject_uuid_idx",
    "typed_assertion_claim_key_idx",
    "typed_assertion_source_key_idx",
    "typed_assertion_episode_idx",
    "typed_assertion_head_source_key_unique",
    "assertion_rebind_key_unique",
    "assertion_rebind_op_idx",
    "scalar_reconcile_receipt_key_unique",
    "scalar_reconcile_op_idx",
    "scalar_projection_repair_key_unique",
    "scalar_projection_repair_pending_idx",
    "scalar_state_view_current_key_unique",
)


def get_scalar_state_activation_queries() -> list[str]:
    """Indexes/constraints backing the durable :TypedAssertion event log + its per-claim head
    (ScalarStateView Piece C). These are DELIBERATELY NOT in `get_phase1_bootstrap_queries()`: they
    define the source_key-anchored identity space (head unique on source_key; assertion_key built
    from source_key), so creating them over a legacy (v1, claim_key-anchored) store would silently
    mix identity spaces. They are created ONLY by the gated activation path
    (`MemoryGraphAdapter.activate_scalar_state`), which first refuses any legacy/unstamped node via
    `assert_scalar_state_activatable`. Fresh-only: after a clean activation every node carries
    `identity_version = IDENTITY_VERSION`, so the two identity spaces never coexist.

    assertion_key is the idempotency merge key; assertion_id is a unique node id;
    subject_uuid/claim_key/source_key/episode back the per-entity fold input and provenance lookups;
    the head's source_key is unique (one current per source claim). The leading DROP removes the
    superseded v1 head claim_key uniqueness constraint if a legacy deploy still has it online (the
    head is now source_key-keyed; claim_key is a non-unique historical property)."""
    return [
        # retire the superseded v1 identity constraint (head was claim_key-unique) if still online.
        "DROP CONSTRAINT typed_assertion_head_claim_key_unique IF EXISTS",
        # superseded by the namespace-keyed receipt identity (C.4.4): one op may hold one receipt PER
        # namespace, so operation_id must NOT be unique.
        "DROP CONSTRAINT scalar_reconcile_op_unique IF EXISTS",
        "CREATE CONSTRAINT typed_assertion_key_unique IF NOT EXISTS FOR (a:TypedAssertion) REQUIRE a.assertion_key IS UNIQUE",
        "CREATE CONSTRAINT typed_assertion_id_unique IF NOT EXISTS FOR (a:TypedAssertion) REQUIRE a.assertion_id IS UNIQUE",
        "CREATE INDEX typed_assertion_subject_uuid_idx IF NOT EXISTS FOR (a:TypedAssertion) ON (a.subject_uuid)",
        "CREATE INDEX typed_assertion_claim_key_idx IF NOT EXISTS FOR (a:TypedAssertion) ON (a.claim_key)",
        "CREATE INDEX typed_assertion_source_key_idx IF NOT EXISTS FOR (a:TypedAssertion) ON (a.source_key)",
        "CREATE INDEX typed_assertion_episode_idx IF NOT EXISTS FOR (a:TypedAssertion) ON (a.episode_uuid)",
        # the head's ATOMIC identity is the binding-stable source_key (DB-enforced), so two concurrent
        # first writes for one source claim — even bound through different subject_uuids after a merge
        # — converge on one head. claim_key is a non-unique historical property (index only).
        "CREATE CONSTRAINT typed_assertion_head_source_key_unique IF NOT EXISTS FOR (h:TypedAssertionHead) REQUIRE h.source_key IS UNIQUE",
        "CREATE INDEX typed_assertion_head_claim_key_idx IF NOT EXISTS FOR (h:TypedAssertionHead) ON (h.claim_key)",
        # #170 D1: one read marker per (lane, turn); records and the prior-version retire MERGE it.
        "CREATE CONSTRAINT typed_read_marker_key_unique IF NOT EXISTS FOR (m:TypedReadMarker) REQUIRE m.marker_key IS UNIQUE",
        # merge-lineage journal (DB-unique per op+assertion) + reconciliation receipts (Piece C.3)
        "CREATE CONSTRAINT assertion_rebind_key_unique IF NOT EXISTS FOR (r:AssertionRebind) REQUIRE r.rebind_key IS UNIQUE",
        "CREATE INDEX assertion_rebind_op_idx IF NOT EXISTS FOR (r:AssertionRebind) ON (r.merge_op_id)",
        # Reconciliation receipts are NAMESPACE-KEYED (C.4.4): one lifecycle op can span two assertion
        # silos and is repaired independently per silo, so identity is (operation_id, kind, namespace)
        # hashed into receipt_key. operation_id is a non-unique lookup property (index only) — a
        # UNIQUE constraint on it would collapse the per-namespace receipts and let one silo's success
        # certify another silo's failure.
        "CREATE CONSTRAINT scalar_reconcile_receipt_key_unique IF NOT EXISTS FOR (rc:ScalarReconcile) REQUIRE rc.receipt_key IS UNIQUE",
        "CREATE INDEX scalar_reconcile_op_idx IF NOT EXISTS FOR (rc:ScalarReconcile) ON (rc.operation_id)",
        # Delete/time-activation projection receipts: DB-unique replay identity plus the scheduler's
        # pending FIFO access path (G19/G20).
        "CREATE CONSTRAINT scalar_projection_repair_key_unique IF NOT EXISTS FOR (rr:ScalarProjectionRepair) REQUIRE rr.repair_key IS UNIQUE",
        "CREATE INDEX scalar_projection_repair_pending_idx IF NOT EXISTS FOR (rr:ScalarProjectionRepair) ON (rr.status, rr.started_at)",
        # ONE current scalar_state View per view_key, DB-ENFORCED (C.4.4.4). The View writer reads the
        # current version then CREATEs a new one with a random uuid; under read-committed isolation two
        # independent workers rebuilding the same projection both read "no current" and each create a
        # view_current=true node -> duplicate current Views for one slot. No query-level check-then-create
        # can prevent that; only a DB constraint does. `ss_view_key_current` is set to the view_key ONLY
        # while a scalar_state node is current, and REMOVED on supersession/retire, so the uniqueness
        # boundary is exactly "one current per key". The property is NULL on every non-scalar fact, every
        # Metric, and every superseded/retired scalar node, so those never participate (the fingerprinted
        # metric saga and all other View kinds are untouched). Backfill current scalar nodes FIRST so the
        # constraint can come online over an existing single-current store.
        "MATCH (n:Entity {view_kind: 'scalar_state'}) WHERE coalesce(n.view_current, true) AND n.ss_view_key_current IS NULL SET n.ss_view_key_current = n.view_key",
        "CREATE CONSTRAINT scalar_state_view_current_key_unique IF NOT EXISTS FOR (n:Entity) REQUIRE n.ss_view_key_current IS UNIQUE",
        # Scalar Views keep their text out of the :Entity full-text index (ScalarStateKind /
        # ScalarHistoryKind keyword_indexed=False). Move any indexed text -- pre-change nodes, or an
        # older writer during a rolling deploy -- into view_name/view_summary. Newer text wins.
        "MATCH (n:Entity) WHERE n.view_kind IN ['scalar_state', 'scalar_history'] "
        "AND (coalesce(n.name, '') <> '' OR coalesce(n.summary, '') <> '') "
        "SET n.view_name = CASE WHEN coalesce(n.name, '') <> '' "
        f"THEN substring(n.name, 0, {VIEW_NAME_MAX_CHARS}) ELSE n.view_name END, "
        "n.view_summary = CASE WHEN coalesce(n.summary, '') <> '' "
        f"THEN substring(n.summary, 0, {VIEW_SUMMARY_MAX_CHARS}) "
        "ELSE n.view_summary END, n.name = '', n.summary = ''",
        # Counting-lane fence: one watermark per namespace, or concurrent claims split the fence.
        # Pre-constraint stores may hold duplicates from the old unconstrained MERGE; delete every
        # copy (a reset: turns are re-read and the per-turn fold collapse absorbs repeats) so the
        # constraint can come online instead of failing activation for the whole scalar lane.
        "MATCH (w:CountingConsolidationWatermark) WITH w.group_id AS g, collect(w) AS ws "
        "WHERE size(ws) > 1 UNWIND ws AS d DETACH DELETE d",
        "MATCH (m:CountingFlagState) WITH m.namespace_key AS k, collect(m) AS ms "
        "WHERE size(ms) > 1 UNWIND ms AS d DETACH DELETE d",
        "CREATE CONSTRAINT counting_watermark_group_unique IF NOT EXISTS "
        "FOR (w:CountingConsolidationWatermark) REQUIRE w.group_id IS UNIQUE",
        "CREATE CONSTRAINT counting_flag_state_namespace_unique IF NOT EXISTS "
        "FOR (m:CountingFlagState) REQUIRE m.namespace_key IS UNIQUE",
        # The flag sweep finds namespaces holding occurrence assertions with this index each pass.
        "CREATE INDEX typed_assertion_operation_idx IF NOT EXISTS "
        "FOR (a:TypedAssertion) ON (a.operation)",
    ]


def get_view_evidence_lifecycle_activation_queries() -> list[str]:
    """Return optional DDL for the activation-gated View evidence lifecycle.

    These constraints and indexes support the namespace serialization fence, durable publication
    intents and tombstones, and leased projection repair queue.  They are deliberately separate
    from :func:`get_phase1_bootstrap_queries`: activation must first validate and reconcile existing
    evidence/View state before uniqueness becomes authoritative.
    """
    return [
        "CREATE CONSTRAINT evidence_namespace_fence_namespace_unique IF NOT EXISTS "
        "FOR (f:EvidenceNamespaceFence) REQUIRE f.namespace_key IS UNIQUE",
        "CREATE CONSTRAINT evidence_publication_intent_key_unique IF NOT EXISTS "
        "FOR (i:EvidencePublicationIntent) REQUIRE i.intent_key IS UNIQUE",
        "CREATE INDEX evidence_publication_intent_status_idx IF NOT EXISTS "
        "FOR (i:EvidencePublicationIntent) ON (i.status)",
        "CREATE CONSTRAINT evidence_tombstone_key_unique IF NOT EXISTS "
        "FOR (t:EvidenceTombstone) REQUIRE t.tombstone_key IS UNIQUE",
        "CREATE INDEX evidence_tombstone_digest_idx IF NOT EXISTS "
        "FOR (t:EvidenceTombstone) ON (t.digest)",
        "CREATE INDEX evidence_tombstone_key_id_idx IF NOT EXISTS "
        "FOR (t:EvidenceTombstone) ON (t.key_id)",
        "CREATE CONSTRAINT view_projection_repair_key_unique IF NOT EXISTS "
        "FOR (r:ViewProjectionRepair) REQUIRE r.repair_key IS UNIQUE",
        "CREATE INDEX view_projection_repair_status_lease_idx IF NOT EXISTS "
        "FOR (r:ViewProjectionRepair) ON (r.status, r.lease_expires_at)",
    ]


def _edge_index_queries() -> list[str]:
    queries: list[str] = []
    for edge_label in EDGE_LABELS:
        edge_suffix = edge_label.lower()
        queries.extend(
            [
                f"CREATE INDEX {edge_suffix}_type_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.type)",
                f"CREATE INDEX {edge_suffix}_weight_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.weight)",
                f"CREATE INDEX {edge_suffix}_source_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.source)",
                f"CREATE INDEX {edge_suffix}_scope_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.scope)",
                f"CREATE INDEX {edge_suffix}_created_at_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.created_at)",
                f"CREATE INDEX {edge_suffix}_last_traversed_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r.last_traversed)",
                f"CREATE INDEX {edge_suffix}_menhir_schema_v_idx IF NOT EXISTS FOR ()-[r:{edge_label}]-() ON (r._menhir_schema_v)",
            ]
        )
    return queries


def _node_defaults_queries(*, now_expression: str = "datetime()") -> list[str]:
    return [
        f"""
        MATCH (n:Entity)
        WHERE n._menhir_schema_v IS NULL OR n._menhir_schema_v < {_SCHEMA_V}
        SET n.type = coalesce(n.type, 'SEMANTIC'),
            n.scope = coalesce(n.scope, 'SESSION'),
            n.freshness = CASE
                WHEN coalesce(n.scope, 'SESSION') = 'SESSION' THEN n.freshness
                ELSE coalesce(n.freshness, 'ACTIVE')
            END,
            n.source = coalesce(n.source, 'system-inferred'),
            n.source_confidence = coalesce(toFloat(n.source_confidence), 0.5),
            n.user_flagged = coalesce(n.user_flagged, false),
            n.session_id = coalesce(n.session_id, randomUuid()),
            n.user_id = coalesce(n.user_id, 'default'),
            n.created_at = coalesce(n.created_at, {now_expression}),
            n.last_accessed = coalesce(n.last_accessed, n.created_at),
            n.sharpness = coalesce(toFloat(n.sharpness), 0.0),
            n.edge_count = coalesce(toInteger(n.edge_count), 0),
            n.rehydration_count = coalesce(toInteger(n.rehydration_count), 0),
            n.emotions = coalesce(n.emotions, []),
            n.conflict_created_at = CASE
                WHEN n.conflict_created_at IS NULL AND n.conflict_group_id IS NOT NULL
                THEN {now_expression}
                ELSE n.conflict_created_at
            END,
            n._menhir_schema_v = {_SCHEMA_V}
        """,
        f"""
        MATCH (n:Episodic)
        WHERE n._menhir_schema_v IS NULL OR n._menhir_schema_v < {_SCHEMA_V}
        SET n.type = coalesce(n.type, 'EPISODIC'),
            n.scope = coalesce(n.scope, 'SESSION'),
            n.freshness = CASE
                WHEN coalesce(n.scope, 'SESSION') = 'SESSION' THEN n.freshness
                ELSE coalesce(n.freshness, 'ACTIVE')
            END,
            n.source = coalesce(n.source, 'system-inferred'),
            n.source_confidence = coalesce(toFloat(n.source_confidence), 0.5),
            n.user_flagged = coalesce(n.user_flagged, false),
            n.session_id = coalesce(n.session_id, randomUuid()),
            n.user_id = coalesce(n.user_id, 'default'),
            n.created_at = coalesce(n.created_at, {now_expression}),
            n.last_accessed = coalesce(n.last_accessed, n.created_at),
            n.sharpness = coalesce(toFloat(n.sharpness), 0.0),
            n.edge_count = coalesce(toInteger(n.edge_count), 0),
            n.processing_state = coalesce(n.processing_state, 'READY'),
            n.processing_stage = coalesce(n.processing_stage, CASE
                WHEN n.processing_state = 'PENDING' THEN 'queued'
                WHEN n.processing_state = 'ENRICHING' THEN 'processing'
                WHEN n.processing_state = 'READY' THEN 'ready'
                WHEN n.processing_state = 'FAILED' THEN 'failed'
                ELSE 'unknown'
            END),
            n.processing_progress = coalesce(toFloat(n.processing_progress), CASE
                WHEN n.processing_state IN ['READY', 'FAILED'] THEN 100.0
                ELSE 0.0
            END),
            n.processing_steps_total = coalesce(toInteger(n.processing_steps_total), 5),
            n.processing_steps_completed = coalesce(toInteger(n.processing_steps_completed), CASE
                WHEN n.processing_state IN ['READY', 'FAILED'] THEN coalesce(toInteger(n.processing_steps_total), 5)
                ELSE 0
            END),
            n.processing_llm_tasks_attempt = coalesce(toInteger(n.processing_llm_tasks_attempt), 0),
            n.processing_llm_last_task_at = n.processing_llm_last_task_at,
            n.processing_llm_tasks_total = coalesce(toInteger(n.processing_llm_tasks_total), 0),
            n.processing_attempts = coalesce(toInteger(n.processing_attempts), 0),
            n.processing_owner = n.processing_owner,
            n.processing_lease_expires_at = n.processing_lease_expires_at,
            n.queued_at = coalesce(n.queued_at, n.created_at),
            n.processing_heartbeat_at = coalesce(n.processing_heartbeat_at, n.queued_at, n.created_at),
            n.enrichment_priority = coalesce(n.enrichment_priority, 'P1'),
            n.enriched_nodes_touched = coalesce(toInteger(n.enriched_nodes_touched), 0),
            n.enriched_edges_touched = coalesce(toInteger(n.enriched_edges_touched), 0),
            n.emotions = coalesce(n.emotions, []),
            n.conflict_created_at = CASE
                WHEN n.conflict_created_at IS NULL AND n.conflict_group_id IS NOT NULL
                THEN {now_expression}
                ELSE n.conflict_created_at
            END,
            n._menhir_schema_v = {_SCHEMA_V}
        """,
        """
        MATCH (n)
        WHERE n.conflict_group_id IS NOT NULL AND n.conflict_status IS NULL
        SET n.conflict_status = 'unresolved'
        """,
    ]


def _edge_defaults_queries(*, now_expression: str = "datetime()") -> list[str]:
    #: DIRECTED, like `increment_edge_weight` and `update_edge_facts` (CF-75, CF-250). A match
    #: whose endpoints are both anonymous yields every relationship twice -- once per assignment
    #: of the two free endpoints -- so this backfill visited each edge twice on every startup.
    #: Every SET here is `coalesce`-idempotent or a constant, so the second visit never wrote a
    #: different value and no data was wrong; the cost was. Five edge labels, five full scans,
    #: each doing double the traversals, at every startup -- and the `_menhir_schema_v` filter
    #: does not avoid the scan, it is evaluated per row against an unindexed property.
    queries: list[str] = []
    for edge_label in EDGE_LABELS:
        queries.append(
            f"""
            MATCH ()-[r:{edge_label}]->()
            WHERE r._menhir_schema_v IS NULL OR r._menhir_schema_v < {_SCHEMA_V}
            SET r.weight = coalesce(toFloat(r.weight), 1.0),
                r.created_at = coalesce(r.created_at, {now_expression}),
                r.last_traversed = coalesce(r.last_traversed, r.created_at),
                r.source = coalesce(r.source, 'system-derived'),
                r.scope = coalesce(r.scope, 'PERSISTENT'),
                r._menhir_schema_v = {_SCHEMA_V}
            """
        )
    return queries


def _project_identity_index_queries() -> list[str]:
    """Constraints backing project and structural identity (CF-257).

    In the phase-1 bootstrap rather than only in the migration script: a constraint that only a
    one-off migration creates is one a fresh deployment does not have, and the whole point of the
    root constraint is that it is the enforcement rather than the Python check in front of it.

    All three are safe to create over accepted live data. `project_id` was already unique. Neo4j
    does not enforce a composite constraint for a node with NULL in either property (verified,
    Neo4j 5.26.21), so legacy bindings without `root_key` and legacy :Entity nodes without
    `structure_project_id` remain outside their composites. Live structure acceptance refuses an
    id-less scan and revalidates its identity claim before writing, so every accepted structural
    node enters the :Entity composite under its current authorised project identity.
    """
    from menhir.infrastructure.project_identity_binding import PROJECT_IDENTITY_CONSTRAINTS

    return list(PROJECT_IDENTITY_CONSTRAINTS) + [
        "CREATE CONSTRAINT structure_project_path_unique IF NOT EXISTS "
        "FOR (n:Entity) REQUIRE (n.structure_project_id, n.structure_path) IS UNIQUE"
    ]


def get_phase1_bootstrap_queries(*, schema_only: bool = False) -> list[str]:
    """Return idempotent phase-one DDL and optional data backfill queries."""
    ddl = (
        [query.strip() for query in _node_index_queries()]
        + [query.strip() for query in _project_identity_index_queries()]
        + list(HOSTED_REPOSITORY_CONSTRAINTS)
        + [query.strip() for query in _artifact_index_queries()]
        + [query.strip() for query in _view_index_queries()]
        + [query.strip() for query in _metric_index_queries()]
        + [query.strip() for query in _turn_evidence_index_queries()]
        # NOTE: typed-assertion / scalar-state DDL is intentionally NOT here. It is created only by
        # the gated activation path (get_scalar_state_activation_queries via
        # MemoryGraphAdapter.activate_scalar_state) so the source_key-anchored identity space is
        # never silently established over a legacy store. See that function's docstring.
        + [query.strip() for query in _edge_index_queries()]
    )
    if schema_only:
        return ddl
    return (
        ddl + [query.strip() for query in _node_defaults_queries()]
        + [query.strip() for query in _edge_defaults_queries()]
    )
