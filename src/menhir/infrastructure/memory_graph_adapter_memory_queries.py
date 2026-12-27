"""Memory-query delegates: namespace counts, retention flags, recall/timeline reads, derived-rederive queue.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import (
    datetime,
    timezone,
)
from typing import Any

import uuid as uuidlib

from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
from menhir.infrastructure.namespace_erase_members import NamespaceMembers


import logging

logger = logging.getLogger("menhir.infrastructure.memory_graph_adapter")


class MemoryQueryMixin:
    """Memory-query delegates: namespace counts, retention flags, recall/timeline reads, derived-rederive queue."""

    def count_namespace(self, group_id: str, *, namespace: str | None = None) -> int:
        """Count nodes in the given graphiti group partition, without deleting anything.

        :TurnEvidence is included here for the same reason it is included in the delete and in
        the pre-erasure capture: these three predicates must name the same set. A dry_run that
        under-reported the blast radius, a capture that missed a subject, and a delete that left
        the node behind were all the same omission.

        Used by the delete_namespace safety gate to report the blast radius before an
        irreversible DETACH DELETE.

        In addition to the ``group_id`` partition (which already covers the namespace-keyed
        :EventConsolidationWatermark cursor) and the scalar/episode namespace rows, counts the
        legacy event log (event-history lane archived): every :TypedEventAssertion in the namespace and every
        :TypedEventAssertionHead that HAS_VERSION to an event assertion in the namespace.
        """
        return self._backend.count_namespace(group_id, namespace=namespace)

    def count_namespace_by_label(
        self, group_id: str, *, namespace: str | None = None
    ) -> dict[str, int]:
        """Per-label counts over the exact set count_namespace counts.

        The label is the first match in NAMESPACE_PRIMARY_LABEL_CASE (a fixed priority list of
        the known labels), falling back to head(labels(n)); never a bare head(labels(n)) for
        known labels, since multi-label nodes make that order arbitrary.
        """
        return self._backend.count_namespace_by_label(group_id, namespace=namespace)

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]:
        """Map uuid -> namespace for nodes that still exist. Missing uuids are absent.

        Used by the CF-165 lineage backfill. Absence is the load-bearing part: a uuid with no
        row here has no provable namespace, and the backfill must leave it NULL rather than
        guess one.
        """
        return self._backend.fetch_node_namespaces(uuids)

    def live_node_uuids(self, uuids: list[str]) -> set[str]:
        """Return which of ``uuids`` still exist in the graph, across every label."""
        return self._backend.live_node_uuids(uuids)

    def live_relationship_uuids(self, uuids: list[str]) -> set[str]:
        """Return which of ``uuids`` some relationship of any type carries as ``r.uuid``."""
        return self._backend.live_relationship_uuids(uuids)

    def reserved_episode_uuids_among(self, uuids: list[str]) -> set[str]:
        """Return which of ``uuids`` any Episodic node names as reserved or resolved."""
        return self._backend.reserved_episode_uuids_among(uuids)

    def oldest_item_created_at(self) -> str | None:
        """Return the oldest ``created_at`` over Entity and Episodic nodes, as a string."""
        return self._backend.oldest_item_created_at()

    def snapshot_store_identity(self) -> tuple[str, str | None] | None:
        """Return the underlying store's snapshot identity, or None when unavailable."""
        return self._backend.snapshot_store_identity()

    def capture_namespace_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        """Return the uuids in a namespace partition, for capture BEFORE erasure (CF-165).

        Deliberately mirrors ``count_namespace``'s predicate rather than inventing its own: the
        captured set is what a sidecar purge will be keyed on, so it must cover exactly what
        ``delete_namespace`` is about to destroy. If the two predicates drifted, an erasure
        would delete graph nodes whose sidecar content it never recorded a subject for.
        """
        return self._backend.capture_namespace_uuids(group_id, namespace=namespace)

    def namespace_reserved_episode_uuids(
        self, group_id: str, *, namespace: str | None = None
    ) -> list[str]:
        """Return the twin and resolved-episode uuids the namespace erase selects."""
        return self._backend.namespace_reserved_episode_uuids(group_id, namespace=namespace)

    def namespace_erasure_epochs(self) -> list[tuple[str, int]]:
        """Return (namespace_key, erasure_epoch) of every fence that has erased."""
        return self._backend.namespace_erasure_epochs()

    def capture_namespace_members(
        self, group_id: str, *, namespace: str | None = None
    ) -> NamespaceMembers:
        """List every node ``delete_namespace`` and the turn purge would remove, for the retry guard.

        Reads only. Pass the result as ``ErasureAttempt.members`` so a retry deletes only if every
        node its two deletes would remove is on this list (ADR 0028 decision 6).
        """
        return self._backend.capture_namespace_members(group_id, namespace=namespace)

    def delete_namespace(
        self, group_id: str, *, namespace: str | None = None, attempt: ErasureAttempt | None = None
    ) -> int:
        """Delete every node in the given graphiti group partition; returns the count.

        The caller is responsible for refusing the default/shared group and for any
        node-count safety gate. Intended for tearing down throwaway/eval namespaces.
        """
        # With an attempt the id carries its op_id, so the guard can tell this erase's own repair rows.
        operation_id = (
            uuidlib.uuid4().hex if attempt is None else f"{attempt.op_id}:{uuidlib.uuid4().hex}"
        )
        logical_namespace = str(namespace or group_id).strip()
        extra = {"attempt": attempt} if attempt is not None else {}
        result = self._memory_queries.delete_namespace_with_scalar_cascade(
            group_id, logical_namespace, operation_id=operation_id, **extra)
        # With an attempt the erase's fence is still closed: the coordinator repairs after release.
        if attempt is None:
            repair = self.scalar_state_service().repair_pending_deletions(
                operation_id=operation_id, as_of=datetime.now(timezone.utc))
            if repair["failed"]:
                logger.warning(
                    "namespace %s deleted with %d scalar projection repair(s) pending retry",
                    namespace, len(repair["failed"]),
                )
            if repair.get("refused"):
                logger.info(
                    "namespace %s deleted with %d scalar projection repair(s) refused by another "
                    "erase; pending retry", namespace, len(repair["refused"]),
                )
        return int(result["deleted"])

    def flag_memory(
        self,
        node_uuid: str,
        bootstrap_scope: str | None = None,
        pin_priority: int | None = None,
    ) -> bool:
        """Persist the explicit v1 retention override on a node."""
        return self._memory_queries.flag_memory(
            node_uuid, bootstrap_scope=bootstrap_scope, pin_priority=pin_priority
        )

    def unflag_memory(self, node_uuid: str) -> bool:
        """Remove the explicit user retention override from a node."""
        return self._memory_queries.unflag_memory(node_uuid)

    def promote_memory(self, node_uuid: str) -> bool:
        """Promote a PERSISTENT memory to PROMOTED (operator-curated ground truth, SSOT-08)."""
        return self._memory_queries.promote_memory(node_uuid)

    def retire_memory(
        self, node_uuid: str, *, reason: str = "", retired_by: str = ""
    ) -> dict[str, Any]:
        """Hide a memory from default recall (visibility only); see MemoryQueryRepository."""
        return self._memory_queries.retire_memory(node_uuid, reason=reason, retired_by=retired_by)

    def restore_memory(self, node_uuid: str) -> dict[str, Any]:
        """Undo retire_memory: the memory returns to its prior visibility."""
        return self._memory_queries.restore_memory(node_uuid)

    def delete_memory(self, node_uuid: str) -> bool:
        """Delete a memory/observation, cascade its assertions, and repair scalar projections."""
        return bool(self.delete_memory_detailed(node_uuid)["touched"])

    def delete_memory_detailed(
        self,
        node_uuid: str,
        *,
        erased_uuids: list[str] | None = None,
        deletable_entity_uuids: list[str] | None = None,
        scope_namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, object]:
        """delete_memory returning the full cascade result; erased_uuids spans the whole erasure.

        deletable_entity_uuids: when given, only these single-source entities are deleted (the
        erasure fenced them); any other single-source entity is flagged instead.
        scope_namespace: the caller's namespace; bounds the cleanup when the target is gone.
        """
        # With an attempt the id carries its op_id, so the erase finds its repair rows after release.
        operation_id = (
            uuidlib.uuid4().hex if attempt is None else f"{attempt.op_id}:{uuidlib.uuid4().hex}"
        )
        extra: dict[str, object] = {"erased_uuids": erased_uuids} if erased_uuids else {}
        if deletable_entity_uuids is not None:
            extra["deletable_entity_uuids"] = list(deletable_entity_uuids)
        if receipt_op:
            extra["receipt_op"] = receipt_op
        if attempt is not None:
            extra["attempt"] = attempt
        if scope_namespace is not None:
            extra["scope_namespace"] = scope_namespace
        result = self._memory_queries.delete_memory_with_scalar_cascade(
            node_uuid, operation_id=operation_id, **extra)
        if attempt is None:
            repair = self.scalar_state_service().repair_pending_deletions(
                operation_id=operation_id, as_of=datetime.now(timezone.utc))
            if repair["failed"]:
                logger.warning(
                    "memory %s deleted with %d scalar projection repair(s) pending retry",
                    node_uuid, len(repair["failed"]),
                )
            if repair.get("refused"):
                logger.info(
                    "memory %s deleted with %d scalar projection repair(s) refused by another "
                    "erase; pending retry", node_uuid, len(repair["refused"]),
                )
        return result

    def read_reread_blocked_sources(
        self, receipt_op: str, *, scope_namespace: str | None = None
    ) -> list[str]:
        """Read the source messages an erase marked never to read claims from again."""
        return self._memory_queries.read_reread_blocked_sources(
            receipt_op, scope_namespace=scope_namespace
        )

    def repair_erased_projections(self, *, op_id: str | None = None) -> dict[str, int]:
        """Rebuild the scalar Views an erase left pending receipts for, after its fence opened.

        With ``op_id``, that erase's receipts; without it, the pending receipts of every erase
        (never ``TIME_ACTIVATION``, which belongs to the scalar job). A full page that repaired
        something is followed by another; ``failed`` is the last pass's count.

        A namespace that lists an erase is skipped: a View written there is not on that erase's
        member list, so its retry would stop for an operator. The scheduled job repairs it later.
        """
        selection: dict[str, Any] = (
            {"operation_kinds": ["MEMORY_DELETE", "NAMESPACE_DELETE"]}
            if op_id is None else {"erase_op_id": op_id}
        )
        service = self.scalar_state_service()
        limit = 200
        repaired = 0
        while True:
            result = service.repair_pending_deletions(
                limit=limit, skip_erasing=True, **selection)
            done = len(result["repaired"])
            repaired += done
            if result["examined"] < limit or not done:
                break
        failed = len(result["failed"])
        if failed:
            logger.warning(
                "erased scalar views: %d repaired, %d still pending retry", repaired, failed)
        refused = len(result.get("refused") or ())
        if refused:
            logger.info(
                "erased scalar views: %d refused while an erase runs; still pending", refused)
        return {"repaired": repaired, "failed": failed}

    def fetch_candidate_metadata(
        self, node_uuids: list[str]
    ) -> list[dict[str, object]]:
        """Fetch scoring-relevant fields for candidate nodes."""
        return self._memory_queries.fetch_candidate_metadata(node_uuids)

    def get_session_episode_neighbors(
        self,
        session_id: str,
        anchor_uuid: str,
        *,
        window: int = 2,
        namespace: str | None = None,
        sources: Sequence[str] | None = None,
    ) -> list[dict[str, object]]:
        """Cypher-bounded +-window adjacent queue :Episodic turns in ``session_id`` (#1057)."""
        return self._memory_queries.get_session_episode_neighbors(
            session_id,
            anchor_uuid,
            window=window,
            namespace=namespace,
            sources=sources,
        )

    def search_episode_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        namespace: str | None = None,
        model: str | None = None,
        subject_uuid: str | None = None,
        resolved_only: bool = False,
        sources: Sequence[str] | None = None,
        include_retired: bool = False,
    ) -> list[dict[str, object]]:
        """Source-memory lane search over :Episodic content embeddings (read-only)."""
        return self._memory_queries.search_episode_embeddings(
            query_vector, limit=limit, namespace=namespace, model=model,
            subject_uuid=subject_uuid, resolved_only=resolved_only, sources=sources,
            include_retired=include_retired,
        )

    def timeline_page(
        self,
        *,
        namespace: str | None,
        subject_uuid: str | None = None,
        after: tuple[str, str | None, str] | None = None,
        before: tuple[str, str | None, str] | None = None,
        window_from: str | None = None,
        window_to: str | None = None,
        limit: int,
    ) -> list[dict[str, object]]:
        """Recorded-time page over visible episodes (recall_timeline, read-only)."""
        return self._memory_queries.timeline_page(
            namespace=namespace, subject_uuid=subject_uuid, after=after, before=before,
            window_from=window_from, window_to=window_to, limit=limit,
        )

    def timeline_anchor(
        self,
        *,
        uuid: str,
        namespace: str | None,
        subject_uuid: str | None = None,
    ) -> dict[str, object] | None:
        """Visible anchor episode for `around` navigation (recall_timeline, read-only)."""
        return self._memory_queries.timeline_anchor(
            uuid=uuid, namespace=namespace, subject_uuid=subject_uuid
        )

    def timeline_facts(
        self, *, episode_uuids: list[str], namespace: str | None
    ) -> dict[str, list[dict[str, object]]]:
        """RELATES_TO facts grouped per episode (recall_timeline, read-only)."""
        return self._memory_queries.timeline_facts(
            episode_uuids=episode_uuids, namespace=namespace
        )

    def resolve_timeline_subject(
        self, *, subject: str, namespace: str | None
    ) -> list[dict[str, object]]:
        """Resolve a subject thread anchor to candidate `{uuid, name}` rows."""
        return self._memory_queries.resolve_timeline_subject(
            subject=subject, namespace=namespace
        )

    def search_assertion_embeddings(
        self,
        query_vector: list[float],
        *,
        limit: int = 50,
        namespaces: list[str] | None = None,
    ) -> list[dict[str, object]]:
        """Observation-lane candidate search over :TypedAssertion embeddings (Phase 4a.2)."""
        return self._memory_queries.search_assertion_embeddings(
            query_vector, limit=limit, namespaces=namespaces
        )

    def fetch_assertion_candidate_metadata(
        self, assertion_ids: list[str]
    ) -> list[dict[str, object]]:
        """Hydrate surfaced :TypedAssertion observations by id (Phase 4a.2 observation lane)."""
        return self._memory_queries.fetch_assertion_candidate_metadata(assertion_ids)

    # Derived re-derive repair (see services/derived_rederive).
    def list_pending_derived_rederive(self, limit: int) -> list[dict]:
        return self._memory_queries.list_pending_derived_rederive(limit)

    def load_derived_rederive_item(
        self, item_kind: str, item_uuid: str, namespace: str | None = None
    ) -> dict | None:
        return self._memory_queries.load_derived_rederive_item(item_kind, item_uuid, namespace)

    def apply_derived_rederive(self, **kwargs) -> bool:
        return self._memory_queries.apply_derived_rederive(**kwargs)

    def mark_derived_rederive_status(self, repair_key: str, status: str) -> bool:
        return self._memory_queries.mark_derived_rederive_status(repair_key, status)

    def defer_derived_rederive(self, repair_key: str) -> bool:
        return self._memory_queries.defer_derived_rederive(repair_key)

    def list_embed_pending_derived_rederive(self, limit: int) -> list[dict]:
        return self._memory_queries.list_embed_pending_derived_rederive(limit)

    def requeue_failed_derived_rederive(
        self, cooldown_days: float, limit: int, max_requeues: int
    ) -> list[dict]:
        return self._memory_queries.requeue_failed_derived_rederive(
            cooldown_days, limit, max_requeues
        )

    def record_derived_rederive_embed_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        return self._memory_queries.record_derived_rederive_embed_failure(
            repair_key, error_class, max_attempts
        )

    def record_derived_rederive_failure(
        self, repair_key: str, error_class: str, max_attempts: int
    ) -> str | None:
        return self._memory_queries.record_derived_rederive_failure(
            repair_key, error_class, max_attempts
        )

    def fetch_temporal_facts(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Fetch bi-temporal fact-edge state for candidate nodes, scoped to ``namespace``."""
        return self._memory_queries.fetch_temporal_facts(node_uuids, namespace=namespace)

    def fetch_profile_entity(
        self, *, node_uuid: str, namespace: str
    ) -> dict[str, Any] | None:
        """Fetch one ordinary entity for a profile read, or None when not visible."""
        return self._memory_queries.fetch_profile_entity(
            node_uuid=node_uuid, namespace=namespace
        )

    def fetch_entity_kinds(
        self, uuids: list[str], namespace: str
    ) -> dict[str, str]:
        """Fetch the stored ``entity_kind`` of each visible entity, keyed by uuid."""
        return self._memory_queries.fetch_entity_kinds(uuids, namespace)

    def find_entities_by_relation_said(
        self, *, namespace: str, role: str, limit: int = 3
    ) -> list[dict[str, Any]]:
        """Entities an episode in ``namespace`` called by the relation ``role`` ("my brother")."""
        return self._memory_queries.find_entities_by_relation_said(
            namespace=namespace, role=role, limit=limit
        )

    def find_entities_by_relation_said_seam(
        self, namespace: str, role: str
    ) -> list[dict[str, Any]]:
        """Seam for typed-scalar binding: the relation read op with a small (limit 2) bound.

        Limit 2 is deliberately just above unique: zero or one row binds, two distinct rows abstain
        (the caller requires a UNIQUE match), so the bound can never hide an ambiguity.
        """
        return self.find_entities_by_relation_said(namespace=namespace, role=role, limit=2)

    def list_profile_entities(
        self, *, namespace: str, kind: str | None = None, limit: int, after: str | None = None
    ) -> list[dict[str, Any]]:
        """List ordinary entities in ``namespace``, optionally of one ``kind``, in name order."""
        return self._memory_queries.list_profile_entities(
            namespace=namespace, kind=kind, limit=limit, after=after
        )

    def fetch_profile_facts(
        self, *, node_uuids: list[str], namespace: str, limit: int
    ) -> list[dict[str, object]]:
        """Fetch profile facts touching the given nodes, in stored direction."""
        return self._memory_queries.fetch_profile_facts(
            node_uuids=node_uuids, namespace=namespace, limit=limit
        )

    def fetch_profile_facts_by_uuid(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        """Fetch profile facts by edge uuid, with the same columns and filters."""
        return self._memory_queries.fetch_profile_facts_by_uuid(
            edge_uuids=edge_uuids, namespace=namespace
        )

    def fetch_fact_conflicts(
        self, *, edge_uuids: list[str], namespace: str
    ) -> list[dict[str, object]]:
        """Fetch unresolved edge-invalidation conflicts touching the given edges."""
        return self._memory_queries.fetch_fact_conflicts(
            edge_uuids=edge_uuids, namespace=namespace
        )

    def fetch_profile_mentions(
        self, *, node_uuids: list[str], namespace: str, surface_limit: int
    ) -> dict[str, Any]:
        """Fetch mention totals and surface forms for the given nodes."""
        return self._memory_queries.fetch_profile_mentions(
            node_uuids=node_uuids, namespace=namespace, surface_limit=surface_limit
        )

    def fetch_identity_evidence(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 200
    ) -> list[str]:
        """Raw surface strings of the node's newest ``edge_limit`` MENTIONS edges."""
        return self._memory_queries.fetch_identity_evidence(
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def fetch_mention_bands(
        self, *, node_uuid: str, namespace: str, edge_limit: int = 500
    ) -> dict[str, Any]:
        """Bounded per-(episode, surface) MENTIONS rows plus proposed-uuid existence."""
        return self._memory_queries.fetch_mention_bands(
            node_uuid=node_uuid, namespace=namespace, edge_limit=edge_limit
        )

    def fetch_identity_proposals(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded identity proposals from the ``p`` keys on the newest MENTIONS surfaces."""
        return self._memory_queries.fetch_identity_proposals(
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def fetch_self_relation_evidence(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Bounded ``r`` mentions and self/person profile facts, read-only."""
        return self._memory_queries.fetch_self_relation_evidence(
            namespace=namespace, limit=limit, entity_uuids=entity_uuids
        )

    def count_current_assertions(
        self, subject_uuids: list[str], *, namespace: str | None = None
    ) -> int:
        """Count current typed assertions for the given subjects."""
        return self._typed_assertions.count_current_assertions(
            subject_uuids, namespace=namespace
        )

    def fetch_candidate_fact_edges(
        self, node_uuids: list[str]
    ) -> list[dict[str, object]]:
        """Fetch fact-edge identity (edge uuid + both endpoints) for candidate nodes."""
        return self._memory_queries.fetch_candidate_fact_edges(node_uuids)

    def fetch_candidate_provenance(
        self, node_uuids: list[str], *, namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Raw per-candidate provenance (SUPPORTED_BY / ANCHORED_TO project / MENTIONS source)."""
        return self._memory_queries.fetch_candidate_provenance(node_uuids, namespace=namespace)

    def fetch_result_provenance(
        self, uuids: list[str], namespace: str | None = None
    ) -> list[dict[str, object]]:
        """Raw who-said-it signals (episode sources, first seen, turn ids) per result id."""
        return self._memory_queries.fetch_result_provenance(uuids, namespace)

    def fetch_node_receipts(
        self, node_uuid: str, namespace: str | None = None
    ) -> dict[str, object] | None:
        """Receipts for one node: its MENTIONS source episodes + SUPPORTED_BY evidence + ANCHORED_TO paths."""
        return self._memory_queries.fetch_node_receipts(node_uuid, namespace=namespace)

    def fetch_adjacency_pairs(
        self,
        candidate_uuids: list[str],
        namespace: str | None = None,
    ) -> list[dict[str, object]]:
        """Find edges connecting candidates to each other."""
        return self._memory_queries.fetch_adjacency_pairs(
            candidate_uuids, namespace=namespace,
        )

    def touch_retrieved_nodes(self, node_uuids: list[str], *, namespace: str | None = None) -> int:
        """Update last_accessed for retrieved nodes, return count touched."""
        return self._memory_queries.touch_retrieved_nodes(node_uuids, namespace=namespace)
