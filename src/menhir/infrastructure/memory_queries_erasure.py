"""Part of MemoryQueryRepository: Single-memory erasure with the scalar cascade.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.claim_reread_block import (
    claim_reread_mark_block,
    erased_assertion_set_block,
    reread_blocked_sources_statement,
)
from menhir.infrastructure.cypher_dialect import CypherDialect
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt, ErasureTargetMovedError
from menhir.infrastructure.erasure_fence_cypher import fence_key_cypher
from menhir.infrastructure.erasure_receipts import receipt_clause
from menhir.infrastructure.memory_queries_core import MemoryQueryBase
from menhir.infrastructure.owed_counts_carry import (
    drop_absent_owed_subjects_statement,
    drop_erased_owed_subjects_calls,
    reset_watermarks_cypher,
)
from menhir.infrastructure.view_erase_blank import (
    blank_view_text,
    blanked_property_names,
    erased_assertion_slot_reads,
    scalar_view_kind_predicate,
    view_anchored_on_erased_assertion,
    view_needs_erase_work,
    view_on_erased_slot,
)

#: The four View-cleanup counts one namespace's absent-target View write reports.
_VIEW_CLEANUP_COUNT_KEYS: tuple[str, ...] = (
    "dependent_views_retired",
    "dependent_views_scrubbed",
    "view_repairs_created",
    "watermarks_reset",
)


def _erased_assertion_condition(assertion: str, *, dialect: CypherDialect) -> str:
    """Cypher predicate true for a :TypedAssertion this single-memory erase deletes.

    ``assertion`` names the variable holding the assertion; ``dialect`` picks the FalkorDB
    pattern-comprehension form of the admission lookup.
    """
    admitted = (
        f"any(link IN [(ep:Episodic)-[:ADMITTED_ON]->(t:TurnEvidence) | "
        f"{{episode:ep.uuid,turn:t.turn_id}}] WHERE link.episode = $node_uuid "
        f"AND link.turn = {assertion}.episode_uuid)"
        if dialect.native else f"""EXISTS {{
                           MATCH (source_ep:Episodic {{uuid: $node_uuid}})
                                 -[:ADMITTED_ON]->(:TurnEvidence {{turn_id: {assertion}.episode_uuid}})
                       }}"""
    )
    return (
        f"{assertion}.assertion_id = $node_uuid OR {assertion}.episode_uuid = $node_uuid "
        f"OR {assertion}.subject_uuid = $node_uuid OR {admitted}"
    )


class MemoryErasureMixin(MemoryQueryBase):
    """Single-memory erasure with the scalar cascade."""

    def erase_target_namespace_keys(self, node_uuid: str) -> list[str]:
        """The canonical namespace keys of every node an erase of ``node_uuid`` addresses.

        Entity/Episodic by uuid, TurnEvidence by turn_id, assertions by their cascade ids. Empty when the
        target is absent. The cascade and the coordinator's scope check share this (CF-326).
        """
        rows = self.neo4j.execute(
            """
            OPTIONAL MATCH (target)
            WHERE ((target:Entity OR target:Episodic) AND target.uuid = $node_uuid)
               OR (target:TurnEvidence AND target.turn_id = $node_uuid)
               OR (target:TypedEventAssertion AND (
                   target.episode_uuid = $node_uuid OR target.turn_evidence_uuid = $node_uuid
               ))
               OR (target:TypedAssertion AND (
                   target.assertion_id = $node_uuid
                   OR target.episode_uuid = $node_uuid
                   OR target.subject_uuid = $node_uuid
               ))
            WITH [target IN collect(DISTINCT target) WHERE target IS NOT NULL |
                CASE
                    WHEN trim(toString(coalesce(target.namespace, target.group_id, ''))) = ''
                    THEN 'default'
                    ELSE trim(toString(coalesce(target.namespace, target.group_id)))
                END
            ] AS keys
            UNWIND CASE WHEN size(keys) = 0 THEN [null] ELSE keys END AS namespace_key
            RETURN collect(DISTINCT namespace_key) AS namespace_keys
            """,
            params={"node_uuid": node_uuid},
        )
        return [
            str(value) for value in (
                rows[0].get("namespace_keys", []) if rows else []
            ) if value is not None and str(value).strip()
        ]

    def delete_memory_with_scalar_cascade(
        self,
        node_uuid: str,
        *,
        operation_id: str,
        erased_uuids: Sequence[str] | None = None,
        deletable_entity_uuids: Sequence[str] | None = None,
        scope_namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, Any]:
        """Delete one memory/observation and its authoritative scalar assertions atomically.

        A surfaced observation is addressed by ``assertion_id``; an Entity/Episodic deletion also
        removes assertions bound to or grounded on that node.  A pending repair receipt is created
        for every affected subject+namespace in the SAME Neo4j transaction as the deletion.  Thus a
        crash can delay View repair, but can never make the work undiscoverable (G15/G20).
        """
        namespace_keys = self.erase_target_namespace_keys(node_uuid)
        scope = normalize_namespace(scope_namespace) if scope_namespace is not None else None
        if scope and namespace_keys and namespace_keys != [scope]:
            # CF-326: a scoped caller never cascades into another namespace, even when it names
            # an existing foreign node (e.g. a TurnEvidence turn_id the ownership guard missed).
            raise PermissionError(
                f"erase target resolves to namespace(s) {namespace_keys}, outside {scope!r}; "
                "refusing a cross-namespace cascade"
            )
        erased = list(dict.fromkeys(str(u) for u in (erased_uuids or [node_uuid]) if u))
        if not namespace_keys:
            if not erased:
                return self._empty_memory_erasure_result()
            # Target already gone: its derived fact edges and leftover raw captures can still carry
            # the erased text. A scoped caller (pinned, or naming a namespace) touches only its own
            # namespace: an absent uuid passes the ownership guard, so it must not reach other
            # silos (F4).
            return self._erase_absent_target(
                node_uuid, erased, scope, receipt_op, operation_id, attempt
            )
        if len(namespace_keys) != 1:
            raise RuntimeError(
                "evidence erasure target resolves to multiple canonical namespaces; refusing "
                "an unfenced cross-namespace mutation"
            )
        result = self._delete_memory_with_scalar_cascade_in_namespace(
            node_uuid,
            operation_id=operation_id,
            namespace_key=namespace_keys[0],
            receipt_op=receipt_op,
            erased_uuids=erased or [node_uuid],
            deletable_entity_uuids=deletable_entity_uuids,
            attempt=attempt,
        )
        if result is not None:
            return result
        # Nothing matched: the target went away or changed namespace after the read above (#1324).
        if self.erase_target_namespace_keys(node_uuid):
            # Not retried here: this attempt sealed the namespace first read, not the current one.
            raise ErasureTargetMovedError(
                "erase target still exists but was not deleted: its namespace changed during the erase"
            )
        return self._erase_absent_target(
            node_uuid, erased or [node_uuid], scope, receipt_op, operation_id, attempt
        )

    @staticmethod
    def _empty_memory_erasure_result() -> dict[str, Any]:
        return {
            "derived_edges_deleted": 0,
            "derived_edges_flagged": 0,
            "derived_entities_deleted": 0,
            "derived_entities_flagged": 0,
            "derived_unknown_provenance": 0,
            "derived_conflicts_deleted": 0,
            "derived_edges_deleted_uuids": [],
            "derived_edges_flagged_uuids": [],
            "derived_entities_deleted_uuids": [],
            "derived_entities_flagged_uuids": [],
            "touched": False,
            "memory_touched": 0,
            "assertions_deleted": 0,
            "sibling_assertion_uuids": [],
            "reread_blocked_sources": [],
            "heads_deleted": 0,
            "dependent_views_retired": 0,
            "dependent_views_scrubbed": 0,
            "view_repairs_created": 0,
            "watermarks_reset": 0,
            "leftover_views_scrubbed": 0,
            "leftover_notes_deleted": 0,
            "event_assertions_deleted": 0,
            "event_heads_deleted": 0,
            "repairs": [],
        }

    def _erase_absent_target(
        self,
        node_uuid: str,
        erased: list[str],
        scope: str | None,
        receipt_op: str | None,
        operation_id: str,
        attempt: ErasureAttempt | None,
    ) -> dict[str, Any]:
        """Clean what still names a target already gone: retired Views, stale-anchor notes, edges,
        raw captures and the lists of counts still owed."""
        view_counts = self._erase_absent_views(node_uuid, scope, operation_id, attempt)
        note_params: dict[str, Any] = {"erased_uuids": erased}
        if scope:
            note_params["namespace_key"] = scope
        note_rows = self._execute_erasure(
            self._absent_note_delete_statement(scoped=bool(scope)),
            params=note_params,
            attempt=attempt,
        )
        dialect = self._dialect
        edge_params: dict[str, Any] = {
            "node_uuid": node_uuid, "erased_uuids": erased, "receipt_op": receipt_op,
        }
        edge_stmt = self._derived_edge_only_statement(dialect)
        if scope:
            edge_params["namespace_key"] = scope
            edge_stmt = self._derived_edge_only_scoped_statement(dialect)
        edge_rows = self._execute_erasure(edge_stmt, params=edge_params, attempt=attempt)
        raw_stmt = (
            self._derived_raw_capture_only_scoped_statement(dialect) if scope
            else self._derived_raw_capture_only_statement(dialect)
        )
        raw_rows = self._execute_erasure(
            raw_stmt,
            # The entity statement merges a DerivedRederiveRepair, which needs a namespace
            # even when the caller named none: an unscoped erasure files under the default.
            params={**edge_params, "namespace_key": scope or "default"},
            attempt=attempt,
        )
        raw_row = dict(raw_rows[0]) if raw_rows else {}
        result = self._empty_memory_erasure_result()
        self._merge_absent_derived_result(
            result, dict(edge_rows[0]) if edge_rows else {}, raw_row
        )
        result["leftover_views_scrubbed"] = view_counts["dependent_views_scrubbed"]
        result["leftover_notes_deleted"] = (
            int(note_rows[0].get("leftover_notes_deleted") or 0) if note_rows else 0
        )
        result.update(view_counts)
        owed_params: dict[str, Any] = {
            "gone_uuids": [*erased, *result["derived_entities_deleted_uuids"]]
        }
        if scope:
            owed_params["namespace_key"] = scope
        self._execute_erasure(
            drop_absent_owed_subjects_statement(
                f"{fence_key_cypher('cw')} = $namespace_key" if scope else ""
            ),
            params=owed_params,
            attempt=attempt,
        )
        if receipt_op is not None:
            blocked_params: dict[str, Any] = {"receipt_op": receipt_op}
            if scope:
                blocked_params["namespace_key"] = scope
            blocked_rows = self._execute_erasure(
                reread_blocked_sources_statement(scoped=bool(scope)),
                params=blocked_params,
                attempt=attempt,
            )
            result["reread_blocked_sources"] = list(
                (blocked_rows[0].get("reread_blocked_sources") or []) if blocked_rows else []
            )
        return result

    def read_reread_blocked_sources(
        self, receipt_op: str, *, scope_namespace: str | None = None
    ) -> list[str]:
        """Read back the source messages an erase marked with ``receipt_op`` (read-only).

        A replay whose graph delete is not repeated calls this to recover the ids its
        committed result reports. ``scope_namespace`` limits the read to that namespace's
        fence, as the absent-target erase does.
        """
        scope = normalize_namespace(scope_namespace) if scope_namespace is not None else None
        params: dict[str, Any] = {"receipt_op": receipt_op}
        if scope:
            params["namespace_key"] = scope
        rows = self._execute_erasure(
            reread_blocked_sources_statement(scoped=bool(scope)), params=params
        )
        values = rows[0].get("reread_blocked_sources") if rows else None
        return [
            str(value)
            for value in (values or [])
            if value is not None and str(value).strip()
        ]

    @classmethod
    def _absent_note_delete_statement(cls, *, scoped: bool) -> str:
        """Delete the stale-anchor notes of the raw captures an absent-target erase drops.

        A note filed against the erased memory or against a leftover raw capture of it still
        names it. ``scoped`` adds the caller's silo filters to both the raw-capture and the note
        match, so a scoped erase leaves another namespace's nodes alone. Every list concatenation
        stays bracketed: FalkorDB misparses ``x IN a + b``.
        """
        rc_filter = cls._ABSENT_RAW_CAPTURE_NS_FILTER  # exactly what the raw-capture pass deletes
        note_filter = "n.memory_uuid IN memory_uuids"
        if scoped:
            rc_filter += " " + cls._DERIVED_ENTITY_NS_FILTER.replace("e.", "rc.")
            note_filter += f" AND ({fence_key_cypher('n')}) = $namespace_key"
        return f"""
        OPTIONAL MATCH (rc:Entity)
        WHERE rc.raw_capture_for IN $erased_uuids {rc_filter}
        WITH [x IN collect(DISTINCT rc.uuid) WHERE x IS NOT NULL] AS rc_uuids
        WITH ($erased_uuids + rc_uuids) AS memory_uuids
        OPTIONAL MATCH (n:StaleAnchorVerification)
        WHERE {note_filter}
        WITH collect(DISTINCT n) AS notes
        FOREACH (n IN notes | DETACH DELETE n)
        RETURN size(notes) AS leftover_notes_deleted
        """

    def _erase_absent_views(
        self,
        node_uuid: str,
        scope: str | None,
        operation_id: str,
        attempt: ErasureAttempt | None,
    ) -> dict[str, int]:
        """Blank and retire the Views that still name a target already gone from the graph.

        A read finds the namespaces holding such a View, so an erase that reaches no View creates no
        fence node. Each returned namespace is then fenced and cleaned by one write.
        """
        blanked = sorted(blanked_property_names())
        namespaces = self._absent_view_namespaces(node_uuid, scope, blanked, attempt)
        write_statement = self._absent_view_write_statement(
            self._absent_view_predicate(scoped=True)
        )
        counts: dict[str, int] = dict.fromkeys(_VIEW_CLEANUP_COUNT_KEYS, 0)
        for namespace_key in namespaces:
            rows = self._execute_erasure(
                write_statement,
                params={
                    "node_uuid": node_uuid,
                    "operation_id": operation_id,
                    "namespace_key": namespace_key,
                    "blanked_properties": blanked,
                },
                attempt=attempt,
            )
            counts = self._add_view_counts(counts, rows[0] if rows else {})
        return counts

    def _absent_view_namespaces(
        self,
        node_uuid: str,
        scope: str | None,
        blanked: list[str],
        attempt: ErasureAttempt | None,
    ) -> list[str]:
        """The namespaces of the Views still naming ``node_uuid``, read under the caller scope."""
        params: dict[str, Any] = {"node_uuid": node_uuid, "blanked_properties": blanked}
        if scope:
            params["namespace_key"] = scope
        rows = self._execute_erasure(
            self._absent_view_read_statement(self._absent_view_predicate(scoped=bool(scope))),
            params=params,
            attempt=attempt,
        )
        keys = (rows[0].get("view_namespace_keys") or []) if rows else []
        return [str(key) for key in keys if key is not None and str(key).strip()]

    @classmethod
    def _absent_view_predicate(cls, *, scoped: bool) -> str:
        """The dependent-View admission test of the absent-target View read and write.

        ``scoped`` appends the caller's namespace filter; the write always appends one, so an
        unscoped erase still fences each namespace the read returned separately.
        """
        predicate = (
            f"($node_uuid IN coalesce(v.episode_uuids, []) "
            f"OR v.turn_evidence_uuid = $node_uuid "
            f"OR v.view_subject_uuid = $node_uuid) "
            f"AND coalesce(v.uuid, '') <> $node_uuid "
            f"AND {view_needs_erase_work('v')}"
        )
        if not scoped:
            return predicate
        return f"{predicate} {cls._DERIVED_ENTITY_NS_FILTER.replace('e.', 'v.')}"

    @staticmethod
    def _absent_view_read_statement(predicate: str) -> str:
        """Statement reading the namespaces of the Views that still need erase work."""
        return f"""
        OPTIONAL MATCH (v:Entity)
        WHERE (coalesce(v.is_view, false) OR coalesce(v.is_quantstate, false)
               OR v.view_kind IS NOT NULL)
          AND ({predicate})
        WITH CASE
                 WHEN v IS NULL THEN null
                 WHEN trim(toString(coalesce(v.namespace, v.group_id, ''))) = ''
                 THEN 'default'
                 ELSE trim(toString(coalesce(v.namespace, v.group_id)))
             END AS view_namespace_key
        RETURN collect(DISTINCT view_namespace_key) AS view_namespace_keys
        """

    def _absent_view_write_statement(self, predicate: str) -> str:
        """Statement fencing one namespace and retiring, repairing and scrubbing its Views."""
        clock = self._erasure_clock_expression
        return f"""
        MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
        ON CREATE SET f.generation = 0, f.created_at = {clock}
        SET f.lock_nonce = $operation_id, f.locked_at = {clock}
        WITH [f] AS fences, [] AS erased_assertions
        CALL {{
            WITH fences, erased_assertions
            {self._view_cleanup_block(predicate)}
        }}
        RETURN dependent_views_retired, dependent_views_scrubbed,
               view_repairs_created, watermarks_reset
        """

    @staticmethod
    def _add_view_counts(counts: dict[str, int], row: dict[str, Any]) -> dict[str, int]:
        """Add the View-cleanup counts of one namespace write row into *counts*."""
        return {key: counts[key] + int(row.get(key) or 0) for key in counts}

    @classmethod
    def _merge_absent_derived_result(
        cls, result: dict[str, Any], edge_row: dict[str, Any], raw_row: dict[str, Any]
    ) -> None:
        """Fold the edge-statement row and the raw-capture row into *result*.

        A uuid the raw-capture statement deleted is never reported as flagged: the sidecar purge
        reads the deleted uuids and would otherwise treat the same item as still present.
        """
        entities_deleted = cls._uuids_of(raw_row.get("entities_deleted_uuids"))
        edges_deleted = cls._uuids_of(
            edge_row.get("edges_deleted_uuids"), raw_row.get("dropped_edge_uuids")
        )
        entities_flagged = cls._uuids_of(
            edge_row.get("holders_flagged_uuids"), raw_row.get("entities_flagged_uuids")
        )
        result["derived_entities_deleted_uuids"] = entities_deleted
        result["derived_entities_deleted"] = len(entities_deleted)
        result["derived_edges_deleted_uuids"] = edges_deleted
        result["derived_edges_deleted"] = len(edges_deleted)
        result["derived_conflicts_deleted"] = int(edge_row.get("conflicts_deleted") or 0) + int(
            raw_row.get("dropped_conflicts_deleted") or 0
        )
        edges_deleted_set = set(edges_deleted)
        edges_flagged = [
            uuid for uuid in cls._uuids_of(edge_row.get("edges_flagged_uuids"))
            if uuid not in edges_deleted_set
        ]
        result["derived_edges_flagged_uuids"] = edges_flagged
        result["derived_edges_flagged"] = len(edges_flagged)
        entities_deleted_set = set(entities_deleted)
        kept_flagged = [
            uuid for uuid in entities_flagged if uuid not in entities_deleted_set
        ]
        result["derived_entities_flagged_uuids"] = kept_flagged
        result["derived_entities_flagged"] = len(kept_flagged)

    @staticmethod
    def _uuids_of(*groups: Sequence[str] | None) -> list[str]:
        """The non-null uuids of *groups*, deduplicated in first-seen order."""
        return list(
            dict.fromkeys(str(u) for group in groups for u in (group or []) if u is not None)
        )

    def _view_cleanup_block(self, match_predicate: str) -> str:
        """Body of the CALL block that retires, repairs and scrubs the erase's Views.

        ``match_predicate`` is the caller-specific tail of the dependent-View admission test.
        """
        native = self._dialect.native
        view_has_events = (
            'size([(v)-[:EVENT_HISTORY_ENTRY]->(entry:TypedEventAssertion) | entry]) > 0'
            if native else """EXISTS {
                                 MATCH (v)-[:EVENT_HISTORY_ENTRY]->(:TypedEventAssertion)
                             }"""
        )
        surviving_scalar_source = (
            'any(source IN [(v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(source:TypedAssertion) | '
            'source] WHERE NOT (source IN erased_assertions))'
            if native else """EXISTS {
                                 MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]
                                       ->(source:TypedAssertion)
                                 WHERE NOT (source IN erased_assertions)
                             }"""
        )
        surviving_event_source = (
            'any(source IN [(v)-[:EVENT_HISTORY_ENTRY]->(source:TypedEventAssertion) | source] WHERE '
            "coalesce(source.episode_uuid,'')<>$node_uuid AND coalesce(source.turn_evidence_uuid,'')<>$node_uuid)"
            if native else """EXISTS {
                                 MATCH (v)-[:EVENT_HISTORY_ENTRY]->(source:TypedEventAssertion)
                                 WHERE coalesce(source.episode_uuid, '') <> $node_uuid
                                   AND coalesce(source.turn_evidence_uuid, '') <> $node_uuid
                             }"""
        )
        scalar_kind = scalar_view_kind_predicate("repair.view.view_kind")
        return f"""OPTIONAL MATCH (v:Entity)
                {'WITH fences, erased_assertions, collect(DISTINCT CASE WHEN' if native else 'WHERE'} (coalesce(v.is_view, false)
                       OR coalesce(v.is_quantstate, false)
                       OR v.view_kind IS NOT NULL)
                  AND (
                      {match_predicate}
                  )
                {'THEN v ELSE null END) AS dependent_views' if native else 'WITH fences, erased_assertions, collect(DISTINCT v) AS dependent_views'}
                WITH fences, erased_assertions, dependent_views,
                     [v IN dependent_views
                      WHERE coalesce(v.view_current, v.qs_current, true)
                        AND NOT coalesce(v.retired, false)] AS current_views
                FOREACH (v IN dependent_views |
                    SET v.episode_uuids = [eid IN coalesce(v.episode_uuids, [])
                                           WHERE eid <> $node_uuid],
                        v.supporting_event_count = size([eid IN coalesce(v.episode_uuids, [])
                                                         WHERE eid <> $node_uuid])
                )
                FOREACH (v IN [candidate IN dependent_views
                               WHERE candidate.turn_evidence_uuid = $node_uuid] |
                    REMOVE v.turn_evidence_uuid
                )
                FOREACH (v IN current_views |
                    SET v.view_current = false,
                        v.qs_current = false,
                        v.retired = true,
                        v.retired_reason = 'contributing_evidence_erased',
                        v.expired_at = {self._erasure_clock_expression},
                        v.last_accessed = {self._erasure_clock_expression}
                    REMOVE v.ss_view_key_current
                )
                {'WITH fences, erased_assertions, dependent_views, current_views' if native else ''}
                {'UNWIND CASE WHEN size(current_views)=0 THEN [null] ELSE current_views END AS v' if native else ''}
                WITH fences, erased_assertions, dependent_views, current_views,
                     {'collect(CASE WHEN v IS NULL THEN null ELSE' if native else '[v IN current_views |'} {{
                         view: v,
                         source_family: CASE
                             WHEN v.view_kind IN ['scalar_state', 'scalar_history']
                             THEN 'typed_scalar_assertions'
                             WHEN v.view_kind = 'timeline' AND {view_has_events}
                             THEN 'typed_event_assertions'
                             ELSE 'none'
                         END,
                         reconstructible: CASE
                             WHEN v.view_kind IN ['scalar_state', 'scalar_history'] AND {surviving_scalar_source}
                             THEN true
                             WHEN v.view_kind = 'timeline' AND {surviving_event_source}
                             THEN true
                             ELSE false
                         END
                     }} {'END)' if native else ']'} AS view_repairs
                FOREACH (repair IN view_repairs |
                    MERGE (rr:ViewProjectionRepair {{
                        repair_key: $operation_id + '\u001f' + repair.view.uuid
                    }})
                    ON CREATE SET rr.operation_id = $operation_id,
                                  rr.operation_kind = 'EVIDENCE_ERASURE',
                                  rr.view_uuid = repair.view.uuid,
                                  rr.view_key = CASE WHEN {scalar_kind}
                                  THEN coalesce(repair.view.view_key, repair.view.qs_key)
                                  ELSE null END,
                                  rr.view_kind = repair.view.view_kind,
                                  rr.namespace = coalesce(
                                      repair.view.namespace, repair.view.group_id, 'default'),
                                  rr.namespace_key = head(fences).namespace_key,
                                  rr.fence_generation = head(fences).generation,
                                  rr.view_subtype = repair.view.view_subtype,
                                  rr.subject_uuid = repair.view.view_subject_uuid,
                                  rr.predicate = CASE WHEN {scalar_kind}
                                      THEN repair.view.view_predicate ELSE null END,
                                  rr.domain = CASE WHEN {scalar_kind}
                                      THEN coalesce(repair.view.view_domain, '') ELSE null END,
                                  rr.source_family = repair.source_family,
                                  rr.reconstructible = repair.reconstructible,
                                  rr.remaining_evidence_count = size(
                                      coalesce(repair.view.episode_uuids, [])),
                                  rr.status = CASE
                                      WHEN repair.reconstructible THEN 'pending'
                                      ELSE 'terminal_not_rebuildable'
                                  END,
                                  rr.terminal_reason = CASE
                                      WHEN NOT repair.reconstructible
                                      THEN 'not_rebuildable'
                                      ELSE null
                                  END,
                                  rr.started_at = {self._erasure_clock_expression}
                )
                FOREACH (blanked IN dependent_views | {blank_view_text("blanked")})
                WITH fences, dependent_views, current_views
                CALL {{
                    WITH fences, dependent_views
                    WITH [fence IN fences | fence.namespace_key]
                         + [v IN dependent_views |
                            coalesce(v.namespace, v.group_id, 'default')] AS namespaces
                    UNWIND CASE WHEN size(namespaces) = 0
                                THEN [null] ELSE namespaces END AS ns
                    OPTIONAL MATCH (w)
                    WHERE (w:ConsolidationWatermark OR w:ScalarConsolidationWatermark
                           OR w:EventConsolidationWatermark OR w:CountingConsolidationWatermark)
                      AND (coalesce(w.group_id, w.namespace, '') = ns
                           OR (ns = 'default'
                               AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null', '::nul::null']))
                    {reset_watermarks_cypher()}
                    RETURN size([w IN watermarks WHERE w IS NOT NULL]) AS watermarks_reset
                }}
                RETURN size(current_views) AS dependent_views_retired,
                       size(dependent_views) AS dependent_views_scrubbed,
                       size(current_views) AS view_repairs_created,
                       watermarks_reset"""

    def _delete_memory_with_scalar_cascade_in_namespace(
        self,
        node_uuid: str,
        *,
        operation_id: str,
        namespace_key: str,
        receipt_op: str | None = None,
        erased_uuids: Sequence[str] | None = None,
        deletable_entity_uuids: Sequence[str] | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, Any] | None:
        """Apply one erasure after locking and revalidating its preflight namespace; None on a miss."""
        dialect = self._dialect
        native = dialect.native
        erased = list(erased_uuids) if erased_uuids else [node_uuid]
        deletable = None if deletable_entity_uuids is None else list(deletable_entity_uuids)
        evidence_mentions_view = (
            'any(evidence IN [(evidence)-[:MENTIONS]->(v) | evidence] WHERE '
            '(evidence:Episodic AND evidence.uuid=$node_uuid) OR '
            '(evidence:TurnEvidence AND evidence.turn_id=$node_uuid))'
            if native else """EXISTS {
                          MATCH (evidence)-[:MENTIONS]->(v)
                          WHERE (evidence:Episodic AND evidence.uuid = $node_uuid)
                             OR (evidence:TurnEvidence AND evidence.turn_id = $node_uuid)
                      }"""
        )
        view_event_from_target = (
            'any(entry IN [(v)-[:EVENT_HISTORY_ENTRY]->(entry:TypedEventAssertion) | entry] WHERE '
            'entry.episode_uuid=$node_uuid OR entry.turn_evidence_uuid=$node_uuid)'
            if native else """EXISTS {
                          MATCH (v)-[:EVENT_HISTORY_ENTRY]->(entry:TypedEventAssertion)
                          WHERE entry.episode_uuid = $node_uuid
                             OR entry.turn_evidence_uuid = $node_uuid
                      }"""
        )
        erased_condition = _erased_assertion_condition("matched_assertion", dialect=dialect)
        # A scalar View with a provenance edge to an assertion this erase deletes (#901).
        view_scalar_from_target = view_anchored_on_erased_assertion(
            "anchor IN erased_assertions"
        )
        # A View dependent on this erase: one whose provenance names the erased memory.
        view_match = f"""$node_uuid IN coalesce(v.episode_uuids, [])
                      OR v.turn_evidence_uuid = $node_uuid
                      OR v.view_subject_uuid = $node_uuid
                      OR {evidence_mentions_view}
                      // An event timeline shows its entries' text. the events below are deleted.
                      OR {view_event_from_target}
                      OR {view_scalar_from_target}
                      OR {view_on_erased_slot()}"""
        event_grounded_on_target = (
            'any(source IN [(source)-[:FOUNDS|GROUNDS]->(event) | source] WHERE '
            '(source:TurnEvidence AND source.turn_id=$node_uuid) OR (source:Episodic AND source.uuid=$node_uuid))'
            if native else """EXISTS {
                       MATCH (source)-[:FOUNDS|GROUNDS]->(event)
                       WHERE (source:TurnEvidence AND source.turn_id = $node_uuid)
                          OR (source:Episodic AND source.uuid = $node_uuid)
                   }"""
        )
        event_head_has_survivors = (
            'any(outside IN [(event_head)-[:HAS_VERSION]->(outside:TypedEventAssertion) | outside] WHERE NOT '
            'outside IN doomed_events)'
            if native else """EXISTS {
                      MATCH (event_head)-[:HAS_VERSION]->(outside:TypedEventAssertion)
                      WHERE NOT outside IN doomed_events
                  }"""
        )
        derived_cleanup = self._derived_edge_call(dialect) + self._derived_entity_call(dialect)
        # Read-marker keys: FalkorDB's "+" is unsafe at 512 bytes, so the dialect joins the text.
        read_marker_keys = ", ".join(
            dialect.join_text([f"'{kind}:'", "$node_uuid"]) for kind in ("scalar", "event")
        )
        # legacy event-history data cleanup, kept after the lane was archived so erasure stays complete
        rows = self._execute_erasure(
            f"""
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._erasure_clock_expression}
            SET f.lock_nonce = $operation_id, f.locked_at = {self._erasure_clock_expression}
            WITH f
            OPTIONAL MATCH (target)
            WHERE ((target:Entity OR target:Episodic) AND target.uuid = $node_uuid)
               OR (target:TurnEvidence AND target.turn_id = $node_uuid)
               OR (target:TypedEventAssertion AND (
                   target.episode_uuid = $node_uuid OR target.turn_evidence_uuid = $node_uuid
               ))
               OR (target:TypedAssertion AND (
                   target.assertion_id = $node_uuid
                   OR target.episode_uuid = $node_uuid
                   OR target.subject_uuid = $node_uuid
               ))
            WITH f, [candidate IN collect(DISTINCT target) WHERE candidate IS NOT NULL |
                CASE
                    WHEN trim(toString(coalesce(candidate.namespace, candidate.group_id, ''))) = ''
                    THEN 'default'
                    ELSE trim(toString(coalesce(candidate.namespace, candidate.group_id)))
                END
            ] AS actual_namespace_keys
            WHERE size(actual_namespace_keys) > 0
              AND all(actual_key IN actual_namespace_keys WHERE actual_key = f.namespace_key)
            WITH [f] AS fences
            {erased_assertion_set_block(erased_condition)}
            CALL {{
                WITH fences, erased_assertions, claim_assertions
                {erased_assertion_slot_reads("fences, erased_assertions", "claim_assertions")}
                {self._view_cleanup_block(view_match)}
            }}
            CALL {{
                WITH erased_assertions, claim_assertions
                WITH [a IN erased_assertions WHERE a IS NOT NULL] AS doomed_assertions,
                     [c IN claim_assertions WHERE c IS NOT NULL] AS reread_claim_assertions
                WITH doomed_assertions, reread_claim_assertions,
                     [c IN reread_claim_assertions
                      WHERE c.assertion_id IS NOT NULL AND c.assertion_id <> $node_uuid
                      | c.assertion_id] AS sibling_assertion_uuids
                {claim_reread_mark_block("doomed_assertions, sibling_assertion_uuids", claim_list="reread_claim_assertions")}
                UNWIND CASE WHEN size(doomed_assertions) = 0
                            THEN [null] ELSE doomed_assertions END AS doomed_assertion
                WITH reread_blocked_sources, sibling_assertion_uuids,
                     collect(DISTINCT CASE WHEN doomed_assertion IS NULL THEN null ELSE
                         {{ subject_uuid: doomed_assertion.subject_uuid,
                            namespace: doomed_assertion.namespace }} END) AS repairs_raw,
                     collect(DISTINCT CASE WHEN doomed_assertion IS NULL THEN null
                                           ELSE doomed_assertion.source_key END) AS source_keys_raw,
                     collect(DISTINCT CASE WHEN doomed_assertion IS NULL THEN null
                                           ELSE doomed_assertion.assertion_id END) AS assertion_ids_raw,
                     collect(DISTINCT doomed_assertion) AS doomed_raw
                WITH reread_blocked_sources, sibling_assertion_uuids,
                     [r IN repairs_raw WHERE r IS NOT NULL] AS repairs,
                     [k IN source_keys_raw WHERE k IS NOT NULL] AS source_keys,
                     [i IN assertion_ids_raw WHERE i IS NOT NULL] AS assertion_ids,
                     [a IN doomed_raw WHERE a IS NOT NULL] AS doomed
                FOREACH (repair IN repairs |
                    MERGE (rr:ScalarProjectionRepair {{
                        repair_key: {self._scalar_repair_key_expression('MEMORY_DELETE')}
                    }})
                    ON CREATE SET rr.operation_id = $operation_id,
                                  rr.operation_kind = 'MEMORY_DELETE',
                                  rr.namespace = repair.namespace,
                                  rr.subject_uuid = repair.subject_uuid,
                                  rr.status = 'pending', rr.started_at = {self._erasure_clock_expression}
                )
                WITH reread_blocked_sources, sibling_assertion_uuids,
                     repairs, source_keys, assertion_ids, doomed,
                     size(doomed) AS assertions_deleted
                FOREACH (a IN doomed | DETACH DELETE a)
                WITH repairs, source_keys, assertion_ids, assertions_deleted,
                     reread_blocked_sources, sibling_assertion_uuids
                OPTIONAL MATCH (rb:AssertionRebind)
                WHERE rb.assertion_id IN assertion_ids
                WITH repairs, source_keys, assertions_deleted,
                     reread_blocked_sources, sibling_assertion_uuids,
                     collect(rb) AS stale_rebinds
                FOREACH (rb IN stale_rebinds | DETACH DELETE rb)
                RETURN repairs, source_keys, assertions_deleted,
                       reread_blocked_sources, sibling_assertion_uuids
            }}
            // Event assertions grounded on the target itself. Left in place they outlive their
            // evidence and the lane's timeline rebuild fails closed on them (#170 item 5). Not
            // via ADMITTED_ON: an admitted turn is erased by its own call, under its own fence.
            CALL {{
                OPTIONAL MATCH (event:TypedEventAssertion)
                {'WITH collect(DISTINCT CASE WHEN' if native else 'WHERE'} event.episode_uuid = $node_uuid
                   OR event.turn_evidence_uuid = $node_uuid
                   OR {event_grounded_on_target}
                {'THEN event ELSE null END) AS doomed_events' if native else 'WITH collect(DISTINCT event) AS doomed_events'}
                OPTIONAL MATCH (event_head:TypedEventAssertionHead)
                      -[:HAS_VERSION]->(head_event:TypedEventAssertion)
                {'WITH doomed_events, collect(DISTINCT CASE WHEN' if native else 'WHERE'} head_event IN doomed_events
                  AND NOT {event_head_has_survivors}
                {'THEN event_head ELSE null END) AS event_heads' if native else 'WITH doomed_events, collect(DISTINCT event_head) AS event_heads'}
                FOREACH (event IN doomed_events | DETACH DELETE event)
                FOREACH (head IN event_heads | DETACH DELETE head)
                RETURN size(doomed_events) AS event_assertions_deleted,
                       size(event_heads) AS event_heads_deleted
            }}
            // Derived edges/entities restating the erased text, before the node's MENTIONS go.
            {derived_cleanup}
            CALL {{
                WITH entities_deleted_uuids
                WITH [$node_uuid] + entities_deleted_uuids AS memory_uuids
                OPTIONAL MATCH (v:StaleAnchorVerification)
                WHERE v.memory_uuid IN memory_uuids
                WITH collect(DISTINCT v) AS stale_notes
                FOREACH (v IN stale_notes | DETACH DELETE v)
                RETURN size([v IN stale_notes WHERE v IS NOT NULL]) AS stale_notes_deleted
            }}
            {drop_erased_owed_subjects_calls("[$node_uuid] + entities_deleted_uuids",
                                             imports="entities_deleted_uuids")}
            // Only the target owns artifact evidence; evidence shared with another owner stays.
            CALL {{
                OPTIONAL MATCH (:Entity {{uuid: $node_uuid}})-[:SUPPORTED_BY]->(candidate:Evidence)
                WITH [u IN collect(DISTINCT CASE WHEN candidate IS NOT NULL THEN candidate.uuid
                                                 ELSE null END) WHERE u IS NOT NULL] AS evidence_uuids
                // '' keeps the indexed lookup valid when the target owns no evidence.
                WITH CASE WHEN size(evidence_uuids) = 0 THEN [''] ELSE evidence_uuids
                     END AS evidence_uuids
                OPTIONAL MATCH (e:Evidence)
                WHERE e.uuid IN evidence_uuids
                WITH e WHERE e IS NOT NULL
                OPTIONAL MATCH (other)-[:SUPPORTED_BY]->(e)
                WHERE coalesce(other.uuid, '') <> $node_uuid
                WITH collect(DISTINCT CASE WHEN e IS NOT NULL AND other IS NULL THEN e
                                           ELSE null END) AS doomed_evidence
                FOREACH (e IN doomed_evidence | DETACH DELETE e)
                RETURN size([e IN doomed_evidence WHERE e IS NOT NULL]) AS evidence_deleted
            }}
            CALL {{
                OPTIONAL MATCH (rm:TypedReadMarker)
                WHERE rm.marker_key IN [{read_marker_keys}]
                WITH collect(DISTINCT rm) AS read_markers
                FOREACH (m IN read_markers | DETACH DELETE m)
                RETURN size([m IN read_markers WHERE m IS NOT NULL]) AS read_markers_deleted
            }}
            CALL {{
                OPTIONAL MATCH (n)
                WHERE ((n:Entity OR n:Episodic) AND n.uuid = $node_uuid)
                   OR (n:TurnEvidence AND n.turn_id = $node_uuid)
                // UNION branches run in order and see earlier branches' writes: branch 2 sets
                // FAILED, so branch 3 must test the state from BEFORE any branch ran or it deletes
                // the in-flight tombstone the worker needs (e2e-21 erase_during_enrichment).
                //
                // A queue node is kept as a content-less tombstone whenever a twin could still
                // exist that this erase does not cover: enrichment running (PENDING/ENRICHING), an
                // unlinked tombstone whose worker may still publish (a repeat erase or replay,
                // review B-2), or a twin linked after the erase resolved its targets (B-1). The
                // late-twin case is flagged so compensation erases the twin.
                WITH n, coalesce(n.processing_state, '') AS prior_state,
                     n.resolved_episode_uuid AS prior_resolved,
                     (n['erased_at'] IS NOT NULL
                      OR coalesce(n.processing_substage, '') = 'deleted_by_user') AS prior_erased
                {'OPTIONAL MATCH (lt:Episodic {uuid: prior_resolved})' if native else ''}
                WITH n, prior_state,
                     {'(prior_resolved IS NOT NULL AND NOT prior_resolved IN $erased_uuids AND lt IS NOT NULL)' if native else '(prior_resolved IS NOT NULL AND NOT prior_resolved IN $erased_uuids AND EXISTS { MATCH (lt:Episodic {uuid: prior_resolved}) })'}
                         AS late_twin,
                     (prior_erased AND prior_resolved IS NULL) AS unlinked_tombstone,
                     (prior_resolved IS NOT NULL AND prior_resolved IN $erased_uuids)
                         AS drop_link
                WITH n, late_twin, drop_link,
                     (prior_state IN ['PENDING', 'ENRICHING'] OR unlinked_tombstone OR late_twin)
                         AS keep_tombstone
                CALL {{
                    WITH n, late_twin, keep_tombstone, drop_link
                    WITH n WHERE n:Entity
                    DETACH DELETE n
                    RETURN 1 AS touched
                    UNION
                    WITH n, late_twin, keep_tombstone, drop_link
                    WITH n, late_twin, drop_link WHERE n:Episodic AND keep_tombstone
                    FOREACH (_ IN CASE WHEN drop_link THEN [1] ELSE [] END |
                        REMOVE n.resolved_episode_uuid)
                    SET n.erasure_compensation_pending = CASE
                            WHEN late_twin THEN true ELSE n.erasure_compensation_pending END,
                        n.processing_state = 'FAILED',
                        n.processing_stage = 'failed',
                        n.processing_substage = 'deleted_by_user',
                        n.processing_substage_started_at = {self._erasure_clock_expression},
                        n.processing_progress = coalesce(n.processing_progress, 100.0),
                        n.processing_completed_at = {self._erasure_clock_expression},
                        n.processing_owner = null,
                        n.processing_lease_expires_at = null,
                        n.processing_heartbeat_at = {self._erasure_clock_expression},
                        n.processing_error = 'deleted_by_user',
                        n.erased_at = coalesce(n.erased_at, {self._erasure_clock_expression}),
                        n.processing_llm_active_task = null,
                        n.processing_llm_active_kind = null,
                        n.processing_llm_active_model = null,
                        n.processing_llm_active_endpoint = null
                    // The node is kept so the queue stops. the erased text is not.
                    REMOVE n.content, n.content_embedding, n.content_embedding_model,
                           n.preference_json, n.preference_key,
                           n.diff, n.ingest_key, n.ingest_request_sha256,
                           n.ingest_source_capture_version, n.ingest_embedding_input_version,
                           n.ingest_embedding_input_sha256, n.ingest_embedding_input_at,
                           n.ingest_graphiti_receipt_schema_version,
                           n.ingest_graphiti_replay_outcome,
                           n.ingest_graphiti_request_digest_version,
                           n.ingest_graphiti_request_log_status,
                           n.ingest_graphiti_causal_prefix_sha256,
                           n.ingest_graphiti_request_count,
                           n.ingest_graphiti_requests_sha256,
                           n.ingest_graphiti_request_models,
                           n.ingest_graphiti_embed_status,
                           n.ingest_graphiti_embed_inputs_sha256,
                           n.ingest_graphiti_embed_vectors_sha256,
                           n.ingest_graphiti_publish_seq,
                           n.ingest_graphiti_candidate_status,
                           n.ingest_graphiti_universe_sha256,
                           n.ingest_graphiti_candidate_incomplete_reasons,
                           n.ingest_graphiti_pending_capture_id,
                           n.ingest_graphiti_replay_reason,
                           n.ingest_graphiti_observation_sha256,
                           n.ingest_graphiti_observation_schema_id,
                           n.ingest_graphiti_effective_inputs_sha256,
                           n.ingest_graphiti_finalize_universe_sha256,
                           n.ingest_graphiti_source_revision_sha256,
                           n.ingest_graphiti_stage_contract_version,
                           n.ingest_graphiti_graphiti_build,
                           n.ingest_graphiti_model_identities,
                           n.ingest_graphiti_model_contract_sha256,
                           n.ingest_graphiti_prompt_bundle_sha256,
                           n.ingest_graphiti_menhir_build,
                           n.ingest_graphiti_candidate_scope,
                           n.ingest_graphiti_output_sha256,
                           n.ingest_graphiti_observation_store_id,
                           n.ingest_graphiti_replayed_from,
                           n.ingest_graphiti_migrated_from
                    RETURN 1 AS touched
                    UNION
                    WITH n, late_twin, keep_tombstone
                    WITH n WHERE n:Episodic AND NOT keep_tombstone
                    DETACH DELETE n
                    RETURN 1 AS touched
                    UNION
                    WITH n, late_twin, keep_tombstone
                    WITH n WHERE n:TurnEvidence
                    DETACH DELETE n
                    RETURN 1 AS touched
                }}
                RETURN count(touched) AS memory_touched
            }}
            WITH repairs, source_keys, assertions_deleted, memory_touched,
                 reread_blocked_sources, sibling_assertion_uuids,
                 dependent_views_retired, dependent_views_scrubbed,
                 view_repairs_created, watermarks_reset,
                 event_assertions_deleted, event_heads_deleted,
                 edges_deleted_uuids + dropped_edge_uuids AS all_edges_deleted_uuids,
                 [u IN edges_flagged_uuids WHERE NOT u IN dropped_edge_uuids]
                     AS edges_flagged_uuids,
                 conflicts_deleted + dropped_conflicts_deleted AS all_conflicts_deleted,
                 entities_deleted_uuids, entities_flagged_uuids, derived_unknown_provenance
            UNWIND CASE WHEN size(source_keys) = 0 THEN [null] ELSE source_keys END AS source_key
            OPTIONAL MATCH (h:TypedAssertionHead {{source_key: source_key}})
            WHERE source_key IS NOT NULL AND NOT (h)-[:HAS_VERSION]->(:TypedAssertion)
            WITH repairs, assertions_deleted, memory_touched, collect(h) AS orphan_heads,
                 reread_blocked_sources, sibling_assertion_uuids,
                 dependent_views_retired, dependent_views_scrubbed,
                 view_repairs_created, watermarks_reset,
                 event_assertions_deleted, event_heads_deleted,
                 all_edges_deleted_uuids, edges_flagged_uuids, all_conflicts_deleted,
                 entities_deleted_uuids, entities_flagged_uuids, derived_unknown_provenance
            FOREACH (h IN orphan_heads | DETACH DELETE h)
            {receipt_clause("all_edges_deleted_uuids + entities_deleted_uuids + sibling_assertion_uuids", "edges_flagged_uuids + entities_flagged_uuids", "derived_unknown_provenance")}
            RETURN assertions_deleted, memory_touched, repairs,
                   size([h IN orphan_heads WHERE h IS NOT NULL]) AS heads_deleted,
                   reread_blocked_sources, sibling_assertion_uuids,
                   dependent_views_retired, dependent_views_scrubbed,
                   view_repairs_created, watermarks_reset,
                   event_assertions_deleted, event_heads_deleted,
                   all_edges_deleted_uuids AS edges_deleted_uuids,
                   edges_flagged_uuids,
                   all_conflicts_deleted AS conflicts_deleted,
                   entities_deleted_uuids, entities_flagged_uuids, derived_unknown_provenance
            """,
            params={
                "node_uuid": node_uuid,
                "operation_id": operation_id,
                "receipt_op": receipt_op,
                "namespace_key": namespace_key,
                "erased_uuids": erased,
                "deletable_entity_uuids": deletable,
            },
            attempt=attempt,
            require_listed=True,
        )
        if not rows:
            return None
        row = dict(rows[0])
        return {
            "touched": bool(int(row.get("memory_touched", 0) or 0)
                            or int(row.get("assertions_deleted", 0) or 0)),
            "memory_touched": int(row.get("memory_touched", 0) or 0),
            "assertions_deleted": int(row.get("assertions_deleted", 0) or 0),
            "sibling_assertion_uuids": list(row.get("sibling_assertion_uuids") or []),
            "reread_blocked_sources": list(row.get("reread_blocked_sources") or []),
            "heads_deleted": int(row.get("heads_deleted", 0) or 0),
            "dependent_views_retired": int(row.get("dependent_views_retired", 0) or 0),
            "dependent_views_scrubbed": int(row.get("dependent_views_scrubbed", 0) or 0),
            "view_repairs_created": int(row.get("view_repairs_created", 0) or 0),
            "watermarks_reset": int(row.get("watermarks_reset", 0) or 0),
            "event_assertions_deleted": int(row.get("event_assertions_deleted", 0) or 0),
            "event_heads_deleted": int(row.get("event_heads_deleted", 0) or 0),
            "repairs": [dict(r) for r in (row.get("repairs") or [])],
            "derived_edges_deleted": len(row.get("edges_deleted_uuids") or []),
            "derived_edges_flagged": len(row.get("edges_flagged_uuids") or []),
            "derived_entities_deleted": len(row.get("entities_deleted_uuids") or []),
            "derived_entities_flagged": len(row.get("entities_flagged_uuids") or []),
            "derived_unknown_provenance": int(row.get("derived_unknown_provenance", 0) or 0),
            "derived_conflicts_deleted": int(row.get("conflicts_deleted", 0) or 0),
            "derived_edges_deleted_uuids": list(row.get("edges_deleted_uuids") or []),
            "derived_edges_flagged_uuids": list(row.get("edges_flagged_uuids") or []),
            "derived_entities_deleted_uuids": list(row.get("entities_deleted_uuids") or []),
            "derived_entities_flagged_uuids": list(row.get("entities_flagged_uuids") or []),
        }
