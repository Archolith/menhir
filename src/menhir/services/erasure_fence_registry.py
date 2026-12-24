"""Copier registry: every function that writes inventoried memory text, and the gate it runs under.

Plan: ``.agent/plans/menhir-erasure-audit-remediation-plan-2026-11-11.md`` R1.3 and plan v2 section
3.6. The T14 lint (``tests/test_erasure_text_writer_lint.py``) scans ``src/menhir`` and ``scripts/``
for writers of the text properties in ``infrastructure/graph_text_inventory.py`` and fails when a
writer has no entry here, when an entry matches no writer any more, when an UNFENCED entry lacks an
R2/P5/owner-accepted/UNTRIAGED tag, or when a claimed gate shows no evidence in the function.

An entry is a CLAIM about one (module, function). The lint checks the claim has evidence for the
gates it can see (G_Q, G_CREATE, G_COPY, G_STMT, G_FENCED); EXEMPT and G_PUBLISH are reviewed by hand.

Gate meanings (plan v2 section 2.2):

* ``G_Q``: queue-node writer with the ``EPISODE_NOT_MARKED`` predicate.
* ``G_CREATE``: creator of a deterministic-uuid node under the fence lock, ``created_epoch`` stamped.
* ``G_COPY``: ``execute_copy_fenced``, the write admission of ADR 0028 (epoch unchanged unless
  ``NEW_TEXT``, no erasing op, no marked source or anchor, no recorded retry key, no
  ``rederive_pending`` source).
* ``G_STMT``: the check of ``G_COPY``'s epoch and erase list written into the function's own
  statements, for statements that take the fence lock themselves (FalkorDB's fence lock is not
  reentrant, so they cannot run under ``execute_copy_fenced``). Every statement that locks the
  fence carries ``fence_idle_cypher`` and compares ``erasure_epoch`` with ``$read_epoch``. No
  source or anchor marker check.
* ``G_FENCED``: ``run_fenced`` / ``check_fence`` post-claim write.
* ``G_PUBLISH``: runs inside the fork's publish transaction (``MenhirPublishFence`` extras).
* ``EXEMPT``: needs no gate; the note names why (erase path, one-off migration, tooling, fresh text
  with no erased source, or a property that is not memory text).
* ``UNFENCED``: a current violator. The note MUST start with ``R2 <finding>``, ``P5 <item>``,
  ``owner-accepted: <reason>`` or ``UNTRIAGED: <why>``. The count only shrinks.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = ["COPIERS", "CopierEntry", "Gate"]


class Gate(str, Enum):
    G_Q = "G-q"
    G_CREATE = "G-create"
    G_COPY = "G-copy"
    G_STMT = "G-statement"
    G_FENCED = "G-fenced"
    G_PUBLISH = "G-publish"
    EXEMPT = "exempt"
    UNFENCED = "UNFENCED"


@dataclass(frozen=True)
class CopierEntry:
    module: str  # dotted module name
    function: str  # qualname, or "<module>" for module-level statements and unused constants
    sources: str  # what text it copies from
    gate: Gate
    note: str
    #: (module, qualname) of the function that runs the statement, when ``function`` only builds its
    #: text. The lint then looks for the gate's evidence there.
    gate_at: tuple[str, str] | None = None


_I = "menhir.infrastructure."
_S = "menhir.services."

#: R1.1's Entity allowlist is open-ended (every property not listed is text). These properties are
#: not memory text but are not in ENTITY_STRUCTURAL_PROPERTIES yet, so their writers are listed.
_AL = "Not memory text; listed only because ENTITY_STRUCTURAL_PROPERTIES lacks "

COPIERS: tuple[CopierEntry, ...] = (
    # ------------------------------------------------------------------ gated
    CopierEntry(
        _I + "episode_lifecycle_evidence", "EvidenceProjectionMixin.create_evidence_projection",
        "TurnEvidence text of an existing turn", Gate.G_CREATE,
        "fence lock + erasing_ops = 0 + markers on turn and projection + created_epoch "
        "(episode_lifecycle_evidence.py, lane G class 2 #13)",
    ),
    CopierEntry(
        _I + "episode_lifecycle_self", "EpisodeSelfMixin.ensure_self_entity",
        "fixed self-entity summary", Gate.G_CREATE,
        "fence lock + erasing_ops + created_epoch (lane G class 2 #14)",
    ),
    CopierEntry(
        _I + "graphiti_edge_invalidation", "kept_conflict_statement",
        "kept and cause edge facts of one extraction", Gate.G_PUBLISH,
        "runs as an after_write extra inside the fenced publish tx; the outside-tx path "
        "(claim_fence is None) has 0 production constructors (lane G class 1). Cascade deletion of "
        "these nodes is CF-331 (R2), a separate gap",
    ),
    CopierEntry(
        _I + "anchored_time_persist", "persist_statement",
        "time_expression of an extracted edge", Gate.G_PUBLISH,
        "persist_anchored_time_in_tx runs inside the fenced publish tx; persist_anchored_time "
        "outside the tx is reachable only when claim_fence is None (0 production constructors)",
    ),
    CopierEntry(
        _I + "mention_surfaces", "surfaces_after_write_extra",
        "surfaces property on MENTIONS edges", Gate.G_PUBLISH,
        "runs as an after_write extra inside the fenced publish tx",
    ),
    CopierEntry(
        _I + "neo4j_backend.timeline_replay", "TimelineReplayMixin.restore_replay_episode_metadata",
        "queue-node metadata and TurnEvidence of a source episode", Gate.EXEMPT,
        "bench-only replay into an isolated target graph after the CLI verifies its identity "
        "and checks the source erasure markers (#469 Phase 4b)",
    ),
    CopierEntry(
        _I + "base.graph_writes", "write_replay_loose_turns",
        "unadmitted TurnEvidence of a source namespace", Gate.EXEMPT,
        "bench-only migration into the same disposable target as replay seeding (#469 proof 8)",
    ),
    CopierEntry(
        _I + "base.graph_writes", "write_replay_verbatim_episodes",
        "verbatim-skipped queue nodes of a source namespace", Gate.EXEMPT,
        "bench-only migration into a disposable target after its projection is READY (#469 proof 8)",
    ),
    CopierEntry(
        _I + "falkor_backend.timeline_replay", "TimelineReplayMixin.restore_replay_episode_metadata",
        "queue-node metadata and TurnEvidence of a source episode", Gate.EXEMPT,
        "replay into a disposable target after the CLI verifies the source markers and target",
    ),
    CopierEntry(
        _I + "falkor_backend._consolidation_cypher_decay", "compress_node_falkor",
        "entity content read before the scrub", Gate.G_COPY,
        "native implementation of R2 CF-338 with the same epoch, marker and rederive guards",
    ),
    CopierEntry(
        _I + "falkor_backend._consolidation_cypher_decay", "complete_rehydration_falkor",
        "merged text over an archived original", Gate.G_COPY,
        "native implementation of R2 CF-338 checks source markers and in-flight erasure",
    ),
    CopierEntry(
        _I + "falkor_backend.lifecycle_and_repairs", "FalkorCandidateRepository.create_candidate",
        "candidate text supplied by the caller", Gate.EXEMPT,
        "fresh caller-supplied text with a new identifier and no graph source",
    ),
    CopierEntry(
        _I + "falkor_backend.lifecycle_and_repairs", "FalkorCandidateRepository.promote_candidate",
        "the candidate's own content copied to its summary", Gate.EXEMPT,
        "the write stays on the existing candidate so deletion removes both fields",
    ),
    CopierEntry(
        _I + "falkor_backend.lifecycle_and_repairs", "FalkorVerifierRepository.flag_referencing_beliefs",
        "verifier configuration display string", Gate.EXEMPT,
        "the review reason comes from the verifier configuration and has no memory source",
    ),
    CopierEntry(
        _I + "falkor_backend.lifecycle_and_repairs", "FalkorVerifierRepository._adopt_verifier",
        "verifier display name on a legacy verifier adopted in place", Gate.EXEMPT,
        "the fallback name is built from the configured subject, counter and kind; coalesce keeps "
        "the node's own existing name, so no text is copied from another node or a memory source",
    ),
    CopierEntry(
        _I + "falkor_backend.todos_and_artifacts_artifacts", "FalkorArtifactRepository.create_artifact",
        "artifact summary and body supplied by the caller", Gate.EXEMPT,
        "fresh caller-supplied text with a new identifier and no graph source",
    ),
    CopierEntry(
        _I + "falkor_backend.todos_and_artifacts_todo_create", "FalkorTodoCreateMixin.create_todo",
        "todo text supplied by the caller", Gate.EXEMPT,
        "fresh caller-supplied text with a new identifier and no graph source",
    ),
    # ------------------------------------------------------------------ R2 / P5 violators
    CopierEntry(
        _I + "episode_maintenance", "EpisodeMaintenanceRepository.create_raw_capture_entity",
        "episode content read before the seal", Gate.G_COPY,
        "R2 CF-327: one MERGE+MENTIONS statement under execute_copy_fenced (source = episode "
        "uuid; the epoch the caller read with the content is required); episode must exist "
        "untombstoned",
    ),
    CopierEntry(
        _I + "consolidation_queries_decay", "DecayMixin.compress_node",
        "entity content read by decay before the scrub", Gate.G_COPY,
        "R2 CF-338: fetch_decay_candidates reads fence key+epoch with the content and skips "
        "rederive_pending; the write runs under execute_copy_fenced and NOT rederive_pending",
    ),
    CopierEntry(
        _I + "consolidation_queries_decay", "DecayMixin.complete_rehydration",
        "merged LLM text over an archived original", Gate.G_COPY,
        "R2 CF-338: a content write runs under execute_copy_fenced with the node and the "
        "context's source as sources, the epoch read with the rehydration state, and NOT "
        "rederive_pending",
    ),
    CopierEntry(
        _I + "consolidation_queries_resolve", "ConflictResolveMixin.resolve_conflict_group",
        "content of the kept and removed entities, read in earlier statements", Gate.G_COPY,
        "R2 CF-332: epoch read before keep/removed content; absorption write under "
        "execute_copy_fenced with the kept and removed uuids as sources and the other group "
        "members as anchors; records absorbed_from for the erase",
    ),
    CopierEntry(
        _I + "correlation_queries_split", "CorrelationSplitMixin.split_entity",
        "the original entity's silo properties and the copied retention provenance text of its "
        "picked episodes", Gate.G_COPY,
        "P5: ONE statement runs under execute_copy_fenced with O and the picked episodes as "
        "sources (fence lock + markers on every source + erasing_ops in flight refuse); no epoch "
        "is read with them, so only the epoch comparison is skipped -- the name comes from the "
        "operator, not from text read earlier, and a completed namespace erase leaves no O to "
        "match",
    ),
    CopierEntry(
        _I + "correlation_queries_split", "CorrelationSplitMixin.undo_split_entity",
        "the split node's own MENTIONS and fact text moved back onto the original", Gate.G_COPY,
        "P5: ONE statement runs under execute_copy_fenced with O and the split node as sources "
        "(fence lock + markers on both + erasing_ops in flight refuse); no epoch is read with "
        "them, so only the epoch comparison is skipped -- the text moved back is the split "
        "node's own, and a completed namespace erase leaves no O to match. A picked episode "
        "erased since the split is not a source, so it cannot block the undo",
    ),
    CopierEntry(
        _I + "base.graph_writes", "write_edge_facts",
        "in-memory fact of every extracted or resumed edge", Gate.G_FENCED,
        "P5 lane G G-3: written under run_fenced with the gate epoch read before the facts, and "
        "NOT rederive_pending; claim is None has 0 production constructors",
    ),
    CopierEntry(
        _I + "correlation_queries_merge", "CorrelationMergeMixin.merge_entity",
        "absorbed entity summary/content/merge_audit read in phase 1", Gate.G_COPY,
        "ADR 0028 step 3: phase 2 runs under execute_copy_fenced with survivor and absorbed as "
        "sources and the epoch the coordinator read before the snapshot",
    ),
    CopierEntry(
        _I + "correlation_queries_snapshots", "CorrelationSnapshotMixin.restore_merge_snapshot",
        "merge snapshot (properties of absorbed node and moved edges)", Gate.G_COPY,
        "ADR 0028 step 3: the restore runs under execute_copy_fenced with the survivor as source, "
        "every uuid the snapshot mentions as anchors and the epoch read before the snapshot",
    ),
    CopierEntry(
        _I + "base.graph_writes", "write_turn_evidence",
        "new turn text for a turn_key", Gate.G_COPY,
        "Write admission with NEW_TEXT and the stored turn_key: refused while an erase is listed, "
        "when an erase recorded the key, or when the turn under it carries an ErasureMarker",
    ),
    CopierEntry(
        _I + "typed_assertion_models", "_record_cypher",
        "stated span and value of a turn read before the seal", Gate.G_COPY,
        "ADR 0028 step 3: record_assertion runs the statement under execute_copy_fenced with the "
        "grounding episode or turn as source and the epoch read before "
        "the source; the statement keeps its own marker predicate",
        gate_at=(_I + "typed_assertion_write_repository",
                 "TypedAssertionWriteMixin.record_assertion"),
    ),
    CopierEntry(
        _I + "memory_queries_rederive", "DerivedRederiveMixin.apply_derived_rederive",
        "re-derived summary and fact text", Gate.G_COPY,
        "P5 lane G C-05 / S1 audit 07: every branch runs under execute_copy_fenced with the "
        "loaded fence_key and epoch (cited episodes as sources; the only caller that passes "
        "repairs_flagged) plus the item CAS; the load returns fenced=True (no sources) for a "
        "sealed source or an erase in flight",
    ),
    CopierEntry(
        _I + "candidate_write_repository", "write_approved_candidate",
        "approved candidate row quotes copied into new TurnEvidence and TypedAssertion text",
        Gate.G_COPY,
        "E3b approval saga: ONE statement runs under execute_copy_fenced with the candidate and "
        "the evidence turn as sources and the subject as an anchor (fence lock + epoch vs "
        "read_epoch + erasing_ops + marker checks), then flips the candidate; a sealed source or "
        "an erase in flight refuses, and a claim with no stored epoch writes nothing",
    ),
    CopierEntry(
        _I + "view_write_repository_write", "ViewWriteVersionMixin._write_version",
        "view text derived from live evidence episodes", Gate.G_STMT,
        "after the fence lock each statement requires no listed erase and, for text read from "
        "memory, an unmoved epoch (NEW_TEXT skips the epoch only). No erase-marker check: an erase "
        "deletes a source's assertions in its own statement, so a later read cannot return them, "
        "and the self entity's old marker is permanent, so requiring none would block every "
        "rebuild. Contributor turns are locked through guard_fence_keys and checked by "
        "generation. The METRIC unchanged-value touch takes no lock and writes lifecycle stamps "
        "only",
    ),
    CopierEntry(
        _I + "view_write_repository_fact_provenance", "ViewWriteFactProvenanceMixin._refresh_fact_provenance",
        "view provenance refresh (n += $refresh)", Gate.G_STMT,
        "same epoch and listed-erase check in the statement as _write_version; no marker check, "
        "for the same reason",
    ),
    CopierEntry(
        _I + "view_write_repository_fact_provenance", "ViewWriteFactProvenanceMixin._replace_fact_provenance",
        "view provenance replace (n += $refresh)", Gate.G_STMT,
        "same epoch and listed-erase check in the statement as _write_version; no marker check, "
        "for the same reason",
    ),
    CopierEntry(
        _I + "verifier_repository", "VerifierRepository.flag_referencing_beliefs",
        "verifier display string appended to review_reason", Gate.EXEMPT,
        "display is the raw probed config value (verifier_sync.env_key_executor), never memory "
        "text",
    ),
    CopierEntry(
        "scripts.repair_embedding_dimensions", "_reembed_relationships",
        "current fact of each edge, written by elementId", Gate.UNFENCED,
        "P5 plan v2 3.6 operator script: needs G-copy or an owner-accepted reason",
    ),
    CopierEntry(
        "scripts.replay_fold_flags", "main",
        "episode content replayed from a file into new Episodic nodes", Gate.UNFENCED,
        "P5 plan v2 3.6 operator script (replay_fold_flags.py:226): needs G-copy or an "
        "owner-accepted reason",
    ),
    CopierEntry(
        "scripts.falkordblite_prepared_materialization", "real_view_statement",
        "synthetic view materialization proof query on disposable FalkorDBLite temp graph",
        Gate.EXEMPT,
        "isolated #109 compatibility proof helper; never invoked by production runtime",
    ),
    CopierEntry(
        "scripts.falkordblite_prepared_proof", "production_schema_proofs",
        "synthetic schema proof query on disposable FalkorDBLite temp graph",
        Gate.EXEMPT,
        "isolated #109 compatibility proof helper; never invoked by production runtime",
    ),
    # ------------------------------------------------------------------ exempt: erase path
    CopierEntry(
        _I + "memory_queries_retention", "MemoryRetentionMixin.retire_memory",
        "operator-supplied retire reason (memory_retired_reason)", Gate.G_Q,
        "probe and write refuse a node or episode-pair member with an erase marker, erased_at or "
        "deleted_by_user (marker_absent_cypher); erasure scrubs the reason as Entity text",
    ),
    CopierEntry(
        _I + "memory_queries_derived", "DerivedErasureMixin._derived_edge_body",
        "scrub statement (blank fact, drop anchored-time keys)", Gate.EXEMPT,
        "erase path: the edge scrub writes blanks and sets rederive_pending; the key removal is "
        "rendered by the dialect (remove_keys)",
    ),
    CopierEntry(
        _I + "memory_queries_derived", "DerivedErasureMixin._derived_entity_write",
        "the shared entity's own structural keys and blanked summary", Gate.EXEMPT,
        "erase path itself: the entity scrub blanks the summary, then keeps only the structural "
        "keys and rederive state (dialect keep_only_keys: a map replace on FalkorDB, which has no "
        "dynamic REMOVE)",
    ),
    CopierEntry(
        _I + "memory_queries_derived", "DerivedErasureMixin._holder_scrub_fragment",
        "erased memory's holders", Gate.EXEMPT,
        "erase path itself: scrubs and deletes holders under the seal",
    ),
    CopierEntry(
        _I + "cypher_dialect", "CypherDialect.remove_keys",
        "the property keys a caller names (anchored-time keys on a scrubbed fact edge)", Gate.EXEMPT,
        "erase path renderer: emits the key removal the derived erasure scrub embeds; the caller "
        "(memory_queries_derived._derived_edge_body) is registered",
    ),
    CopierEntry(
        _I + "cypher_dialect", "CypherDialect.keep_only_keys",
        "every non-structural entity key (free text, Graphiti custom attributes)", Gate.EXEMPT,
        "erase path renderer: emits the CF-330 keep-only scrub the derived erasure embeds; the caller "
        "(memory_queries_derived._derived_entity_write) is registered",
    ),
    CopierEntry(
        _I + "memory_queries_namespace_erase", "NamespaceEraseMixin.scrub_merge_audit_for_episodes",
        "merge_audit entries naming erased episodes", Gate.EXEMPT,
        "erase path itself: rewrites merge_audit with the erased marker",
    ),
    # ------------------------------------------------------------------ exempt: fresh text
    CopierEntry(
        _I + "episode_lifecycle_pending", "PendingEpisodeMixin.create_pending_episode",
        "new memory text from the ingest caller, or an approved candidate's quotes", Gate.G_COPY,
        "every write runs under execute_copy_fenced and the client's ingest_key is checked as a "
        "retry key; with copy_source (candidate approval) epoch from the ingest claim, source = the "
        "candidate; without it NEW_TEXT, the text being fresh from the caller under a new uuid4",
    ),
    CopierEntry(
        _I + "artifact_repository", "ArtifactRepository.create_artifact",
        "artifact summary and body from the caller", Gate.EXEMPT,
        "new caller-supplied artifact text with a fresh uuid; no erased source",
    ),
    CopierEntry(
        _I + "candidate_repository", "CandidateRepository.create_candidate",
        "candidate content from the caller", Gate.EXEMPT,
        "new caller-supplied text (MCP add_candidate -> backend create_candidate); lane G O-8 "
        "asked whether any internal caller builds it from episodes; only the MCP/backend callers "
        "were found by grep",
    ),
    CopierEntry(
        _I + "candidate_repository", "CandidateRepository.promote_candidate",
        "the candidate's own content copied to its own empty summary on approval", Gate.EXEMPT,
        "same node and same caller-supplied text as create_candidate (#431): no episode text is "
        "read, and deleting the node removes both properties",
    ),
    CopierEntry(
        _I + "temporal_repository", "TemporalRepository.create_temporal",
        "temporal item text from the caller", Gate.EXEMPT,
        "new caller-supplied text with a fresh uuid (lane G class 2 #29)",
    ),
    CopierEntry(
        _I + "todo_repository_create", "TodoCreateMixin.create_todo",
        "todo text from the caller", Gate.EXEMPT,
        "new caller-supplied text with a fresh uuid; no erased source",
    ),
    # ------------------------------------------------------------------ exempt: not memory text
    CopierEntry(
        _I + "structure_queries_writes", "StructureWritesMixin._merge_entity",
        "code-structure entities built from files on disk", Gate.EXEMPT,
        "structure graph from repository files, not memory (lane G class 2 #27)",
    ),
    CopierEntry(
        _I + "structure_queries_writes", "StructureWritesMixin._merge_entities_batch",
        "code-structure entities from disk", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_writes", "StructureWritesMixin._merge_symbols_batch",
        "code symbols from disk", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_writes", "StructureWritesMixin._write_calls_edge",
        "code call-graph from disk", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_writes", "StructureWritesMixin._write_contains_repo_edge",
        "code containment from disk", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "schema", "_node_defaults_queries",
        "default values for missing properties", Gate.EXEMPT,
        "one-off schema migration of defaults (session_id, user_id, edge_count, emotions); "
        + _AL + "those names",
    ),
    CopierEntry(
        _I + "schema", "get_scalar_state_activation_queries",
        "a node's own name/summary moved to view_name/view_summary", Gate.EXEMPT,
        "one-off activation migration: moves a node's own text between its properties, no new copy",
    ),
    CopierEntry(
        "scripts.smoke.hook_center_stale_lane_smoke_backend", "Neo4jBackend.create_fixture",
        "smoke fixture entity", Gate.EXEMPT, "test/bench tooling: creates a synthetic smoke entity",
    ),
)
