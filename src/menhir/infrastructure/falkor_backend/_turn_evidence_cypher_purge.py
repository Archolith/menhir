"""Namespace purge cypher builder.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.falkor_backend.clock import falkor_now

def purge_namespace_falkor(repo: Any, namespace: str) -> int:
    """FalkorDBLite equivalent of ``TurnEvidenceRepository.purge_namespace``."""
    namespace_key = normalize_namespace(namespace)
    operation_id = uuid4().hex
    now = falkor_now()
    scope_params = tenant_scope_params(namespace)

    with repo.fence_locks.hold(namespace_key):
        fence_rows = repo.execute(
            """
            MERGE (f:EvidenceNamespaceFence {namespace_key: $namespace_key})
            ON CREATE SET f.generation = 0, f.created_at = $now
            SET f.lock_nonce = $operation_id,
                f.locked_at = $now,
                f.generation = coalesce(f.generation, 0) + 1,
                f.last_reset_operation_id = $operation_id,
                f.last_reset_at = $now
            RETURN f.generation AS generation
            """,
            params={
                "namespace_key": namespace_key,
                "operation_id": operation_id,
                "now": now,
            },
        )
        fence_generation = int(fence_rows[0]["generation"]) if fence_rows else 1

        turn_rows = repo.execute(
            f"""
            MATCH (t:TurnEvidence)
            WHERE {tenant_scope_cypher("t")}
            RETURN id(t) AS tid, t.turn_id AS turn_id
            """,
            params=scope_params,
        )
        doomed_tids = [int(r["tid"]) for r in turn_rows]
        doomed_ids = [str(r["turn_id"]) for r in turn_rows if r.get("turn_id")]

        scalar_rows = repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            OPTIONAL MATCH (src:TurnEvidence)-[:FOUNDS]->(a)
            WHERE id(src) IN $doomed_tids
            WITH a, count(src) AS src_cnt
            WHERE {tenant_scope_cypher("a")}
               OR a.episode_uuid IN $doomed_ids
               OR src_cnt > 0
            RETURN DISTINCT id(a) AS aid, a.assertion_id AS assertion_id
            """,
            params={"doomed_tids": doomed_tids, "doomed_ids": doomed_ids, **scope_params},
        )
        scalar_aids = [int(r["aid"]) for r in scalar_rows]
        scalar_assertion_ids = [
            str(r["assertion_id"]) for r in scalar_rows if r.get("assertion_id")
        ]

        event_rows = repo.execute(
            f"""
            MATCH (event:TypedEventAssertion)
            OPTIONAL MATCH (src:TurnEvidence)-[:FOUNDS]->(event)
            WHERE id(src) IN $doomed_tids
            WITH event, count(src) AS src_cnt
            WHERE {tenant_scope_cypher("event")}
               OR event.episode_uuid IN $doomed_ids
               OR event.turn_evidence_uuid IN $doomed_ids
               OR src_cnt > 0
            RETURN DISTINCT id(event) AS eid
            """,
            params={"doomed_tids": doomed_tids, "doomed_ids": doomed_ids, **scope_params},
        )
        event_aids = [int(r["eid"]) for r in event_rows]

        # Dependent views: scrub episode_uuids, retire current views, record ViewProjectionRepair
        view_rows = repo.execute(
            """
            MATCH (v:Entity)
            WHERE (coalesce(v.is_view, false)
                   OR coalesce(v.is_quantstate, false)
                   OR v.view_kind IS NOT NULL)
            OPTIONAL MATCH (src:TurnEvidence)-[:MENTIONS]->(v)
            WHERE id(src) IN $doomed_tids
            WITH v, count(src) AS src_cnt
            WHERE any(eid IN coalesce(v.episode_uuids, []) WHERE eid IN $doomed_ids)
               OR v.turn_evidence_uuid IN $doomed_ids
               OR src_cnt > 0
            OPTIONAL MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(sa:TypedAssertion)
            WHERE NOT (id(sa) IN $scalar_aids)
            WITH v, count(DISTINCT sa) AS rem_sa
            OPTIONAL MATCH (v)-[:EVENT_HISTORY_ENTRY]->(ea:TypedEventAssertion)
            WITH v, rem_sa, count(DISTINCT ea) AS any_ea,
                 count(DISTINCT CASE WHEN NOT (id(ea) IN $event_aids) THEN ea ELSE null END) AS rem_ea
            RETURN id(v) AS vid, v.uuid AS uuid,
                   coalesce(v.view_key, v.qs_key) AS view_key,
                   v.view_kind AS view_kind,
                   coalesce(v.namespace, v.group_id, 'default') AS ns,
                   v.view_subtype AS view_subtype,
                   v.view_subject_uuid AS subject_uuid,
                   v.view_predicate AS predicate,
                   coalesce(v.view_domain, '') AS domain,
                   coalesce(v.view_current, v.qs_current, true) AS is_current,
                   coalesce(v.retired, false) AS is_retired,
                   coalesce(v.episode_uuids, []) AS episode_uuids,
                   v.turn_evidence_uuid AS turn_evidence_uuid,
                   rem_sa, any_ea, rem_ea
            """,
            params={
                "doomed_tids": doomed_tids,
                "doomed_ids": doomed_ids,
                "scalar_aids": scalar_aids,
                "event_aids": event_aids,
            },
        )

        namespaces_to_reset = {namespace_key}
        doomed_set = set(doomed_ids)
        for v in view_rows:
            namespaces_to_reset.add(str(v["ns"]))
            remaining_eps = [e for e in (v.get("episode_uuids") or []) if e not in doomed_set]
            repo.execute(
                """
                MATCH (v:Entity) WHERE id(v) = $vid
                SET v.episode_uuids = $eps, v.supporting_event_count = $cnt
                """,
                params={"vid": int(v["vid"]), "eps": remaining_eps, "cnt": len(remaining_eps)},
            )
            if v.get("turn_evidence_uuid") in doomed_set:
                repo.execute(
                    "MATCH (v:Entity) WHERE id(v) = $vid REMOVE v.turn_evidence_uuid",
                    params={"vid": int(v["vid"])},
                )
            if bool(v["is_current"]) and not bool(v["is_retired"]):
                vk = v.get("view_kind")
                if vk in ("scalar_state", "scalar_history"):
                    source_family = "typed_scalar_assertions"
                    reconstructible = int(v["rem_sa"] or 0) > 0
                elif vk == "timeline" and int(v["any_ea"] or 0) > 0:
                    source_family = "typed_event_assertions"
                    reconstructible = int(v["rem_ea"] or 0) > 0
                else:
                    source_family = "none"
                    reconstructible = False
                repo.execute(
                    """
                    MATCH (v:Entity) WHERE id(v) = $vid
                    SET v.view_current = false,
                        v.qs_current = false,
                        v.retired = true,
                        v.retired_reason = 'contributing_evidence_erased',
                        v.expired_at = $now,
                        v.last_accessed = $now
                    REMOVE v.ss_view_key_current
                    """,
                    params={"vid": int(v["vid"]), "now": now},
                )
                repo.execute(
                    """
                    MERGE (rr:ViewProjectionRepair {repair_key: $repair_key})
                    ON CREATE SET rr.operation_id = $operation_id,
                                  rr.operation_kind = 'TURN_EVIDENCE_NAMESPACE_PURGE',
                                  rr.view_uuid = $view_uuid,
                                  rr.view_key = $view_key,
                                  rr.view_kind = $view_kind,
                                  rr.namespace = $ns,
                                  rr.namespace_key = $namespace_key,
                                  rr.fence_generation = $fence_generation,
                                  rr.view_subtype = $view_subtype,
                                  rr.subject_uuid = $subject_uuid,
                                  rr.predicate = $predicate,
                                  rr.domain = $domain,
                                  rr.source_family = $source_family,
                                  rr.reconstructible = $reconstructible,
                                  rr.remaining_evidence_count = $remaining_cnt,
                                  rr.status = $status,
                                  rr.terminal_reason = $terminal_reason,
                                  rr.started_at = $now
                    """,
                    params={
                        "repair_key": f"{operation_id}\u001f{v['uuid']}",
                        "operation_id": operation_id,
                        "view_uuid": v["uuid"],
                        "view_key": v["view_key"],
                        "view_kind": vk,
                        "ns": v["ns"],
                        "namespace_key": namespace_key,
                        "fence_generation": fence_generation,
                        "view_subtype": v["view_subtype"],
                        "subject_uuid": v["subject_uuid"],
                        "predicate": v["predicate"],
                        "domain": v["domain"],
                        "source_family": source_family,
                        "reconstructible": reconstructible,
                        "remaining_cnt": len(remaining_eps),
                        "status": "pending" if reconstructible else "terminal_not_rebuildable",
                        "terminal_reason": None if reconstructible else "not_rebuildable",
                        "now": now,
                    },
                )

        # Delete stale repairs, read markers, watermarks, assertions, heads, and turns
        repo.execute(
            f"""
            MATCH (stale_repair)
            WHERE ((stale_repair:ScalarProjectionRepair OR stale_repair:ViewProjectionRepair)
                   AND {tenant_scope_cypher("stale_repair")}
                   AND coalesce(stale_repair.operation_id, '') <> $operation_id)
               OR (stale_repair:AssertionRebind
                   AND stale_repair.assertion_id IN $scalar_assertion_ids)
            DETACH DELETE stale_repair
            """,
            params={
                "operation_id": operation_id,
                "scalar_assertion_ids": scalar_assertion_ids,
                **scope_params,
            },
        )
        if doomed_ids:
            marker_keys = [f"scalar:{i}" for i in doomed_ids] + [f"event:{i}" for i in doomed_ids]
            repo.execute(
                "MATCH (rm:TypedReadMarker) WHERE rm.marker_key IN $keys DETACH DELETE rm",
                params={"keys": marker_keys},
            )
        repo.execute(
            """
            UNWIND $namespaces AS ns
            MATCH (w)
            WHERE (w:ConsolidationWatermark OR w:ScalarConsolidationWatermark
                   OR w:EventConsolidationWatermark OR w:CountingConsolidationWatermark)
              AND (coalesce(w.group_id, w.namespace, '') = ns
                   OR (ns = 'default'
                       AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null']))
            DETACH DELETE w
            """,
            params={"namespaces": sorted(namespaces_to_reset)},
        )
        if scalar_aids:
            repo.execute(
                """
                MATCH (h:TypedAssertionHead)-[:HAS_VERSION]->(a:TypedAssertion)
                WHERE id(a) IN $aids
                OPTIONAL MATCH (h)-[:HAS_VERSION]->(outside:TypedAssertion)
                WHERE NOT (id(outside) IN $aids)
                WITH h, count(outside) AS outside_cnt
                WHERE outside_cnt = 0
                DETACH DELETE h
                """,
                params={"aids": scalar_aids},
            )
            repo.execute(
                "MATCH (a:TypedAssertion) WHERE id(a) IN $aids DETACH DELETE a",
                params={"aids": scalar_aids},
            )
        if event_aids:
            repo.execute(
                """
                MATCH (h:TypedEventAssertionHead)-[:HAS_VERSION]->(e:TypedEventAssertion)
                WHERE id(e) IN $eids
                OPTIONAL MATCH (h)-[:HAS_VERSION]->(outside:TypedEventAssertion)
                WHERE NOT (id(outside) IN $eids)
                WITH h, count(outside) AS outside_cnt
                WHERE outside_cnt = 0
                DETACH DELETE h
                """,
                params={"eids": event_aids},
            )
            repo.execute(
                "MATCH (e:TypedEventAssertion) WHERE id(e) IN $eids DETACH DELETE e",
                params={"eids": event_aids},
            )
        if doomed_tids:
            repo.execute(
                "MATCH (t:TurnEvidence) WHERE id(t) IN $tids DETACH DELETE t",
                params={"tids": doomed_tids},
            )
        return len(doomed_tids)
