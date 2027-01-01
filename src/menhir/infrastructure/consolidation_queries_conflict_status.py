"""Conflict state writes: set, status, member removal, auto-resolve, requeue.

Part of ConsolidationRepository; composed by menhir.infrastructure.consolidation_queries.
"""

from __future__ import annotations

from typing import Any

from menhir.domain.namespace import (
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall_visibility import memory_removed_cypher, memory_retired_cypher
from menhir.domain.retention import same_tenant_cypher
from menhir.infrastructure.consolidation_queries_core import (
    CONFLICT_RESOLVE_LOCK,
    automatic_lifecycle_protection_cypher,
)
from menhir.infrastructure.erasure_fence import marker_absent_cypher


def _counted_conflict_member_cypher(var: str) -> str:
    """Exclude removed (GONE), retired and erasure-marked nodes from conflict member counts.

    Protected members (derived Views, evidence retained by a live FACT View) are still counted:
    they are visible to review, so an unreviewed one must still refuse a removal.
    """
    return (
        f"NOT {memory_removed_cypher(var)}"
        f" AND NOT {memory_retired_cypher(var, native=False)}"
        f" AND {marker_absent_cypher(var)}"
    )


def _active_conflict_member_cypher(var: str) -> str:
    """Exclude protected, removed, retired and erasure-marked nodes from conflict operations."""
    return (
        f"{automatic_lifecycle_protection_cypher(var)}"
        f" AND {_counted_conflict_member_cypher(var)}"
    )


class ConflictStatusMixin:
    """Conflict state writes: set, status, member removal, auto-resolve, requeue."""

    # -------------------------------------------------------------------------
    # Conflict governance (M5)
    # -------------------------------------------------------------------------

    def set_conflict(
        self,
        node_uuid_a: str,
        node_uuid_b: str,
        new_group_id: str,
        *,
        initial_status: str = "pending_llm_review",
    ) -> tuple[str, int]:
        """Mark two nodes as conflicting, joining or merging any existing groups.

        The caller passes ``new_group_id`` as a fallback; if either node already
        belongs to a conflict group the existing ID is used as canonical.  When
        both nodes are in *different* existing groups all members of the retired
        group are migrated into the canonical one.

        ``initial_status`` defaults to ``'pending_llm_review'`` so new detections
        wait for LLM confirmation before surfacing to the user as ``'unresolved'``.

        ``a``, ``b`` and every member of either group are write-locked in one transaction before
        the groups are read, so a concurrent resolve, removal or join cannot be overwritten.

        Writes nothing when either node is protected, retired, erasure-marked, or was removed by
        an earlier resolve (#1976).

        Returns (canonical_group_id, nodes_updated).
        """
        decide_query = f"""
            MATCH (a:Entity), (b:Entity)
            WHERE a.uuid = $uuid_a AND b.uuid = $uuid_b
              AND {_active_conflict_member_cypher("a")}
              AND {_active_conflict_member_cypher("b")}
              // A conflict group must not span tenants: resolving it would bridge and retire
              // across them.
              AND {same_tenant_cypher("a", "b")}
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
            WHERE orphan.conflict_group_id = retired_group_id
              AND {_active_conflict_member_cypher("orphan")}
            WITH a, b, canonical_group_id, collect(orphan) AS orphans,
              // #654: a confirmed member is never sent back to review by a new pair.
              // Read before the SET below assigns the group id.
              (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'unresolved') AS a_confirmed,
              (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'unresolved') AS b_confirmed,
              // A node joining fresh starts a new age; a stale stamp from an earlier,
              // resolved conflict would make it look overdue at once.
              a.conflict_group_id IS NULL AS a_fresh,
              b.conflict_group_id IS NULL AS b_fresh,
              (a.conflict_group_id IS NOT NULL AND a.conflict_status = 'pending_llm_review') AS a_was_pending,
              (b.conflict_group_id IS NOT NULL AND b.conflict_status = 'pending_llm_review') AS b_was_pending
            SET a.conflict_group_id  = canonical_group_id,
                a.conflict_status    = CASE WHEN a_confirmed THEN 'unresolved' ELSE $initial_status END,
                a.conflict_created_at = CASE WHEN a_fresh THEN datetime()
                                             ELSE coalesce(a.conflict_created_at, datetime()) END,
                a.conflict_confirmed_at = CASE WHEN NOT a_confirmed AND $initial_status = 'unresolved'
                                               THEN datetime() ELSE a.conflict_confirmed_at END,
                a.conflict_pending_since = CASE
                    WHEN NOT a_confirmed AND $initial_status = 'pending_llm_review' AND NOT a_was_pending
                    THEN datetime() ELSE a.conflict_pending_since END,
                b.conflict_group_id  = canonical_group_id,
                b.conflict_status    = CASE WHEN b_confirmed THEN 'unresolved' ELSE $initial_status END,
                b.conflict_created_at = CASE WHEN b_fresh THEN datetime()
                                             ELSE coalesce(b.conflict_created_at, datetime()) END,
                b.conflict_confirmed_at = CASE WHEN NOT b_confirmed AND $initial_status = 'unresolved'
                                               THEN datetime() ELSE b.conflict_confirmed_at END,
                b.conflict_pending_since = CASE
                    WHEN NOT b_confirmed AND $initial_status = 'pending_llm_review' AND NOT b_was_pending
                    THEN datetime() ELSE b.conflict_pending_since END
            // #654: members absorbed from a merged group keep their own status and age.
            // A member resolved after the orphan read must not be left in a live group
            // with a terminal status, so anything not live goes back to review.
            FOREACH (o IN orphans |
                SET o.conflict_group_id = canonical_group_id,
                    o.conflict_pending_since = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_pending_since ELSE datetime() END,
                    o.conflict_status = CASE
                        WHEN o.conflict_status IN ['pending_llm_review', 'unresolved']
                        THEN o.conflict_status ELSE 'pending_llm_review' END,
                    o.conflict_created_at = coalesce(o.conflict_created_at, datetime())
            )
            // b is among the orphans of its own retired group, so it is not counted twice.
            RETURN canonical_group_id,
                   2 + size([o IN orphans WHERE o.uuid <> b.uuid]) AS updated
            """
        params = {
            "uuid_a": node_uuid_a,
            "uuid_b": node_uuid_b,
            "new_group_id": new_group_id,
            "initial_status": initial_status,
        }

        def work(tx: Any) -> list[dict[str, Any]]:
            tx.execute(
                f"""
                MATCH (x:Entity) WHERE x.uuid IN [$uuid_a, $uuid_b]
                WITH x ORDER BY x.uuid
                SET x.{CONFLICT_RESOLVE_LOCK} = true REMOVE x.{CONFLICT_RESOLVE_LOCK}
                RETURN count(x) AS locked
                """,
                params,
            )
            # a and b are locked now, so their group ids cannot move while the members are locked.
            tx.execute(
                f"""
                MATCH (a:Entity {{uuid: $uuid_a}}), (b:Entity {{uuid: $uuid_b}})
                WITH [a.conflict_group_id, b.conflict_group_id] AS group_ids
                MATCH (m:Entity) WHERE m.conflict_group_id IN group_ids
                WITH m ORDER BY m.uuid
                SET m.{CONFLICT_RESOLVE_LOCK} = true REMOVE m.{CONFLICT_RESOLVE_LOCK}
                RETURN count(m) AS locked
                """,
                params,
            )
            return tx.execute(decide_query, params)

        rows = self.neo4j.execute_write(work)
        if not rows:
            return new_group_id, 0
        canonical = str(rows[0].get("canonical_group_id") or new_group_id)
        updated = int(rows[0].get("updated", 0))
        return canonical, updated

    def set_conflict_group_status(self, group_id: str, status: str) -> int:
        """Update conflict_status for all members of a group. Returns nodes updated."""
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id = $group_id
              AND {_active_conflict_member_cypher("n")}
            SET n.conflict_status = $status
            RETURN count(n) AS updated
            """,
            params={"group_id": group_id, "status": status},
        )
        return int(rows[0].get("updated", 0)) if rows else 0

    def set_conflict_member_status(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        to_status: str,
        namespace: str | None = None,
    ) -> bool:
        """Move one member from ``from_status`` to ``to_status`` (#654).

        Compare-and-set: a member that left the group or changed status since it was
        read is not touched, so a concurrent review or resolution wins. Returns whether
        the member was updated.
        """
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.uuid = $uuid
              AND n.conflict_group_id = $group_id
              AND n.conflict_status = $from_status
              AND {tenant_scope_cypher("n")}
              AND {_active_conflict_member_cypher("n")}
            SET n.conflict_status = $to_status,
                n.conflict_confirmed_at = CASE WHEN $to_status = 'unresolved'
                                               THEN datetime() ELSE n.conflict_confirmed_at END
            RETURN count(n) AS updated
            """,
            params={
                "uuid": node_uuid,
                "group_id": group_id,
                "from_status": from_status,
                "to_status": to_status,
                **tenant_scope_params(ns or None),
            },
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    def remove_conflict_member(
        self,
        group_id: str,
        node_uuid: str,
        *,
        from_status: str,
        resolution_status: str = "false_positive",
        namespace: str | None = None,
        reviewed_uuids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Take one member out of a group after review cleared all its pairs (#654).

        ``reviewed_uuids`` names the partners the verdict covered. The removal is refused when
        the group now holds any other member, since that pair was never reviewed. Retired and
        erasure-marked members are not counted; every other member still is.

        Compare-and-set on ``from_status`` like ``set_conflict_member_status``. When fewer
        than two members remain, the group is dissolved: a group of one is not a conflict.

        Every current member is write-locked before the remainder is counted. A concurrent
        ``set_conflict`` joining through an existing member writes that member, so it either
        commits before the recount (and is counted) or waits for this statement.

        Returns ``removed`` (bool), ``dissolved`` (bool) and ``remaining_uuids``. A refusal also
        carries ``reason`` (``unreviewed_members`` with ``unreviewed_uuids``, or ``member_changed``
        when the member left the group, changed status or is out of scope).
        """
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self.neo4j.execute(
            f"""
            MATCH (target:Entity)
            WHERE target.uuid = $uuid
              AND target.conflict_group_id = $group_id
              AND target.conflict_status = $from_status
              AND {tenant_scope_cypher("target")}
              AND {_active_conflict_member_cypher("target")}
            MATCH (lockm:Entity)
            WHERE lockm.conflict_group_id = $group_id
            SET lockm._conflict_group_lock = true
            REMOVE lockm._conflict_group_lock
            WITH DISTINCT target
            // Re-check under the lock: a concurrent review may have moved it already.
            WHERE target.conflict_group_id = $group_id
              AND target.conflict_status = $from_status
            OPTIONAL MATCH (o:Entity)
            WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
              AND {_counted_conflict_member_cypher("o")}
            WITH target, collect(o) AS others
            // The verdict covers only the partners that were reviewed. A member that joined
            // since then has not been compared, so the removal waits for the next run.
            WHERE $reviewed_uuids IS NULL
               OR all(x IN others WHERE x.uuid IN $reviewed_uuids)
            SET target.conflict_group_id = null,
                target.conflict_status = $resolution_status
            // Dissolve only when no members remain or the lone remaining member is in-scope and
            // writable; never mutate a foreign-namespace singleton or falsely report dissolved=true.
            // Only return in-scope member uuids in remaining_uuids (S4.2.2 F02).
            WITH size(others) AS other_count,
                 [x IN others WHERE {tenant_scope_cypher("x")} | x.uuid] AS remaining_uuids
            OPTIONAL MATCH (m:Entity)
            WHERE other_count = 1
              AND m.conflict_group_id = $group_id
              AND {tenant_scope_cypher("m")}
              AND {_active_conflict_member_cypher("m")}
            WITH other_count, remaining_uuids, collect(m) AS writable
            FOREACH (r IN writable |
                SET r.conflict_group_id = null,
                    r.conflict_status = $resolution_status
            )
            RETURN (other_count = 0 OR (other_count = 1 AND size(writable) = 1)) AS dissolved,
                   remaining_uuids
            """,
            params={
                "uuid": node_uuid,
                "group_id": group_id,
                "from_status": from_status,
                "resolution_status": resolution_status,
                "reviewed_uuids": list(reviewed_uuids) if reviewed_uuids is not None else None,
                **tenant_scope_params(ns or None),
            },
        )
        if not rows:
            # Advisory diagnosis of the refusal, so the caller can log why nothing was removed.
            # The refusal counts what the removal does (all but retired and erasure-marked
            # members); only this namespace's uuids are named.
            unreviewed: list[str] = []
            any_unreviewed = False
            if reviewed_uuids is not None:
                unreviewed_rows = self.neo4j.execute(
                    f"""
                    MATCH (o:Entity)
                    WHERE o.conflict_group_id = $group_id AND o.uuid <> $uuid
                      AND NOT o.uuid IN $reviewed_uuids
                      AND {_counted_conflict_member_cypher("o")}
                    RETURN o.uuid AS uuid, {tenant_scope_cypher("o")} AS visible
                    ORDER BY o.uuid
                    """,
                    params={
                        "group_id": group_id,
                        "uuid": node_uuid,
                        "reviewed_uuids": list(reviewed_uuids),
                        **tenant_scope_params(ns or None),
                    },
                )
                any_unreviewed = bool(unreviewed_rows)
                unreviewed = [
                    str(r["uuid"]) for r in unreviewed_rows if r.get("uuid") and r.get("visible")
                ]
            return {
                "removed": False,
                "dissolved": False,
                "remaining_uuids": [],
                "reason": "unreviewed_members" if any_unreviewed else "member_changed",
                "unreviewed_uuids": unreviewed,
            }
        row = rows[0]
        return {
            "removed": True,
            "dissolved": bool(row.get("dissolved")),
            "remaining_uuids": [str(u) for u in (row.get("remaining_uuids") or [])],
        }

    def auto_resolve_settled_conflict_group(self, group_id: str) -> list[str]:
        """Age out a confirmed group as ``auto-resolved``, only if every member is confirmed.

        A member still pending review was never compared, so marking it auto-resolved would
        label it a confirmed contradiction and suppress its pairs unreviewed (#654 review F1).
        Such a group is skipped until review settles it. Retired and erasure-marked members are
        not counted, so they cannot block the ageing out. When every other member was removed by a
        resolve, the last one has nothing left to contradict and leaves as ``false_positive``:
        ``auto-resolved`` would flag it in recall for good (#1976). Members are write-locked first, so a
        pair joining concurrently either commits before the check (and blocks the resolve) or
        waits for it. Returns the resolved member uuids, empty when skipped.
        """
        rows = self.neo4j.execute(
            f"""
            MATCH (lockm:Entity)
            WHERE lockm.conflict_group_id = $group_id
            SET lockm._conflict_group_lock = true
            REMOVE lockm._conflict_group_lock
            WITH count(lockm) AS locked,
                 count(CASE WHEN NOT {memory_removed_cypher("lockm")} THEN 1 END) AS not_removed
            WHERE locked > 0
            MATCH (m:Entity)
            WHERE m.conflict_group_id = $group_id
              AND {_counted_conflict_member_cypher("m")}
            WITH not_removed, collect(m) AS members
            WHERE size(members) > 0
              AND all(x IN members WHERE x.conflict_status = 'unresolved')
            WITH members, CASE WHEN not_removed = 1 THEN 'false_positive'
                               ELSE 'auto-resolved' END AS outcome
            UNWIND members AS m
            WITH m, outcome
            WHERE {_active_conflict_member_cypher("m")}
            SET m.conflict_group_id = null,
                m.conflict_status = outcome
            RETURN collect(m.uuid) AS member_uuids
            """,
            params={"group_id": group_id},
        )
        if not rows:
            return []
        return [str(u) for u in (rows[0].get("member_uuids") or [])]

    def requeue_conflicts_for_llm_review(
        self,
        *,
        from_status: str = "unresolved",
        limit: int = 200,
        namespace: str | None = None,
    ) -> int:
        """Re-set conflict_status to pending_llm_review for groups in from_status.

        Returns distinct group count re-queued.

        ``namespace`` is opt-in and filters BOTH halves of this statement. Filtering only
        the selecting match would pick groups by the caller's silo and then mutate every
        member of them, including members in another silo if a legacy group is mixed --
        a cross-namespace write authorized by a same-namespace read. The predicate on ``m`` is
        what makes the write set a subset of what the caller may see. Both use
        ``tenant_scope_cypher`` so a node carrying only ``group_id`` is matched by its group,
        not treated as default.
        """
        safe_limit = max(1, min(limit, 1000))
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.conflict_group_id IS NOT NULL
              AND n.conflict_status = $from_status
              AND {tenant_scope_cypher("n")}
              AND {_active_conflict_member_cypher("n")}
            WITH DISTINCT n.conflict_group_id AS gid
            LIMIT $limit
            MATCH (m:Entity)
            WHERE m.conflict_group_id = gid
              AND {tenant_scope_cypher("m")}
              AND {_active_conflict_member_cypher("m")}
            SET m.conflict_pending_since = CASE WHEN m.conflict_status = 'pending_llm_review'
                                                THEN m.conflict_pending_since ELSE datetime() END,
                m.conflict_status = 'pending_llm_review'
            RETURN count(DISTINCT gid) AS groups_requeued
            """,
            params={
                "from_status": from_status,
                "limit": safe_limit,
                **tenant_scope_params(ns or None),
            },
        )
        return int(rows[0].get("groups_requeued", 0)) if rows else 0
