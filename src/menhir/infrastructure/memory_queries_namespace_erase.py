"""Part of MemoryQueryRepository: Merge-audit scrub and whole-namespace erasure.

Composed by menhir.infrastructure.memory_queries.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import uuid4

from menhir.domain.erase_target import canonical_uuid_needles
from menhir.domain.namespace import (
    normalize_namespace,
    silo_key_cypher,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.erasure_attempt_guard import (
    ErasureAttempt,
    run_checked,
    run_checked_members,
)
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J
from menhir.infrastructure.erasure_receipts import receipt_clause
from menhir.infrastructure.memory_queries_core import (
    NAMESPACE_ERASE_PREDICATE,
    NAMESPACE_SUBORDINATES_CALL,
    _NAMESPACE_ERASE_END,
    _NAMESPACE_ERASE_START,
    MemoryQueryBase,
    logger,
)
from menhir.infrastructure.namespace_erase_members import (
    MembersGateClosed,
    check_rows,
    expected_params,
    gate_cypher,
    member_rows_cypher,
    reset_namespaces_cypher,
    split_member_rows,
)
from menhir.infrastructure.owed_counts_carry import (
    drop_erased_owed_subjects_calls,
    reset_watermarks_cypher,
)
from menhir.infrastructure.view_erase_blank import (
    blank_view_text,
    scalar_view_kind_predicate,
    view_anchored_on_erased_assertion,
)

if TYPE_CHECKING:
    from menhir.infrastructure.erasure_fence_attempts import FenceExecutor

# A head is doomed only when some version lies in the erased scope and no version lies
# outside it. Sibling scope is the normalized silo key, never NULL: a NULL-namespace
# version coalesces to 'default', so it counts as outside a named scope (and inside
# the default scope) instead of making ``<> $namespace_key`` UNKNOWN.
_NAMESPACE_ERASE_PREDICATE_NATIVE = (
    _NAMESPACE_ERASE_START
    + f"""
               OR (n:TypedEventAssertionHead
                   AND any(ev IN [(n)-[:HAS_VERSION]->(ev:TypedEventAssertion) | ev] WHERE {silo_key_cypher('ev')} = $namespace_key)
                   AND NOT any(ev2 IN [(n)-[:HAS_VERSION]->(ev2:TypedEventAssertion) | ev2] WHERE {silo_key_cypher('ev2')} <> $namespace_key))"""
    + _NAMESPACE_ERASE_END
)
_NAMESPACE_SUBORDINATES_CALL_NATIVE = """
            CALL {
                WITH direct
                UNWIND CASE WHEN size(direct) = 0 THEN [null] ELSE direct END AS d
                OPTIONAL MATCH (d)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES|SUPPORTED_BY]->(s)
                RETURN collect(DISTINCT CASE WHEN (
                        (d:Todo AND s:TodoLocation)
                        OR (d:WorkArtifact AND (s:ArtifactSource OR s:ArtifactLocation
                                                OR s:OpenQuestion OR s:ArtifactDeclaration))
                        OR (d:Entity AND s:Evidence)
                      )
                  AND NOT (s IN direct)
                  AND NOT any(o IN [(o)-[:HAS_LOCATION|EMBODIED_IN|HAS_OPEN_QUESTION|DECLARES|SUPPORTED_BY]->(s) | o] WHERE NOT (o IN direct))
                THEN s ELSE null END) AS subs
            }
"""

NAMESPACE_ERASE_PREDICATE_NATIVE = _NAMESPACE_ERASE_PREDICATE_NATIVE
NAMESPACE_SUBORDINATES_CALL_NATIVE = _NAMESPACE_SUBORDINATES_CALL_NATIVE


def doomed_selection_cypher(
    engine_native: bool, carry: str = "f, repairs, ", predicate: str | None = None
) -> str:
    """The namespace delete's selection, shared with the member list.

    From ``OPTIONAL MATCH (n)`` to the ``WITH`` that names ``doomed``, ``doomed_uuids``,
    ``dependent_views``, ``current_views`` and ``dependent_namespaces``. ``carry`` is what the
    statement carries along: ``"f, repairs, "`` in the delete, ``""`` in the listing. Reads only.
    """
    native = engine_native
    if predicate is None:
        predicate = _NAMESPACE_ERASE_PREDICATE_NATIVE if native else NAMESPACE_ERASE_PREDICATE
    doomed_mentions_view = (
        "any(evidence IN [(evidence)-[:MENTIONS]->(v) | evidence] WHERE evidence IN doomed)"
        if native else """EXISTS {
                      MATCH (evidence)-[:MENTIONS]->(v)
                      WHERE evidence IN doomed
                  }"""
    )
    anchored_view = view_anchored_on_erased_assertion("anchor IN doomed", events=True)
    # FalkorDB hashes the whole list for every row when a list is a grouping key, which makes an
    # erase quadratic. So on that engine each collect runs alone inside a CALL block.
    return f"""{'CALL { ' if native else ''}OPTIONAL MATCH (n)
            {'RETURN collect(DISTINCT CASE WHEN' if native else 'WHERE'} {predicate}
            {'THEN n ELSE null END) AS direct }' if native else f'WITH {carry}collect(DISTINCT n) AS direct'}
            {_NAMESPACE_SUBORDINATES_CALL_NATIVE if native else NAMESPACE_SUBORDINATES_CALL}
            WITH {carry}direct + subs AS doomed
            WITH {carry}doomed,
                 [n IN doomed WHERE coalesce(n.uuid, n.turn_id) IS NOT NULL |
                    coalesce(n.uuid, n.turn_id)] AS doomed_uuids
            {'CALL { WITH doomed, doomed_uuids ' if native else ''}OPTIONAL MATCH (v:Entity)
            {'RETURN collect(DISTINCT CASE WHEN' if native else 'WHERE'} (coalesce(v.is_view, false)
                   OR coalesce(v.is_quantstate, false)
                   OR v.view_kind IS NOT NULL)
              AND NOT v IN doomed
              AND (
                  any(eid IN coalesce(v.episode_uuids, []) WHERE eid IN doomed_uuids)
                  OR v.turn_evidence_uuid IN doomed_uuids
                  OR {doomed_mentions_view}
                  OR {anchored_view}
              )
            {'THEN v ELSE null END) AS dependent_views }' if native else f'WITH {carry}doomed, doomed_uuids, collect(DISTINCT v) AS dependent_views'}
            WITH {carry}doomed, doomed_uuids, dependent_views,
                 [v IN dependent_views
                  WHERE coalesce(v.view_current, v.qs_current, true)
                    AND NOT coalesce(v.retired, false)] AS current_views,
                 [v IN dependent_views
                  | coalesce(v.namespace, v.group_id, 'default')] AS dependent_namespaces"""


def doomed_members_select_cypher(engine_native: bool) -> str:
    """Read-only: identity rows of the namespace delete's doomed set plus the namespaces it resets."""
    return (
        doomed_selection_cypher(engine_native, "")
        + member_rows_cypher("doomed", "doomed", dialect=FALKOR if engine_native else NEO4J)
        + "\n            "
        + reset_namespaces_cypher("dependent_namespaces", "[$namespace_key] + dependent_namespaces")
        + "\n            RETURN member_rows, reset_namespaces AS namespaces"
    )


#: Top-level merge_audit keys that describe the survivor, never the absorbed entity.
_SURVIVOR_AUDIT_KEYS = frozenset({
    "survivor_episodes_before", "survivor_retention_sources_before",
})


class _MergeAuditPlan(NamedTuple):
    """What one survivor's merge_audit becomes, and which absorbed ids it reports."""

    entries: list[str]
    tombstoned: int
    unparseable: int
    report_ids: list[str]
    #: ``merged_from`` ids of a target survivor that no entry of its own explains.
    unproven_ids: list[str]


class _SurvivorScrub(NamedTuple):
    """What one survivor's pre-erase scrub wrote and reported."""

    tombstoned: int
    unscrubbed: int
    report_ids: list[str]


def _merge_audit_leaves(node: Any) -> Iterator[str]:
    """Every JSON string leaf (and object key) inside a parsed merge_audit value."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield str(key)
            yield from _merge_audit_leaves(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _merge_audit_leaves(value)


def _classify_merge_entry(
    entry: str, needle_set: set[str], *, survivor_is_target: bool
) -> tuple[str, object]:
    """``(kind, parsed)`` for one entry: ``'tombstoned'``, ``'unparseable'``, ``'match'`` or ``'keep'``.

    An already-tombstoned entry (a parsed dict with ``erased`` true) is recognised before any
    needle matching, so it is never counted, reported or rewritten again. Every entry of a
    survivor that is itself a target is a ``'match'``. Otherwise an entry matches only when one
    of its parsed JSON string leaves EQUALS a needle; only an entry that mentions a needle but is
    not JSON is ``'unparseable'`` (the prefilter proves mere substrings).
    """
    try:
        parsed: object = json.loads(entry)
    except (TypeError, ValueError):
        mentions = any(needle in entry for needle in needle_set)
        return ("unparseable" if mentions or survivor_is_target else "keep"), None
    if isinstance(parsed, dict) and parsed.get("erased") is True:
        return "tombstoned", parsed
    if survivor_is_target or any(leaf in needle_set for leaf in _merge_audit_leaves(parsed)):
        return "match", parsed
    return "keep", parsed


def _entry_hits_outside_survivor_keys(parsed: object, needle_set: set[str]) -> bool:
    """True when a needle leaf lies outside the two top-level keys that describe the survivor."""
    if not isinstance(parsed, dict):
        return any(leaf in needle_set for leaf in _merge_audit_leaves(parsed))
    return any(
        key not in _SURVIVOR_AUDIT_KEYS
        and any(leaf in needle_set for leaf in _merge_audit_leaves(value))
        for key, value in parsed.items()
    )


def _absorbed_uuid_of(parsed: object) -> str | None:
    """The ``absorbed_uuid`` a parsed entry carries, if it is a dict that names one."""
    if not isinstance(parsed, dict):
        return None
    absorbed = parsed.get("absorbed_uuid")
    return str(absorbed) if absorbed else None


def _entry_report_uuid(kind: str, parsed: object, needle_set: set[str]) -> str | None:
    """The absorbed uuid one entry reports: a match whose hit is not only about the survivor."""
    if kind != "match":
        return None
    absorbed = _absorbed_uuid_of(parsed)
    if not absorbed or not _entry_hits_outside_survivor_keys(parsed, needle_set):
        return None
    return absorbed


def _target_lineage(
    parsed_entries: Sequence[object], merged_from: Sequence[str], survivor_uuid: str
) -> tuple[list[str], list[str]]:
    """``(owned, unproven)`` absorbed ids of a survivor that is itself being erased.

    A merge copies the absorbed node's whole lineage onto the survivor, but an unmerge removes
    only that one id. After B -> A -> S and an unmerge of A, S still lists B although B belongs
    to live A. So an id is owned only when its recorded absorbers lead to the survivor, or to an
    id the survivor still lists. An id in ``merged_from`` with no entry at all is unproven.
    """
    absorbers: dict[str, set[str]] = {}
    for parsed in parsed_entries:
        absorbed = _absorbed_uuid_of(parsed)
        if absorbed and isinstance(parsed, dict):
            absorbers.setdefault(absorbed, set()).add(
                str(parsed.get("survivor_uuid") or survivor_uuid)
            )
    listed = set(merged_from)
    owned: list[str] = []
    unproven: list[str] = []
    for start in dict.fromkeys([*merged_from, *absorbers]):
        if start not in absorbers:
            unproven.append(start)
            continue
        seen: set[str] = set()
        pending = [start]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if current == survivor_uuid or (current in listed and current not in absorbers):
                owned.append(start)
                break
            pending.extend(absorbers.get(current, ()))
    return owned, unproven


def _tombstone_merge_entry(parsed: object, survivor_uuid: str) -> str:
    """The tombstone JSON that replaces one matched entry."""
    fields = parsed if isinstance(parsed, dict) else {}
    return json.dumps({
        "erased": True,
        "absorbed_uuid": fields.get("absorbed_uuid"),
        "survivor_uuid": fields.get("survivor_uuid") or survivor_uuid,
        "reason": "source_erased",
    })


def _plan_merge_audit_row(
    entries: Sequence[str],
    merged_from: Sequence[str],
    survivor_uuid: str,
    needle_set: set[str],
    *,
    survivor_is_target: bool,
) -> _MergeAuditPlan:
    """Decide, without writing, one survivor's new merge_audit and the ids it reports."""
    # A target's own uuid is in every one of its entries, so it proves nothing about their content.
    content_needles = needle_set - {survivor_uuid}
    content_ids: list[str] = []
    parsed_entries: list[object] = []
    new_entries: list[str] = []
    tombstoned = 0
    unparseable = 0
    for entry in entries:
        kind, parsed = _classify_merge_entry(
            entry, needle_set, survivor_is_target=survivor_is_target
        )
        unparseable += int(kind == "unparseable")
        parsed_entries.append(parsed)
        report = _entry_report_uuid(kind, parsed, content_needles)
        if report:
            content_ids.append(report)
        if kind == "match":
            new_entries.append(_tombstone_merge_entry(parsed, survivor_uuid))
            tombstoned += 1
        else:
            new_entries.append(entry)
    owned: list[str] = []
    unproven: list[str] = []
    if survivor_is_target:
        owned, unproven = _target_lineage(parsed_entries, merged_from, survivor_uuid)
    return _MergeAuditPlan(
        new_entries, tombstoned, unparseable,
        list(dict.fromkeys([*owned, *content_ids])), unproven,
    )


class NamespaceEraseMixin(MemoryQueryBase):
    """Merge-audit scrub and whole-namespace erasure."""

    def delete_memory(self, node_uuid: str) -> bool:
        """Compatibility seam that cannot bypass View invalidation or repair journalling."""
        result = self.delete_memory_with_scalar_cascade(
            node_uuid, operation_id=uuid4().hex
        )
        return bool(result["touched"])

    def scrub_merge_audit_for_episodes(
        self,
        erased_uuids: Sequence[str],
        deleted_entity_uuids: Sequence[str] = (),
        *,
        namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, Any]:
        """Tombstone merge_audit entries that copied erased content; such merges become irreversible.

        Survivors are matched inside ``namespace`` only (``None`` is the legacy unscoped
        behaviour). Needles must be canonical uuids; an entry is tombstoned only when one of its
        parsed JSON string leaves EQUALS a needle. An entry that mentions a needle but cannot be
        parsed is left in place and counted in ``merge_audits_unscrubbed``.
        """
        needles = canonical_uuid_needles([*erased_uuids, *deleted_entity_uuids])
        result: dict[str, Any] = {
            "merge_audits_tombstoned": 0,
            "merge_absorbed_uuids": [],
            "merge_audits_unscrubbed": 0,
        }
        if not needles:
            return result
        needle_set = set(needles)

        def _write_scrub(stmt: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            """One compare-and-set write, guarded by ``run_checked`` when an attempt is present."""
            if attempt is None:
                return self.neo4j.execute(stmt, params=params)
            return run_checked(
                self.neo4j, attempt, lambda store: store.execute(stmt, params=params)
            )

        def _classify(entry: str) -> str:
            """'tombstoned', 'keep' (no needle), 'match' (exact leaf hit) or 'unparseable'."""
            return _classify_merge_entry(entry, needle_set, survivor_is_target=False)[0]

        # CONTAINS is only a candidate prefilter over validated uuids; the exact decision is made
        # per parsed entry in Python.
        rows = self.neo4j.execute(
            f"""
            MATCH (s:Entity)
            WHERE {tenant_scope_cypher("s")}
              AND any(entry IN coalesce(s.merge_audit, [])
                      WHERE any(u IN $all WHERE entry CONTAINS u))
            RETURN s.uuid AS uuid, s.merge_audit AS merge_audit
            """,
            params={"all": needles, **tenant_scope_params(namespace)},
        )
        absorbed: list[str] = []
        for row in rows or []:
            suuid = row.get("uuid")
            if not suuid:
                continue
            row_unparseable = 0
            for cas_round in range(2):
                old = [str(e) for e in (row.get("merge_audit") or [])]
                new: list[str] = []
                tombstoned = 0
                unparseable = 0
                found: list[str] = []
                for entry in old:
                    kind = _classify(entry)
                    if kind == "unparseable":
                        unparseable += 1
                    if kind != "match":
                        new.append(entry)
                        continue
                    try:
                        parsed = json.loads(entry)
                    except (TypeError, ValueError):
                        parsed = None
                    parsed = parsed if isinstance(parsed, dict) else {}
                    absorbed_uuid = parsed.get("absorbed_uuid")
                    if absorbed_uuid:
                        found.append(str(absorbed_uuid))
                    new.append(_tombstone_merge_entry(parsed, suuid))
                    tombstoned += 1
                row_unparseable = unparseable
                if not tombstoned:
                    break
                written = _write_scrub(
                    """
                    MATCH (s:Entity {uuid: $uuid})
                    WHERE s.merge_audit = $old
                    SET s.merge_audit = $new, s.merge_irreversible = true
                    """ + receipt_clause("$absorbed", "[]") + """
                    RETURN count(s) AS updated
                    """,
                    {"uuid": suuid, "old": old, "new": new, "node_uuid": suuid,
                            "receipt_op": receipt_op, "absorbed": found},
                )
                if written and int(written[0].get("updated", 0) or 0) > 0:
                    result["merge_audits_tombstoned"] += tombstoned
                    absorbed.extend(found)
                    break
                if cas_round == 0:
                    # merge_audit changed under us: re-read once and retry.
                    again = self.neo4j.execute(
                        "MATCH (s:Entity {uuid: $uuid}) RETURN s.merge_audit AS merge_audit",
                        params={"uuid": suuid},
                    )
                    row = {"uuid": suuid, "merge_audit": (again[0].get("merge_audit") if again else [])}
                else:
                    logger.warning(
                        "merge_audit scrub lost a compare-and-set twice for %s; entry left in place",
                        suuid,
                    )
                    result["merge_audits_unscrubbed"] += 1
            result["merge_audits_unscrubbed"] += row_unparseable
        result["merge_absorbed_uuids"] = list(dict.fromkeys(absorbed))
        return result

    def scrub_merge_audit_before_erase(
        self,
        target_uuids: Sequence[str],
        *,
        namespace: str | None = None,
        receipt_op: str | None = None,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, Any]:
        """Tombstone merge lineage and report what it names BEFORE the delete cascade strips it.

        A survivor that is itself a target has every entry tombstoned and reports every absorbed
        id its lineage still owns (see ``_target_lineage``); an id no entry explains is kept, and
        counted as unscrubbed, when another live entity lists it too. Any other survivor is
        scrubbed and
        reported as ``scrub_merge_audit_for_episodes`` does, except that an ``absorbed_uuid`` whose
        hits only describe the survivor (its ``survivor_episodes_before`` or
        ``survivor_retention_sources_before``) is not reported. Entries already tombstoned are kept
        unchanged. Ids that are still a live ``:Entity`` are dropped before anything is written to
        the receipt or returned.
        """
        needles = canonical_uuid_needles(target_uuids)
        result: dict[str, Any] = {
            "merge_audits_tombstoned": 0,
            "merge_absorbed_uuids": [],
            "merge_audits_unscrubbed": 0,
        }
        if not needles:
            return result
        needle_set = set(needles)
        rows = self.neo4j.execute(
            f"""
            MATCH (s:Entity)
            WHERE {tenant_scope_cypher("s")}
              AND (s.uuid IN $all
                   OR any(entry IN coalesce(s.merge_audit, [])
                          WHERE any(u IN $all WHERE entry CONTAINS u)))
            RETURN s.uuid AS uuid, s.merge_audit AS merge_audit,
                   coalesce(s.merged_from, []) AS merged_from
            """,
            params={"all": needles, **tenant_scope_params(namespace)},
        )
        absorbed: list[str] = []
        for row in rows or []:
            suuid = row.get("uuid")
            if not suuid:
                continue
            outcome = self._scrub_merge_audit_survivor(
                str(suuid), row, needle_set, receipt_op=receipt_op, attempt=attempt
            )
            result["merge_audits_tombstoned"] += outcome.tombstoned
            result["merge_audits_unscrubbed"] += outcome.unscrubbed
            absorbed.extend(outcome.report_ids)
        result["merge_absorbed_uuids"] = list(dict.fromkeys(absorbed))
        return result

    def _scrub_merge_audit_survivor(
        self,
        suuid: str,
        row: dict[str, Any],
        needle_set: set[str],
        *,
        receipt_op: str | None,
        attempt: ErasureAttempt | None,
    ) -> _SurvivorScrub:
        """Plan, filter and write one survivor's merge_audit, retrying a lost compare-and-set once."""
        state = row
        carried: list[str] = []
        for cas_round in range(2):
            old, plan = self._plan_survivor_row(state, suuid, needle_set)
            claimed = self._ids_listed_by_other_entities(plan.unproven_ids, needle_set)
            unscrubbed = plan.unparseable + len(claimed)
            unclaimed = [uuid for uuid in plan.unproven_ids if uuid not in claimed]
            report_ids = self._drop_live_entity_ids([*unclaimed, *plan.report_ids, *carried])
            if not plan.tombstoned:
                return self._report_merge_scrub_without_tombstone(
                    suuid, unscrubbed, report_ids, receipt_op, attempt
                )
            if self._compare_and_set_merge_audit(
                suuid, old, plan, report_ids, receipt_op, attempt
            ):
                return _SurvivorScrub(plan.tombstoned, unscrubbed, report_ids)
            if cas_round == 0:
                state = self._reread_merge_row(suuid)
                # The survivor was deleted or stripped meanwhile: only the first read has its ids.
                carried = [] if state.get("merge_audit") else report_ids
                continue
            logger.warning(
                "merge_audit pre-erase scrub lost a compare-and-set twice for %s; "
                "entry left in place",
                suuid,
            )
            # The cascade is about to strip the entry, so its ids must still be recorded.
            return self._report_merge_scrub_without_tombstone(
                suuid, unscrubbed + 1, report_ids, receipt_op, attempt
            )
        return _SurvivorScrub(0, 0, [])  # pragma: no cover - both rounds return above

    def _plan_survivor_row(
        self, state: dict[str, Any], suuid: str, needle_set: set[str]
    ) -> tuple[list[str], _MergeAuditPlan]:
        """The old entry list and the plan for one survivor state as read."""
        old = [str(entry) for entry in (state.get("merge_audit") or [])]
        plan = _plan_merge_audit_row(
            old,
            [str(uuid) for uuid in (state.get("merged_from") or [])],
            suuid,
            needle_set,
            survivor_is_target=suuid in needle_set,
        )
        return old, plan

    def _report_merge_scrub_without_tombstone(
        self,
        suuid: str,
        unparseable: int,
        report_ids: list[str],
        receipt_op: str | None,
        attempt: ErasureAttempt | None,
    ) -> _SurvivorScrub:
        """Write the receipt alone when ids are reported but no entry needed tombstoning."""
        if report_ids and receipt_op is not None:
            self._merge_audit_write(
                "MATCH (s:Entity {uuid: $uuid})"
                + receipt_clause("$absorbed", "[]")
                + "\nRETURN count(s) AS updated\n",
                {
                    "uuid": suuid,
                    "node_uuid": suuid,
                    "receipt_op": receipt_op,
                    "absorbed": report_ids,
                },
                attempt,
            )
        return _SurvivorScrub(0, unparseable, report_ids)

    def _compare_and_set_merge_audit(
        self,
        suuid: str,
        old: list[str],
        plan: _MergeAuditPlan,
        report_ids: list[str],
        receipt_op: str | None,
        attempt: ErasureAttempt | None,
    ) -> bool:
        """Rewrite one survivor's merge_audit only while it still equals *old*; True if applied."""
        written = self._merge_audit_write(
            """
            MATCH (s:Entity {uuid: $uuid})
            WHERE s.merge_audit = $old
            SET s.merge_audit = $new, s.merge_irreversible = true
            """ + receipt_clause("$absorbed", "[]") + """
            RETURN count(s) AS updated
            """,
            {
                "uuid": suuid,
                "old": old,
                "new": plan.entries,
                "node_uuid": suuid,
                "receipt_op": receipt_op,
                "absorbed": report_ids,
            },
            attempt,
        )
        return bool(written) and int(written[0].get("updated", 0) or 0) > 0

    def _merge_audit_write(
        self, statement: str, params: dict[str, Any], attempt: ErasureAttempt | None
    ) -> Sequence[dict[str, Any]]:
        """One merge-audit scrub write, guarded by ``run_checked`` when an attempt is present."""
        if attempt is None:
            return self.neo4j.execute(statement, params=params)
        return run_checked(
            self.neo4j, attempt, lambda store: store.execute(statement, params=params)
        )

    def _reread_merge_row(self, suuid: str) -> dict[str, Any]:
        """Re-read one survivor's merge_audit and merged_from after a lost compare-and-set."""
        again = self.neo4j.execute(
            """
            MATCH (s:Entity {uuid: $uuid})
            RETURN s.merge_audit AS merge_audit, coalesce(s.merged_from, []) AS merged_from
            """,
            params={"uuid": suuid},
        )
        return dict(again[0]) if again else {}

    def _ids_listed_by_other_entities(
        self, ids: Sequence[str], targets: set[str]
    ) -> set[str]:
        """The *ids* that a live ``:Entity`` outside *targets* lists in its ``merged_from``."""
        if not ids:
            return set()
        rows = self.neo4j.execute(
            """
            MATCH (holder:Entity)
            WHERE any(x IN coalesce(holder.merged_from, []) WHERE x IN $ids)
              AND NOT (holder.uuid IN $targets)
            RETURN holder.merged_from AS merged_from
            """,
            params={"ids": list(ids), "targets": sorted(targets)},
        )
        listed = {str(uuid) for row in (rows or []) for uuid in (row.get("merged_from") or [])}
        return listed & set(ids)

    def _drop_live_entity_ids(self, ids: Sequence[str]) -> list[str]:
        """Drop the ids that are still a live ``:Entity`` (any namespace); one read, no write."""
        wanted = list(dict.fromkeys(str(value) for value in ids))
        if not wanted:
            return []
        rows = self.neo4j.execute(
            """
            MATCH (e:Entity)
            WHERE e.uuid IN $ids
            RETURN e.uuid AS uuid
            """,
            params={"ids": wanted},
        )
        live = {str(row.get("uuid")) for row in (rows or []) if row.get("uuid")}
        return [uuid for uuid in wanted if uuid not in live]

    def delete_namespace_with_scalar_cascade(
        self,
        group_id: str,
        namespace: str,
        *,
        operation_id: str,
        attempt: ErasureAttempt | None = None,
    ) -> dict[str, Any]:
        """Atomically delete a graph partition plus its namespace-keyed scalar and event logs (G15/G20).

        In addition to the ``group_id`` partition (which already covers the namespace-keyed
        :EventConsolidationWatermark cursor) and the scalar/episode namespace rows, deletes the
        durable event log: every :TypedEventAssertion in the namespace and every
        :TypedEventAssertionHead that HAS_VERSION to an event assertion in the namespace AND to no
        event assertion outside it. A shared head (still HAS_VERSION to a surviving assertion in
        another namespace) is PRESERVED; its deleted CURRENT is repaired by a later idempotent
        write, and event recall reads durable assertions, so a shared head may temporarily carry no
        CURRENT without data loss. Scalar repair receipts and return shape are unchanged.

        :TurnEvidence is deleted HERE, inside this query, rather than by a follow-up call. It holds
        raw user prompts plus ``cwd`` and ``transcript_path``, and it used to be omitted from this
        clause entirely -- so two of the three deletion paths left it behind. The one path that did
        purge it did so as a separate, unjournaled step AFTER this saga had already committed, which
        meant a crash in that window left raw prompts behind with no unresolved erasure row capable
        of resuming them. Folding the label into this MATCH makes its removal atomic with the rest
        of the partition, which is the only way that durability argument holds."""
        namespace_key = normalize_namespace(namespace)
        native = self._dialect.native
        view_has_events = (
            "size([(v)-[:EVENT_HISTORY_ENTRY]->(entry:TypedEventAssertion) | entry]) > 0"
            if native else """EXISTS {
                             MATCH (v)-[:EVENT_HISTORY_ENTRY]->(:TypedEventAssertion)
                         }"""
        )
        surviving_scalar_source = (
            "any(source IN [(v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(source:TypedAssertion) | source] "
            "WHERE NOT source IN doomed)"
            if native else """EXISTS {
                             MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]
                                   ->(source:TypedAssertion)
                             WHERE NOT source IN doomed
                         }"""
        )
        surviving_event_source = (
            "any(source IN [(v)-[:EVENT_HISTORY_ENTRY]->(source:TypedEventAssertion) | source] "
            "WHERE NOT source IN doomed)"
            if native else """EXISTS {
                             MATCH (v)-[:EVENT_HISTORY_ENTRY]->(source:TypedEventAssertion)
                             WHERE NOT source IN doomed
                         }"""
        )
        # Own CALL block on FalkorDB: see doomed_selection_cypher (no list as a grouping key).
        view_repairs_open = (
            """CALL {
                WITH doomed, current_views
                UNWIND CASE WHEN size(current_views)=0 THEN [null] ELSE current_views END AS v
                RETURN"""
            if native else """WITH f, repairs, doomed, doomed_uuids, dependent_views, current_views,
                 dependent_namespaces,"""
        )
        members = attempt is not None and attempt.members is not None
        scalar_kind = scalar_view_kind_predicate("repair.view.view_kind")
        scalar_repair_foreach = f"""FOREACH (repair IN repairs |
                MERGE (rr:ScalarProjectionRepair {{
                    repair_key: {self._scalar_repair_key_expression('NAMESPACE_DELETE')}
                }})
                ON CREATE SET rr.operation_id = $operation_id,
                              rr.operation_kind = 'NAMESPACE_DELETE',
                              rr.namespace = repair.namespace,
                              rr.subject_uuid = repair.subject_uuid,
                              rr.status = 'pending', rr.started_at = {self._erasure_clock_expression}
            )"""
        # With a member list the gate comes before the first write other than the fence bump, so
        # the repair rows are merged after it (the doomed set does not match repair rows).
        members_gate = (
            gate_cypher(
                "doomed", "doomed", "f, dependent_namespaces",
                "[f.namespace_key] + dependent_namespaces",
                "f, repairs, doomed, doomed_uuids, dependent_views, current_views, dependent_namespaces",
                dialect=self._dialect,
            )
            + "\n            " + scalar_repair_foreach
        ) if members else ""
        # Read-marker keys: FalkorDB's "+" is unsafe at 512 bytes, so the dialect joins the text.
        scalar_marker_key = self._dialect.join_text(["'scalar:'", "k"])
        event_marker_key = self._dialect.join_text(["'event:'", "k"])
        # legacy event-history data cleanup, kept after the lane was archived so erasure stays complete
        def statement(predicate: str) -> str:
            return (
            f"""
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._erasure_clock_expression}
            SET f.lock_nonce = $operation_id,
                f.locked_at = {self._erasure_clock_expression},
                f.generation = coalesce(f.generation, 0) + 1,
                f.last_reset_operation_id = $operation_id,
                f.last_reset_at = {self._erasure_clock_expression}
            WITH f
            OPTIONAL MATCH (a:TypedAssertion)
            WHERE {silo_key_cypher('a')} = $namespace_key
            WITH f, collect(DISTINCT CASE WHEN a IS NULL OR a.subject_uuid IS NULL THEN null ELSE {{
                     subject_uuid: a.subject_uuid,
                     namespace: a.namespace
                 }} END) AS repairs
            {'' if members else scalar_repair_foreach}
            WITH f, repairs
            {doomed_selection_cypher(native, predicate=predicate)}{members_gate}
            FOREACH (v IN dependent_views |
                SET v.episode_uuids = [eid IN coalesce(v.episode_uuids, [])
                                       WHERE NOT eid IN doomed_uuids],
                    v.supporting_event_count = size([eid IN coalesce(v.episode_uuids, [])
                                                     WHERE NOT eid IN doomed_uuids])
            )
            FOREACH (v IN [candidate IN dependent_views
                           WHERE candidate.turn_evidence_uuid IN doomed_uuids] |
                REMOVE v.turn_evidence_uuid
            )
            FOREACH (v IN current_views |
                SET v.view_current = false,
                    v.qs_current = false,
                    v.retired = true,
                    v.retired_reason = 'contributing_namespace_erased',
                    v.expired_at = {self._erasure_clock_expression},
                    v.last_accessed = {self._erasure_clock_expression}
                REMOVE v.ss_view_key_current
            )
            {'WITH f, repairs, doomed, doomed_uuids, dependent_views, current_views, dependent_namespaces' if native else ''}
            {view_repairs_open}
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
                 }} {'END) AS view_repairs }' if native else '] AS view_repairs'}
            FOREACH (repair IN view_repairs |
                MERGE (rr:ViewProjectionRepair {{
                    repair_key: $operation_id + '\u001f' + repair.view.uuid
                }})
                ON CREATE SET rr.operation_id = $operation_id,
                              rr.operation_kind = 'NAMESPACE_ERASURE',
                              rr.view_uuid = repair.view.uuid,
                              rr.view_key = CASE WHEN {scalar_kind}
                                  THEN coalesce(repair.view.view_key, repair.view.qs_key)
                                  ELSE null END,
                              rr.view_kind = repair.view.view_kind,
                              rr.namespace = coalesce(
                                  repair.view.namespace, repair.view.group_id, 'default'),
                              rr.namespace_key = f.namespace_key,
                              rr.fence_generation = f.generation,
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
            WITH f, repairs, doomed, dependent_views, current_views,
                 dependent_namespaces,
                 [k IN [x IN doomed |
                        CASE WHEN x:TurnEvidence THEN x.turn_id
                             WHEN x:Episodic THEN x.uuid ELSE null END]
                  WHERE k IS NOT NULL] AS marker_ids,
                 [u IN [x IN doomed | CASE WHEN x:Entity THEN x.uuid ELSE null END]
                  WHERE u IS NOT NULL] AS memory_uuids
            CALL {{
                WITH f, dependent_namespaces
                WITH f.namespace_key AS own_namespace,
                     [f.namespace_key] + dependent_namespaces AS namespaces
                UNWIND namespaces AS ns
                OPTIONAL MATCH (w)
                WHERE (w:ConsolidationWatermark OR w:ScalarConsolidationWatermark
                       OR w:EventConsolidationWatermark OR w:CountingConsolidationWatermark)
                  AND (coalesce(w.group_id, w.namespace, '') = ns
                       OR (ns = 'default'
                           AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null', '::nul::null']))
                {reset_watermarks_cypher(own="own_namespace")}
                RETURN size([w IN watermarks WHERE w IS NOT NULL]) AS watermarks_reset
            }}
            {drop_erased_owed_subjects_calls("memory_uuids", imports="memory_uuids")}
            CALL {{
                WITH marker_ids
                WITH CASE WHEN size(marker_ids) = 0 THEN ['']
                          ELSE [k IN marker_ids | {scalar_marker_key}]
                               + [k IN marker_ids | {event_marker_key}]
                     END AS marker_keys
                OPTIONAL MATCH (rm:TypedReadMarker)
                WHERE rm.marker_key IN marker_keys
                WITH collect(DISTINCT rm) AS read_markers
                FOREACH (m IN read_markers | DETACH DELETE m)
                RETURN size([m IN read_markers WHERE m IS NOT NULL]) AS read_markers_reset
            }}
            // Check notes from before notes carried a namespace: only their memory says whose they are.
            CALL {{
                WITH memory_uuids
                OPTIONAL MATCH (v:StaleAnchorVerification)
                WHERE v.memory_uuid IN memory_uuids
                RETURN collect(DISTINCT v) AS memory_notes
            }}
            FOREACH (v IN [v IN memory_notes WHERE NOT v IN doomed] | DETACH DELETE v)
            FOREACH (n IN doomed | DETACH DELETE n)
            RETURN size(doomed) AS deleted, repairs,
                   size(current_views) AS dependent_views_retired,
                   size(dependent_views) AS dependent_views_scrubbed,
                   size(current_views) AS view_repairs_created,
                   watermarks_reset
            """
        )
        params = {
            "group_id": group_id,
            "namespace": namespace,
            "namespace_key": namespace_key,
            "operation_id": operation_id,
        }
        if attempt is not None and attempt.members is not None:
            rows = self._delete_namespace_with_members(
                statement(_NAMESPACE_ERASE_PREDICATE_NATIVE if native else NAMESPACE_ERASE_PREDICATE),
                params, attempt, doomed_members_select_cypher(native)
            )
        else:
            # ``namespace_key`` is bound at the call too: test_namespace_erase_predicate_callers
            # reads this call segment (it needs the predicate name and the key together).
            rows = self._execute_erasure(
                statement(_NAMESPACE_ERASE_PREDICATE_NATIVE if native else NAMESPACE_ERASE_PREDICATE),
                params={**params, "namespace_key": namespace_key},
                attempt=attempt,
                require_listed=True,
            )
        row = dict(rows[0]) if rows else {}
        return {
            "deleted": int(row.get("deleted", 0) or 0),
            "dependent_views_retired": int(row.get("dependent_views_retired", 0) or 0),
            "dependent_views_scrubbed": int(row.get("dependent_views_scrubbed", 0) or 0),
            "view_repairs_created": int(row.get("view_repairs_created", 0) or 0),
            "watermarks_reset": int(row.get("watermarks_reset", 0) or 0),
            "repairs": [dict(r) for r in (row.get("repairs") or [])],
        }

    def _delete_namespace_with_members(
        self,
        query: str,
        params: dict[str, Any],
        attempt: ErasureAttempt,
        select_query: str,
    ) -> list[dict[str, Any]]:
        """Select, check against the member list, then delete under the gate (ADR 0028 decision 6).

        Inside ``run_checked``'s work: read the identities of the doomed set, refuse unless every
        one is listed, then run the delete with ``$expected_identities`` and ``$expected_namespaces``.
        The statement's own gate (``gate_cypher``) writes nothing when the doomed set differs, and
        the round restarts (``run_checked_members``, at most 3 rounds).
        """
        native = self._dialect.native
        run_params = dict(params)
        if native:
            run_params.update(self._dialect.now_params("erasure_now"))
        select_params = {k: params[k] for k in ("group_id", "namespace", "namespace_key")}

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            rows, namespaces = split_member_rows(tx.execute(select_query, params=select_params))
            check_rows(attempt.members, rows, namespaces, attempt.op_id)
            out = tx.execute(query, params={**run_params, **expected_params(rows, namespaces)})
            if not out:
                raise MembersGateClosed()
            return out

        return run_checked_members(
            self.neo4j, attempt, work,
            extra_keys=[str(params["namespace_key"])] if native else (),
            require_listed=True,
        )
