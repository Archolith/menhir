"""Backend-method tiers, deprecated-operation recording, and admin client models.

Part of menhir.api.routes_support; re-exported by that facade.
"""

from __future__ import annotations

from fastapi import HTTPException, Request
from pydantic import BaseModel
from menhir.mcp.service_access import get_request_tier
from menhir.api.routes_support_core import logger

_BACKEND_METHODS = {
    "queue_episode",
    "record_turn_evidence",
    "fetch_namespace_build_counts",
    "list_failed_evidence_projections",
    "promote_namespace_scope",
    "reset_namespace",
    "flag_memory",
    "unflag_memory",
    "promote_memory",
    "retire_memory",
    "restore_memory",
    "delete_memory",
    "erase_memory",
    "delete_namespace",
    "list_namespace_records",
    "get_namespace_status",
    "erase_status",
    "enqueue_pending_episode",
    "recall",
    "recall_history",
    "recall_timeline",
    "get_entity_profile",
    "list_entities",
    "list_merge_proposals",
    "list_split_suggestions",
    "get_scalar_view_items",
    "build_context",
    "view_entropy",
    "fetch_memory_by_uuid",
    "fetch_node_receipts",
    "fetch_recent_memories",
    "fetch_flagged_memories",
    "fetch_flagged_memory_bootstrap_version",
    "fetch_flagged_pin_counts",
    "fetch_memories_by_scope",
    "fetch_memories_by_type",
    "get_scan_fingerprint",
    "ingest_document",
    "scan_and_write_project",
    "write_project_structure",
    "query_structure",
    "list_conflict_groups",
    "resolve_conflict_group",
    "estimate_bridges_for_nodes",
    "requeue_conflicts_for_llm_review",
    "scan_for_conflicts",
    "confirm_pending_conflicts",
    "fetch_episode_processing",
    "list_episode_processing",
    "get_queue_depth",
    "get_failed_enrichment_count",
    "force_reset_failed_episode",
    "force_release_episode_lease",
    "fetch_stale_enriching_episodes",
    "recover_stale_enrichment_leases",
    "get_max_enrichment_attempts",
    "recover_orphans",
    "fetch_session_entities",
    "scheduler_force_takeover",
    "scheduler_status_snapshot",
    "scheduler_pause",
    "scheduler_resume",
    "fetch_operation_stats",
    "fetch_failure_summary",
    "fetch_enrichment_rate",
    "fetch_lifecycle_summary",
    "fetch_episode_task_events",
    "fetch_recent_failures",
    "fetch_recent_lifecycle_events",
    "record_conflict_resolution",
    "fetch_memory_overview",
    "get_operator_warnings",
    "acknowledge_operator_warning",
    "circuit_breaker_snapshots",
    "embedding_cache_stats",
    "get_provider_config",
    "create_todo",
    "list_todos",
    "get_todo",
    "get_artifact",
    "list_artifacts",
    "list_artifact_questions",
    "get_artifact_relationships",
    "link_artifacts",
    "supersede_artifact",
    "transition_artifact_status",
    # Backs the MCP tool `audit_artifact_corpus`. It reads a caller-named server
    # directory, so it is listed in _OP_TIER_AGENT below despite the read prefix.
    "fetch_artifact_corpus_audit",
    "relocate_artifact_source",
    "close_todo",
    "delete_todo",
    "close_stale_todos",
    "supersede_todo",
    "resolve_todo",
    "reopen_todo",
    "link_memory_to_todo",
    "create_temporal",
    "list_temporal_in_window",
    "complete_temporal",
    "create_candidate",
    "list_candidates",
    "fetch_candidate",
    "promote_candidate",
    "reject_candidate",
    "approve_candidate",
    "decide_merge_proposal",
    "decide_split_suggestion",
    "request_entity_split",
    "request_entity_split_undo",
    "host_repository",
    "unhost_repository",
    "list_hosted_repositories",
    "apply_project_observation",
}


_OP_TIER_OPERATOR = {
    "delete_memory", "erase_memory", "delete_namespace",
    # Build ops (P4a): reset_namespace is phase3 reset (delete + evidence purge); promote rewrites
    # every SESSION entity/edge scope in a silo.
    "reset_namespace", "promote_namespace_scope",
    # Read-only, but previews every record in a silo: operator, like the deletes it feeds.
    "list_namespace_records",
    # Read-only, but describes erasure progress and outcomes: operator, like the erases it follows.
    "erase_status",
    # Read-only, but the dry run of resolve_conflict_group, which is operator: same audience.
    "estimate_bridges_for_nodes",
    "resolve_conflict_group", "requeue_conflicts_for_llm_review", "scan_for_conflicts",
    "confirm_pending_conflicts", "record_conflict_resolution",
    "force_reset_failed_episode", "force_release_episode_lease",
    "recover_stale_enrichment_leases", "recover_orphans",
    "scheduler_force_takeover", "scheduler_pause", "scheduler_resume",
    "promote_candidate", "reject_candidate", "approve_candidate",
    "decide_merge_proposal", "decide_split_suggestion",
    "request_entity_split", "request_entity_split_undo",
    "host_repository", "unhost_repository",
    "promote_memory",
    "retire_memory", "restore_memory",
    "acknowledge_operator_warning",
    # CF-257 phase 0. Raised from agent tier. This op writes a structure payload the CALLER
    # produced, and judges it using a `root_path` the same caller supplied -- so the server
    # classifies a path string, never the directory that actually produced the payload. A remote
    # worktree that reports the server's canonical path is classified as the canonical clone and
    # accepted, and the write carries the per-project stale prune. No metadata check can close
    # that, because every input to it is attacker-controlled; the only sound options are a
    # trusted server-side scan (`scan_and_write_project`, which is the modern path) or operator
    # tier. It also always belonged here by this file's own rule: the sets below reserve operator
    # for what deletes, and the stale prune deletes.
    "write_project_structure",
}


_OP_TIER_AGENT = {
    "queue_episode", "flag_memory", "unflag_memory", "enqueue_pending_episode",
    # Agent, matching POST /api/turn-evidence: it writes evidence, deletes nothing.
    "record_turn_evidence",
    "ingest_document", "scan_and_write_project",
    # Remote observation apply: the MCP tool is agent tier; the op follows it.
    "apply_project_observation",
    "create_todo", "close_todo", "delete_todo", "close_stale_todos",
    # Todo lifecycle and lineage. Same standing as the artifact writes below: each moves a
    # lifecycle state or declares a relationship, so none is readonly, and none is operator
    # either -- all are reversible and none deletes anything.
    "supersede_todo", "resolve_todo", "reopen_todo", "link_memory_to_todo",
    "create_temporal", "complete_temporal", "create_candidate",
    # Artifact writes. Declaring a relationship or moving a lifecycle state is
    # an assertion about engineering history, so it is not readonly. None are
    # operator-tier: they are all reversible and none deletes anything.
    "link_artifacts", "supersede_artifact", "transition_artifact_status",
    # Relocation changes a source locator, which is an assertion about where a
    # document is -- reversible, and never a lifecycle or relationship change,
    # so agent rather than operator.
    "relocate_artifact_source",
    # Writes nothing, but walks a caller-named directory on the server. Reading the server
    # filesystem is agent tier, like ingest_document, and matches the MCP tool's tier.
    "fetch_artifact_corpus_audit",
}


# Keep the dispatch allowlist independent of permission assignments. Adding a
# backend method alone must never grant access, even for a read-shaped name.
_OP_TIER_READONLY = {
    "build_context",
    "circuit_breaker_snapshots",
    "embedding_cache_stats",
    "fetch_candidate",
    "fetch_enrichment_rate",
    "fetch_episode_processing",
    "fetch_episode_task_events",
    "fetch_failure_summary",
    "fetch_flagged_memories",
    "fetch_flagged_memory_bootstrap_version",
    "fetch_flagged_pin_counts",
    "fetch_lifecycle_summary",
    "fetch_memories_by_scope",
    "fetch_memories_by_type",
    "fetch_memory_by_uuid",
    "fetch_memory_overview",
    "fetch_namespace_build_counts",
    "fetch_node_receipts",
    "fetch_operation_stats",
    "fetch_recent_failures",
    "fetch_recent_lifecycle_events",
    "fetch_recent_memories",
    "fetch_session_entities",
    "fetch_stale_enriching_episodes",
    "get_artifact",
    "get_artifact_relationships",
    "get_entity_profile",
    "get_failed_enrichment_count",
    "get_max_enrichment_attempts",
    "get_namespace_status",
    "get_operator_warnings",
    "get_provider_config",
    "get_queue_depth",
    "get_scalar_view_items",
    "get_scan_fingerprint",
    "get_todo",
    "list_artifact_questions",
    "list_artifacts",
    "list_candidates",
    "list_conflict_groups",
    "list_entities",
    "list_episode_processing",
    "list_failed_evidence_projections",
    "list_hosted_repositories",
    "list_merge_proposals",
    "list_split_suggestions",
    "list_temporal_in_window",
    "list_todos",
    "query_structure",
    "recall",
    "recall_history",
    "recall_timeline",
    "scheduler_status_snapshot",
    "view_entropy",
}


def _validate_operation_tiers() -> None:
    assigned = _OP_TIER_READONLY | _OP_TIER_AGENT | _OP_TIER_OPERATOR
    overlapping = (
        (_OP_TIER_READONLY & _OP_TIER_AGENT)
        | (_OP_TIER_READONLY & _OP_TIER_OPERATOR)
        | (_OP_TIER_AGENT & _OP_TIER_OPERATOR)
    )
    if assigned != _BACKEND_METHODS or overlapping:
        raise RuntimeError(
            f"Invalid backend tier map: missing={sorted(_BACKEND_METHODS - assigned)}, "
            f"unknown={sorted(assigned - _BACKEND_METHODS)}, overlapping={sorted(overlapping)}"
        )


_validate_operation_tiers()


DEPRECATED_OPERATIONS: dict[str, str] = {
    "write_project_structure": (
        "write_project_structure is DEPRECATED and will be removed. It accepts a structure "
        "payload the caller produced and cannot verify which directory produced it, so a stale "
        "or secondary checkout can overwrite a project and prune its files. "
        "Use scan_and_write_project instead -- it scans server-side, so the structure is "
        "verified against a directory the server actually read. If you must submit a "
        "pre-computed payload, call this operation with an operator-tier credential."
    ),
}


def deprecated_operation_notice(operation: str) -> str | None:
    """The actionable message for a deprecated operation, or None if it is current."""
    return DEPRECATED_OPERATIONS.get(operation)


def record_deprecated_operation_call(operation: str, *, admitted: bool) -> None:
    """Count a call to a deprecated operation, so removal rests on evidence.

    BOTH outcomes are recorded, not only refusals. A window with zero refusals proves only that
    nobody under-privileged tried; showing there is no LEGITIMATE use needs the admitted count to
    be zero as well. Removing on refusals alone would delete an endpoint an operator still runs.

    Best-effort by construction: telemetry must never break the operation it observes, and this
    sits on the request path of an already-failing call.
    """
    try:
        from menhir.infrastructure.telemetry import recorders

        recorders.record_mcp_event(
            kind="deprecated_operation",
            operation=operation,
            duration_ms=0,
            success=admitted,
            payload={"admitted": admitted, "tier": get_request_tier() or ""},
        )
    except Exception:  # pragma: no cover - never let measurement break the caller
        logger.debug("deprecated-op telemetry failed for %s", operation, exc_info=True)


def _required_tier_for_operation(operation: str) -> str:
    if operation in _OP_TIER_OPERATOR:
        return "operator"
    if operation in _OP_TIER_AGENT:
        return "agent"
    if operation in _OP_TIER_READONLY:
        return "readonly"
    raise RuntimeError(f"Unclassified backend operation: {operation}")


_VALID_CLIENT_TIERS = frozenset({"operator", "agent", "readonly"})


class MintClientRequest(BaseModel):
    client_name: str
    tier: str = "readonly"


class MintClientResponse(BaseModel):
    client_id: str
    client_name: str
    tier: str
    token: str  # shown once at mint time — never retrievable again


class RevokeClientResponse(BaseModel):
    client_id: str
    revoked: bool


class ClientSummary(BaseModel):
    client_id: str
    client_name: str
    tier: str
    created_at: float


class ListClientsResponse(BaseModel):
    clients: list[ClientSummary]


def _get_client_token_store(request: Request):
    store = getattr(request.app.state, "client_token_store", None)
    if store is None:
        raise HTTPException(status_code=404, detail="Per-client token tier is not enabled")
    return store
