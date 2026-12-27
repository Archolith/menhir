"""Namespace counting, purge, and evidence stats.

Part of TurnEvidenceRepository; composed by menhir.infrastructure.turn_evidence_repository.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt, run_checked, run_checked_members
from menhir.infrastructure.namespace_erase_members import (
    MembersGateClosed,
    NamespaceMembers,
    build_members,
    check_rows,
    expected_params,
    gate_cypher,
    member_rows_cypher,
    reset_namespaces_cypher,
    split_member_rows,
)
from menhir.infrastructure.owed_counts_carry import reset_watermarks_cypher
from menhir.infrastructure.view_erase_blank import (
    blank_view_text,
    scalar_view_kind_predicate,
    view_anchored_on_erased_assertion,
)

if TYPE_CHECKING:
    from menhir.infrastructure.erasure_fence_attempts import FenceExecutor, FenceStore

#: The turn purge's selection, shared with the member list. ``__CARRY__`` is ``f, `` in the purge
#: (the fence node is carried) and empty in the listing; ``__NSKEY__`` is ``f.namespace_key`` or
#: ``$namespace_key``. Reads only.
_PURGE_SELECTION = """OPTIONAL MATCH (t:TurnEvidence)
            WHERE __TURN_SCOPE__
            WITH __CARRY__collect(DISTINCT t) AS doomed
            WITH __CARRY__doomed, [t IN doomed WHERE t.turn_id IS NOT NULL | t.turn_id] AS doomed_ids
            OPTIONAL MATCH (a:TypedAssertion)
            WHERE __ASSERTION_SCOPE__
               OR a.episode_uuid IN doomed_ids
               OR EXISTS { MATCH (source:TurnEvidence)-[:FOUNDS]->(a) WHERE source IN doomed }
            WITH __CARRY__doomed, doomed_ids, collect(DISTINCT a) AS scalar_assertions
            WITH __CARRY__doomed, doomed_ids, scalar_assertions,
                 [a IN scalar_assertions | a.assertion_id] AS scalar_assertion_ids
            OPTIONAL MATCH (event:TypedEventAssertion)
            WHERE __EVENT_SCOPE__
               OR event.episode_uuid IN doomed_ids
               OR event.turn_evidence_uuid IN doomed_ids
               OR EXISTS { MATCH (source:TurnEvidence)-[:FOUNDS]->(event) WHERE source IN doomed }
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 collect(DISTINCT event) AS event_assertions
            OPTIONAL MATCH (scalar_head:TypedAssertionHead)-[:HAS_VERSION]->(head_assertion:TypedAssertion)
            WHERE head_assertion IN scalar_assertions
              AND NOT EXISTS {
                  MATCH (scalar_head)-[:HAS_VERSION]->(outside:TypedAssertion)
                  WHERE NOT outside IN scalar_assertions
              }
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 event_assertions, collect(DISTINCT scalar_head) AS scalar_heads
            OPTIONAL MATCH (event_head:TypedEventAssertionHead)
                  -[:HAS_VERSION]->(head_event:TypedEventAssertion)
            WHERE head_event IN event_assertions
              AND NOT EXISTS {
                  MATCH (event_head)-[:HAS_VERSION]->(outside:TypedEventAssertion)
                  WHERE NOT outside IN event_assertions
              }
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, scalar_assertion_ids,
                 event_assertions, scalar_heads,
                 collect(DISTINCT event_head) AS event_heads
            OPTIONAL MATCH (stale_repair)
            WHERE ((stale_repair:ScalarProjectionRepair
                    OR stale_repair:ViewProjectionRepair)
                   AND __REPAIR_SCOPE__)
               OR (stale_repair:AssertionRebind
                   AND stale_repair.assertion_id IN scalar_assertion_ids)
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, event_assertions,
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
                  OR __ANCHORED_VIEW__
              )
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, event_assertions,
                 scalar_heads, event_heads, stale_repairs,
                 collect(DISTINCT v) AS dependent_views
            WITH __CARRY__doomed, doomed_ids, scalar_assertions, event_assertions,
                 scalar_heads, event_heads, stale_repairs, dependent_views,
                 [v IN dependent_views
                  WHERE coalesce(v.view_current, v.qs_current, true)
                    AND NOT coalesce(v.retired, false)] AS current_views,
                 [__NSKEY__] + [v IN dependent_views |
                     coalesce(v.namespace, v.group_id, 'default')] AS namespaces
"""

#: Every node kind the Neo4j purge deletes in one statement (read markers follow from the turns).
_PURGE_DOOMED_IMPORTS = "doomed, scalar_assertions, event_assertions, scalar_heads, event_heads, stale_repairs"
_PURGE_DOOMED_NODES = "doomed + scalar_assertions + event_assertions + scalar_heads + event_heads + stale_repairs"


def purge_selection_cypher(carry: str = "f, ", ns_key: str = "f.namespace_key") -> str:
    """The Neo4j turn purge's selection (shared by the purge and the member list)."""
    anchored_view = view_anchored_on_erased_assertion(
        "anchor IN scalar_assertions OR anchor IN event_assertions", events=True)
    return (
        _PURGE_SELECTION
        .replace("__CARRY__", carry)
        .replace("__NSKEY__", ns_key)
        .replace("__ANCHORED_VIEW__", anchored_view)
        .replace("__TURN_SCOPE__", tenant_scope_cypher("t"))
        .replace("__ASSERTION_SCOPE__", tenant_scope_cypher("a"))
        .replace("__EVENT_SCOPE__", tenant_scope_cypher("event"))
        .replace("__REPAIR_SCOPE__", tenant_scope_cypher("stale_repair"))
    )


def purge_members_select_cypher() -> str:
    """Read-only: identity rows of everything the turn purge would delete, plus the namespaces it resets."""
    return (
        purge_selection_cypher("", "$namespace_key")
        + member_rows_cypher(_PURGE_DOOMED_IMPORTS, _PURGE_DOOMED_NODES)
        + "\n            "
        + reset_namespaces_cypher("namespaces", "namespaces")
        + "\n            RETURN member_rows, reset_namespaces AS namespaces, doomed_ids"
    )


def list_turn_purge_members(store: FenceStore, logical_namespace: str) -> NamespaceMembers:
    """The turn purge's part of the member list (Neo4j); reads only."""
    namespace_key = normalize_namespace(logical_namespace)
    params = {"namespace_key": namespace_key, **tenant_scope_params(logical_namespace)}
    rows = store.execute(purge_members_select_cypher(), params=params)
    member_rows, namespaces = split_member_rows(rows)
    turn_ids = [str(i) for i in (rows[0].get("doomed_ids") or [])] if rows else []
    return build_members(member_rows, namespaces, turn_ids, extra_namespaces=[namespace_key])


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
        # With an attempt the id carries the attempt's op_id, so the guard can tell this erase's own
        # repair rows from another operation's.
        operation_id = uuid4().hex if attempt is None else f"{attempt.op_id}:{uuid4().hex}"
        members = attempt is not None and attempt.members is not None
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
            __SELECTION__            FOREACH (v IN dependent_views |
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
                              rr.view_key = CASE WHEN __SCALAR_KIND__
                                  THEN coalesce(repair.view.view_key, repair.view.qs_key)
                                  ELSE null END,
                              rr.view_kind = repair.view.view_kind,
                              rr.namespace = coalesce(
                                  repair.view.namespace, repair.view.group_id, 'default'),
                              rr.namespace_key = f.namespace_key,
                              rr.fence_generation = f.generation,
                              rr.view_subtype = repair.view.view_subtype,
                              rr.subject_uuid = repair.view.view_subject_uuid,
                              rr.predicate = CASE WHEN __SCALAR_KIND__
                                  THEN repair.view.view_predicate ELSE null END,
                              rr.domain = CASE WHEN __SCALAR_KIND__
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
                              rr.started_at = datetime()
            )
            FOREACH (blanked IN dependent_views | __BLANK_VIEW__)
            WITH f, doomed, scalar_assertions, event_assertions, scalar_heads, event_heads,
                 stale_repairs, dependent_views, current_views, namespaces, view_repairs
            CALL {
                WITH f, namespaces
                WITH f.namespace_key AS own_namespace, namespaces
                UNWIND namespaces AS ns
                OPTIONAL MATCH (w)
                WHERE (w:ConsolidationWatermark OR w:ScalarConsolidationWatermark
                       OR w:EventConsolidationWatermark OR w:CountingConsolidationWatermark)
                  AND (coalesce(w.group_id, w.namespace, '') = ns
                       OR (ns = 'default'
                           AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null', '::nul::null']))
                __RESET_WATERMARKS__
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
        selection = purge_selection_cypher()
        if members:
            # The gate sits after the doomed set is known and before the first write other than the
            # fence bump; the ScalarProjectionRepair-free statement has no earlier writes.
            selection += gate_cypher(
                _PURGE_DOOMED_IMPORTS,
                _PURGE_DOOMED_NODES,
                "namespaces",
                "namespaces",
                "f, doomed, doomed_ids, scalar_assertions, event_assertions, scalar_heads, "
                "event_heads, stale_repairs, dependent_views, current_views, namespaces",
            ) + "\n"
        purge_query = (
            purge_query.replace("__SELECTION__", selection)
            .replace("__SCALAR_KIND__", scalar_view_kind_predicate("repair.view.view_kind"))
            .replace("__BLANK_VIEW__", blank_view_text("blanked"))
            .replace("__RESET_WATERMARKS__", reset_watermarks_cypher(own="own_namespace"))
        )
        purge_params = {
            "namespace_key": namespace_key,
            "operation_id": operation_id,
            **tenant_scope_params(namespace),
        }
        if members:
            select_query = purge_members_select_cypher()
            select_params = {"namespace_key": namespace_key, **tenant_scope_params(namespace)}

            def work(store: FenceExecutor) -> list[dict[str, Any]]:
                found = store.execute(select_query, params=select_params)
                member_rows, namespaces = split_member_rows(found)
                check_rows(attempt.members, member_rows, namespaces, attempt.op_id)
                rows_ = store.execute(
                    purge_query, params={**purge_params, **expected_params(member_rows, namespaces)}
                )
                if not rows_:
                    raise MembersGateClosed()
                return rows_

            rows = run_checked_members(
                self._neo4j, attempt, work, extra_keys=[namespace_key], require_listed=True
            )
        elif attempt is None:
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
