"""Whole conflict-group resolution.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from collections.abc import Iterable
from itertools import combinations
from typing import Any
from uuid import uuid4
from menhir.domain.namespace import (
    edge_create_namespace_cypher,
    edge_create_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_fence_cypher import fence_idle_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.graph_text_inventory import (
    ABSORBED_BLOCK_SEPARATOR,
    absorbed_via_links,
)
from menhir.infrastructure.fence_reasons import (
    SEVERAL_NAMESPACES,
    refuse_removed_members,
    removed_member_uuids,
    resolve_refusal_detail,
    several_namespaces_detail,
)
from menhir.infrastructure.publish_fence import CopyFenced, execute_copy_fenced
from menhir.infrastructure.falkor_backend._consolidation_cypher_gates import (
    _bridge_neighbor_read, _eligible_bridge_neighbors_falkor,
)
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _reTAINING_view_optional, _today_iso,
)

def resolve_conflict_group_falkor(
    repo: Any,
    conflict_group_id: str,
    action: str,
    *,
    keep_uuid: str | None = None,
    remove_uuid: str | None = None,
    resolution_status: str = "resolved",
    allow_promoted_removal: bool = False,
    namespace: str | None = None,
    max_bridge_neighbours: int = 20,
    summary_sha256_fn: Any,
    overlap_fn: Any,
    refused_exc_cls: type[Exception],
) -> dict[str, Any]:
    _VALID_ACTIONS = {"keep_both", "replace", "discard_new"}
    if action not in _VALID_ACTIONS:
        raise ValueError(f"Invalid action {action!r}; must be one of {_VALID_ACTIONS}")

    ns = str(namespace).strip() if namespace is not None else ""
    namespace_value = ns or None
    namespace_predicate = tenant_scope_cypher("n")
    namespace_params = tenant_scope_params(namespace_value)
    group_params = {"group_id": conflict_group_id, **namespace_params}

    def refuse_several_namespaces(fence_keys: Iterable[object]) -> None:
        detail = several_namespaces_detail(fence_keys)
        if detail is not None:
            raise refused_exc_cls(SEVERAL_NAMESPACES, detail)

    if action == "keep_both":
        # One statement: a group in several namespaces is found and left alone atomically (#1346).
        with repo.fence_locks.hold("conflict:governance"):
            rows = repo.execute(
                f"""
                MATCH (n:Entity)
                WHERE n.conflict_group_id = $group_id
                  AND {namespace_predicate}
                  AND {non_derived_view_cypher("n")}
                {_reTAINING_view_optional("n")}
                WITH n, count(_rv) AS _rv_cnt
                WHERE _rv_cnt = 0
                WITH collect(n) AS members,
                     collect(DISTINCT {fence_key_cypher("n")}) AS fence_keys
                FOREACH (m IN CASE WHEN size(fence_keys) < 2 THEN members ELSE [] END |
                    SET m.conflict_status = $resolution_status,
                        m.conflict_group_id = null
                )
                RETURN size(members) AS resolved, [m IN members | m.uuid] AS member_uuids,
                       fence_keys
                """,
                params={**group_params, "resolution_status": resolution_status},
            )
        refuse_several_namespaces(rows[0].get("fence_keys") or [] if rows else [])
        resolved = int(rows[0].get("resolved", 0)) if rows else 0
        member_uuids_written = (
            sorted(str(u) for u in (rows[0].get("member_uuids") or []) if u) if rows else []
        )
        return {
            "action": action,
            "group_id": conflict_group_id,
            "resolved": resolved,
            "removed_uuid": None,
            "removed_uuids": [],
            "bridged_edges": 0,
            "member_uuids": member_uuids_written,
        }

    if not keep_uuid:
        raise ValueError(f"action={action!r} requires keep_uuid")

    def validated_removals(rows: list[dict[str, Any]]) -> list[str]:
        member_uuids = {str(row.get("uuid") or "") for row in rows if row.get("uuid")}
        if keep_uuid not in member_uuids:
            raise ValueError(
                f"keep_uuid {keep_uuid!r} is not a member of conflict_group_id={conflict_group_id!r}"
            )
        # Same rule as Neo4j: a member an earlier resolve removed is never kept or removed (#1976).
        already_removed = removed_member_uuids(rows)
        refuse_removed_members(already_removed, keep_uuid=keep_uuid, remove_uuid=remove_uuid)
        if remove_uuid is None:
            remove_uuids = sorted(member_uuids - already_removed - {keep_uuid})
        else:
            if remove_uuid == keep_uuid:
                raise ValueError("remove_uuid cannot equal keep_uuid")
            if remove_uuid not in member_uuids:
                raise ValueError(
                    f"remove_uuid {remove_uuid!r} is not a member of "
                    f"conflict_group_id={conflict_group_id!r}"
                )
            remove_uuids = [remove_uuid]
        if not remove_uuids:
            raise ValueError("No removable members found in conflict group")
        if not allow_promoted_removal:
            promoted = sorted(
                (
                    "(name withheld)" if row.get("erasing")
                    else str(row.get("name") or "(unnamed)"),
                    str(row.get("uuid") or ""),
                )
                for row in rows
                if str(row.get("uuid") or "") in set(remove_uuids)
                and str(row.get("scope") or "") == "PROMOTED"
            )
            if promoted:
                raise ValueError(
                    "Refusing to GONE PROMOTED node(s): "
                    + ", ".join(f"{name} ({uid})" for name, uid in promoted)
                    + ". Pass allow_promoted_removal=True to override."
                )
        return remove_uuids

    members = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id = $group_id
          AND {namespace_predicate}
          AND {non_derived_view_cypher("n")}
        {_reTAINING_view_optional("n")}
        WITH n, count(_rv) AS _rv_cnt
        WHERE _rv_cnt = 0
        WITH n, {fence_key_cypher("n")} AS fence_key
        OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: fence_key}})
        RETURN n.uuid AS uuid, n.scope AS scope, n.name AS name, n.freshness AS freshness,
               fence_key AS fence_key, coalesce(f.erasure_epoch, 0) AS fence_epoch,
               NOT ({fence_idle_cypher("f")}) AS erasing
        """,
        params=group_params,
    )
    refuse_several_namespaces(r.get("fence_key") for r in members)
    # The text the resolve reads and writes is the keep's and the removed members'; the other
    # members only change their conflict state.
    text_uuids = [keep_uuid, *validated_removals(members)]
    fence_keys = {
        str(r["uuid"]): str(r.get("fence_key") or "default") for r in members if r.get("uuid")
    }
    fence_epochs = {
        str(r["uuid"]): int(r.get("fence_epoch") or 0) for r in members if r.get("uuid")
    }
    copy_key = fence_keys.get(keep_uuid, "default")
    copy_epoch = fence_epochs.get(keep_uuid, 0)

    def work(tx: Any) -> dict[str, Any]:
        locked_rows = tx.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id = $group_id
              AND {namespace_predicate}
              AND {non_derived_view_cypher("n")}
            {_reTAINING_view_optional("n")}
            WITH n, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            RETURN n.uuid AS uuid, n.scope AS scope, n.name AS name,
                   {fence_key_cypher("n")} AS fence_key, n.freshness AS freshness,
                   n.content AS content, n.original_content AS original_content,
                   n.compressed_summary_sha256 AS marker, n.absorbed_from AS absorbed_from,
                   n.absorbed_via AS absorbed_via
            """,
            group_params,
        )
        by_uuid = {str(r["uuid"]): r for r in locked_rows if r.get("uuid")}
        if set(by_uuid) != set(fence_keys):
            raise refused_exc_cls(
                "member_changed",
                "the group's members changed since they were read: "
                + ", ".join(sorted(set(by_uuid) ^ set(fence_keys))),
            )
        refuse_several_namespaces(r.get("fence_key") for r in locked_rows)
        try:
            remove_uuids = validated_removals(locked_rows)
        except Exception as exc:
            if isinstance(exc, refused_exc_cls):
                raise
            raise refused_exc_cls("member_changed", str(exc)) from exc
        keep_row = by_uuid[keep_uuid]
        if str(keep_row.get("fence_key") or "default") != copy_key:
            raise refused_exc_cls("fence_key_changed", f"keep {keep_uuid}")

        keep_content = str(keep_row.get("content") or "")
        keep_original = keep_row.get("original_content")
        keep_marker = keep_row.get("marker")
        keep_compressed = keep_row.get("freshness") == "COMPRESSED"
        absorbed_from = [str(u) for u in (keep_row.get("absorbed_from") or [])]
        absorbed_via = [str(v) for v in (keep_row.get("absorbed_via") or [])]

        new_absorbed_targets: list[str] = []
        new_links: list[str] = []
        set_original = False
        set_marker = False
        for target_uuid in remove_uuids:
            target = by_uuid[target_uuid]
            remove_content = str(target.get("content") or "")
            if not remove_content.strip() or target_uuid in absorbed_from:
                continue
            if action == "discard_new" and overlap_fn(keep_content, remove_content) >= 0.85:
                continue
            absorbed_date = _today_iso()
            block = (
                f"{ABSORBED_BLOCK_SEPARATOR}{target_uuid}) on {absorbed_date} ---\n"
                f"{remove_content}"
            )
            merged = f"{keep_content}{block}"
            # Text the target itself had taken in comes along (#902).
            links = absorbed_via_links(
                keep_uuid,
                {"content": keep_content, "original_content": keep_original,
                 "absorbed_from": absorbed_from, "absorbed_via": absorbed_via},
                target_uuid,
                target,
            )
            next_original, next_marker = keep_original, keep_marker
            if keep_compressed:
                if keep_original is not None and keep_marker == summary_sha256_fn(keep_content):
                    next_original = f"{keep_original}{block}"
                    next_marker = summary_sha256_fn(merged)
                    set_original = True
                else:
                    next_marker = None
                set_marker = True
            elif keep_original is None and keep_content:
                next_original = keep_content
                set_original = True
            keep_content = merged
            keep_original, keep_marker = next_original, next_marker
            absorbed_from.append(target_uuid)
            new_absorbed_targets.append(target_uuid)
            absorbed_via.extend(links)
            new_links.extend(links)

        bridge_sources = []
        bridge_pairs: dict[tuple[str, str], dict[str, str]] = {}
        bridge_skipped_hubs = []
        for removed_uuid in remove_uuids:
            neighbors = _eligible_bridge_neighbors_falkor(
                tx,
                removed_uuid,
                remove_uuids,
                max_bridge_neighbours=max_bridge_neighbours,
                namespace=namespace_value,
            )
            bridge_sources.append({"removed_uuid": removed_uuid, "neighbors": neighbors})
            if len(neighbors) > max_bridge_neighbours:
                bridge_skipped_hubs.append(removed_uuid)
                continue
            for a, b in combinations(neighbors, 2):
                if (a, b) not in bridge_pairs:
                    bridge_pairs[a, b] = {
                        "a": a,
                        "b": b,
                        "uuid": uuid4().hex,
                        "source": removed_uuid,
                    }

        keep_set_parts = [
            "k.content = $keep_content",
            "k.absorbed_from = coalesce(k.absorbed_from, []) + $new_absorbed_targets",
        ]
        bridge_scope_params = edge_create_scope_params(namespace_value)
        has_bridge_scope = bool(bridge_scope_params["edge_write_namespaces"])
        # Read the removed member from the already validated transaction row, not
        # a second UUID lookup or an owner inferred from the two endpoints.
        bind_bridge_owner = (
            "WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b, can_bridge, "
            "[x IN rem_list WHERE x.uuid = bridge.source] AS bridge_owners "
            "WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b, can_bridge, "
            "CASE WHEN size(bridge_owners) = 1 THEN head(bridge_owners) END AS bridge_owner"
            if has_bridge_scope else ""
        )
        bridge_owner_prop = (
            f", namespace: {edge_create_namespace_cypher('bridge_owner', 'a', 'b')}"
            if has_bridge_scope else ""
        )
        atomic_params: dict[str, Any] = {
            **group_params,
            **bridge_scope_params,
            "keep_uuid": keep_uuid,
            "copy_key": copy_key,
            "remove_uuids": remove_uuids,
            "resolution_status": resolution_status,
            "allow_promoted": bool(allow_promoted_removal),
            "need_absorb": bool(new_absorbed_targets),
            "keep_content": keep_content,
            "new_absorbed_targets": new_absorbed_targets,
            "is_discard_new": action == "discard_new",
            "bridge_sources": bridge_sources,
            "bridge_pairs": list(bridge_pairs.values()),
            "excluded": remove_uuids,
            "cap_plus_one": max_bridge_neighbours + 1,
            "bridge_now": falkor_now(),
        }
        if new_links:
            keep_set_parts.append("k.absorbed_via = coalesce(k.absorbed_via, []) + $new_links")
            atomic_params["new_links"] = new_links
        if set_original:
            keep_set_parts.append("k.original_content = $keep_original")
            atomic_params["keep_original"] = keep_original
        if set_marker:
            keep_set_parts.append("k.compressed_summary_sha256 = $keep_marker")
            atomic_params["keep_marker"] = keep_marker

        # The native fence serializes this copy against erasure. Only a single graph
        # command can roll back the conflict mutation and its bridge writes together.
        atomic_rows = tx.execute(
            f"""
            OPTIONAL MATCH (k:Entity {{uuid: $keep_uuid}})
            WHERE {namespace_predicate.replace("n.", "k.")}
              AND {non_derived_view_cypher("k")}
              AND (NOT $need_absorb
                   OR all(t IN $new_absorbed_targets
                          WHERE NOT (t IN coalesce(k.absorbed_from, []))))
            {_reTAINING_view_optional("k")}
            WITH k, count(_rv) AS _k_rv
            WITH CASE WHEN k IS NOT NULL AND _k_rv = 0 THEN [k] ELSE [] END AS keep_list
            OPTIONAL MATCH (rem:Entity)
            WHERE rem.conflict_group_id = $group_id AND rem.uuid IN $remove_uuids
              AND {namespace_predicate.replace("n.", "rem.")}
              AND {non_derived_view_cypher("rem")}
              AND ($allow_promoted OR coalesce(rem.scope, '') <> 'PROMOTED')
            {_reTAINING_view_optional("rem")}
            WITH keep_list, rem, count(_rv) AS _r_rv
            WITH keep_list,
                 [x IN collect(CASE WHEN rem IS NOT NULL AND _r_rv = 0 THEN rem ELSE null END)
                  WHERE x IS NOT NULL] AS rem_list
            OPTIONAL MATCH (grp:Entity)
            WHERE grp.conflict_group_id = $group_id
              AND NOT (grp.uuid IN $remove_uuids)
              AND {namespace_predicate.replace("n.", "grp.")}
              AND {non_derived_view_cypher("grp")}
            {_reTAINING_view_optional("grp")}
            WITH keep_list, rem_list, grp, count(_rv) AS _g_rv
            WITH keep_list, rem_list,
                 [x IN collect(CASE WHEN grp IS NOT NULL AND _g_rv = 0 THEN grp ELSE null END)
                  WHERE x IS NOT NULL] AS rest_list
            WITH keep_list, rem_list, rest_list,
                 ((NOT $need_absorb OR size(keep_list) = 1)
                  AND size(rem_list) = size($remove_uuids)
                  AND all(x IN (rem_list + rest_list)
                          WHERE {fence_key_cypher("x")} = $copy_key)) AS can_apply
            UNWIND $bridge_sources AS expected
            OPTIONAL MATCH (n:Entity {{uuid: expected.removed_uuid}})
            {_bridge_neighbor_read(
                scoped=namespace_value is not None,
                carry="keep_list, rem_list, rest_list, can_apply, expected, ",
            )}
            WITH keep_list, rem_list, rest_list, can_apply, expected,
                 collect(DISTINCT uuid)[0..$cap_plus_one] AS observed
            WITH keep_list, rem_list, rest_list, can_apply,
                 count(CASE WHEN size(observed) = size(expected.neighbors)
                             AND all(u IN observed WHERE u IN expected.neighbors) THEN 1 END)
                    = size($bridge_sources) AS bridges_match
            WITH keep_list, rem_list, rest_list, bridges_match,
                 can_apply AND bridges_match AS can_apply
            FOREACH (k IN CASE WHEN can_apply AND $need_absorb THEN keep_list ELSE [] END |
                SET {", ".join(keep_set_parts)}
            )
            FOREACH (rem IN CASE WHEN can_apply THEN rem_list ELSE [] END |
                SET rem.freshness = 'GONE',
                    rem.conflict_status = $resolution_status,
                    rem.conflict_group_id = null
            )
            FOREACH (grp IN CASE WHEN can_apply THEN rest_list ELSE [] END |
                SET grp.conflict_status = $resolution_status,
                    grp.conflict_group_id = null
            )
            FOREACH (k IN CASE WHEN can_apply AND $is_discard_new THEN keep_list ELSE [] END |
                SET k.sharpness = CASE
                        WHEN k.sharpness IS NULL THEN 0.0
                        WHEN toFloat(k.sharpness) - 0.1 < 0.0 THEN 0.0
                        ELSE toFloat(k.sharpness) - 0.1 END,
                    k.pending_review = true
            )
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match
            UNWIND CASE WHEN can_apply AND size($bridge_pairs) > 0
                        THEN $bridge_pairs ELSE [null] END AS bridge
            OPTIONAL MATCH (a:Entity {{uuid: bridge.a}})
            OPTIONAL MATCH (b:Entity {{uuid: bridge.b}})
            OPTIONAL MATCH (a)-[existing:{adjacency_edge_pattern()}]-(b)
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b,
                 count(existing) AS adjacent
            WITH keep_list, rem_list, rest_list, can_apply, bridges_match, bridge, a, b,
                 can_apply AND bridge IS NOT NULL AND a IS NOT NULL AND b IS NOT NULL
                     AND adjacent = 0 AS can_bridge
            {bind_bridge_owner}
            FOREACH (_ IN CASE WHEN can_bridge THEN [1] ELSE [] END |
                CREATE (a)-[:RELATES_TO {{
                    uuid: bridge.uuid, type: 'bridged', bridged_from: bridge.source,
                    weight: 1.0, source: 'system-derived', scope: 'PERSISTENT',
                    created_at: $bridge_now, last_traversed: $bridge_now{bridge_owner_prop}
                }}]->(b)
            )
            RETURN can_apply, bridges_match,
                   size(keep_list) AS keep_matched,
                   [x IN rem_list | x.uuid] AS removed_uuids,
                   [x IN (rem_list + rest_list) | {fence_key_cypher("x")}] AS fence_keys,
                   CASE WHEN can_apply THEN size(rest_list) ELSE 0 END AS resolved,
                   sum(CASE WHEN can_bridge THEN 1 ELSE 0 END) AS edges_bridged
            """,
            atomic_params,
        )
        if not atomic_rows or not atomic_rows[0].get("can_apply"):
            found_keys = (atomic_rows[0].get("fence_keys") or []) if atomic_rows else []
            joined = several_namespaces_detail([copy_key, *found_keys])
            if joined is not None:
                raise refused_exc_cls(SEVERAL_NAMESPACES, joined)
            if atomic_rows and atomic_rows[0].get("bridges_match") is False:
                raise refused_exc_cls(
                    "member_changed", "bridge neighbors changed during the resolve"
                )
            if new_absorbed_targets and (not atomic_rows or int(atomic_rows[0].get("keep_matched") or 0) != 1):
                raise refused_exc_cls("keep_changed", f"absorb into {keep_uuid} matched nothing")
            raise refused_exc_cls(
                "member_changed", "a member left the group or was promoted during the resolve"
            )
        removed_uuids = sorted(
            str(u) for u in (atomic_rows[0].get("removed_uuids") or []) if str(u)
        )
        resolved = int(atomic_rows[0].get("resolved") or 0)

        return {
            "action": action,
            "group_id": conflict_group_id,
            "resolved": resolved,
            "removed_uuid": removed_uuids[0] if removed_uuids else None,
            "removed_uuids": removed_uuids,
            "bridged_edges": int(atomic_rows[0].get("edges_bridged") or 0),
            "bridge_skipped_hubs": bridge_skipped_hubs,
            "member_uuids": sorted(by_uuid),
        }

    try:
        return execute_copy_fenced(
            repo, copy_key, copy_epoch, text_uuids, work,
            anchor_uuids=sorted(set(fence_keys) - set(text_uuids)),
        )
    except CopyFenced as fenced:
        raise refused_exc_cls(
            "erasure_fence", resolve_refusal_detail(fenced.reason)
        ) from fenced
