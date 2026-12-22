"""Namespace counting, purge, and evidence stats.

Part of TurnEvidenceRepository; composed by menhir.infrastructure.turn_evidence_repository.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt, run_checked

class TurnEvidencePurgeMixin:
    """Namespace counting, purge, and evidence stats."""

    def count_namespace(self, namespace: str) -> int:
        """Count `:TurnEvidence` nodes captured for a namespace (throwaway-eval observability)."""
        rows = self._neo4j.execute(
            "MATCH (t:TurnEvidence {namespace: $ns}) RETURN count(t) AS c",
            params={"ns": namespace},
        )
        return int(rows[0]["c"]) if rows else 0

    def purge_namespace(self, namespace: str, *, attempt: ErasureAttempt | None = None) -> int:
        """Delete a namespace's evidence and atomically invalidate dependent Views.

        `:TurnEvidence` is keyed by `t.namespace` (not `group_id`), so the graph-partition
        teardown (`delete_namespace`, which matches `group_id`) does NOT remove it. Throwaway
        Phase 3 eval resets must call this to leave zero residue and stay re-runnable. Contributor
        UUIDs on retained historical Views are scrubbed, current dependent Views are retired, and
        fold cursors are reset in the same transaction so no caller can leave a recallable ghost.
        """
        namespace_key = normalize_namespace(namespace)
        operation_id = uuid4().hex
        # legacy event-history data cleanup, kept after the lane was archived so erasure stays complete
        purge_query = """
            MERGE (f:EvidenceNamespaceFence {namespace_key: $namespace_key})
            ON CREATE SET f.generation = 0, f.created_at = datetime()
            SET f.lock_nonce = $operation_id,
                f.locked_at = datetime(),
                f.generation = coalesce(f.generation, 0) + 1,
                f.last_reset_operation_id = $operation_id,
                f.last_reset_at = datetime()
            WITH f
            OPTIONAL MATCH (t:TurnEvidence)
            WHERE __TURN_SCOPE__
            WITH f, collect(DISTINCT t) AS doomed
            WITH f, doomed, [t IN doomed WHERE t.turn_id IS NOT NULL | t.turn_id] AS doomed_ids
            OPTIONAL MATCH (a:TypedAssertion)
            WHERE __ASSERTION_SCOPE__
               OR a.episode_uuid IN doomed_ids
               OR EXISTS { MATCH (source:TurnEvidence)-[:FOUNDS]->(a) WHERE source IN doomed }
            WITH f, doomed, doomed_ids, collect(DISTINCT a) AS scalar_assertions
            WITH f, doomed, doomed_ids, scalar_assertions,
                 [a IN scalar_assertions | a.assertion_id] AS scalar_assertion_ids
            OPTIONAL MATCH (event:TypedEventAssertion)
            WHERE __EVENT_SCOPE__
               OR event.episode_uuid IN doomed_ids
               OR event.turn_evidence_uuid IN doomed_ids
               OR EXISTS { MATCH (source:TurnEvidence)-[:FOUNDS]->(event) WHERE source IN doomed }
            WITH f, doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 collect(DISTINCT event) AS event_assertions
            OPTIONAL MATCH (scalar_head:TypedAssertionHead)-[:HAS_VERSION]->(head_assertion:TypedAssertion)
            WHERE head_assertion IN scalar_assertions
              AND NOT EXISTS {
                  MATCH (scalar_head)-[:HAS_VERSION]->(outside:TypedAssertion)
                  WHERE NOT outside IN scalar_assertions
              }
            WITH f, doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 event_assertions, collect(DISTINCT scalar_head) AS scalar_heads
            OPTIONAL MATCH (event_head:TypedEventAssertionHead)
                  -[:HAS_VERSION]->(head_event:TypedEventAssertion)
            WHERE head_event IN event_assertions
              AND NOT EXISTS {
                  MATCH (event_head)-[:HAS_VERSION]->(outside:TypedEventAssertion)
                  WHERE NOT outside IN event_assertions
              }
            WITH f, doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 event_assertions, scalar_heads,
                 collect(DISTINCT event_head) AS event_heads
            OPTIONAL MATCH (stale_repair)
            WHERE ((stale_repair:ScalarProjectionRepair
                    OR stale_repair:ViewProjectionRepair)
                   AND __REPAIR_SCOPE__)
               OR (stale_repair:AssertionRebind
                   AND stale_repair.assertion_id IN scalar_assertion_ids)
            WITH f, doomed, doomed_ids, scalar_assertions, event_assertions,
                 scalar_heads, event_heads, collect(DISTINCT stale_repair) AS stale_repairs
            OPTIONAL MATCH (v:Entity)
            WHERE (coalesce(v.is_view, false)
                   OR coalesce(v.is_quantstate, false)
                   OR v.view_kind IS NOT NULL)
              AND (
                  any(eid IN coalesce(v.episode_uuids, []) WHERE eid IN doomed_ids)
                  OR v.turn_evidence_uuid IN doomed_ids
                  OR EXISTS {
                      MATCH (source:TurnEvidence)-[:MENTIONS]->(v)
                      WHERE source IN doomed
                  }
              )
            WITH f, doomed, doomed_ids, scalar_assertions, event_assertions,
                 scalar_heads, event_heads, stale_repairs,
                 collect(DISTINCT v) AS dependent_views
            WITH f, doomed, doomed_ids, scalar_assertions, event_assertions,
                 scalar_heads, event_heads, stale_repairs, dependent_views,
                 [v IN dependent_views
                  WHERE coalesce(v.view_current, v.qs_current, true)
                    AND NOT coalesce(v.retired, false)] AS current_views,
                 [f.namespace_key] + [v IN dependent_views |
                     coalesce(v.namespace, v.group_id, 'default')] AS namespaces
            FOREACH (v IN dependent_views |
                SET v.episode_uuids = [eid IN coalesce(v.episode_uuids, [])
                                       WHERE NOT eid IN doomed_ids],
                    v.supporting_event_count = size([eid IN coalesce(v.episode_uuids, [])
                                                     WHERE NOT eid IN doomed_ids])
            )
            FOREACH (v IN [candidate IN dependent_views
                           WHERE candidate.turn_evidence_uuid IN doomed_ids] |
                REMOVE v.turn_evidence_uuid
            )
            FOREACH (v IN current_views |
                SET v.view_current = false,
                    v.qs_current = false,
                    v.retired = true,
                    v.retired_reason = 'contributing_evidence_erased',
                    v.expired_at = datetime(),
                    v.last_accessed = datetime()
                REMOVE v.ss_view_key_current
            )
            FOREACH (repair IN stale_repairs | DETACH DELETE repair)
            WITH f, doomed, doomed_ids, scalar_assertions, event_assertions, scalar_heads,
                 event_heads, stale_repairs, dependent_views, current_views, namespaces
            // #170 D1 read markers of the erased turns (reversion_repository).
            OPTIONAL MATCH (rm:TypedReadMarker)
            WHERE rm.marker_key IN [i IN doomed_ids | 'scalar:' + i]
                                   + [i IN doomed_ids | 'event:' + i]
            WITH f, doomed, scalar_assertions, event_assertions, scalar_heads, event_heads,
                 stale_repairs, dependent_views, current_views, namespaces,
                 collect(rm) AS read_markers
            FOREACH (m IN read_markers | DETACH DELETE m)
            WITH f, doomed, scalar_assertions, event_assertions, scalar_heads, event_heads,
                 stale_repairs, dependent_views, current_views, namespaces,
                 [v IN current_views | {
                     view: v,
                     source_family: CASE
                         WHEN v.view_kind IN ['scalar_state', 'scalar_history']
                         THEN 'typed_scalar_assertions'
                         WHEN v.view_kind = 'timeline' AND EXISTS {
                             MATCH (v)-[:EVENT_HISTORY_ENTRY]->(:TypedEventAssertion)
                         }
                         THEN 'typed_event_assertions'
                         ELSE 'none'
                     END,
                     reconstructible: CASE
                         WHEN v.view_kind IN ['scalar_state', 'scalar_history'] AND EXISTS {
                             MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]
                                   ->(source:TypedAssertion)
                             WHERE NOT source IN scalar_assertions
                         }
                         THEN true
                         WHEN v.view_kind = 'timeline' AND EXISTS {
                             MATCH (v)-[:EVENT_HISTORY_ENTRY]->(source:TypedEventAssertion)
                             WHERE NOT source IN event_assertions
                         }
                         THEN true
                         ELSE false
                     END
                 }] AS view_repairs
            FOREACH (repair IN view_repairs |
                MERGE (rr:ViewProjectionRepair {
                    repair_key: $operation_id + '\u001f' + repair.view.uuid
                })
                ON CREATE SET rr.operation_id = $operation_id,
                              rr.operation_kind = 'TURN_EVIDENCE_NAMESPACE_PURGE',
                              rr.view_uuid = repair.view.uuid,
                              rr.view_key = coalesce(repair.view.view_key, repair.view.qs_key),
                              rr.view_kind = repair.view.view_kind,
                              rr.namespace = coalesce(
                                  repair.view.namespace, repair.view.group_id, 'default'),
                              rr.namespace_key = f.namespace_key,
                              rr.fence_generation = f.generation,
                              rr.view_subtype = repair.view.view_subtype,
                              rr.subject_uuid = repair.view.view_subject_uuid,
                              rr.predicate = repair.view.view_predicate,
                              rr.domain = coalesce(repair.view.view_domain, ''),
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
                              rr.started_at = datetime()
            )
            WITH f, doomed, scalar_assertions, event_assertions, scalar_heads, event_heads,
                 stale_repairs, dependent_views, current_views, namespaces, view_repairs
            CALL {
                WITH namespaces
                UNWIND namespaces AS ns
                OPTIONAL MATCH (w)
                WHERE (w:ConsolidationWatermark OR w:ScalarConsolidationWatermark
                       OR w:EventConsolidationWatermark OR w:CountingConsolidationWatermark)
                  AND (coalesce(w.group_id, w.namespace, '') = ns
                       OR (ns = 'default'
                           AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null']))
                WITH collect(DISTINCT w) AS watermarks
                FOREACH (w IN watermarks | DETACH DELETE w)
                RETURN size([w IN watermarks WHERE w IS NOT NULL]) AS watermarks_reset
            }
            FOREACH (a IN scalar_assertions | DETACH DELETE a)
            FOREACH (event IN event_assertions | DETACH DELETE event)
            FOREACH (head IN scalar_heads | DETACH DELETE head)
            FOREACH (head IN event_heads | DETACH DELETE head)
            FOREACH (t IN doomed | DETACH DELETE t)
            RETURN size(doomed) AS c, size(current_views) AS dependent_views_retired,
                   size(dependent_views) AS dependent_views_scrubbed,
                   size(current_views) AS view_repairs_created,
                   size(scalar_assertions) AS typed_assertions_deleted,
                   size(event_assertions) AS typed_event_assertions_deleted,
                   size(stale_repairs) AS stale_repairs_deleted,
                   watermarks_reset
            """
        purge_query = (
            purge_query
            .replace("__TURN_SCOPE__", tenant_scope_cypher("t"))
            .replace("__ASSERTION_SCOPE__", tenant_scope_cypher("a"))
            .replace("__EVENT_SCOPE__", tenant_scope_cypher("event"))
            .replace("__REPAIR_SCOPE__", tenant_scope_cypher("stale_repair"))
        )
        purge_params = {
            "namespace_key": namespace_key,
            "operation_id": operation_id,
            **tenant_scope_params(namespace),
        }
        if attempt is None:
            rows = self._neo4j.execute(purge_query, params=purge_params)
        else:
            rows = run_checked(
                self._neo4j,
                attempt,
                lambda store: store.execute(purge_query, params=purge_params),
                extra_keys=[namespace_key],
                require_listed=True,
            )
        return int(rows[0]["c"]) if rows else 0

    def evidence_stats(self) -> dict[str, Any]:
        """Capture stats for the Phase 3 debug report, including triage breakdowns.

        CF-114: was SIX sequential full-label scans of `:TurnEvidence`, one per metric, each its own
        round trip. Now THREE, and every aggregation stays server-side.

        The obvious collapse -- one pass that `collect()`s the grouped fields and counts them in
        Python -- was implemented, measured, and rejected. It trades scan count for unbounded
        transfer, which is the wrong trade for a label the entry itself says grows without bound
        (Neo4j 5.26.21, test instance):

            n=50,000   6 queries (before)   400,007 dbHits    20 rows over wire    105 ms
                       1 query  (collect)   300,001 dbHits   250,000 values        303 ms
                       3 queries (this)     400,003 dbHits    15 rows over wire    100 ms

        The `collect` version is 3x slower at 50k and degrades further with N. This shape keeps the
        payload bounded by DISTINCT-value cardinality rather than row count.

        `role` and `triage_version` are folded into one composite grouping, and the marginals plus
        `total` and `latest` are derived from it -- correct because summing a partition gives the
        whole, and max-of-maxes is the max. `source_kind` keeps its own query so its `LIMIT 10`
        stays server-side. `triage_reason` keeps its own because `UNWIND` on a list property
        multiplies cardinality and would corrupt every other aggregate sharing the pass.

        Ordering (count DESC) and the `source_kind` top-10 truncation are unchanged, so the
        returned dict is identical in shape and content to the six-query version.
        """
        composite = self._neo4j.execute(
            """
            MATCH (t:TurnEvidence)
            RETURN t.role AS role, t.triage_version AS version, count(*) AS c,
                   toString(max(t.recorded_at)) AS latest
            """
        )

        total = 0
        role_counts: dict[str, int] = {}
        version_counts: dict[str, int] = {}
        latest: str | None = None
        for row in composite:
            count = int(row["c"] or 0)
            total += count
            role_counts[str(row["role"])] = role_counts.get(str(row["role"]), 0) + count
            version_counts[str(row["version"])] = version_counts.get(str(row["version"]), 0) + count
            row_latest = row["latest"]
            if row_latest is not None and (latest is None or str(row_latest) > latest):
                latest = str(row_latest)

        def _desc(counts: dict[str, int]) -> dict[str, int]:
            return dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))

        by_role = _desc(role_counts)
        by_version = _desc(version_counts)

        by_source: dict[str, int] = {}
        for row in self._neo4j.execute(
            "MATCH (t:TurnEvidence) RETURN t.source_kind AS sk, count(t) AS c ORDER BY c DESC LIMIT 10"
        ):
            by_source[str(row["sk"])] = int(row["c"])

        by_reason: dict[str, int] = {}
        for row in self._neo4j.execute(
            "MATCH (t:TurnEvidence) UNWIND t.triage_reason AS reason "
            "RETURN reason AS reason, count(*) AS c ORDER BY c DESC"
        ):
            by_reason[str(row["reason"])] = int(row["c"])

        return {
            "turn_evidence_table_exists": total > 0,
            "total_turn_evidence": total,
            "by_role": by_role,
            "by_source_kind": by_source,
            "claude_code_hook_evidence": int(by_source.get("claude_code_hook", 0)),
            "triage_version_counts": by_version,
            "triage_reason_counts": by_reason,
            "user_evidence": int(by_role.get("user", 0)),
            "latest_recorded_at": latest,
        }
