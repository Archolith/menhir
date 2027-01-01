"""resolve_conflict_group: the conflict-resolution transaction.

Part of ConsolidationRepository; composed by menhir.infrastructure.consolidation_queries.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import (
    datetime,
    timezone,
)
from typing import Any

from menhir.domain.namespace import (
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.cypher import Cypher
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erasure_fence_cypher import episode_erasure_lookup_cypher
from menhir.infrastructure.fence_reasons import (
    SEVERAL_NAMESPACES,
    refuse_removed_members,
    removed_member_uuids,
    resolve_refusal_detail,
    several_namespaces_detail,
)
from menhir.infrastructure.graph_text_inventory import (
    ABSORBED_BLOCK_SEPARATOR,
    absorbed_via_links,
)
from menhir.infrastructure.publish_fence import (
    CopyFenced,
    execute_copy_fenced,
)
from menhir.infrastructure.consolidation_queries_core import (
    CONFLICT_RESOLVE_LOCK,
    ConflictResolveRefused,
    _content_overlap_ratio,
    automatic_lifecycle_protection_cypher,
    logger,
    summary_sha256,
)


def _refuse_several_namespaces(fence_keys: Iterable[object]) -> None:
    detail = several_namespaces_detail(fence_keys)
    if detail is not None:
        raise ConflictResolveRefused(SEVERAL_NAMESPACES, detail)


class ConflictResolveMixin:
    """resolve_conflict_group: the conflict-resolution transaction."""

    def resolve_conflict_group(
        self,
        conflict_group_id: str,
        action: str,
        *,
        keep_uuid: str | None = None,
        remove_uuid: str | None = None,
        resolution_status: str = "resolved",
        allow_promoted_removal: bool = False,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Resolve a conflict group via one of three actions.

        Actions:
        - ``keep_both``    — both nodes are valid; clear group, set resolved on all.
        - ``replace``      — ``remove_uuid`` is superseded; content absorbed into
                             ``keep_uuid``, removed node set to GONE, edges bridged.
        - ``discard_new``  — same mechanics as ``replace``.

        ``replace`` and ``discard_new`` commit all-or-nothing in one transaction: every member is
        write-locked, then membership, keep and PROMOTED are re-checked, each target is absorbed
        at most once, and only then are members marked GONE and bridged. A refused absorption
        (erasure fence) or a changed member raises ``ConflictResolveRefused`` and changes nothing.

        A member an earlier resolve removed (GONE) cannot be kept or removed again; it only leaves
        the group with the others (#1976).

        ``resolution_status`` defaults to ``'resolved'``; the scheduler's auto-resolve path is
        ``auto_resolve_settled_conflict_group``, not this method.

        ``namespace`` is opt-in. When supplied, every read and mutation is
        restricted to that silo, including mixed legacy groups. Without it, a group whose
        members are in more than one namespace is refused (#1346), for every action.

        Returns a summary dict with action, group_id, resolved count, and
        remove_uuid when applicable.
        """
        _VALID_ACTIONS = {"keep_both", "replace", "discard_new"}
        if action not in _VALID_ACTIONS:
            raise ValueError(f"Invalid action {action!r}; must be one of {_VALID_ACTIONS}")

        ns = str(namespace).strip() if namespace is not None else ""
        namespace_value = ns or None
        namespace_predicate = tenant_scope_cypher("n")
        namespace_params = tenant_scope_params(namespace_value)
        lock = CONFLICT_RESOLVE_LOCK

        # Locks every member, in uuid order, for the transaction. Lockers that take other nodes
        # first (set_conflict's a and b, the bridge's neighbours) can still deadlock with it;
        # Neo4j detects that and execute_write retries.
        lock_members_query = (
            f"MATCH (n:Entity) WHERE n.conflict_group_id = $group_id AND {namespace_predicate} "
            f"AND {automatic_lifecycle_protection_cypher('n')} "
            f"WITH n ORDER BY n.uuid SET n.{lock} = true REMOVE n.{lock} "
            "RETURN count(n) AS locked"
        )
        group_params = {"group_id": conflict_group_id, **namespace_params}

        if action == "keep_both":

            def keep_both_work(tx: Any) -> list[dict[str, Any]]:
                tx.execute(lock_members_query, group_params)
                changed = tx.execute(
                    (Cypher()
                        .match("(n:Entity)")
                        .where("n.conflict_group_id = $group_id",
                               namespace_predicate,
                               automatic_lifecycle_protection_cypher("n"))
                        .set(("n.conflict_status = $resolution_status", "n.conflict_group_id = null"))
                        .return_raw("count(n) AS resolved, collect(n.uuid) AS member_uuids, "
                                    f"collect(DISTINCT {fence_key_cypher('n')}) AS fence_keys")
                        .build()),
                    {**group_params, "resolution_status": resolution_status},
                )
                # Checked on the rows the write changed, so a late joiner counts; raising rolls
                # the write back.
                _refuse_several_namespaces(changed[0].get("fence_keys") or [] if changed else [])
                return changed

            rows = self.neo4j.execute_write(keep_both_work)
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
            """The python guards: keep and targets are live members, targets are not PROMOTED."""
            member_uuids = {str(row.get("uuid") or "") for row in rows if row.get("uuid")}
            if keep_uuid not in member_uuids:
                raise ValueError(
                    f"keep_uuid {keep_uuid!r} is not a member of conflict_group_id={conflict_group_id!r}"
                )
            # A group written before #1976 can hold a member an earlier resolve removed. The
            # listing and the dry run leave it out, so it is never kept, absorbed or removed again.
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
                        + ", ".join(f"{name} ({uuid})" for name, uuid in promoted)
                        + ". Pass allow_promoted_removal=True to override."
                    )
            return remove_uuids

        # Early read, outside the lock: fails fast on a bad request and supplies the G-copy fence
        # key and epoch (CF-332). The epoch is read before any content, so an erase landing before
        # the transaction's fence check refuses the copy instead of resurrecting scrubbed text.
        members = self.neo4j.execute(
            (Cypher()
                .match("(n:Entity)")
                .where("n.conflict_group_id = $group_id",
                       namespace_predicate,
                       automatic_lifecycle_protection_cypher("n"))
                .raw(episode_erasure_lookup_cypher("n"))
                .raw("WITH DISTINCT n, (_episode_fence IS NOT NULL) AS erasing")
                .return_raw("n.uuid AS uuid, n.scope AS scope, n.name AS name, "
                            "n.freshness AS freshness, "
                            f"{fence_key_cypher('n')} AS fence_key, "
                            "head(COLLECT { MATCH (f:EvidenceNamespaceFence) WHERE "
                            f"f.namespace_key = {fence_key_cypher('n')} "
                            "RETURN coalesce(f.erasure_epoch, 0) }) AS fence_epoch, "
                            "erasing")
                .build()),
            params=group_params,
        )
        _refuse_several_namespaces(r.get("fence_key") for r in members)
        # The text the resolve reads and writes is the keep's and the removed members'; the other
        # members only change their conflict state.
        text_uuids = [keep_uuid, *validated_removals(members)]
        fence_keys = {
            str(r["uuid"]): str(r.get("fence_key") or "default") for r in members if r.get("uuid")
        }
        fence_epochs = {str(r["uuid"]): int(r.get("fence_epoch") or 0) for r in members if r.get("uuid")}
        copy_key = fence_keys.get(keep_uuid, "default")
        copy_epoch = fence_epochs.get(keep_uuid, 0)

        read_members_query = (
            Cypher()
            .match("(n:Entity)")
            .where("n.conflict_group_id = $group_id",
                   namespace_predicate,
                   automatic_lifecycle_protection_cypher("n"))
            .return_raw("n.uuid AS uuid, n.scope AS scope, n.name AS name, "
                        f"{fence_key_cypher('n')} AS fence_key, n.freshness AS freshness, "
                        "n.content AS content, n.original_content AS original_content, "
                        "n.compressed_summary_sha256 AS marker, n.absorbed_from AS absorbed_from, "
                        "n.absorbed_via AS absorbed_via")
            .build()
        )

        def work(tx: Any) -> dict[str, Any]:
            # execute_write may re-run this body, so every piece of state is local to it.
            tx.execute(lock_members_query, group_params)
            locked_rows = tx.execute(read_members_query, group_params)
            by_uuid = {str(r["uuid"]): r for r in locked_rows if r.get("uuid")}
            if set(by_uuid) != set(fence_keys):
                # A member joined or left since the early read. The fence's ErasureMarker check
                # covered only the early members, so a late joiner's text must not be copied.
                raise ConflictResolveRefused(
                    "member_changed",
                    "the group's members changed since they were read: "
                    + ", ".join(sorted(set(by_uuid) ^ set(fence_keys))),
                )
            _refuse_several_namespaces(r.get("fence_key") for r in locked_rows)
            # Re-check under the lock. The early read passed, so a failure here is a concurrent
            # change (a promotion), reported as a refusal rather than a bad request.
            try:
                remove_uuids = validated_removals(locked_rows)
            except ConflictResolveRefused:
                raise
            except ValueError as exc:
                raise ConflictResolveRefused("member_changed", str(exc)) from exc
            keep_row = by_uuid[keep_uuid]
            if str(keep_row.get("fence_key") or "default") != copy_key:
                raise ConflictResolveRefused("fence_key_changed", f"keep {keep_uuid}")

            # The keep's content as read under the lock is authoritative; it is advanced after
            # each target so that every block survives the next write.
            keep_content = str(keep_row.get("content") or "")
            keep_original = keep_row.get("original_content")
            keep_marker = keep_row.get("marker")
            keep_compressed = keep_row.get("freshness") == "COMPRESSED"
            absorbed_from = [str(u) for u in (keep_row.get("absorbed_from") or [])]
            absorbed_via = [str(v) for v in (keep_row.get("absorbed_via") or [])]

            for target_uuid in remove_uuids:
                target = by_uuid[target_uuid]
                remove_content = str(target.get("content") or "")
                if not remove_content.strip() or target_uuid in absorbed_from:
                    continue
                if action == "discard_new":
                    overlap = _content_overlap_ratio(keep_content, remove_content)
                    if overlap >= 0.85:
                        logger.debug(
                            "Skipping absorption for discard_new due to high overlap keep=%s remove=%s ratio=%.3f",
                            keep_uuid,
                            target_uuid,
                            overlap,
                        )
                        continue
                absorbed_date = datetime.now(timezone.utc).date().isoformat()
                block = (
                    f"{ABSORBED_BLOCK_SEPARATOR}{target_uuid}) on {absorbed_date} ---\n"
                    f"{remove_content}"
                )
                merged = f"{keep_content}{block}"
                assignments = [
                    "n.content = $content",
                    # The erase's selector for this block.
                    "n.absorbed_from = coalesce(n.absorbed_from, []) + $target",
                ]
                absorb_params: dict[str, Any] = {
                    "uuid": keep_uuid,
                    "content": merged,
                    "target": target_uuid,
                    **namespace_params,
                }
                # Text the target itself had taken in comes along (#902).
                links = absorbed_via_links(
                    keep_uuid,
                    {"content": keep_content, "original_content": keep_original,
                     "absorbed_from": absorbed_from, "absorbed_via": absorbed_via},
                    target_uuid,
                    target,
                )
                if links:
                    assignments.append("n.absorbed_via = coalesce(n.absorbed_via, []) + $links")
                    absorb_params["links"] = links
                next_original, next_marker = keep_original, keep_marker
                if keep_compressed:
                    # A COMPRESSED keep holds its replaced body in original_content: the block goes
                    # there too and the digest follows the new content, but only over a base
                    # already trusted (marker = digest of the content read). Otherwise the base
                    # stays and the marker is removed.
                    if keep_original is not None and keep_marker == summary_sha256(keep_content):
                        next_original = f"{keep_original}{block}"
                        next_marker = summary_sha256(merged)
                        assignments.append("n.original_content = $original")
                        absorb_params["original"] = next_original
                    else:
                        next_marker = None
                    assignments.append("n.compressed_summary_sha256 = $marker")
                    absorb_params["marker"] = next_marker
                elif keep_original is None and keep_content:
                    # First absorption keeps a snapshot of the text it is about to extend.
                    next_original = keep_content
                    assignments.append("n.original_content = $original")
                    absorb_params["original"] = next_original
                absorbed_rows = tx.execute(
                    (Cypher()
                        .match("(n:Entity)")
                        .where("n.uuid = $uuid", namespace_predicate,
                               automatic_lifecycle_protection_cypher("n"),
                               # A target already absorbed is a no-op, never a second block.
                               "NOT $target IN coalesce(n.absorbed_from, [])")
                        .set(tuple(assignments))
                        .return_raw("count(n) AS absorbed")
                        .build()),
                    absorb_params,
                )
                if not absorbed_rows or int(absorbed_rows[0].get("absorbed") or 0) != 1:
                    raise ConflictResolveRefused("keep_changed", f"absorb into {keep_uuid} matched nothing")
                logger.debug(
                    "Content absorbed from %s into %s (%d chars appended)",
                    target_uuid,
                    keep_uuid,
                    len(remove_content),
                )
                keep_content = merged
                keep_original, keep_marker = next_original, next_marker
                absorbed_from.append(target_uuid)
                absorbed_via.extend(links)

            # --- Step 1: GONE selected members, re-checking group and PROMOTED ---
            gone_rows = tx.execute(
                (Cypher()
                    .match("(n:Entity)")
                    .where("n.conflict_group_id = $group_id", "n.uuid IN $remove_uuids",
                           namespace_predicate,
                           automatic_lifecycle_protection_cypher("n"),
                           "($allow_promoted OR coalesce(n.scope, '') <> 'PROMOTED')")
                    .set(("n.freshness = 'GONE'",
                          "n.conflict_status = $resolution_status",
                          "n.conflict_group_id = null"))
                    .return_raw("collect(n.uuid) AS removed_uuids")
                    .build()),
                {
                    **group_params,
                    "remove_uuids": remove_uuids,
                    "resolution_status": resolution_status,
                    "allow_promoted": bool(allow_promoted_removal),
                },
            )
            removed_uuids = (
                sorted(str(u) for u in (gone_rows[0].get("removed_uuids") or []) if str(u))
                if gone_rows else []
            )
            if removed_uuids != sorted(remove_uuids):
                raise ConflictResolveRefused(
                    "member_changed", "a member left the group or was promoted during the resolve"
                )

            # --- Step 2: resolve all remaining group members ---
            rest_rows = tx.execute(
                (Cypher()
                    .match("(n:Entity)")
                    .where("n.conflict_group_id = $group_id",
                           namespace_predicate,
                           automatic_lifecycle_protection_cypher("n"))
                    .set(("n.conflict_status = $resolution_status", "n.conflict_group_id = null"))
                    .return_raw("count(n) AS resolved, "
                                f"collect(DISTINCT {fence_key_cypher('n')}) AS fence_keys")
                    .build()),
                {**group_params, "resolution_status": resolution_status},
            )
            resolved = int(rest_rows[0].get("resolved", 0)) if rest_rows else 0
            # A member that joined after the locked read is changed here too.
            _refuse_several_namespaces(
                [copy_key, *(rest_rows[0].get("fence_keys") or [] if rest_rows else [])]
            )

            if action == "discard_new":
                tx.execute(
                    (Cypher()
                        .match("(n:Entity)")
                        .where("n.uuid = $keep_uuid", namespace_predicate,
                               automatic_lifecycle_protection_cypher("n"))
                        .set(("n.sharpness = CASE"
                              " WHEN n.sharpness IS NULL THEN 0.0"
                              " WHEN toFloat(n.sharpness) - 0.1 < 0.0 THEN 0.0"
                              " ELSE toFloat(n.sharpness) - 0.1 END",
                              "n.pending_review = true"))
                        .build()),
                    {"keep_uuid": keep_uuid, **namespace_params},
                )

            # --- Immediate edge bridge (avoid 24 h dead zone), in the same transaction ---
            bridged = self.bridge_edges_for_nodes_detailed(
                removed_uuids, namespace=namespace_value, tx=tx
            )
            return {
                "action": action,
                "group_id": conflict_group_id,
                "resolved": resolved,
                "removed_uuid": removed_uuids[0] if removed_uuids else None,
                "removed_uuids": removed_uuids,
                "bridged_edges": bridged["edges_bridged"],
                "bridge_skipped_hubs": bridged["bridge_skipped_hubs"],
                "member_uuids": sorted(by_uuid),
            }

        try:
            return execute_copy_fenced(
                self.neo4j, copy_key, copy_epoch, text_uuids, work,
                anchor_uuids=sorted(set(fence_keys) - set(text_uuids)),
            )
        except CopyFenced as fenced:
            # An erase touched the namespace since the reads. Refuse the whole resolve rather
            # than retire members whose text was never absorbed.
            logger.info(
                "Resolve of %s into %s refused by the erasure fence (%s)",
                conflict_group_id, keep_uuid, fenced.reason,
            )
            raise ConflictResolveRefused(
                "erasure_fence", resolve_refusal_detail(fenced.reason)
            ) from fenced
