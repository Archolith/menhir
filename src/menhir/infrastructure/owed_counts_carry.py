"""What an erase does with the consolidation watermarks of the namespaces it touches (#1656).

An erase resets the fold cursors, so the lanes read those namespaces again. The counting watermark
also holds the subjects whose counts are still to be rebuilt (``rebuild_subjects``), and nothing
else remembers those: the turns that caused them may already be behind the cursor.

Carries no imports, so every erase statement can share it.
"""

from __future__ import annotations


def reset_watermarks_cypher(*, own: str | None = None) -> str:
    """Delete the matched watermarks ``w``, keeping what a surviving namespace still owes.

    Follows an ``OPTIONAL MATCH (w)`` that has ``ns``, the namespace ``w`` matched, in scope, and
    leaves ``watermarks`` for the caller to count. ``own`` is a variable or parameter holding the
    namespace that is itself erased: its watermarks are deleted with their lists.

    A watermark with subjects still owed is replaced by one with no owner, so the run that held it
    is refused. A counting write that was already waiting for the old node is refused too, because
    it reads the owner only after it has the lock.
    """
    flag = f"CASE WHEN ns = {own} THEN true ELSE false END" if own else "false"
    return f"""WITH w, {flag} AS own_mark
                    WITH collect(DISTINCT w) AS watermarks,
                         collect(DISTINCT CASE WHEN own_mark THEN w ELSE null END) AS own_watermarks
                    // Takes the lock before the list is read: a retire may be adding to it.
                    FOREACH (mark IN watermarks | SET mark.owner = null)
                    WITH watermarks,
                         [mark IN watermarks
                          WHERE mark.group_id IS NOT NULL AND NOT (mark IN own_watermarks) |
                          {{group_id: mark.group_id, created_at: mark.created_at,
                            last_claim_attempt_at: mark.last_claim_attempt_at,
                            subjects: [s IN coalesce(mark.rebuild_subjects, []) WHERE s <> '']}}
                         ] AS marks
                    WITH watermarks, [mark IN marks WHERE size(mark.subjects) > 0] AS owed_marks
                    FOREACH (mark IN watermarks | DETACH DELETE mark)
                    FOREACH (mark IN owed_marks |
                        CREATE (:CountingConsolidationWatermark {{
                            group_id: mark.group_id, created_at: mark.created_at, epoch: 0,
                            last_claim_attempt_at: mark.last_claim_attempt_at,
                            rebuild_subjects: mark.subjects}}))"""


def drop_absent_owed_subjects_statement(namespace_filter: str = "") -> str:
    """Take erased uuids that have no node (any more) off the owed lists.

    For the erase of a target already gone. A uuid whose entity exists again is still owed.
    ``namespace_filter`` is a predicate on ``cw`` that keeps a scoped erase in its own namespace.
    """
    calls = drop_erased_owed_subjects_calls(
        "absent_uuids", imports="absent_uuids", namespace_filter=namespace_filter
    )
    return f"""
            OPTIONAL MATCH (n:Entity)
            WHERE n.uuid IN $gone_uuids
            WITH collect(DISTINCT n.uuid) AS present_uuids
            WITH [u IN $gone_uuids WHERE NOT (u IN present_uuids)] AS absent_uuids
            {calls}
            RETURN owed_lists_trimmed
            """


def drop_erased_owed_subjects_calls(
    gone: str, *, imports: str, namespace_filter: str = ""
) -> str:
    """CALL blocks taking the uuids in ``gone`` off every counting watermark's owed list.

    Runs after the reset. Two blocks, so the uuid list is never a grouping key: FalkorDB hashes
    such a list once per row.
    """
    scope = f" AND {namespace_filter}" if namespace_filter else ""
    return f"""CALL {{
                OPTIONAL MATCH (cw:CountingConsolidationWatermark)
                WHERE size(coalesce(cw.rebuild_subjects, [])) > 0{scope}
                RETURN collect(DISTINCT cw) AS owing_marks
            }}
            CALL {{
                WITH {imports}, owing_marks
                WITH {gone} AS gone_uuids, owing_marks
                WITH gone_uuids, [mark IN owing_marks
                     WHERE any(s IN mark.rebuild_subjects WHERE s IN gone_uuids)] AS trimmed_marks
                // Lock, then read: a retire may be adding to the list.
                FOREACH (mark IN trimmed_marks | SET mark.owed_lock = true)
                FOREACH (mark IN trimmed_marks |
                    SET mark.rebuild_subjects = [s IN coalesce(mark.rebuild_subjects, [])
                                                 WHERE NOT (s IN gone_uuids)]
                    REMOVE mark.owed_lock)
                RETURN size(trimmed_marks) AS owed_lists_trimmed
            }}"""
