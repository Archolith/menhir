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
  with no erased source, a MATCH-based update of a node that must still exist, or a property that
  is not memory text), and says why its text cannot come from an erased source or a retry.
* ``UNFENCED``: a current violator at the recorded ceiling. No ``menhir.*`` module may have one:
  the remaining entries are owner-accepted operator scripts and their note MUST start with
  ``owner-accepted: <reason>``. The count only shrinks.

``MOVERS`` is a separate registry: every function that writes ``subject_uuid`` on a
``TypedAssertion`` or ``TypedAssertionHead``, which can carry a claim out of what an erase is
deleting. The same lint discovers them and accepts two gates:

* ``G_COPY``: as above.
* ``G_MOVE``: each moving statement itself locks the fence, then matches the claims again and checks
  the fence is idle, all before its first move.

``EXEMPT`` is for code outside ``menhir.*`` only, and its note says why.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

__all__ = ["COPIERS", "MOVERS", "CopierEntry", "Gate"]


class Gate(str, Enum):
    G_Q = "G-q"
    G_CREATE = "G-create"
    G_COPY = "G-copy"
    G_STMT = "G-statement"
    G_FENCED = "G-fenced"
    G_PUBLISH = "G-publish"
    G_MOVE = "G-move"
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
        "candidate text supplied by the caller", Gate.G_COPY,
        "runs under execute_copy_fenced with NEW_TEXT and the candidate retry key "
        "(CANDIDATE_KEY, candidate_stored_key); the text is fresh caller input under a new "
        "uuid4 and the write copies no graph source",
    ),
    CopierEntry(
        _I + "falkor_backend.lifecycle_and_repairs", "FalkorCandidateRepository.promote_candidate",
        "the candidate's own content copied to its summary", Gate.EXEMPT,
        "MATCH-based SET on the candidate node itself (scope='CANDIDATE'): the only text written "
        "is that node's own content copied to its own empty summary, so no erased source is read "
        "(an erased candidate matches nothing) and a retry copies the same node's own text; "
        "deleting the node removes both fields",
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
        "artifact summary and body supplied by the caller", Gate.G_COPY,
        "ONE statement runs under execute_copy_fenced with NEW_TEXT (fence key = the default "
        "namespace; the artifact is written with group_id ''); the text is fresh caller input "
        "under a new artifact uuid and no retry key, source or anchor is read from the graph",
    ),
    CopierEntry(
        _I + "falkor_backend.todos_and_artifacts_todo_create", "FalkorTodoCreateMixin.create_todo",
        "todo text, its reminder and its location rows supplied by the caller", Gate.G_COPY,
        "one execute_copy_fenced admission (NEW_TEXT, anchor = the source episode) around the "
        "todo, its TEMPORAL reminder, CREATED_FROM and the location writes",
    ),
    CopierEntry(
        _I + "falkor_backend.todos_and_artifacts_todo_create", "FalkorTodoCreateMixin._location_clause",
        "TodoLocation rows derived from the caller's code_ref", Gate.G_COPY,
        "runs inside create_todo's execute_copy_fenced admission as the location part of its ONE "
        "statement; this helper only builds that statement's clause text",
        gate_at=(_I + "falkor_backend.todos_and_artifacts_todo_create",
                 "FalkorTodoCreateMixin.create_todo"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_write", "WriteMixin._create_artifact_body",
        "WorkArtifact title and status text from the caller", Gate.G_COPY,
        "runs inside WriteMixin.create_artifact's execute_copy_fenced admission (NEW_TEXT); the "
        "statement text lives in this helper, run on the admitted tx (Neo4j) or write plan (FalkorDB)",
        gate_at=(_I + "base.work_artifact_base_write", "WriteMixin.create_artifact"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_write", "WriteMixin._write_source",
        "ArtifactSource locator properties supplied by the caller", Gate.G_COPY,
        "runs inside WriteMixin.create_artifact's execute_copy_fenced admission (NEW_TEXT); the "
        "statement text lives in this helper, run on the admitted tx (Neo4j) or write plan (FalkorDB)",
        gate_at=(_I + "base.work_artifact_base_write", "WriteMixin.create_artifact"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_write", "WriteMixin._write_locations",
        "ArtifactLocation rows derived from the caller's code_refs", Gate.G_COPY,
        "runs inside WriteMixin.create_artifact's execute_copy_fenced admission (NEW_TEXT); the "
        "statement text lives in this helper, run on the admitted tx (Neo4j) or write plan (FalkorDB)",
        gate_at=(_I + "base.work_artifact_base_write", "WriteMixin.create_artifact"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_write", "WriteMixin._write_shape",
        "shape verdict codes of the caller's document", Gate.G_COPY,
        "runs inside WriteMixin.create_artifact's execute_copy_fenced admission (NEW_TEXT); the "
        "statement text lives in this helper, run on the admitted tx (Neo4j) or write plan (FalkorDB)",
        gate_at=(_I + "base.work_artifact_base_write", "WriteMixin.create_artifact"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_write", "WriteMixin.relocate_source",
        "new locator and version of an existing ArtifactSource", Gate.EXEMPT,
        "MATCH-based SET on an ArtifactSource that must still exist (MATCH (a:WorkArtifact)"
        "-[:EMBODIED_IN]->(s:ArtifactSource)); it writes the caller's new locator/version legs "
        "and last_seen_at, never reads memory text, so its text cannot come from an erased "
        "source, and a retry writes the same caller-supplied locator",
    ),
    CopierEntry(
        _I + "base.work_artifact_base_register", "RegisterMixin._register_body",
        "work artifact, its embodiment and locator from the caller", Gate.G_COPY,
        "run inside register_work_artifact's execute_copy_fenced admission (NEW_TEXT), around "
        "both idempotency lookups, the create body and the source observation write; the fence "
        "key is the artifact's normalized namespace",
        gate_at=(_I + "base.work_artifact_base_register", "RegisterMixin.register_work_artifact"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_register", "RegisterMixin.attach_artifact_source",
        "ArtifactSource locator properties supplied by the caller", Gate.G_COPY,
        "runs inside _admit_artifact_write's execute_copy_fenced admission (NEW_TEXT, fence key "
        "read from the stored artifact's namespace; an absent artifact writes nothing)",
        gate_at=(_I + "base.work_artifact_base_register",
                 "RegisterMixin._admit_artifact_write"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_declarations", "DeclarationMixin.declare_from_frontmatter",
        "declared frontmatter raw_target text", Gate.G_COPY,
        "runs inside _admit_artifact_write's execute_copy_fenced admission (NEW_TEXT); the MERGE "
        "on (owner, key, raw_target) is the creating write",
        gate_at=(_I + "base.work_artifact_base_register",
                 "RegisterMixin._admit_artifact_write"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_declarations", "DeclarationMixin.record_shape",
        "shape verdict codes of a document on disk", Gate.EXEMPT,
        "MATCH-based SET on a WorkArtifact that must still exist; it writes only the recomputed "
        "shape verdict (status enum and finding codes) from the document bytes, so its text "
        "cannot come from an erased source, and a retry recomputes the same verdict",
    ),
    CopierEntry(
        _I + "base.work_artifact_base_questions", "QuestionMixin.add_open_questions",
        "open-question text supplied by the caller", Gate.G_COPY,
        "runs inside _admit_artifact_write's execute_copy_fenced admission (NEW_TEXT) and "
        "creates the OpenQuestion rows on the existing artifact",
        gate_at=(_I + "base.work_artifact_base_register",
                 "RegisterMixin._admit_artifact_write"),
    ),
    CopierEntry(
        _I + "base.work_artifact_base_sources", "SourceMixin.refresh_artifact_source",
        "re-observed integrity and locator of an existing ArtifactSource", Gate.EXEMPT,
        "MATCH-based SET on an ArtifactSource that must still exist; it writes only the freshly "
        "observed properties and last_seen_at, no memory text is read, so its text cannot come "
        "from an erased source, and a retry writes the same observation",
    ),
    CopierEntry(
        _I + "base.work_artifact_base_sources", "SourceMixin.relocate_artifact_source",
        "new locator, medium and observation of an existing ArtifactSource", Gate.EXEMPT,
        "MATCH-based SET on an ArtifactSource that must still exist, guarded by the old locator "
        "and expected integrity; it writes the caller's new locator and observation, no memory "
        "text is read, so its text cannot come from an erased source and a retry is refused as "
        "stale once the locator moved",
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
        "members as anchors; records absorbed_from and absorbed_via for the erase",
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
        "search vector of the edge's own current fact, matched by element id", Gate.UNFENCED,
        "owner-accepted: the statement SETs only r.fact_embedding, and its MATCH requires "
        "the same relationship element id, the same uuid, both endpoint uuids and r.fact = $fact, so it replaces "
        "the search vector of a fact that is still there with the same text and never writes "
        "erased or altered text; the vector is recomputed from that live text (operator script)",
    ),
    CopierEntry(
        "scripts.backfill_todo_locations", "replace_locations",
        "TodoLocation rows parsed from the todo's own code_ref", Gate.G_COPY,
        "one execute_copy_fenced admission (NEW_TEXT) per todo, keyed on the todo's namespace; "
        "both statements MATCH the todo, so an erased todo gets no location",
    ),
    CopierEntry(
        "scripts.replay_fold_flags", "main",
        "episode content replayed from a file into new Episodic nodes", Gate.UNFENCED,
        "owner-accepted: bench replay into a throwaway namespace on the ephemeral test Neo4j "
        "(MENHIR_TEST_NEO4J_URI, docker-compose.test.yml, tmpfs); main refuses to run when the "
        "target host:port equals NEO4J_URI (the configured production graph) or the read-only "
        "LME source (operator script)",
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
        _I + "view_erase_blank", "blank_view_text",
        "the dependent View's own kept properties, with its text emptied", Gate.EXEMPT,
        "erase path renderer: emits the shared keep-list SET that blanks every erased dependent "
        "View (the emptied text properties written as '', the node's own kept properties "
        "re-assigned, no text copied from evidence); the callers (memory_queries_erasure, "
        "memory_queries_namespace_erase, turn_evidence_repository_purge and "
        "falkor_backend._turn_evidence_cypher_purge) are registered",
    ),
    CopierEntry(
        _I + "memory_queries_namespace_erase", "NamespaceEraseMixin.scrub_merge_audit_for_episodes",
        "merge_audit entries naming erased episodes", Gate.EXEMPT,
        "erase path itself: rewrites merge_audit with the erased marker",
    ),
    CopierEntry(
        _I + "memory_queries_namespace_erase",
        "NamespaceEraseMixin._compare_and_set_merge_audit",
        "merge_audit entries naming erased targets or episodes", Gate.EXEMPT,
        "erase path itself: the pre-erase scrub's rewrite of merge_audit with the erased marker",
    ),
    # ------------------------------------------------- exempt: repair receipts and intents
    CopierEntry(
        _I + "memory_queries_erasure",
        "MemoryErasureMixin._view_cleanup_block",
        "the retired View's kind, key, predicate and domain", Gate.EXEMPT,
        "erase path itself: leaves a repair receipt for the View it retires. The key, "
        "predicate and domain are stored for scalar kinds only, whose rebuild needs them; "
        "other kinds store NULL",
    ),
    CopierEntry(
        _I + "memory_queries_namespace_erase",
        "NamespaceEraseMixin.delete_namespace_with_scalar_cascade",
        "the retired View's kind, key, predicate and domain", Gate.EXEMPT,
        "erase path itself: leaves a repair receipt for the View it retires. The key, "
        "predicate and domain are stored for scalar kinds only, whose rebuild needs them; "
        "other kinds store NULL",
    ),
    CopierEntry(
        _I + "turn_evidence_repository_purge",
        "TurnEvidencePurgeMixin.purge_namespace",
        "the retired View's kind, key, predicate and domain", Gate.EXEMPT,
        "erase path itself: leaves a repair receipt for the View it retires. The key, "
        "predicate and domain are stored for scalar kinds only, whose rebuild needs them; "
        "other kinds store NULL",
    ),
    CopierEntry(
        _I + "falkor_backend._turn_evidence_cypher_purge",
        "_apply_view_writes",
        "the retired View's kind, key, predicate and domain", Gate.EXEMPT,
        "erase path itself: leaves a repair receipt for the View it retires. The key, "
        "predicate and domain are stored for scalar kinds only, whose rebuild needs them; "
        "other kinds store NULL",
    ),
    CopierEntry(
        _I + "view_erase_cleanup",
        "write_clear_receipts",
        "nothing: clears names on old receipts", Gate.EXEMPT,
        "erase cleanup: only blanks the name fields of receipts an earlier erase left",
    ),
    CopierEntry(
        _I + "view_projection_repair",
        "ViewProjectionRepairRepository.claim_pending",
        "the receipt's own fields", Gate.EXEMPT,
        "MATCH-based SET on an existing receipt: copies the receipt's own key, predicate and "
        "domain into its claimed_ fields; from the View it names it fills only a missing "
        "namespace, subject uuid and subtype",
    ),
    CopierEntry(
        _I + "falkor_backend.repairs_and_bindings",
        "FalkorViewProjectionRepairRepository.claim_pending",
        "the receipt's own fields", Gate.EXEMPT,
        "MATCH-based SET on an existing receipt: copies the receipt's own key, predicate and "
        "domain into its claimed_ fields; from the View it names it fills only a missing "
        "namespace, subject uuid and subtype",
    ),
    CopierEntry(
        _I + "view_projection_repair",
        "ViewProjectionRepairRepository.produce_scalar_rebuild_receipts",
        "the kind and subject uuid of a rebuild target", Gate.EXEMPT,
        "fixed text: view_key is 'ingest-apply:' plus the kind and subject uuid, predicate "
        "and domain are empty. The statement also creates nothing while the fence lists an "
        "erase",
    ),
    CopierEntry(
        _I + "falkor_backend.repairs_and_bindings",
        "FalkorViewProjectionRepairRepository.produce_scalar_rebuild_receipts",
        "the kind and subject uuid of a rebuild target", Gate.EXEMPT,
        "fixed text: view_key is 'ingest-apply:' plus the kind and subject uuid, predicate "
        "and domain are empty. The statement also creates nothing while the fence lists an "
        "erase",
    ),
    CopierEntry(
        _I + "evidence_publication_intents",
        "EvidencePublicationIntentRepository.begin",
        "the queued episode's name and claimed source", Gate.EXEMPT,
        "cannot run today: require_activation refuses without the tombstone digest and "
        "artifact manifest services, and no production code supplies them. It locks the fence "
        "but does not check for an erase, so it needs a gate before it is switched on (#895)",
    ),
    CopierEntry(
        _I + "falkor_backend.publication_and_counting",
        "FalkorEvidencePublicationIntentRepository.begin",
        "the queued episode's name and claimed source", Gate.EXEMPT,
        "cannot run today: require_activation refuses without the tombstone digest and "
        "artifact manifest services, and no production code supplies them. It locks the fence "
        "but does not check for an erase, so it needs a gate before it is switched on (#895)",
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
        "artifact summary and body from the caller", Gate.G_COPY,
        "ONE statement runs under execute_copy_fenced with NEW_TEXT (fence key = the default "
        "namespace; the artifact is written with group_id ''); fresh caller text under a new "
        "uuid, no retry key, source or anchor is read from the graph",
    ),
    CopierEntry(
        _I + "candidate_repository", "pending_candidate_refresh",
        "updated evidence from the scanner for a pending candidate", Gate.G_COPY,
        "Query builder shared by CandidateRepository.create_candidate and the separately "
        "registered FalkorCandidateRepository.create_candidate. Both check the candidate retry "
        "key under execute_copy_fenced with NEW_TEXT. MATCH cannot recreate a rejection.",
        gate_at=(_I + "candidate_repository", "CandidateRepository.create_candidate"),
    ),
    CopierEntry(
        _I + "candidate_repository", "CandidateRepository.create_candidate",
        "candidate content from the caller", Gate.G_COPY,
        "runs under execute_copy_fenced with NEW_TEXT and the candidate retry key "
        "(CANDIDATE_KEY, candidate_stored_key); the text is fresh caller-supplied input under a "
        "new uuid4 (MCP add_candidate -> backend create_candidate) and no graph source is read",
    ),
    CopierEntry(
        _I + "candidate_repository", "CandidateRepository.promote_candidate",
        "the candidate's own content copied to its own empty summary on approval", Gate.EXEMPT,
        "MATCH-based SET on the candidate node itself (scope='CANDIDATE'): the only text written "
        "is the node's own content copied to its own empty summary, so it reads no erased source "
        "(an erased candidate matches nothing) and a retry copies the same node's own text; "
        "deleting the node removes both properties",
    ),
    CopierEntry(
        _I + "temporal_repository", "TemporalRepository.create_temporal",
        "temporal item text from the caller", Gate.G_COPY,
        "runs under execute_copy_fenced with NEW_TEXT and the caller's turn-evidence uuid as "
        "anchor; the text is fresh caller input under a new uuid4 (lane G class 2 #29)",
    ),
    CopierEntry(
        _I + "tool_event_repository", "ToolEventRepository.record_stale_anchor_verification",
        "verification notes, path and basis supplied by the caller", Gate.G_COPY,
        "ONE statement runs under execute_copy_fenced with NEW_TEXT and the memory uuid as an "
        "anchor (fence key = the normalized write namespace); the ownership MATCH on the memory "
        "precedes WITH m LIMIT 1 and the CREATE, so a missing or unowned memory writes nothing, "
        "and the text is fresh caller input under a uuid generated once outside work",
    ),
    CopierEntry(
        _I + "todo_repository_create", "TodoCreateMixin.create_todo",
        "todo text, its reminder and its location rows supplied by the caller", Gate.G_COPY,
        "one execute_copy_fenced admission (NEW_TEXT, anchor = the source episode) around the "
        "todo, its TEMPORAL reminder, CREATED_FROM and the location writes",
    ),
    CopierEntry(
        _I + "todo_repository_create", "TodoCreateMixin._write_locations",
        "TodoLocation rows derived from the caller's code_ref", Gate.G_COPY,
        "runs inside create_todo's execute_copy_fenced admission; its statement text lives in "
        "this helper, which takes the admitted tx as executor",
        gate_at=(_I + "todo_repository_create", "TodoCreateMixin.create_todo"),
    ),
    # ------------------------------------------------------------------ exempt: not memory text
    CopierEntry(
        _I + "structure_proof_bulk", "refresh_bulk",
        "local proof edges and artifact digests", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_proof_bulk", "repair_sources",
        "local proof targets from the active artifact", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_proofs", "publish_compiled_proofs",
        "local proof edges and hashes", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_proofs", "reconcile_sources",
        "theorem source fingerprint and freshness", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.delete_symbols_not_in",
        "retired symbol and caller status", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_queries_project", "ProjectWriteMixin.complete_project",
        "project publication metadata", Gate.EXEMPT, "derived code structure without memory text",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.open_folder_save",
        "code-structure project node from disk", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.mark_folders_pending",
        "folder-save marks on the project node", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.mark_folders_saved",
        "folder-save marks on the project node", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.set_folder_digest",
        "hash of a folder's code-structure rows", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.set_folder_digests",
        "hashes of folders' code-structure rows", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_folders", "FolderSaveMixin.set_project_rows_digest",
        "hash of the project's code-structure rows", Gate.EXEMPT, "structure graph from files, not memory",
    ),
    CopierEntry(
        _I + "structure_queries_index", "IndexMixin.note_fill",
        "paths and states of the background folder fill, on the project node", Gate.EXEMPT,
        "structure graph from files, not memory: a path is stored only when it is an indexed file or folder",
    ),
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
        _I + "structure_queries_adopt", "AdoptMixin._adopt_statements",
        "an existing structure edge's own properties, moved onto the kept duplicate row", Gate.EXEMPT,
        "structure graph, not memory: ON CREATE SET moved = properties(r) copies only the edge's "
        "own properties (ANCHORED_TO, REFERENCES_FILE, CALLS, CONTAINS_REPO); the target label is "
        "the fixed structure edge set the lint cannot bind, and dirty_at/structure_dirty move "
        "between the two rows of one path",
    ),
    CopierEntry(
        _I + "structure_queries_retire", "RetireMixin._retire_rows",
        "nothing: a removed file's row is retired", Gate.EXEMPT,
        "structure graph, not memory: sets a role constant and an empty test runner",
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

_MOVE_NOTE = (
    "one statement: locks the fence of every touched namespace in sorted order, matches again, "
    "writes only if all are idle"
)

#: Functions that move a claim or its head to another subject.
MOVERS: tuple[CopierEntry, ...] = (
    CopierEntry(
        _I + "typed_assertion_reconciliation",
        "TypedAssertionReconciliationMixin.rebind_assertions",
        "claims and heads of a merged or split-undone entity", Gate.G_MOVE, _MOVE_NOTE,
    ),
    CopierEntry(
        _I + "typed_assertion_reconciliation",
        "TypedAssertionReconciliationMixin.rebind_split_assertions",
        "claims and heads of a split entity", Gate.G_MOVE, _MOVE_NOTE,
    ),
    CopierEntry(
        _I + "typed_assertion_reconciliation",
        "TypedAssertionReconciliationMixin.restore_rebound_assertions",
        "claims and heads an unmerge returns to the absorbed entity", Gate.G_MOVE, _MOVE_NOTE,
    ),
    CopierEntry(
        _I + "typed_assertion_models", "_record_cypher",
        "subject of a new claim and its head, and adoption of a pending one", Gate.G_COPY,
        "record_assertion runs the statement under execute_copy_fenced",
        gate_at=(_I + "typed_assertion_write_repository",
                 "TypedAssertionWriteMixin.record_assertion"),
    ),
    CopierEntry(
        _I + "candidate_write_repository", "write_approved_candidate",
        "subject of an approved candidate's claim and head", Gate.G_COPY,
        "the one statement runs under execute_copy_fenced",
    ),
    CopierEntry(
        "scripts.falkordblite_prepared_proof", "production_schema_proofs",
        "copies of an invented fixture claim", Gate.EXEMPT,
        "proof script: writes only the invented claims of its own disposable database",
    ),
)
