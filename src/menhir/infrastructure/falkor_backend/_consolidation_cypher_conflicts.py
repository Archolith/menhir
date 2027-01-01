"""Conflict marking and member/group status writes.

Part of menhir.infrastructure.falkor_backend._consolidation_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.recall_visibility import memory_removed_cypher
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.falkor_backend._consolidation_cypher_helpers import (
    _conflict_member_in_use_scalar,
    _erasure_marker_optional,
    _reTAINING_view_optional,
)

def set_conflict_falkor(
    repo: Any,
    node_uuid_a: str,
    node_uuid_b: str,
    new_group_id: str,
    *,
    initial_status: str = "pending_llm_review",
) -> tuple[str, int]:
    now = falkor_now()
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (a:Entity {{uuid: $uuid_a}}), (b:Entity {{uuid: $uuid_b}})
            WHERE {non_derived_view_cypher("a")}
              AND {non_derived_view_cypher("b")}
              AND {same_tenant_cypher("a", "b")}
            WITH a, b,
                 ({_conflict_member_in_use_scalar("a")}) AS _a_active,
                 ({_conflict_member_in_use_scalar("b")}) AS _b_active
            WHERE _a_active AND _b_active
            {_reTAINING_view_optional("a", "_rva")}
            {_reTAINING_view_optional("b", "_rvb")}
            {_erasure_marker_optional("a", "_ema")}
            {_erasure_marker_optional("b", "_emb")}
            WITH a, b, count(_rva) AS rva_cnt, count(_rvb) AS rvb_cnt,
                 count(_ema) AS ema_cnt, count(_emb) AS emb_cnt
            WHERE rva_cnt = 0 AND rvb_cnt = 0 AND ema_cnt = 0 AND emb_cnt = 0
            WITH a, b,
              CASE
                WHEN a.conflict_group_id IS NOT NULL THEN a.conflict_group_id
                WHEN b.conflict_group_id IS NOT NULL THEN b.conflict_group_id
                ELSE $new_group_id
              END AS canonical_group_id,
              CASE
                WHEN a.conflict_group_id IS NOT NULL
                     AND b.conflict_group_id IS NOT NULL
                     AND a.conflict_group_id <> b.conflict_group_id
                THEN b.conflict_group_id
                ELSE null
              END AS retired_group_id
            OPTIONAL MATCH (orphan:Entity)
            WHERE retired_group_id IS NOT NULL
              AND orphan.conflict_group_id = retired_group_id
              AND {non_derived_view_cypher("orphan")}
            WITH a, b, canonical_group_id, orphan,
                 (orphan IS NOT NULL AND {_conflict_member_in_use_scalar("orphan")}) AS _o_active
            {_reTAINING_view_optional("orphan", "_rvo")}
            {_erasure_marker_optional("orphan", "_emo")}
            WITH a, b, canonical_group_id, orphan, _o_active, count(_rvo) AS rvo_cnt, count(_emo) AS emo_cnt
            WITH a, b, canonical_group_id,
                 collect(CASE WHEN _o_active AND rvo_cnt = 0 AND emo_cnt = 0 THEN orphan ELSE null END) AS raw_orphans,
                 (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'unresolved') AS a_confirmed,
                 (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'unresolved') AS b_confirmed,
                 a.conflict_group_id IS NULL AS a_fresh,
                 b.conflict_group_id IS NULL AS b_fresh,
                 (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'pending_llm_review') AS a_was_pending,
                 (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'pending_llm_review') AS b_was_pending
            WITH a, b, canonical_group_id,
                 [o IN raw_orphans WHERE o IS NOT NULL] AS orphans,
                 a_confirmed, b_confirmed, a_fresh, b_fresh, a_was_pending, b_was_pending
            SET a.conflict_group_id = canonical_group_id,
                a.conflict_status = CASE WHEN a_confirmed THEN 'unresolved' ELSE $initial_status END,
                a.conflict_created_at = CASE WHEN a_fresh THEN $now
                                             ELSE coalesce(a.conflict_created_at, $now) END,
                a.conflict_confirmed_at = CASE WHEN NOT a_confirmed AND $initial_status = 'unresolved'
                                               THEN $now ELSE a.conflict_confirmed_at END,
                a.conflict_pending_since = CASE
                    WHEN NOT a_confirmed AND $initial_status = 'pending_llm_review' AND NOT a_was_pending
                    THEN $now ELSE a.conflict_pending_since END,
                b.conflict_group_id = canonical_group_id,
                b.conflict_status = CASE WHEN b_confirmed THEN 'unresolved' ELSE $initial_status END,
                b.conflict_created_at = CASE WHEN b_fresh THEN $now
                                             ELSE coalesce(b.conflict_created_at, $now) END,
                b.conflict_confirmed_at = CASE WHEN NOT b_confirmed AND $initial_status = 'unresolved'
                                               THEN $now ELSE b.conflict_confirmed_at END,
                b.conflict_pending_since = CASE
                    WHEN NOT b_confirmed AND $initial_status = 'pending_llm_review' AND NOT b_was_pending
                    THEN $now ELSE b.conflict_pending_since END
            FOREACH (o IN orphans |
                SET o.conflict_group_id = canonical_group_id,
                    o.conflict_pending_since = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_pending_since ELSE $now END,
                    o.conflict_status = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_status ELSE 'pending_llm_review' END,
                    o.conflict_created_at = coalesce(o.conflict_created_at, $now)
            )
            RETURN canonical_group_id,
                   2 + size([o IN orphans WHERE o.uuid <> b.uuid]) AS updated
            """,
            params={
                "uuid_a": node_uuid_a,
                "uuid_b": node_uuid_b,
                "new_group_id": new_group_id,
                "initial_status": initial_status,
                "now": now,
            },
        )
    if not rows:
        return new_group_id, 0
    return str(rows[0].get("canonical_group_id") or new_group_id), int(rows[0].get("updated", 0))


def set_conflict_group_status_falkor(repo: Any, group_id: str, status: str) -> int:
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.conflict_group_id = $group_id
          AND {non_derived_view_cypher("n")}
        WITH n, ({_conflict_member_in_use_scalar("n")}) AS _n_active
        WHERE _n_active
        {_reTAINING_view_optional("n")}
        {_erasure_marker_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
        WHERE _rv_cnt = 0 AND _em_cnt = 0
        SET n.conflict_status = $status
        RETURN count(n) AS updated
        """,
        params={"group_id": group_id, "status": status},
    )
    return int(rows[0].get("updated", 0)) if rows else 0


def set_conflict_member_status_falkor(
    repo: Any,
    group_id: str,
    node_uuid: str,
    *,
    from_status: str,
    to_status: str,
    namespace: str | None = None,
) -> bool:
    ns = str(namespace).strip() if namespace is not None else ""
    rows = repo.execute(
        f"""
        MATCH (n:Entity)
        WHERE n.uuid = $uuid
          AND n.conflict_group_id = $group_id
          AND n.conflict_status = $from_status
          AND {tenant_scope_cypher("n")}
          AND {non_derived_view_cypher("n")}
        WITH n, ({_conflict_member_in_use_scalar("n")}) AS _n_active
        WHERE _n_active
        {_reTAINING_view_optional("n")}
        {_erasure_marker_optional("n")}
        WITH n, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
        WHERE _rv_cnt = 0 AND _em_cnt = 0
        SET n.conflict_status = $to_status,
            n.conflict_confirmed_at = CASE WHEN $to_status = 'unresolved'
                                           THEN $now ELSE n.conflict_confirmed_at END
        RETURN count(n) AS updated
        """,
        params={
            "uuid": node_uuid,
            "group_id": group_id,
            "from_status": from_status,
            "to_status": to_status,
            "now": falkor_now(),
            **tenant_scope_params(ns or None),
        },
    )
    return bool(rows and int(rows[0].get("updated", 0)) > 0)


def remove_conflict_member_falkor(
    repo: Any,
    group_id: str,
    node_uuid: str,
    *,
    from_status: str,
    resolution_status: str = "false_positive",
    namespace: str | None = None,
    reviewed_uuids: list[str] | None = None,
) -> dict[str, Any]:
    """Take one member out of a group, counting only non-retired, unmarked partners."""
    ns = str(namespace).strip() if namespace is not None else ""
    tparams = tenant_scope_params(ns or None)
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (target:Entity)
            WHERE target.uuid = $uuid
              AND target.conflict_group_id = $group_id
              AND target.conflict_status = $from_status
              AND {tenant_scope_cypher("target")}
              AND {non_derived_view_cypher("target")}
            WITH target, ({_conflict_member_in_use_scalar("target")}) AS _t_active
            WHERE _t_active
            {_reTAINING_view_optional("target")}
            {_erasure_marker_optional("target")}
            WITH target, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
            WHERE _rv_cnt = 0 AND _em_cnt = 0
            OPTIONAL MATCH (o:Entity)
            WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
            WITH target, o,
                 (o IS NOT NULL AND {_conflict_member_in_use_scalar("o")}) AS _o_active
            {_erasure_marker_optional("o", "_emo")}
            WITH target, o, _o_active, count(_emo) AS emo_cnt
            WITH target,
                 collect(CASE WHEN _o_active AND emo_cnt = 0 THEN o ELSE null END) AS raw_others,
                 collect(CASE WHEN _o_active AND emo_cnt = 0
                               AND {tenant_scope_cypher("o")} THEN o.uuid ELSE null END) AS raw_remaining
            WITH target,
                 [o IN raw_others WHERE o IS NOT NULL] AS others,
                 [u IN raw_remaining WHERE u IS NOT NULL] AS remaining_uuids
            WHERE $reviewed_uuids IS NULL
               OR all(x IN others WHERE x.uuid IN $reviewed_uuids)
            SET target.conflict_group_id = null,
                target.conflict_status = $resolution_status
            RETURN size(others) AS other_count,
                   remaining_uuids
            """,
            params={
                "uuid": node_uuid,
                "group_id": group_id,
                "from_status": from_status,
                "resolution_status": resolution_status,
                "reviewed_uuids": list(reviewed_uuids) if reviewed_uuids is not None else None,
                **tparams,
            },
        )
        if not rows:
            unreviewed: list[str] = []
            any_unreviewed = False
            if reviewed_uuids is not None:
                unreviewed_rows = repo.execute(
                    f"""
                    MATCH (o:Entity)
                    WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
                      AND NOT (o.uuid IN $reviewed_uuids)
                    WITH o, ({_conflict_member_in_use_scalar("o")}) AS _o_active
                    WHERE _o_active
                    {_erasure_marker_optional("o", "_emo")}
                    WITH o, count(_emo) AS emo_cnt
                    WHERE emo_cnt = 0
                    RETURN o.uuid AS uuid, {tenant_scope_cypher("o")} AS visible
                    ORDER BY o.uuid
                    """,
                    params={
                        "group_id": group_id,
                        "uuid": node_uuid,
                        "reviewed_uuids": list(reviewed_uuids),
                        **tparams,
                    },
                )
                any_unreviewed = bool(unreviewed_rows)
                unreviewed = [
                    str(r["uuid"])
                    for r in unreviewed_rows
                    if r.get("uuid") and r.get("visible")
                ]
            return {
                "removed": False,
                "dissolved": False,
                "remaining_uuids": [],
                "reason": "unreviewed_members" if any_unreviewed else "member_changed",
                "unreviewed_uuids": unreviewed,
            }
        other_count = int(rows[0].get("other_count", 0))
        remaining = [str(u) for u in (rows[0].get("remaining_uuids") or [])]
        dissolved = other_count == 0
        if other_count == 1:
            dissolve_rows = repo.execute(
                f"""
                MATCH (m:Entity)
                WHERE m.conflict_group_id = $group_id
                  AND {tenant_scope_cypher("m")}
                  AND {non_derived_view_cypher("m")}
                WITH m, ({_conflict_member_in_use_scalar("m")}) AS _m_active
                WHERE _m_active
                {_reTAINING_view_optional("m")}
                {_erasure_marker_optional("m")}
                WITH m, count(_rv) AS _rv_cnt, count(_em) AS _em_cnt
                WHERE _rv_cnt = 0 AND _em_cnt = 0
                SET m.conflict_group_id = null,
                    m.conflict_status = $resolution_status
                RETURN count(m) AS dissolved_count
                """,
                params={"group_id": group_id, "resolution_status": resolution_status, **tparams},
            )
            dissolved = bool(
                dissolve_rows and int(dissolve_rows[0].get("dissolved_count", 0)) == 1
            )
        return {"removed": True, "dissolved": dissolved, "remaining_uuids": remaining}


def auto_resolve_settled_conflict_group_falkor(repo: Any, group_id: str) -> list[str]:
    """Age out a confirmed group, counting only members in use and unmarked.

    When every other member was removed by a resolve, the last one leaves as ``false_positive``
    (#1976), as on Neo4j.
    """
    with repo.fence_locks.hold("conflict:governance"):
        rows = repo.execute(
            f"""
            MATCH (every:Entity)
            WHERE every.conflict_group_id = $group_id
              AND NOT {memory_removed_cypher("every")}
            WITH count(every) AS not_removed
            MATCH (m:Entity)
            WHERE m.conflict_group_id = $group_id
            WITH m, not_removed, ({_conflict_member_in_use_scalar("m")}) AS _m_active
            WHERE _m_active
            {_erasure_marker_optional("m")}
            WITH m, not_removed, count(_em) AS em_cnt
            WHERE em_cnt = 0
            WITH not_removed, collect(m) AS members
            WHERE size(members) > 0
              AND all(x IN members WHERE x.conflict_status = 'unresolved')
            WITH members, CASE WHEN not_removed = 1 THEN 'false_positive'
                               ELSE 'auto-resolved' END AS outcome
            UNWIND members AS m
            WITH m, outcome
            WHERE {non_derived_view_cypher("m")}
            {_reTAINING_view_optional("m")}
            WITH m, outcome, count(_rv) AS _rv_cnt
            WHERE _rv_cnt = 0
            SET m.conflict_group_id = null,
                m.conflict_status = outcome
            RETURN collect(m.uuid) AS member_uuids
            """,
            params={"group_id": group_id},
        )
    if not rows:
        return []
    return [str(u) for u in (rows[0].get("member_uuids") or [])]
