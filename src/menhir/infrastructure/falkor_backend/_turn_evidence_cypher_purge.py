"""Namespace purge cypher builder.

Part of menhir.infrastructure.falkor_backend._turn_evidence_cypher; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4
from menhir.domain.namespace import normalize_namespace, tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt, run_checked
from menhir.infrastructure.erasure_fence_attempts import FenceStore
from menhir.infrastructure.falkor_backend.clock import falkor_now
from menhir.infrastructure.namespace_erase_members import (
    REPAIR_LABELS,
    ErasureMembersChangedError,
    NamespaceMembers,
    build_members,
    check_rows,
    identity_cypher,
)
from menhir.infrastructure.owed_counts_carry import reset_watermarks_cypher
from menhir.infrastructure.view_erase_blank import (
    blank_view_text,
    scalar_view_kind_predicate,
)

# Selections shared by the purge's deletes and the member listing: the delete appends
# ``DETACH DELETE ...``, the listing appends a ``RETURN``. Same predicate text, one definition.
_SCALAR_HEAD_SELECT = """
            MATCH (h:TypedAssertionHead)-[:HAS_VERSION]->(a:TypedAssertion)
            WHERE id(a) IN $aids
            OPTIONAL MATCH (h)-[:HAS_VERSION]->(outside:TypedAssertion)
            WHERE NOT (id(outside) IN $aids)
            WITH h, count(outside) AS outside_cnt
            WHERE outside_cnt = 0
            """
_EVENT_HEAD_SELECT = """
            MATCH (h:TypedEventAssertionHead)-[:HAS_VERSION]->(e:TypedEventAssertion)
            WHERE id(e) IN $eids
            OPTIONAL MATCH (h)-[:HAS_VERSION]->(outside:TypedEventAssertion)
            WHERE NOT (id(outside) IN $eids)
            WITH h, count(outside) AS outside_cnt
            WHERE outside_cnt = 0
            """
_STALE_REPAIR_LABELS = ("ScalarProjectionRepair", "ViewProjectionRepair", "AssertionRebind")


def _stale_repair_select() -> str:
    """Stale repairs and rebinds of the purge (needs ``$operation_id``, ``$scalar_assertion_ids``)."""
    return f"""
        MATCH (stale_repair)
        WHERE ((stale_repair:ScalarProjectionRepair OR stale_repair:ViewProjectionRepair)
               AND {tenant_scope_cypher("stale_repair")}
               AND coalesce(stale_repair.operation_id, '') <> $operation_id)
           OR (stale_repair:AssertionRebind
               AND stale_repair.assertion_id IN $scalar_assertion_ids)
        """


def _select_ids(repo: FenceStore, select: str, params: dict[str, Any]) -> list[int]:
    rows = repo.execute(select + "RETURN DISTINCT id(h) AS id", params=params)
    return [int(r["id"]) for r in rows]


def _probe_identities(repo: FenceStore, label: str, ids: list[int]) -> list[dict[str, Any]]:
    """Identity, uuid and (repairs) operation id of the nodes with these ids and this label."""
    if not ids:
        return []
    op = "n.operation_id" if label in REPAIR_LABELS else "null"
    return list(
        repo.execute(
            f"""
            MATCH (n:{label}) WHERE id(n) IN $ids
            RETURN id(n) AS id, {identity_cypher('n', dialect=FALKOR)} AS identity, n.uuid AS uuid,
                   {op} AS op
            """,
            params={"ids": ids},
        )
    )


#: An operation id no node carries, for listings made outside any purge.
_NO_OPERATION = "\u001eno-operation"


def _select_purge_members(
    repo: FenceStore,
    namespace: str,
    operation_id: str,
    scope_params: dict[str, Any],
    core: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Everything the purge would delete, as ``{label: [identity rows with id]}``; reads only.

    Returns ``(by_label, namespaces_to_reset)``. The turn / assertion / event / view selections are
    the purge body's own (``_select_core``, passed in as ``core``); heads and stale repairs use the
    shared constants above.
    """
    by_label: dict[str, list[dict[str, Any]]] = {
        "TurnEvidence": _probe_identities(repo, "TurnEvidence", core["doomed_tids"]),
        "TypedAssertion": _probe_identities(repo, "TypedAssertion", core["scalar_aids"]),
        "TypedEventAssertion": _probe_identities(repo, "TypedEventAssertion", core["event_aids"]),
    }
    head_params = {"aids": core["scalar_aids"]}
    by_label["TypedAssertionHead"] = _probe_identities(
        repo,
        "TypedAssertionHead",
        _select_ids(repo, _SCALAR_HEAD_SELECT, head_params) if core["scalar_aids"] else [],
    )
    by_label["TypedEventAssertionHead"] = _probe_identities(
        repo,
        "TypedEventAssertionHead",
        _select_ids(repo, _EVENT_HEAD_SELECT, {"eids": core["event_aids"]}) if core["event_aids"] else [],
    )
    stale = repo.execute(
        _stale_repair_select() + "RETURN DISTINCT id(stale_repair) AS id",
        params={
            "operation_id": operation_id,
            "scalar_assertion_ids": core["scalar_assertion_ids"],
            **scope_params,
        },
    )
    stale_ids = [int(r["id"]) for r in stale]
    for label in _STALE_REPAIR_LABELS:
        by_label[label] = _probe_identities(repo, label, stale_ids)
    namespaces = {normalize_namespace(namespace)} | {str(v["ns"]) for v in core["view_rows"]}
    return by_label, sorted(namespaces)


def _check_selected(
    repo: FenceStore,
    attempt: ErasureAttempt,
    namespace: str,
    operation_id: str,
    scope_params: dict[str, Any],
    core: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """Select, then check against ``attempt.members``; raises before any write but the fence bump."""
    by_label, namespaces = _select_purge_members(repo, namespace, operation_id, scope_params, core)
    # Only a projection repair's operation id can mark a row as this erase's own (never a rebind).
    rows = [
        {"identity": r.get("identity"), "op": r.get("op") if label in REPAIR_LABELS else None}
        for label, group in by_label.items()
        for r in group
    ]
    check_rows(attempt.members, rows, namespaces, attempt.op_id)
    return by_label


def _delete_selected(repo: FenceStore, label: str, rows: list[dict[str, Any]]) -> int:
    """Delete exactly these nodes and return how many were deleted: the id must still carry the
    identity that was checked.

    The identity is projected first: FalkorDB rejects its pattern comprehension inside ``WHERE``.
    The ids are collected before the delete and counted from that list, never ``count(n)`` over a
    deleted node.

    A member list is in force whenever this runs, so fewer distinct nodes deleted than distinct ids
    passed in means a listed node changed or vanished since the check: that is a failure, not a
    smaller delete (``ErasureMembersChangedError``; the message carries counts only).
    """
    if not rows:
        return 0
    # One row per node: a repeated id would be counted twice and could hide a missing node.
    listed = {int(r["id"]): r["identity"] for r in rows}
    result = repo.execute(
        f"""
        UNWIND $rows AS r
        MATCH (n:{label})
        WHERE id(n) = r.id
        WITH n, r.identity AS expected, {identity_cypher('n', dialect=FALKOR)} AS identity
        WHERE identity = expected
        WITH collect(n) AS doomed, collect(id(n)) AS doomed_ids
        FOREACH (d IN doomed | DETACH DELETE d)
        RETURN size(doomed_ids) AS deleted
        """,
        params={"rows": [{"id": i, "identity": identity} for i, identity in listed.items()]},
    )
    deleted = int(result[0]["deleted"]) if result else 0
    expected_count = len(listed)
    if deleted < expected_count:
        raise ErasureMembersChangedError(
            f"{label}: deleted {deleted} of {expected_count} listed nodes; the set changed"
        )
    return deleted


def list_turn_purge_members(store: FenceStore, logical_namespace: str) -> NamespaceMembers:
    """The Falkor turn purge's part of the member list; reads only (no fence bump, no lock)."""
    scope_params = tenant_scope_params(logical_namespace)
    core = _select_core(store, logical_namespace, scope_params)
    by_label, namespaces = _select_purge_members(
        store, logical_namespace, _NO_OPERATION, scope_params, core
    )
    rows = [r for group in by_label.values() for r in group]
    return build_members(
        rows,
        namespaces,
        core["doomed_ids"],
        extra_namespaces=[normalize_namespace(logical_namespace)],
    )


def purge_namespace_falkor(
    repo: FenceStore, namespace: str, *, attempt: ErasureAttempt | None = None
) -> int:
    """FalkorDBLite equivalent of ``TurnEvidenceRepository.purge_namespace``."""
    namespace_key = normalize_namespace(namespace)
    if attempt is not None:
        # The guard holds the fence and runs the whole multi-statement body inside that hold, so
        # no nested ``fence_locks.hold`` is taken below (the locks are not re-entrant).
        return run_checked(
            repo,
            attempt,
            lambda store: _purge_namespace_body(store, namespace, attempt),
            extra_keys=[namespace_key],
            require_listed=True,
        )
    with repo.fence_locks.hold([namespace_key]):
        return _purge_namespace_body(repo, namespace)


def _select_core(repo: FenceStore, namespace: str, scope_params: dict[str, Any]) -> dict[str, Any]:
    """The purge's turn, assertion, event and dependent-View selections (reads only)."""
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
        OPTIONAL MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(da:TypedAssertion)
        WHERE id(da) IN $scalar_aids
        WITH v, src_cnt, count(da) AS anchor_cnt
        OPTIONAL MATCH (v)-[:EVENT_HISTORY_ENTRY]->(de:TypedEventAssertion)
        WHERE id(de) IN $event_aids
        WITH v, src_cnt, anchor_cnt, count(de) AS event_cnt
        WHERE any(eid IN coalesce(v.episode_uuids, []) WHERE eid IN $doomed_ids)
           OR v.turn_evidence_uuid IN $doomed_ids
           OR src_cnt > 0
           OR anchor_cnt > 0
           OR event_cnt > 0
        RETURN id(v) AS vid, coalesce(v.namespace, v.group_id, 'default') AS ns
        """,
        params={
            "doomed_tids": doomed_tids,
            "doomed_ids": doomed_ids,
            "scalar_aids": scalar_aids,
            "event_aids": event_aids,
        },
    )
    return {
        "doomed_tids": doomed_tids,
        "doomed_ids": doomed_ids,
        "scalar_aids": scalar_aids,
        "scalar_assertion_ids": scalar_assertion_ids,
        "event_aids": event_aids,
        "view_rows": view_rows,
    }


def _apply_view_writes(
    repo: FenceStore,
    view_rows: list[dict[str, Any]],
    doomed_ids: list[str],
    scalar_aids: list[int],
    event_aids: list[int],
    namespace_key: str,
    operation_id: str,
    fence_generation: int,
    now: str,
) -> set[str]:
    """Scrub, retire, queue the repair and blank each dependent View in ONE statement.

    FalkorDB does not roll back across statements, so every write for one View rides the same
    one; a rerun finds an already blanked View not current and leaves its receipt alone. The
    receipt inputs and the was-current/rebuildable flags are captured before any SET.
    """
    namespaces_to_reset: set[str] = set()
    scalar_kind = scalar_view_kind_predicate("v.view_kind")
    for v in view_rows:
        namespaces_to_reset.add(str(v["ns"]))
        repo.execute(
            f"""
            MATCH (v:Entity) WHERE id(v) = $vid
            WITH v,
                 coalesce(v.view_current, v.qs_current, true) AS was_current,
                 coalesce(v.retired, false) AS was_retired,
                 v.uuid AS view_uuid,
                 coalesce(v.view_key, v.qs_key) AS view_key,
                 v.view_kind AS view_kind,
                 coalesce(v.namespace, v.group_id, 'default') AS ns,
                 v.view_subtype AS view_subtype,
                 v.view_subject_uuid AS subject_uuid,
                 v.view_predicate AS predicate,
                 coalesce(v.view_domain, '') AS domain,
                 v.turn_evidence_uuid AS turn_evidence_uuid,
                 ({scalar_kind}) AS scalar_kind
            OPTIONAL MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(sa:TypedAssertion)
            WHERE NOT (id(sa) IN $scalar_aids)
            WITH v, was_current, was_retired, view_uuid, view_key, view_kind, ns, view_subtype,
                 subject_uuid, predicate, domain, turn_evidence_uuid, scalar_kind,
                 count(DISTINCT sa) AS rem_sa
            OPTIONAL MATCH (v)-[:EVENT_HISTORY_ENTRY]->(ea:TypedEventAssertion)
            WITH v, was_current, was_retired, view_uuid, view_key, view_kind, ns, view_subtype,
                 subject_uuid, predicate, domain, turn_evidence_uuid, scalar_kind,
                 rem_sa, count(DISTINCT ea) AS any_ea,
                 count(DISTINCT CASE WHEN NOT (id(ea) IN $event_aids) THEN ea ELSE null END)
                     AS rem_ea
            WITH v, was_current, was_retired, view_uuid, view_key, view_kind, ns, view_subtype,
                 subject_uuid, predicate, domain, turn_evidence_uuid, scalar_kind,
                 CASE
                     WHEN scalar_kind THEN 'typed_scalar_assertions'
                     WHEN view_kind = 'timeline' AND any_ea > 0
                     THEN 'typed_event_assertions'
                     ELSE 'none'
                 END AS source_family,
                 CASE
                     WHEN scalar_kind THEN rem_sa > 0
                     WHEN view_kind = 'timeline' AND any_ea > 0 THEN rem_ea > 0
                     ELSE false
                 END AS reconstructible,
                 [eid IN coalesce(v.episode_uuids, []) WHERE NOT eid IN $doomed_ids]
                     AS remaining_eps
            SET v.episode_uuids = remaining_eps,
                v.supporting_event_count = size(remaining_eps)
            FOREACH (_ IN CASE WHEN turn_evidence_uuid IN $doomed_ids THEN [1] ELSE [] END |
                REMOVE v.turn_evidence_uuid)
            FOREACH (_ IN CASE WHEN was_current AND NOT was_retired THEN [1] ELSE [] END |
                SET v.view_current = false,
                    v.qs_current = false,
                    v.retired = true,
                    v.retired_reason = 'contributing_evidence_erased',
                    v.expired_at = $now,
                    v.last_accessed = $now
                REMOVE v.ss_view_key_current)
            FOREACH (_ IN CASE WHEN was_current AND NOT was_retired THEN [1] ELSE [] END |
                MERGE (rr:ViewProjectionRepair {{repair_key: {FALKOR.join_text(["$repair_key_prefix", "view_uuid"])}}})
                ON CREATE SET rr.operation_id = $operation_id,
                              rr.operation_kind = 'TURN_EVIDENCE_NAMESPACE_PURGE',
                              rr.view_uuid = view_uuid,
                              rr.view_key = CASE WHEN scalar_kind THEN view_key ELSE null END,
                              rr.view_kind = view_kind,
                              rr.namespace = ns,
                              rr.namespace_key = $namespace_key,
                              rr.fence_generation = $fence_generation,
                              rr.view_subtype = view_subtype,
                              rr.subject_uuid = subject_uuid,
                              rr.predicate = CASE WHEN scalar_kind THEN predicate ELSE null END,
                              rr.domain = CASE WHEN scalar_kind THEN domain ELSE null END,
                              rr.source_family = source_family,
                              rr.reconstructible = reconstructible,
                              rr.remaining_evidence_count = size(remaining_eps),
                              rr.status = CASE
                                  WHEN reconstructible THEN 'pending'
                                  ELSE 'terminal_not_rebuildable'
                              END,
                              rr.terminal_reason = CASE
                                  WHEN NOT reconstructible THEN 'not_rebuildable'
                                  ELSE null
                              END,
                              rr.started_at = $now)
            {blank_view_text("v")}
            RETURN count(v) AS written
            """,
            params={
                "vid": int(v["vid"]),
                "doomed_ids": doomed_ids,
                "scalar_aids": scalar_aids,
                "event_aids": event_aids,
                "namespace_key": namespace_key,
                "fence_generation": fence_generation,
                "now": now,
                "operation_id": operation_id,
                "repair_key_prefix": f"{operation_id}\u001f",
            },
        )
    return namespaces_to_reset


def _purge_namespace_body(
    repo: FenceStore, namespace: str, attempt: ErasureAttempt | None = None
) -> int:
    """The whole purge body, run either under the caller's hold or under the guard's hold.

    With ``attempt.members`` set, everything the body would delete is selected and checked against
    the list before any write other than the fence bump, and only the selected nodes are deleted
    (by id and identity), so a node added after the check is never removed.
    """
    namespace_key = normalize_namespace(namespace)
    # The attempt's op_id prefix lets the guard tell this erase's own repair rows from another's.
    operation_id = uuid4().hex if attempt is None else f"{attempt.op_id}:{uuid4().hex}"
    members = attempt is not None and attempt.members is not None
    now = falkor_now()
    scope_params = tenant_scope_params(namespace)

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

    core = _select_core(repo, namespace, scope_params)
    doomed_tids = core["doomed_tids"]
    doomed_ids = core["doomed_ids"]
    scalar_aids = core["scalar_aids"]
    scalar_assertion_ids = core["scalar_assertion_ids"]
    event_aids = core["event_aids"]
    view_rows = core["view_rows"]

    selected: dict[str, list[dict[str, Any]]] = {}
    if members:
        selected = _check_selected(repo, attempt, namespace, operation_id, scope_params, core)

    namespaces_to_reset = {namespace_key} | _apply_view_writes(
        repo, view_rows, doomed_ids, scalar_aids, event_aids,
        namespace_key, operation_id, fence_generation, now,
    )

    # Delete stale repairs, read markers, watermarks, assertions, heads, and turns
    if members:
        for label in _STALE_REPAIR_LABELS:
            _delete_selected(repo, label, selected[label])
    else:
        repo.execute(
            _stale_repair_select() + "DETACH DELETE stale_repair\n        ",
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
                   AND coalesce(w.group_id, w.namespace, '') IN ['', '\\u0000null', '::nul::null']))
        """ + reset_watermarks_cypher(own="$own_namespace"),
        params={"namespaces": sorted(namespaces_to_reset), "own_namespace": namespace_key},
    )
    if members:
        # Heads before their versions, turns last, as below; only the nodes that were checked.
        deleted = {
            label: _delete_selected(repo, label, selected[label])
            for label in ("TypedAssertionHead", "TypedAssertion", "TypedEventAssertionHead",
                          "TypedEventAssertion", "TurnEvidence")
        }
        return deleted["TurnEvidence"]
    if scalar_aids:
        repo.execute(
            _SCALAR_HEAD_SELECT + "DETACH DELETE h\n            ",
            params={"aids": scalar_aids},
        )
        repo.execute(
            "MATCH (a:TypedAssertion) WHERE id(a) IN $aids DETACH DELETE a",
            params={"aids": scalar_aids},
        )
    if event_aids:
        repo.execute(
            _EVENT_HEAD_SELECT + "DETACH DELETE h\n            ",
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
