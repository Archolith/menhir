"""Segregated FalkorDBLite queries for TurnEvidence, ingest receipt inventory, and build reports."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER
from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.graphiti_replay_receipt import GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.domain.ingest_manifest import (
    Coverage,
    NamespaceReceiptCounts,
    Outcome,
    ReceiptInventory,
)
from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.falkor_backend.clock import falkor_now


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _norm_instant(value: str | None) -> str | None:
    dt = _parse_iso(value)
    return encode_instant(dt) if dt is not None else value


def _epoch_millis(value: Any) -> int | None:
    if value is None:
        return None
    dt = _parse_iso(str(value))
    if dt is None:
        return None
    return int(round(dt.timestamp() * 1000))


# ---- TurnEvidenceRepository Falkor helpers -------------------------------------------------------

def advance_keys_cypher_falkor(carry: str = "") -> str:
    """FalkorDBLite equivalent of ``turn_evidence_repository.advance_keys_cypher``."""
    keep = f"{carry}, " if carry else ""
    return f"""
    WITH {keep}w, $cursor_at AS pos
    WITH {keep}w, pos, (w.cursor_at IS NULL OR w.perceiver_version IS NULL
                  OR w.perceiver_version <> $pv OR pos > w.cursor_at
                  OR (pos = w.cursor_at AND $cu > coalesce(w.cursor_uuid, ''))) AS forward
    SET w.cursor_at = CASE WHEN forward THEN pos ELSE w.cursor_at END,
        w.cursor_uuid = CASE WHEN forward THEN $cu ELSE w.cursor_uuid END,
        w.perceiver_version = $pv, w.last_run_at = $at
"""


def evaluation_receipt_cypher_falkor(te_in_keys: str) -> str:
    """FalkorDBLite equivalent of ``turn_evidence_repository.evaluation_receipt_cypher``."""
    return f"""
    WITH count(*) AS _advanced
    CALL {{
        WITH _advanced
        UNWIND $evaluated AS e
        MATCH (t:TurnEvidence {{turn_id: e.turn_id}})
        WHERE {te_in_keys} AND t.recorded_at = e.recorded_at
        SET t.scalar_evaluated_perceiver_version = $pv,
            t.scalar_evaluated_inputs_sha256 = e.inputs_sha256,
            t.scalar_evaluated_receipt_version = $evaluation_receipt_version,
            t.scalar_evaluated_at = $at
        RETURN count(t) AS _stamped
    }}
"""


def record_turn_evidence_falkor(repo: Any, params: dict[str, Any]) -> list[dict[str, Any]]:
    now = falkor_now()
    occ = _norm_instant(params.get("occurred_at"))
    out_params = {
        **params,
        "now": now,
        "turn_id": uuid4().hex,
        "occurred_at": occ,
    }
    return repo.execute(
        """
        MERGE (f:EvidenceNamespaceFence {namespace_key: $namespace_key})
        ON CREATE SET f.generation = 0, f.created_at = $now
        SET f.lock_nonce = $operation_id, f.locked_at = $now
        WITH f
        MERGE (t:TurnEvidence {turn_key: $turn_key})
        ON CREATE SET
            t.turn_id = $turn_id,
            t.recorded_at = $now,
            t.occurred_at = $occurred_at,
            t.role = $role,
            t.declarant = $declarant,
            t.text = $text,
            t.session_id = $session_id,
            t.namespace = $namespace,
            t.source_kind = $source_kind,
            t.source_id = $source_id,
            t.source_client = $source_client,
            t.hook_version = $hook_version,
            t.cwd = $cwd,
            t.transcript_path = $transcript_path,
            t.triage_reason = $triage_reason,
            t.triage_version = $triage_version,
            t.prompt_length = $prompt_length,
            t.prompt_hash = $prompt_hash,
            t.prompt_id = $prompt_id,
            t.metadata = $metadata_json,
            t.evidence_finalized = true,
            t.evidence_generation = f.generation,
            t._created = true
        ON MATCH SET
            t._created = false,
            t.occurred_at = coalesce(t.occurred_at, $occurred_at),
            t.evidence_finalized = true,
            t.evidence_generation = f.generation
        RETURN t.turn_id AS turn_id, coalesce(t._created, false) AS created,
               toString(t.recorded_at) AS recorded_at,
               toString(t.occurred_at) AS occurred_at
        """,
        params=out_params,
    )


def sanitize_silo_params_falkor(params: dict[str, Any]) -> dict[str, Any]:
    """Replace NUL-containing sentinel keys that FalkorDB's C parameter parser rejects."""
    out: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str) and "\x00" in v:
            out[k] = v.replace("\x00", "__nul__")
        elif isinstance(v, list):
            out[k] = [
                item.replace("\x00", "__nul__") if isinstance(item, str) and "\x00" in item else item
                for item in v
            ]
        else:
            out[k] = v
    return out


def load_user_evidence_falkor(
    repo: Any, *, te_in_keys: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    clean = sanitize_silo_params_falkor(params)
    clean.pop("null_key", None)
    clean.pop("keys", None)
    rows = repo.execute(
        f"""
        MATCH (t:TurnEvidence)
        WHERE {te_in_keys}
              AND t.role = 'user' AND t.declarant = 'user' AND t.text IS NOT NULL AND t.text <> ''
        WITH collect(t) AS ts, max(t.recorded_at) AS newest
        UNWIND ts AS t
        RETURN t.turn_id AS uuid,
               toString(coalesce(t.occurred_at, t.recorded_at, $now)) AS valid_at,
               t.text AS content,
               toString(newest) AS newest_recorded_at
        ORDER BY coalesce(t.occurred_at, t.recorded_at), t.recorded_at, t.turn_id
        LIMIT $limit
        """,
        params={**clean, "now": falkor_now()},
    )
    return [dict(r) for r in rows]


def claim_counting_namespace_falkor(
    repo: Any, *, namespace: str, run_id: str, lease_seconds: int, now: str
) -> dict[str, Any] | None:
    dt_now = _parse_iso(now) or datetime.now(UTC)
    now_iso = encode_instant(dt_now)
    lease_expires = encode_instant(dt_now + timedelta(seconds=int(lease_seconds)))
    rows = repo.execute(
        """
        MERGE (w:CountingConsolidationWatermark {group_id: $ns})
        ON CREATE SET w.incarnation = $new_inc, w.epoch = 0, w.created_at = $now
        SET w.last_claim_attempt_at = $now
        WITH w
        WHERE w.owner IS NULL OR w.lease_expires_at IS NULL
              OR w.lease_expires_at < $now OR w.owner = $run_id
        SET w.incarnation = coalesce(w.incarnation, $new_inc), w.owner = $run_id,
            w.epoch = coalesce(w.epoch, 0) + 1,
            w.lease_expires_at = $lease_expires
        RETURN w.incarnation AS incarnation, w.epoch AS epoch,
               coalesce(w.rebuild_subjects, []) AS rebuild_subjects
        """,
        params={
            "ns": namespace,
            "run_id": str(run_id),
            "new_inc": uuid4().hex,
            "now": now_iso,
            "lease_expires": lease_expires,
        },
    )
    if not rows:
        return None
    return {
        "incarnation": str(rows[0]["incarnation"]),
        "epoch": int(rows[0]["epoch"]),
        "rebuild_subjects": [str(s) for s in (rows[0].get("rebuild_subjects") or []) if s],
    }


def renew_counting_claim_falkor(
    repo: Any,
    *,
    namespace: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    lease_seconds: int,
    now: str,
) -> bool:
    dt_now = _parse_iso(now) or datetime.now(UTC)
    lease_expires = encode_instant(dt_now + timedelta(seconds=int(lease_seconds)))
    rows = repo.execute(
        """
        MATCH (w:CountingConsolidationWatermark {group_id: $ns})
        WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
        SET w.lease_expires_at = $lease_expires
        RETURN count(w) AS c
        """,
        params={
            "ns": namespace,
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            "lease_expires": lease_expires,
        },
    )
    return bool(rows) and int(rows[0]["c"]) > 0


def release_counting_claim_falkor(
    repo: Any,
    *,
    namespace: str,
    run_id: str,
    incarnation: str,
    rebuilt_subjects: list[str] | None = None,
) -> None:
    repo.execute(
        """
        MATCH (w:CountingConsolidationWatermark {group_id: $ns})
        WHERE w.owner = $run_id AND w.incarnation = $inc
        SET w.owner = null, w.lease_expires_at = null,
            w.rebuild_subjects = [s IN coalesce(w.rebuild_subjects, []) WHERE NOT (s IN $done)]
        """,
        params={
            "ns": namespace,
            "run_id": str(run_id),
            "inc": str(incarnation),
            "done": [str(s) for s in (rebuilt_subjects or []) if s],
        },
    )


def advance_counting_cursor_falkor(
    repo: Any,
    *,
    namespace: str,
    cursor_at: str,
    cursor_uuid: str,
    perceiver_version: str,
    at: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    silo_params: dict[str, Any],
) -> list[dict[str, Any]]:
    clean_silo = sanitize_silo_params_falkor(silo_params)
    clean_silo.pop("null_key", None)
    return repo.execute(
        """
        MATCH (f:CountingConsolidationWatermark {group_id: $ns})
        WHERE f.owner = $run_id AND f.incarnation = $inc AND f.epoch = $epoch
        UNWIND $keys AS k
        MERGE (w:CountingConsolidationWatermark {group_id: k})
        """
        + advance_keys_cypher_falkor("f")
        + """
        RETURN count(DISTINCT f) AS c
        """,
        params={
            "ns": namespace,
            "cursor_at": _norm_instant(cursor_at) or cursor_at,
            "cu": cursor_uuid,
            "pv": str(perceiver_version),
            "at": _norm_instant(at) or at,
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            **clean_silo,
        },
    )


def current_version_occurrence_spans_falkor(
    repo: Any,
    *,
    namespace: str,
    turn_ids: list[str],
    perceiver_version: str,
    include_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    rows = repo.execute(
        f"""
        MATCH (a:TypedAssertion)
        WHERE {tenant_scope_cypher("a")}
              AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(a.claim_ordinal, 0) = 1
              AND a.episode_uuid IN $turn_ids AND a.perceiver_version = $pv
              AND NOT coalesce(a.binding_pending, false)
        OPTIONAL MATCH (h:TypedAssertionHead)-[:CURRENT]->(a)
        WITH a, count(h) AS curr_cnt
        WHERE curr_cnt > 0 OR a.assertion_id IN $include
        RETURN a.assertion_id AS assertion_id, a.episode_uuid AS episode_uuid,
               a.span_start AS span_start, a.span_end AS span_end
        ORDER BY a.episode_uuid, a.span_start, a.assertion_id
        """,
        params={
            "turn_ids": turn_ids,
            "pv": str(perceiver_version),
            "include": [str(i) for i in (include_ids or []) if i],
            **tenant_scope_params(namespace),
        },
    )
    return [dict(r) for r in rows]


def retire_prior_version_occurrences_falkor(
    repo: Any,
    *,
    namespace: str,
    turn_ids: list[str],
    perceiver_version: str,
    run_id: str,
    incarnation: str,
    epoch: int,
    keep_ids: list[str] | None = None,
    promote_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    now = falkor_now()
    return repo.execute(
        f"""
        OPTIONAL MATCH (w:CountingConsolidationWatermark {{group_id: $ns}})
        WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
        SET w.last_retire_at = $now
        WITH w, w IS NOT NULL AS fence_ok
        OPTIONAL MATCH (h:TypedAssertionHead)-[cr:CURRENT]->(a:TypedAssertion)
        WHERE fence_ok AND {tenant_scope_cypher("a")}
              AND a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
              AND coalesce(a.claim_ordinal, 0) = 1
              AND a.episode_uuid IN $turn_ids
              AND coalesce(a.perceiver_version, '') <> $pv
              AND NOT (a.assertion_id IN $keep)
        SET a.superseded = true, a.expired_at = $now,
            a.retired_reason = 'counting_reversion'
        DELETE cr
        WITH w, fence_ok, h, a
        OPTIONAL MATCH (h)-[:HAS_VERSION]->(n:TypedAssertion)
        WHERE a IS NOT NULL AND n.assertion_id IN $promote AND n.perceiver_version = $pv
              AND NOT coalesce(n.binding_pending, false)
        WITH w, fence_ok, h, a, n ORDER BY n.recorded_at ASC, n.assertion_id ASC
        WITH w, fence_ok, h, a, collect(n)[0] AS n
        FOREACH (_ IN CASE WHEN n IS NULL THEN [] ELSE [1] END |
            SET n.superseded = false, a.superseded_by = n.assertion_id
            MERGE (h)-[:CURRENT]->(n)
            MERGE (n)-[:SUPERSEDES]->(a))
        WITH w, fence_ok, collect(DISTINCT a.subject_uuid) AS subjects
        FOREACH (_ IN CASE WHEN fence_ok AND size(subjects) > 0 THEN [1] ELSE [] END |
            SET w.rebuild_subjects = reduce(
                acc = [], s IN coalesce(w.rebuild_subjects, []) + subjects |
                CASE WHEN s IN acc THEN acc ELSE acc + s END))
        RETURN fence_ok, subjects
        """,
        params={
            "ns": namespace,
            "run_id": str(run_id),
            "inc": str(incarnation),
            "epoch": int(epoch),
            "turn_ids": turn_ids,
            "pv": str(perceiver_version),
            "keep": [str(k) for k in (keep_ids or []) if k],
            "promote": [str(p) for p in (promote_ids or []) if p],
            "now": now,
            **tenant_scope_params(namespace),
        },
    )


def mark_counting_flag_state_falkor(
    repo: Any,
    *,
    namespace: str,
    enabled: bool,
    at: str,
    create_only: bool = False,
    match: bool = False,
) -> None:
    if create_only:
        query = """
        MERGE (m:CountingFlagState {namespace_key: $ns})
        ON CREATE SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
                      m.updated_at = $at
        """
    else:
        query = """
        MERGE (m:CountingFlagState {namespace_key: $ns})
        SET m.group_id = $ns, m.enabled = $enabled, m.match = $match,
            m.updated_at = $at
        """
    repo.execute(
        query,
        params={
            "ns": namespace,
            "enabled": bool(enabled),
            "match": bool(match),
            "at": _norm_instant(at) or at,
        },
    )


def counting_flag_sweep_targets_falkor(
    repo: Any,
    *,
    enabled: bool,
    namespaces: list[str] | None,
    limit: int,
    match: bool = False,
) -> list[str]:
    ns_param = None if namespaces is None else [str(n) for n in namespaces]
    repo.execute(
        f"""
        MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
        WHERE a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
          AND coalesce(a.claim_ordinal, 0) = 1
        WITH DISTINCT a.namespace AS ns
        WHERE ns IS NOT NULL AND ns <> ''
          AND ($namespaces IS NULL OR ns IN $namespaces)
        OPTIONAL MATCH (existing:CountingFlagState {{namespace_key: ns}})
        WITH ns, count(existing) AS existing_cnt
        WHERE existing_cnt = 0
        MERGE (m:CountingFlagState {{namespace_key: ns}})
        ON CREATE SET m.group_id = ns, m.enabled = true, m.updated_at = $now
        """,
        params={"namespaces": ns_param, "now": falkor_now()},
    )
    rows = repo.execute(
        """
        MATCH (m:CountingFlagState)
        WHERE (m.enabled <> $enabled OR coalesce(m.match, false) <> $match)
              AND ($namespaces IS NULL OR m.namespace_key IN $namespaces)
        RETURN m.namespace_key AS namespace
        ORDER BY m.namespace_key
        LIMIT $limit
        """,
        params={
            "enabled": bool(enabled),
            "match": bool(match),
            "namespaces": ns_param,
            "limit": int(limit),
        },
    )
    return [str(r["namespace"]) for r in rows]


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


# ---- ingest_receipt_inventory Falkor helper ------------------------------------------------------

_VECTOR_RECEIPT_CURRENT_FALKOR = (
    "n.ingest_embedding_input_version = $embedding_version"
    " AND n.ingest_embedding_input_sha256 IS NOT NULL"
    " AND size(string.matchRegEx(toString(n.ingest_embedding_input_sha256), '^[0-9a-f]{64}$')) > 0"
)


def read_snapshot_receipts_falkor(
    graph: Any,
    namespaces: list[str],
    *,
    max_embedding_failures: int,
    embedding_model: str | None = None,
    source_capture_version: int,
    vector_receipt_current_cypher: str,
    source_embedding_population_clauses: list[str],
) -> tuple[ReceiptInventory, Coverage | None]:
    """FalkorDBLite equivalent of ``ingest_receipt_inventory.read_snapshot_receipts``."""
    _ = vector_receipt_current_cypher
    vr_curr = _VECTOR_RECEIPT_CURRENT_FALKOR
    fence_rows = graph.execute(
        """
        UNWIND $namespaces AS namespace
        OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
        WHERE coalesce(size(f.erasing_ops), 0) > 0
        RETURN namespace, count(f) > 0 AS erasure_active
        """,
        params={"namespaces": namespaces},
    )
    erasure_active_map = {str(r["namespace"]): bool(r["erasure_active"]) for r in fence_rows}
    open_namespaces = [ns for ns in namespaces if not erasure_active_map.get(ns, False)]

    observed_counts: dict[str, dict[str, int]] = {}
    if open_namespaces:
        q_rows = graph.execute(
            f"""
            MATCH (n:Episodic)
            WHERE {menhir_queue_episode_cypher()}
              AND n.uuid IS NOT NULL
              AND n.processing_state IS NOT NULL
              AND NOT coalesce(n.is_evidence_projection, false)
              AND {EPISODE_NOT_ERASED}
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN $open_namespaces
            OPTIONAL MATCH (em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH namespace, n, count(em) AS em_cnt
            WHERE em_cnt = 0
            OPTIONAL MATCH (g:Episodic {{uuid: n.resolved_episode_uuid, menhir_memory_uuid: n.uuid}})
            WHERE {fence_key_cypher("g")} = namespace
              AND g.erased_at IS NULL AND coalesce(g.processing_substage, '') <> 'deleted_by_user'
              AND g.ingest_graphiti_receipt_schema_version = $graphiti_receipt_schema_version
            OPTIONAL MATCH (gem:ErasureMarker {{subject_uuid: g.uuid}})
            WITH namespace, n,
                 coalesce(size(n.content_embedding), 0) > 0 AS has_vector,
                 collect(CASE WHEN g IS NOT NULL AND gem IS NULL
                              THEN g.ingest_graphiti_replay_outcome ELSE null END) AS raw_caps
            WITH namespace, n, has_vector,
                 [c IN raw_caps WHERE c IS NOT NULL][..2] AS graphiti_captures
            RETURN namespace,
                count(n) AS queue_episodes,
                count(CASE WHEN n.processing_state = 'READY' THEN 1 END) AS ready_episodes,
                count(CASE WHEN n.processing_state = 'FAILED' THEN 1 END) AS failed_episodes,
                count(CASE WHEN n.content IS NOT NULL AND n.ingest_source_capture_version = $source_version
                           THEN 1 END) AS queue_source_receipts,
                count(CASE WHEN has_vector THEN 1 END) AS source_memory_vectors,
                count(CASE WHEN has_vector AND n.content IS NOT NULL AND {vr_curr}
                           THEN 1 END) AS source_memory_vector_receipts,
                count(CASE WHEN graphiti_captures = ['unavailable'] THEN 1 END) AS graphiti_replay_unavailable,
                count(CASE WHEN graphiti_captures = ['failed'] THEN 1 END) AS graphiti_replay_failed
            """,
            params={
                "open_namespaces": open_namespaces,
                "source_version": source_capture_version,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
                "graphiti_receipt_schema_version": GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
            },
        )
        for r in q_rows:
            ns = str(r["namespace"])
            observed_counts[ns] = {
                k: int(r.get(k) or 0) for k in NamespaceReceiptCounts.model_fields
            }

    outcomes: dict[Outcome, int] = {}
    if open_namespaces:
        pop_clauses = [
            c for c in source_embedding_population_clauses if "EXISTS {" not in c
        ]
        pop_where = " AND ".join(pop_clauses)
        emb_rows = graph.execute(
            f"""
            MATCH (n)
            WHERE {pop_where}
            WITH n, {fence_key_cypher("n")} AS namespace
            WHERE namespace IN $open_namespaces
            OPTIONAL MATCH (em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH namespace, n, count(em) AS em_cnt
            WHERE em_cnt = 0
            WITH namespace, coalesce(size(n.content_embedding), 0) > 0 AS has_vector, n
            WITH namespace, CASE
                WHEN has_vector AND {vr_curr}
                    AND coalesce(n.content_embedding_model, '') = $embedding_model
                    THEN 'complete'
                WHEN has_vector AND coalesce(n.content_embedding_model, '') <> $embedding_model
                    THEN 'stale'
                WHEN coalesce(n.source_embedding_failures, 0) >= $max_embedding_failures
                    THEN 'failed'
                WHEN NOT has_vector AND NOT (n.processing_state IN ['READY', 'FAILED'])
                    THEN 'unknown'
                WHEN has_vector AND n.ingest_embedding_input_version IS NULL THEN 'unknown'
                ELSE 'stale'
            END AS outcome
            RETURN namespace, outcome, count(*) AS units
            """,
            params={
                "open_namespaces": open_namespaces,
                "embedding_version": SOURCE_EMBEDDING_INPUT_VERSION,
                "max_embedding_failures": max_embedding_failures,
                "embedding_model": embedding_model,
            },
        )
        for r in emb_rows:
            outcome = r["outcome"]
            outcomes[outcome] = outcomes.get(outcome, 0) + int(r["units"] or 0)

    # Re-check fence after reads (same TOCTOU guard as Neo4j query)
    fence_after = graph.execute(
        """
        UNWIND $namespaces AS namespace
        OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: namespace})
        WHERE coalesce(size(f.erasing_ops), 0) > 0
        RETURN namespace, count(f) > 0 AS erasure_active
        """,
        params={"namespaces": namespaces},
    )
    for r in fence_after:
        ns = str(r["namespace"])
        if bool(r["erasure_active"]):
            erasure_active_map[ns] = True

    by_namespace: dict[str, NamespaceReceiptCounts | None] = {}
    for ns in namespaces:
        if erasure_active_map.get(ns, False):
            by_namespace[ns] = None
        else:
            counts = observed_counts.get(ns) or dict.fromkeys(
                NamespaceReceiptCounts.model_fields, 0
            )
            by_namespace[ns] = NamespaceReceiptCounts.model_validate(counts)

    inventory = ReceiptInventory(
        source_capture_version=source_capture_version,
        embedding_input_version=SOURCE_EMBEDDING_INPUT_VERSION,
        graphiti_receipt_schema_version=GRAPHITI_REPLAY_RECEIPT_SCHEMA_VERSION,
        by_namespace=by_namespace,
    )
    if embedding_model is None or any(counts is None for counts in by_namespace.values()):
        return inventory, None
    coverage = Coverage(
        unit="episode",
        expected=sum(outcomes.values()),
        outcomes=outcomes,
        basis="observed_snapshot",
    )
    return inventory, coverage


# ---- BuildReportQueries Falkor helper ------------------------------------------------------------

def build_report_integrity_falkor(
    repo: Any,
    ns: str,
    submitted_epoch_millis: list[int] | None,
) -> dict[str, Any]:
    """FalkorDBLite equivalent of ``BuildReportQueries._integrity``."""
    gid = namespace_to_group_id(ns)
    store_params = {"ns": ns, "gid": gid, "store_only": EXTRACTION_MODE_STORE_ONLY}

    admitted_rows = repo.execute(
        """
        MATCH (t:TurnEvidence {namespace: $ns})
        OPTIONAL MATCH (q:Episodic)-[:ADMITTED_ON]->(t)
        WHERE q.valid_at IS NULL AND q.source = 'user'
          AND NOT coalesce(q.is_evidence_projection, false)
        OPTIONAL MATCH (p:Episodic)-[:ADMITTED_ON]->(t)
        WHERE coalesce(p.is_evidence_projection, false)
        WITH t,
             count(DISTINCT q) > 0 AS admitted,
             count(DISTINCT CASE WHEN q IS NOT NULL AND coalesce(q.extraction_mode, '') <> $store_only
                                 THEN q ELSE null END) > 0 AS extracted,
             count(DISTINCT p) > 0 AS projected
        RETURN sum(CASE WHEN admitted THEN 1 ELSE 0 END) AS admitted,
               sum(CASE WHEN extracted AND NOT projected THEN 1 ELSE 0 END) AS unprojected
        """,
        params=store_params,
    )
    admitted = admitted_rows[0] if admitted_rows else {"admitted": 0, "unprojected": 0}

    unfounded_rows = repo.execute(
        """
        MATCH (a {namespace: $ns})
        WHERE (a:TypedAssertion OR a:TypedEventAssertion)
        OPTIONAL MATCH (t1:TurnEvidence {namespace: $ns})-[:FOUNDS]->(a)
        OPTIONAL MATCH (t2:TurnEvidence {namespace: $ns})<-[:ADMITTED_ON]-(:Episodic)-[:GROUNDS]->(a)
        WITH a, count(t1) AS c1, count(t2) AS c2
        WHERE c1 = 0 AND c2 = 0
        RETURN count(a) AS c
        """,
        params={"ns": ns},
    )
    unfounded = int(unfounded_rows[0]["c"] or 0) if unfounded_rows else 0

    unsubmitted: int | None = None
    if submitted_epoch_millis is not None:
        epoch_set = {int(e) for e in submitted_epoch_millis}
        g_rows = repo.execute(
            "MATCH (g:Episodic {group_id: $ns}) RETURN g.valid_at AS valid_at",
            params={"ns": gid},
        )
        unsubmitted = sum(
            1
            for r in g_rows
            if r.get("valid_at") is None or _epoch_millis(r.get("valid_at")) not in epoch_set
        )

    unpaired_rows = repo.execute(
        """
        MATCH (q:Episodic {namespace: $ns})
        WHERE q.valid_at IS NULL
          AND q.processing_state = 'READY'
          AND coalesce(q.extraction_mode, '') <> $store_only
        OPTIONAL MATCH (g:Episodic {group_id: $gid})
        WHERE g.uuid = q.resolved_episode_uuid AND g.valid_at IS NOT NULL
        WITH q, collect(g.valid_at) AS gs_valid_at,
             (q.processing_substage = 'verbatim_skipped' AND q.extraction_skipped_for IS NOT NULL) AS skipped
        OPTIONAL MATCH (p:Episodic {namespace: $ns})
        WHERE skipped AND p.uuid = q.extraction_skipped_for
          AND coalesce(p.is_evidence_projection, false)
          AND p.processing_state = 'READY'
        RETURN q.reference_time AS q_ref, skipped, gs_valid_at,
               collect(p.reference_time) AS ps_ref
        """,
        params=store_params,
    )
    unpaired = 0
    for r in unpaired_rows:
        q_ep = _epoch_millis(r.get("q_ref"))
        if r.get("skipped"):
            ps_ref = r.get("ps_ref") or []
            if len(ps_ref) == 1 and q_ep is not None and _epoch_millis(ps_ref[0]) == q_ep:
                continue
            unpaired += 1
        else:
            gs_va = r.get("gs_valid_at") or []
            if len(gs_va) != 1 or q_ep is None or _epoch_millis(gs_va[0]) != q_ep:
                unpaired += 1

    cross_rows = repo.execute(
        """
        MATCH (a) WHERE toLower(a.namespace) = $nl OR toLower(a.group_id) = $gl
        WITH a, CASE WHEN a.namespace IS NOT NULL AND a.group_id IS NOT NULL
            AND [toLower(a.namespace), toLower(a.group_id)] <> [$nl, $gl] THEN 1 ELSE 0 END AS split
        OPTIONAL MATCH (a)-[r]-(b) WHERE toLower(coalesce(b.namespace, $nl)) <> $nl
            OR toLower(coalesce(b.group_id, $gl)) <> $gl
            OR toLower(coalesce(r.namespace, $nl)) <> $nl
            OR toLower(coalesce(r.group_id, $gl)) <> $gl
        WITH a, split, count(r) AS crossing RETURN sum(split) + sum(crossing) AS c
        """,
        params={"nl": ns.lower(), "gl": gid.lower()},
    )
    cross = int(cross_rows[0]["c"] or 0) if cross_rows else 0

    return {
        "user_turns_admitted": int(admitted.get("admitted") or 0),
        "admitted_turns_unprojected": int(admitted.get("unprojected") or 0),
        "assertions_unfounded": unfounded,
        "episodes_valid_at_unsubmitted": unsubmitted,
        "ready_episodes_time_unpaired": unpaired,
        "cross_namespace_links": cross,
    }
