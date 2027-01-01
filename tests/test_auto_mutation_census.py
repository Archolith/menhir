"""AST census: every automatic merge or delete path in src/menhir sits behind its switch.

Two lists are enforced against the source rather than trusted:

* every call that can merge or delete a memory must live in an allowlisted function that is gated
  (the function itself calls auto_merge_mode / auto_delete_mode), a pure delegate, or routed
  through a gated function. A new ungated caller fails here.
* every function or module/class constant holding a Cypher node delete must be classified, so a
  new delete path has to say whether it is automatic, operator-requested, derived or replay-only.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests import _census_corpus

pytestmark = pytest.mark.unit

SRC = Path(__file__).parents[1] / "src" / "menhir"

MERGE_GATE = "auto_merge_mode"
DELETE_GATE = "auto_delete_mode"

#: call target -> which switch must govern it
TARGETS = {
    "merge_entity": "merge",
    "merge": "merge",  # only `*.merge(survivor_uuid=...)`, see _call_targets
    "delete_entities_returning_uuids": "delete",
    "bridge_and_delete": "delete",
    "delete_session_nodes": "delete",
    "cleanup_orphan_episodes": "delete",
    "bridge_and_delete_falkor": "delete",
    "delete_entities_returning_uuids_falkor": "delete",
    "delete_session_nodes_falkor": "delete",
    "_orphan_query": "delete",
    "_run": "delete",  # only _run(kind="SESSION_TTL_DELETE"), see _call_targets
}

_MC = "services/merge_coordinator.py::MergeCoordinator"
_DC = "services/delete_coordinator.py::DeleteCoordinator"
_ADAPTER_CONSOLIDATION = "infrastructure/memory_graph_adapter_consolidation.py::ConsolidationMixin"
_ADAPTER_RESET = "infrastructure/memory_graph_adapter_episode_reset.py::EpisodeResetMixin"
_ADAPTER_MERGE = "infrastructure/memory_graph_adapter_merge.py::MergeMixin"

#: (target, call-site function) -> (how it is safe, why). "gated" = the function calls the
#: switch; "delegate" = the body only forwards; "via:<fn>" = routed through that gated function;
#: "internal" = covered by test_delete_coordinator_run_graph.
ALLOWED = {
    ("merge_entity", f"{_MC}._apply_owned"): (
        f"via:{_MC}._gate2_and_mode_abstention",
        "re-reads the decision and the merge switch immediately before the mutation "
        "(see test_merge_mutation_is_preceded_by_the_gate)"),
    ("merge_entity", f"{_ADAPTER_MERGE}.merge_entity"): (
        "delegate", "adapter forwards to the repository; its only caller is _apply_owned"),
    ("merge", "services/correlation_service.py::CorrelationService.classify_pair"): (
        f"via:{_MC}.merge", "hands the confirmed pair to the coordinator, which gates it"),
    ("delete_entities_returning_uuids", f"{_DC}._mutate_and_verify"): (
        "internal", "only reached from _run: delete_entity (operator) or the gated TTL entry"),
    ("delete_entities_returning_uuids", f"{_ADAPTER_MERGE}.delete_entities_returning_uuids"): (
        "delegate", "adapter forwards to the repository; its only caller is the coordinator"),
    ("_run", f"{_DC}.delete_expired_session_nodes"): (
        "gated", "off/propose return before any graph read or journal write"),
    ("bridge_and_delete", f"{_DC}._mutate_and_verify"): (
        "internal", "only reached from _run via the DECAY_DELETE kind; _run_decay gates delete_decayed_node"),
    ("bridge_and_delete", f"{_ADAPTER_CONSOLIDATION}.bridge_and_delete"): (
        "delegate", "adapter forwards to the repository; its only caller is DeleteCoordinator._mutate_and_verify"),
    ("delete_session_nodes", f"{_ADAPTER_CONSOLIDATION}.delete_session_nodes"): (
        "delegate", "adapter forwards to the repository; nothing else calls it"),
    ("cleanup_orphan_episodes",
     "services/lifecycle_consolidation.py::LifecycleConsolidationMixin._cleanup_orphan_episodes"): (
        "gated", "the one helper both consolidation call sites use"),
    ("cleanup_orphan_episodes", f"{_ADAPTER_RESET}.cleanup_orphan_episodes"): (
        "delegate", "adapter forwards to the repository"),
    ("cleanup_orphan_episodes",
     "infrastructure/neo4j_backend/factories.py::FactoriesMixin.episode_maintenance._Neo4jEpisodeMaintenanceFacade.cleanup_orphan_episodes"): (
        "delegate", "Neo4jBackend facade forwards to EpisodeMaintenanceRepository"),
    ("bridge_and_delete_falkor",
     "infrastructure/falkor_backend/consolidation.py::FalkorConsolidationRepository.bridge_and_delete"):
        ("internal", "native implementation of the adapter's gated decay delete"),
    ("delete_entities_returning_uuids_falkor",
     "infrastructure/falkor_backend/consolidation.py::FalkorConsolidationRepository.delete_entities_returning_uuids"):
        ("internal", "native implementation of the adapter's operator and gated TTL delete"),
    ("delete_session_nodes_falkor",
     "infrastructure/falkor_backend/consolidation.py::FalkorConsolidationRepository.delete_session_nodes"):
        ("internal", "native implementation of the adapter's session purge"),
    ("_orphan_query",
     "infrastructure/falkor_backend/lifecycle_and_repairs.py::FalkorEpisodeMaintenanceRepository.fetch_orphan_episode_uuids"):
        ("internal", "passes delete=False for the read-only orphan listing"),
    ("_orphan_query",
     "infrastructure/falkor_backend/lifecycle_and_repairs.py::FalkorEpisodeMaintenanceRepository.cleanup_orphan_episodes"):
        ("internal", "native implementation behind the gated orphan cleanup"),
    # The dry-run preview in lifecycle_consolidation passes dry_run=True and deletes nothing; it is
    # a read-only count (see test_cleanup_orphan_episodes_call_sites).
    ("cleanup_orphan_episodes",
     "services/lifecycle_consolidation.py::LifecycleConsolidationMixin.preview_orphan_recovery"): (
        "dry_run", "passes dry_run=True: a count, never a delete"),
}

GATED_FUNCTIONS = {
    f"{_MC}.merge": "merge",
    f"{_MC}._gate2_and_mode_abstention": "merge",
    f"{_DC}.delete_expired_session_nodes": "delete",
    "services/lifecycle_decay.py::LifecycleDecayMixin._run_decay": "delete",
    "services/lifecycle_consolidation.py::LifecycleConsolidationMixin._cleanup_orphan_episodes": "delete",
}

#: Functions (or module/class constants) holding a Cypher node delete -> (class, reason).
#: automatic: runs on policy, so its callers must be in ALLOWED. operator: a person or an explicit
#: request asked for it. derived: rebuilds data that is computed from other data. replay-only:
#: reachable only from a journal replay or an unmerge.
_I = "infrastructure/"
CLASSIFIED = {
    _I + "consolidation_queries_decay.py::DecayMixin.bridge_and_delete":
        ("automatic", "decay deletion; gated in _run_decay"),
    _I + "consolidation_queries_session.py::SessionMixin.delete_entities_returning_uuids":
        ("automatic", "TTL sweep and delete_entity; TTL entry gated"),
    _I + "consolidation_queries_session.py::SessionMixin.delete_session_nodes":
        ("automatic", "session purge; no caller beyond the adapter delegate"),
    _I + "correlation_queries_merge.py::CorrelationMergeMixin.merge_entity":
        ("automatic", "entity merge; gated in MergeCoordinator"),
    _I + "episode_maintenance.py::EpisodeMaintenanceRepository.cleanup_orphan_episodes":
        ("automatic", "orphan episode cleanup; gated helper"),
    _I + "correlation_queries_snapshots.py::CorrelationSnapshotMixin.restore_merge_snapshot":
        ("replay-only", "unmerge restores a prior merge"),
    _I + "candidate_repository.py::CandidateRepository.reject_candidate":
        ("operator", "candidate rejection"),
    _I + "correlation_queries_split.py::CorrelationSplitMixin.split_entity":
        ("operator", "operator-requested entity split; deletes the moved edges off the original"),
    _I + "correlation_queries_split.py::CorrelationSplitMixin.undo_split_entity":
        ("operator", "operator-requested split undo; deletes the split node's edges and node"),
    _I + "memory_queries_erasure.py::MemoryErasureMixin._delete_memory_with_scalar_cascade_in_namespace":
        ("operator", "operator-requested erasure"),
    _I + "memory_queries_erasure.py::MemoryErasureMixin._absent_note_delete_statement":
        ("operator", "operator-requested erasure; drops stale-anchor notes left by a memory already gone"),
    _I + "owed_counts_carry.py::reset_watermarks_cypher":
        ("operator", "operator-requested erasure; resets counting progress, keeps what is still owed"),
    _I + "erasure_receipts.py::clear_receipt":
        ("operator", "drops an erasure's purge receipts once its SQLite checkpoint commits"),
    _I + "memory_queries_namespace_erase.py::NamespaceEraseMixin.delete_namespace_with_scalar_cascade.statement":
        ("operator", "namespace delete"),
    _I + "turn_evidence_repository_purge.py::TurnEvidencePurgeMixin.purge_namespace":
        ("operator", "namespace purge"),
    _I + "todo_repository_read.py::TodoReadMixin.delete_todo": ("operator", "explicit todo delete"),
    _I + "base/work_artifact_base_declarations.py::DeclarationMixin.delete_artifact":
        ("operator", "explicit artifact delete"),
    _I + "typed_assertion_models.py::_record_cypher":
        ("derived", "replaces superseded typed assertion link"),
    _I + "cypher.py::Cypher._render_op": ("derived", "query builder rendering, not a call site"),
    _I + "episode_lifecycle_claim.py::EpisodeClaimMixin.clear_uncompleted_twin_link":
        ("derived", "drops an uncited empty twin before re-extraction (#905)"),
    _I + "evidence_lifecycle_schema.py::_REPOINT_PUBLICATIONS_CYPHER":
        ("derived", "repoints evidence publications"),
    _I + "memory_queries_derived.py::DerivedErasureMixin._derived_edge_body":
        ("derived", "derived-edge rebuild"),
    _I + "memory_queries_derived.py::DerivedErasureMixin._derived_entity_write":
        ("derived", "derived-entity rebuild"),
    _I + "memory_queries_rederive.py::DerivedRederiveMixin.apply_derived_rederive":
        ("derived", "derived data rebuild"),
    _I + "projection_lifecycle_repository_writes.py::_ProjectionLifecycleWritesMixin.record_preparation_report":
        ("derived", "prunes per-host upgrade status reports untouched for 30 days; no memory (#1154)"),
    _I + "reversion_repository.py::_RETIRE_SET": ("derived", "retires superseded projections"),
    _I + "scalar_view_repository.py::ScalarViewRepositoryMixin.draw_scalar_history_entries":
        ("derived", "scalar projection rebuild"),
    _I + "scalar_view_repository.py::ScalarViewRepositoryMixin.draw_scalar_state_provenance_edges":
        ("derived", "scalar projection rebuild"),
    _I + "schema.py::get_scalar_state_activation_queries":
        ("derived", "scalar state activation"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_call_edges":
        ("derived", "code index rebuild"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_contains_repo_edges":
        ("derived", "code index rebuild"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_derived_edges":
        ("derived", "code index rebuild"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_project_call_edges":
        ("derived", "code index rebuild"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_directories":
        ("derived", "code index rebuild"),
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_role_entities":
        ("derived", "code index rebuild"),
    _I + "structure_proof_bulk.py::_REPLACE": ("derived", "local theorem proof edges rebuilt from source and compiler evidence"),
    _I + "structure_proofs.py::publish_compiled_proofs.publish": ("derived", "local theorem proof edges rebuilt from source and compiler evidence"),
    _I + "structure_proofs.py::reconcile_sources": ("derived", "local theorem proof edges rebuilt from source and compiler evidence"),
    _I + "structure_queries_folders.py::FolderSaveMixin.delete_directories":
        ("derived", "code index rebuild"),
    _I + "structure_queries_folders.py::FolderSaveMixin.delete_symbols_not_in":
        ("derived", "code index rebuild"),
    _I + "structure_queries_writes.py::StructureWritesMixin._write_contains_repo_edge":
        ("derived", "code index rebuild; replaces other CONTAINS_REPO links of one rel_path (#908)"),
    _I + "structure_queries_retire.py::RetireMixin._retire_rows":
        ("derived", "code index rebuild; retires file, directory and document rows (#910)"),
    _I + "structure_queries_retire.py::RetireMixin._collect_removed_files":
        ("derived", "code index rebuild; collects retired rows after a complete scan (#910)"),
    _I + "structure_queries_adopt.py::AdoptMixin._adopt_statements":
        ("derived", "code index rebuild; publish merges duplicate structure rows of one path"),
    _I + "structure_queries_writes.py::StructureWritesMixin._write_symbols":
        ("derived", "code index rebuild"),
    _I + "turn_evidence_repository_occurrences.py::TurnEvidenceOccurrencesMixin.retire_prior_version_occurrences":
        ("derived", "evidence version retirement"),
    _I + "turn_evidence_repository_occurrences.py::TurnEvidenceOccurrencesMixin.retire_overlapping_version_occurrences":
        ("derived", "evidence version retirement"),
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.purge_scalar_state_nodes":
        ("operator", "explicit scalar-state migration; no caller in src"),
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.rebind_split_assertions":
        ("derived", "moves a claim's owner edge after a committed operator split"),
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.restore_rebound_assertions":
        ("derived", "assertion rebind"),
    _I + "view_write_repository_fact_provenance.py::ViewWriteFactProvenanceMixin._replace_fact_provenance":
        ("derived", "view provenance rewrite"),
    "snapshot/view_root.py::purge_root": ("derived", "view root rebuild"),
    _I + "falkor.py::_CLEANUP_UNLINKED_TWIN_CYPHER":
        ("derived", "removes a rejected Graphiti twin during fenced publish compensation"),
    _I + "falkor_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode":
        ("replay-only", "clears an unpublished queue node before replay into the target"),
    _I + "falkor_backend/_consolidation_cypher_gates.py::bridge_and_delete_falkor":
        ("automatic", "native decay deletion behind the same _run_decay switch"),
    _I + "falkor_backend/_consolidation_cypher_session.py::delete_entities_returning_uuids_falkor":
        ("automatic", "native TTL sweep and operator delete behind the same coordinator"),
    _I + "falkor_backend/_consolidation_cypher_session.py::delete_session_nodes_falkor":
        ("automatic", "native session purge behind the same adapter delegate"),
    _I + "falkor_backend/_correlation_and_episodes_cypher.py::clear_uncompleted_twin_link_falkor":
        ("derived", "clears an unlinked empty twin before re-extraction"),
    _I + "falkor_backend/_turn_evidence_cypher_purge.py::_purge_namespace_body":
        ("operator", "explicit namespace purge"),
    _I + "falkor_backend/_turn_evidence_cypher_purge.py::_delete_selected":
        ("operator", "explicit namespace purge, member-list variant: deletes only the checked nodes"),
    _I + "falkor_backend/_turn_evidence_cypher_counting.py::retire_prior_version_occurrences_falkor":
        ("derived", "retires superseded evidence projections"),
    _I + "falkor_backend/_turn_evidence_cypher_counting.py::retire_overlapping_version_occurrences_falkor":
        ("derived", "retires superseded evidence projections"),
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorCandidateRepository.reject_candidate":
        ("operator", "explicit candidate rejection"),
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorEpisodeMaintenanceRepository._orphan_query":
        ("automatic", "native implementation behind the same gated orphan cleanup"),
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorReversionRepository.retire_scalar_prior_version":
        ("derived", "retires superseded scalar projections"),
    _I + "falkor_backend/projection_lifecycle_retained.py::ProjectionRetainedMixin.record_preparation_report":
        ("derived", "prunes per-host upgrade status reports untouched for 30 days"),
    _I + "falkor_backend/todos_and_artifacts_todo_read.py::FalkorTodoReadMixin.delete_todo":
        ("operator", "explicit todo delete"),
    _I + "neo4j_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode":
        ("replay-only", "#469 ingest-replay redoes a crashed run's unpublished queue node in the target"),
    _I + "namespace_rebuild_erase.py::EDGE_CYPHER":
        ("replay-only", "#469 ingest-reextract drops edges only the erased twins supported"),
    _I + "namespace_rebuild_erase.py::ENTITY_CYPHER":
        ("replay-only", "#469 ingest-reextract drops entities only the erased twins supported"),
    _I + "namespace_rebuild_erase.py::RESET_CYPHER":
        ("replay-only", "#469 ingest-reextract deletes the namespace twins before the ordered rebuild"),
}

#: Which function records the departure for a CLASSIFIED delete key (#895): the qualification
#: is ``<rel>::<qualname>`` in the census corpus, and it must contain a ``record_departures``
#: call or a ``prepare(... departures=...)`` call. A delete builder's recorder is its caller
#: (the coordinator that prepares the delete), so the value may name a different function.
RECORDED_BY: dict[str, str] = {
    _I + "consolidation_queries_decay.py::DecayMixin.bridge_and_delete":
        "services/delete_coordinator.py::DeleteCoordinator._run",
    _I + "consolidation_queries_session.py::SessionMixin.delete_entities_returning_uuids":
        "services/delete_coordinator.py::DeleteCoordinator._run",
    _I + "correlation_queries_merge.py::CorrelationMergeMixin.merge_entity":
        "services/merge_coordinator.py::MergeCoordinator._run_saga",
    _I + "episode_maintenance.py::EpisodeMaintenanceRepository.cleanup_orphan_episodes":
        _I + "episode_maintenance.py::EpisodeMaintenanceRepository.cleanup_orphan_episodes",
    _I + "candidate_repository.py::CandidateRepository.reject_candidate":
        _I + "candidate_repository.py::CandidateRepository.reject_candidate",
    _I + "correlation_queries_split.py::CorrelationSplitMixin.undo_split_entity":
        "services/split_coordinator.py::SplitCoordinator._run_undo",
    _I + "todo_repository_read.py::TodoReadMixin.delete_todo":
        _I + "todo_repository_read.py::TodoReadMixin.delete_todo",
    _I + "falkor_backend/_consolidation_cypher_gates.py::bridge_and_delete_falkor":
        "services/delete_coordinator.py::DeleteCoordinator._run",
    _I + "falkor_backend/_consolidation_cypher_session.py::delete_entities_returning_uuids_falkor":
        "services/delete_coordinator.py::DeleteCoordinator._run",
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorCandidateRepository.reject_candidate":
        _I + "falkor_backend/lifecycle_and_repairs.py::FalkorCandidateRepository.reject_candidate",
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorEpisodeMaintenanceRepository._orphan_query":
        _I + "falkor_backend/lifecycle_and_repairs.py::"
              "FalkorEpisodeMaintenanceRepository.cleanup_orphan_episodes",
    _I + "falkor_backend/todos_and_artifacts_todo_read.py::FalkorTodoReadMixin.delete_todo":
        _I + "falkor_backend/todos_and_artifacts_todo_read.py::FalkorTodoReadMixin.delete_todo",
    _I + "neo4j_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode":
        _I + "neo4j_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode",
    _I + "falkor_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode":
        _I + "falkor_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode",
    # Its other callers (failed publish, startup sweep) keep the queue node, which still names the
    # twin in reserved_twin_uuids. Only the replay reset also deletes that queue node.
    _I + "falkor.py::_CLEANUP_UNLINKED_TWIN_CYPHER":
        _I + "falkor_backend/timeline_replay.py::TimelineReplayMixin.reset_incomplete_replay_episode",
    _I + "namespace_rebuild_erase.py::EDGE_CYPHER":
        _I + "namespace_rebuild_erase.py::erase_namespace_for_rebuild",
    _I + "namespace_rebuild_erase.py::ENTITY_CYPHER":
        _I + "namespace_rebuild_erase.py::erase_namespace_for_rebuild",
    _I + "namespace_rebuild_erase.py::RESET_CYPHER":
        _I + "namespace_rebuild_erase.py::erase_namespace_for_rebuild",
}

_ERASURE = (
    "explicit erasure / derived cleanup: the erase keeps its own subject list "
    "(erasure_subjects). Derived facts and entities join it at the checkpoint just after "
    "their graph delete; the ErasurePurgeReceipt written in the same graph statement covers "
    "a crash in between"
)
_REBUILD = "projection/View/assertion/evidence-version rebuild or preparation report: computed or bookkeeping"
_CODE_INDEX = "code index cleanup: no namespace and no memory history to find"
_TWIN = (
    "twin delete: the surviving Episodic queue node keeps the twin's uuid in "
    "reserved_twin_uuids, so the erase finds it through the queue node"
)
_NO_CALLER = "no caller in src (asserted by test_the_uncalled_deletes_have_no_caller_in_src)"

#: CLASSIFIED delete key -> written reason why it needs no recorder of its own.
EXEMPT: dict[str, str] = {
    _I + "consolidation_queries_session.py::SessionMixin.delete_session_nodes": _NO_CALLER,
    _I + "falkor_backend/_consolidation_cypher_session.py::delete_session_nodes_falkor": _NO_CALLER,
    _I + "base/work_artifact_base_declarations.py::DeclarationMixin.delete_artifact": _NO_CALLER,
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.purge_scalar_state_nodes":
        _NO_CALLER,
    _I + "correlation_queries_snapshots.py::CorrelationSnapshotMixin.restore_merge_snapshot":
        "unmerge restore: deletes only the edges the merge created (verified)",
    _I + "correlation_queries_split.py::CorrelationSplitMixin.split_entity":
        "entity split: deletes only the moved edges off the original node (verified)",
    _I + "episode_lifecycle_claim.py::EpisodeClaimMixin.clear_uncompleted_twin_link": _TWIN,
    _I + "falkor_backend/_correlation_and_episodes_cypher.py::clear_uncompleted_twin_link_falkor":
        _TWIN,
    _I + "memory_queries_erasure.py::MemoryErasureMixin._delete_memory_with_scalar_cascade_in_namespace":
        _ERASURE,
    _I + "memory_queries_erasure.py::MemoryErasureMixin._absent_note_delete_statement": _ERASURE,
    _I + "memory_queries_namespace_erase.py::NamespaceEraseMixin.delete_namespace_with_scalar_cascade.statement":
        _ERASURE,
    _I + "owed_counts_carry.py::reset_watermarks_cypher": _ERASURE,
    _I + "erasure_receipts.py::clear_receipt": _ERASURE + "; receipts are not memory",
    _I + "turn_evidence_repository_purge.py::TurnEvidencePurgeMixin.purge_namespace": _ERASURE,
    _I + "falkor_backend/_turn_evidence_cypher_purge.py::_purge_namespace_body": _ERASURE,
    _I + "falkor_backend/_turn_evidence_cypher_purge.py::_delete_selected": _ERASURE,
    _I + "memory_queries_derived.py::DerivedErasureMixin._derived_edge_body":
        _ERASURE + "; derived-edge cleanup",
    _I + "memory_queries_derived.py::DerivedErasureMixin._derived_entity_write":
        _ERASURE + "; derived-entity cleanup",
    _I + "memory_queries_rederive.py::DerivedRederiveMixin.apply_derived_rederive":
        "deletes a fact edge, never a node",
    _I + "typed_assertion_models.py::_record_cypher": _REBUILD,
    _I + "cypher.py::Cypher._render_op": _REBUILD + "; renders a query string, never deletes",
    _I + "evidence_lifecycle_schema.py::_REPOINT_PUBLICATIONS_CYPHER": _REBUILD,
    _I + "projection_lifecycle_repository_writes.py::_ProjectionLifecycleWritesMixin.record_preparation_report":
        _REBUILD,
    _I + "falkor_backend/projection_lifecycle_retained.py::ProjectionRetainedMixin.record_preparation_report":
        _REBUILD,
    _I + "reversion_repository.py::_RETIRE_SET": _REBUILD,
    _I + "scalar_view_repository.py::ScalarViewRepositoryMixin.draw_scalar_history_entries": _REBUILD,
    _I + "scalar_view_repository.py::ScalarViewRepositoryMixin.draw_scalar_state_provenance_edges":
        _REBUILD,
    _I + "schema.py::get_scalar_state_activation_queries": _REBUILD,
    _I + "turn_evidence_repository_occurrences.py::TurnEvidenceOccurrencesMixin.retire_prior_version_occurrences":
        _REBUILD,
    _I + "falkor_backend/_turn_evidence_cypher_counting.py::retire_prior_version_occurrences_falkor":
        _REBUILD,
    _I + "turn_evidence_repository_occurrences.py::TurnEvidenceOccurrencesMixin.retire_overlapping_version_occurrences":
        _REBUILD,
    _I + "falkor_backend/_turn_evidence_cypher_counting.py::retire_overlapping_version_occurrences_falkor":
        _REBUILD,
    _I + "falkor_backend/lifecycle_and_repairs.py::FalkorReversionRepository.retire_scalar_prior_version":
        _REBUILD,
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.rebind_split_assertions":
        _REBUILD + "; moves a claim's owner edge after a committed operator split",
    _I + "typed_assertion_reconciliation.py::TypedAssertionReconciliationMixin.restore_rebound_assertions":
        _REBUILD,
    _I + "view_write_repository_fact_provenance.py::ViewWriteFactProvenanceMixin._replace_fact_provenance":
        _REBUILD,
    "snapshot/view_root.py::purge_root": _REBUILD,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_call_edges": _CODE_INDEX,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_contains_repo_edges": _CODE_INDEX,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_derived_edges": _CODE_INDEX,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_project_call_edges": _CODE_INDEX,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_directories": _CODE_INDEX,
    _I + "structure_queries_cleanup.py::CleanupMixin._delete_stale_role_entities": _CODE_INDEX,
    _I + "structure_proof_bulk.py::_REPLACE": _CODE_INDEX,
    _I + "structure_proofs.py::publish_compiled_proofs.publish": _CODE_INDEX,
    _I + "structure_proofs.py::reconcile_sources": _CODE_INDEX,
    _I + "structure_queries_folders.py::FolderSaveMixin.delete_directories": _CODE_INDEX,
    _I + "structure_queries_folders.py::FolderSaveMixin.delete_symbols_not_in": _CODE_INDEX,
    _I + "structure_queries_retire.py::RetireMixin._retire_rows": _CODE_INDEX,
    _I + "structure_queries_retire.py::RetireMixin._collect_removed_files": _CODE_INDEX,
    _I + "structure_queries_adopt.py::AdoptMixin._adopt_statements": _CODE_INDEX,
    _I + "structure_queries_writes.py::StructureWritesMixin._write_symbols": _CODE_INDEX,
    _I + "structure_queries_writes.py::StructureWritesMixin._write_contains_repo_edge": _CODE_INDEX,
}

_DELETE_RE = re.compile(r"DETACH\s+DELETE|(?<![A-Za-z_])DELETE\s+(?!FROM\b)[a-z_(]")


# --------------------------------------------------------------------------- AST helpers
def _is_str(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _without_comments(text: str) -> str:
    return "\n".join(line.split("//")[0] for line in text.splitlines())


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and _is_str(body[0].value):
                ids.add(id(body[0].value))
    return ids


def _functions(tree: ast.AST):
    """Yield (qualname, node) for every function, qualified by enclosing classes/functions."""
    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                if not isinstance(child, ast.ClassDef):
                    yield name, child
                yield from walk(child, name)
            else:
                yield from walk(child, prefix)
    yield from walk(tree, "")


def _own_nodes(func: ast.AST):
    """Nodes of a function body excluding nested function/class bodies."""
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _attr_or_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _call_targets(call: ast.Call) -> set[str]:
    """Which census targets this call reaches, directly or as a callable handed to to_thread."""
    found = set()
    keywords = {k.arg: k.value for k in call.keywords}
    handed = [_attr_or_name(a) for a in call.args]
    for name in [_attr_or_name(call.func), *handed]:
        if name in TARGETS and name not in ("merge", "_run"):
            found.add(name)
        if name == "merge" and "survivor_uuid" in keywords:
            found.add("merge")
    if _attr_or_name(call.func) == "_run":
        kind = keywords.get("kind")
        if isinstance(kind, ast.Constant) and kind.value == "SESSION_TTL_DELETE":
            found.add("_run")
    return found


def find_mutation_calls(source: str, rel: str) -> list[tuple[str, str, ast.AST]]:
    """(target, 'rel::qualname', function node) for each census call in this source."""
    out = []
    for qualname, func in _functions(_census_corpus.parse(source)):
        for node in _own_nodes(func):
            if isinstance(node, ast.Call):
                for target in _call_targets(node):
                    out.append((target, f"{rel}::{qualname}", func))
    return out


def calls_gate(func: ast.AST, kind: str) -> bool:
    gate = MERGE_GATE if kind == "merge" else DELETE_GATE
    return any(isinstance(n, ast.Call) and _attr_or_name(n.func) == gate for n in _own_nodes(func))


def is_pure_delegate(func: ast.AST) -> bool:
    body = list(func.body)
    if body and isinstance(body[0], ast.Expr) and _is_str(body[0].value):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], (ast.Return, ast.Expr)):
        return False
    call = body[0].value
    if not isinstance(call, ast.Call):
        return False
    simple = (ast.Name, ast.Attribute, ast.Constant)
    return all(isinstance(a, simple) for a in call.args) and all(
        isinstance(k.value, simple) for k in call.keywords
    ) and isinstance(call.func, ast.Attribute)


def find_delete_scopes(source: str, rel: str) -> set[str]:
    """'rel::scope' for each function or module/class constant with a Cypher node delete."""
    tree = _census_corpus.parse(source)
    docs = _docstring_ids(tree)
    hits: set[str] = set()

    def has_delete(node: ast.AST, own_only: bool) -> bool:
        nodes = _own_nodes(node) if own_only else ast.walk(node)
        for n in nodes:
            if _is_str(n) and id(n) not in docs and _DELETE_RE.search(_without_comments(n.value)):
                return True
            if isinstance(n, ast.Call) and _attr_or_name(n.func) == "detach_delete":
                return True
        return False

    for qualname, func in _functions(tree):
        if has_delete(func, own_only=True):
            hits.add(f"{rel}::{qualname}")

    def constants(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                constants(child, f"{prefix}.{child.name}" if prefix else child.name)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                if has_delete(child, own_only=False):
                    for t in targets:
                        if isinstance(t, ast.Name):
                            hits.add(f"{rel}::{prefix + '.' if prefix else ''}{t.id}")
    constants(tree, "")
    return hits


def _sources():
    for rel, source, _tree in _census_corpus.iter_sources():
        yield rel, source


def _all_calls():
    calls = []
    for rel, source in _sources():
        calls.extend(find_mutation_calls(source, rel))
    return calls


def _function_nodes():
    nodes = {}
    for rel, source in _sources():
        for qualname, func in _functions(_census_corpus.parse(source)):
            nodes[f"{rel}::{qualname}"] = func
    return nodes


# --------------------------------------------------------------------------- the census
def test_every_mutation_call_is_gated_or_delegated():
    nodes = _function_nodes()
    problems = []
    seen = set()
    for target, site, func in _all_calls():
        seen.add((target, site))
        entry = ALLOWED.get((target, site))
        if entry is None:
            problems.append(f"ungated call to {target} in {site}")
            continue
        how = entry[0]
        kind = TARGETS[target]
        if how == "gated" and not calls_gate(func, kind):
            problems.append(f"{site} is listed gated but never calls the {kind} switch")
        elif how == "delegate" and not is_pure_delegate(func):
            problems.append(f"{site} is listed as a pure delegate but does more than forward")
        elif how.startswith("via:"):
            via = how[4:]
            if via not in nodes or not calls_gate(nodes[via], kind):
                problems.append(f"{site} routes through {via}, which is not gated")
        elif how not in ("gated", "delegate", "internal", "dry_run") and not how.startswith("via:"):
            problems.append(f"{site}: unknown allowlist kind {how!r}")
        if not entry[1]:
            problems.append(f"{site}: allowlist entry has no reason")
    stale = sorted(set(ALLOWED) - seen)
    assert problems == [], problems
    assert stale == [], f"allowlist entries with no matching call: {stale}"


def test_gated_functions_really_call_their_switch():
    nodes = _function_nodes()
    for name, kind in GATED_FUNCTIONS.items():
        assert name in nodes, name
        assert calls_gate(nodes[name], kind), f"{name} no longer calls the {kind} switch"


def test_delete_session_nodes_has_no_callers_beyond_its_adapter_delegate():
    sites = [site for target, site, _ in _all_calls() if target == "delete_session_nodes"]
    assert sites == [f"{_ADAPTER_CONSOLIDATION}.delete_session_nodes"]


def test_cleanup_orphan_episodes_call_sites():
    # Live deletion goes through the one gated helper; the only other call is the dry-run preview.
    rel = "services/lifecycle_consolidation.py"
    source = dict(_sources())[rel]
    tree = _census_corpus.parse(source)
    for qualname, func in _functions(tree):
        for node in _own_nodes(func):
            if isinstance(node, ast.Call) and "cleanup_orphan_episodes" in _call_targets(node):
                if qualname.endswith("_cleanup_orphan_episodes"):
                    continue
                assert qualname.endswith("preview_orphan_recovery"), qualname
                assert any(isinstance(a, ast.Constant) and a.value is True
                           for a in node.keywords and [k.value for k in node.keywords]), qualname


def test_delete_coordinator_run_graph():
    """_run is reached only from delete_entity (operator) and the gated TTL entry."""
    rel = "services/delete_coordinator.py"
    tree = _census_corpus.parse(dict(_sources())[rel])
    run_sites, mutate_sites = set(), set()
    for qualname, func in _functions(tree):
        for node in _own_nodes(func):
            if isinstance(node, ast.Call):
                name = _attr_or_name(node.func)
                if name == "_run":
                    kind = {k.arg: k.value for k in node.keywords}["kind"].value
                    run_sites.add((qualname, kind))
                if name == "_mutate_and_verify":
                    mutate_sites.add(qualname)
    assert run_sites == {
        ("DeleteCoordinator.delete_entity", "ENTITY_DELETE"),
        ("DeleteCoordinator.delete_expired_session_nodes", "SESSION_TTL_DELETE"),
        ("DeleteCoordinator.delete_decayed_node", "DECAY_DELETE"),
    }
    assert mutate_sites == {"DeleteCoordinator._run"}


def _own_calls(func: ast.AST, name: str) -> list[ast.Call]:
    return [n for n in _own_nodes(func) if isinstance(n, ast.Call) and _attr_or_name(n.func) == name]


def test_merge_mutation_is_preceded_by_the_gate():
    """_apply_owned returns the gate's refusal before its one merge_entity call."""
    func = _function_nodes()[f"{_MC}._apply_owned"]
    (gate,) = _own_calls(func, "_gate2_and_mode_abstention")
    (mutation,) = _own_calls(func, "merge_entity")
    refusals = [
        n for n in func.body
        if isinstance(n, ast.If) and ast.unparse(n.test) == "abstained is not None"
        and [ast.unparse(b) for b in n.body] == ["return abstained"]
    ]
    assert len(refusals) == 1
    assert gate.lineno < refusals[0].lineno < mutation.lineno


def test_only_the_gated_merge_and_an_operator_approval_start_the_merge_saga():
    """ENTITY_MERGE is prepared only by _run_saga. Its callers are merge, which is gated, and
    approve_merge, which must carry the operator's approval; no other caller may carry one."""
    nodes = _function_nodes()
    assert calls_gate(nodes[f"{_MC}.merge"], "merge")
    prepare_sites, saga_sites = [], {}
    for rel, source in _sources():
        for qualname, func in _functions(_census_corpus.parse(source)):
            for node in _own_calls(func, "prepare"):
                for kw in node.keywords:
                    if kw.arg == "operation_kind" and getattr(kw.value, "value", "") == "ENTITY_MERGE":
                        prepare_sites.append(f"{rel}::{qualname}")
            for node in _own_calls(func, "_run_saga"):
                saga_sites[f"{rel}::{qualname}"] = "operator_approval" in {
                    kw.arg for kw in node.keywords
                }
    assert prepare_sites == [f"{_MC}._run_saga"]
    assert saga_sites == {f"{_MC}.merge": False, f"{_MC}.approve_merge": True}


def test_approve_merge_is_reached_only_from_the_operator_decision():
    sites = {
        f"{rel}::{qualname}"
        for rel, source in _sources()
        for qualname, func in _functions(_census_corpus.parse(source))
        if any(_attr_or_name(n) == "approve_merge" for n in _own_nodes(func))
    }
    assert sites == {"services/merge_proposal_service.py::decide_merge_proposal"}


# --------------------------------------------------------------------------- delete classification
def test_every_cypher_node_delete_is_classified():
    found: set[str] = set()
    for rel, source in _sources():
        found |= find_delete_scopes(source, rel)
    unclassified = sorted(found - CLASSIFIED.keys())
    stale = sorted(CLASSIFIED.keys() - found)
    assert unclassified == [], f"classify these deletes (automatic/operator/derived/replay-only): {unclassified}"
    assert stale == [], f"classified but no longer deleting: {stale}"


def test_classifications_are_well_formed_and_automatic_ones_are_census_targets():
    for key, (category, reason) in CLASSIFIED.items():
        assert category in {"automatic", "operator", "derived", "replay-only"}, key
        assert reason.strip(), key
        if category == "automatic":
            assert key.split("::", 1)[-1].rsplit(".", 1)[-1] in TARGETS, f"{key}: automatic deletes must be census targets"


# --------------------------------------------------------------------------- self-tests
_UNGATED = '''
class Sweeper:
    def sweep(self):
        self.log("sweeping")
        return self.graph_adapter.bridge_and_delete("x")
'''
_GATED = '''
class Sweeper:
    def sweep(self):
        if auto_delete_mode() != "on":
            return 0
        return self.graph_adapter.bridge_and_delete("x")
'''
_DELEGATE = '''
class Adapter:
    def bridge_and_delete(self, node_uuid):
        """Forward."""
        return self._consolidation.bridge_and_delete(node_uuid)
'''
_BUSY_DELEGATE = '''
class Adapter:
    def bridge_and_delete(self, node_uuid):
        self.log(node_uuid)
        return self._consolidation.bridge_and_delete(node_uuid)
'''


def test_selftest_ungated_caller_is_detected():
    ((target, site, func),) = find_mutation_calls(_UNGATED, "x.py")
    assert (target, site) == ("bridge_and_delete", "x.py::Sweeper.sweep")
    assert not calls_gate(func, "delete") and not is_pure_delegate(func)
    assert ("bridge_and_delete", site) not in ALLOWED


def test_selftest_gate_and_delegate_are_recognised():
    ((_, _, gated),) = find_mutation_calls(_GATED, "x.py")
    assert calls_gate(gated, "delete") and not calls_gate(gated, "merge")
    ((_, _, delegate),) = find_mutation_calls(_DELEGATE, "x.py")
    assert is_pure_delegate(delegate)
    ((_, _, busy),) = find_mutation_calls(_BUSY_DELEGATE, "x.py")
    assert not is_pure_delegate(busy)


def test_selftest_to_thread_form_and_run_kind_are_seen():
    src = '''
async def f(self):
    await asyncio.to_thread(self.merge_coordinator.merge, survivor_uuid="s", absorbed_uuid="a")
    self._run(kind="SESSION_TTL_DELETE", targets=[])
    self._run(kind="ENTITY_DELETE", targets=[])
'''
    assert sorted(t for t, _, _ in find_mutation_calls(src, "x.py")) == ["_run", "merge"]


def test_selftest_delete_scan_ignores_docstrings_comments_and_sql():
    src = '''
"""Module doc: DETACH DELETE mentioned here."""
Q = "MATCH (n) DETACH DELETE n"
SQL = "DELETE FROM pending_actions WHERE x = 1"
class C:
    CONST = "MATCH ()-[r]-() DELETE r"
    def doc_only(self):
        """Uses DETACH DELETE in prose."""
        return "// DETACH DELETE below is a comment"
    def builder(self):
        return Cypher().match("(n)").detach_delete("n")
    def literal(self):
        return "MATCH (n) DETACH DELETE n"
'''
    assert find_delete_scopes(src, "x.py") == {
        "x.py::Q", "x.py::C.CONST", "x.py::C.builder", "x.py::C.literal"}


# --------------------------------------------------------------------------- departure recorders
# Every CLASSIFIED delete must EITHER be recorded by a function that writes the departing uuid
# and its namespace (``record_departures`` or ``prepare(... departures=...)``) OR carry a
# written exemption reason.
def records_departures(func: ast.AST) -> bool:
    """True when this function (nested closures included) records a departure before deleting."""
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        name = _attr_or_name(node.func)
        if name == "record_departures":
            return True
        if name == "prepare" and any(kw.arg == "departures" for kw in node.keywords):
            return True
    return False


def recorder_problems(
    classified: dict[str, object],
    recorders: dict[str, str],
    exempt: dict[str, str],
    nodes: dict[str, ast.AST],
) -> list[str]:
    """Missing, unknown or stale recorder/exemption entries and recorders that do not record."""
    problems: list[str] = []
    for key in sorted(classified):
        recorder = recorders.get(key)
        exemption = exempt.get(key)
        if recorder and exemption:
            problems.append(f"{key}: has both a recorder and an exemption")
        elif recorder:
            func = nodes.get(recorder)
            if func is None:
                problems.append(f"{key}: recorder {recorder} is not a function in src")
            elif not records_departures(func):
                problems.append(
                    f"{key}: recorder {recorder} neither calls record_departures nor "
                    "prepares with departures="
                )
        elif exemption:
            if not str(exemption).strip():
                problems.append(f"{key}: exemption has no written reason")
        else:
            problems.append(f"{key}: no recorder and no exemption")
    for label, mapping in (("recorder", recorders), ("exemption", exempt)):
        for key in sorted(set(mapping) - set(classified)):
            problems.append(f"{key}: {label} for a key CLASSIFIED no longer lists")
    return problems


def test_every_classified_delete_records_a_departure_or_is_exempt():
    problems = recorder_problems(CLASSIFIED, RECORDED_BY, EXEMPT, _function_nodes())
    assert problems == [], problems


def test_the_uncalled_deletes_have_no_caller_in_src():
    """delete_session_nodes / delete_artifact / purge_scalar_state_nodes have no caller in src.

    Their exemptions rely on that, so gaining a caller fails HERE first. The one call site is
    the adapter delegate forwarding to the repository it wraps; a call TO that delegate method
    is caught by the same name scan.
    """
    names = {"delete_session_nodes", "delete_artifact", "purge_scalar_state_nodes"}
    sites = {
        f"{rel}::{qualname}"
        for rel, source in _sources()
        for qualname, func in _functions(_census_corpus.parse(source))
        for node in _own_nodes(func)
        if isinstance(node, ast.Call) and _attr_or_name(node.func) in names
    }
    assert sites == {
        (
            "infrastructure/memory_graph_adapter_consolidation.py::"
            "ConsolidationMixin.delete_session_nodes"
        )
    }


def test_selftest_delete_without_recorder_or_exemption_fails():
    problems = recorder_problems({"x.py::Sweeper.sweep": object()}, {}, {}, {})
    assert len(problems) == 1 and "no recorder and no exemption" in problems[0], problems


def test_selftest_named_recorder_that_does_not_record_fails():
    src = """
class Sweeper:
    def sweep(self):
        return self.graph_adapter.bridge_and_delete("x")
    def quiet(self):
        return self.graph_adapter.bridge_and_delete("x")
    def loud(self):
        record_departures([])
        return self.graph_adapter.bridge_and_delete("x")
    def prepared(self):
        self.journal.prepare(kind="ENTITY_DELETE", departures=[], request_json="{}")
"""
    nodes = {f"x.py::{q}": f for q, f in _functions(_census_corpus.parse(src))}
    problems = recorder_problems(
        {"x.py::Sweeper.sweep": object()},
        {"x.py::Sweeper.sweep": "x.py::Sweeper.quiet"},
        {},
        nodes,
    )
    assert len(problems) == 1 and "neither calls record_departures" in problems[0], problems
    assert recorder_problems(
        {"x.py::Sweeper.sweep": object()},
        {"x.py::Sweeper.sweep": "x.py::Sweeper.loud"},
        {},
        nodes,
    ) == []
    assert recorder_problems(
        {"x.py::Sweeper.sweep": object()},
        {"x.py::Sweeper.sweep": "x.py::Sweeper.prepared"},
        {},
        nodes,
    ) == []
