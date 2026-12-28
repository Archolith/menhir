"""Self-contained FalkorDBLite implementations for TurnEvidence, BuildReport, and ReceiptInventory."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER, VALUE_CLAIM_OPS_CYPHER
from menhir.infrastructure.base.graph_reads import preceding_turn_query
from menhir.infrastructure.claim_reread_block import claim_reread_allowed_cypher
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.erasure_fence import (
    fence_idle_cypher, fence_idle_match_cypher, marker_native_match_cypher,
)
from menhir.infrastructure.turn_evidence_repository import (
    EVIDENCE_ROLES,
    CountingFenceLost,
    _normalize_occurred_at,
)
from menhir.domain.ingest import EXTRACTION_MODE_STORE_ONLY
from menhir.domain.namespace import (
    TURN_EVIDENCE_NULL_NAMESPACE_KEY,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
    turn_evidence_cursor_keys,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.turn_evidence_payload import MAX_STORED_CHARS, TurnEvidencePayload
from menhir.infrastructure.episode_lifecycle import QUEUE_SOURCE_CAPTURE_VERSION
from menhir.infrastructure.falkor_backend._turn_evidence_cypher import (
    advance_counting_cursor_falkor,
    build_report_integrity_falkor,
    claim_counting_namespace_falkor,
    counting_flag_sweep_targets_falkor,
    current_version_occurrence_spans_falkor,
    load_user_evidence_falkor,
    mark_counting_flag_state_falkor,
    purge_namespace_falkor,
    read_snapshot_receipts_falkor as _read_snapshot_receipts_impl,
    record_turn_evidence_falkor,
    release_counting_claim_falkor,
    renew_counting_claim_falkor,
    retire_prior_version_occurrences_falkor,
    sanitize_silo_params_falkor,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import counting_key_storable_cypher
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_counting import (
    overlapping_version_occurrences_falkor,
    retire_overlapping_version_occurrences_falkor,
)

_TE_SILO = "CASE WHEN coalesce(t.namespace, '') IN ['', 'default'] THEN 'default' ELSE t.namespace END"
_TE_CURSOR_KEY = "coalesce(t.namespace, $null_key)"
_TE_IN_KEYS = tenant_scope_cypher("t")
#: Only for the counting cursor: the scalar one is not UNIQUE, so any key can be stored there.
_COUNTING_CURSOR_KEY = f"""
    WITH __CARRY__, CASE WHEN ck = '' THEN $null_key ELSE ck END AS ck
    WHERE {counting_key_storable_cypher("ck")}
"""

_SCALAR_GATE = """
    MATCH (s:ScalarConsolidationWatermark {group_id: ck})
    WHERE s.perceiver_version = $spv AND s.cursor_at IS NOT NULL
          AND (toString(t.recorded_at) < toString(s.cursor_at)
               OR (t.recorded_at = s.cursor_at AND toString(t.turn_id) <= toString(s.cursor_uuid)))
    WITH __CARRY__
"""


def _falkor_silo_query(query: str) -> str:
    return (
        query.replace("__SILO__", _TE_SILO)
        .replace("__CKEY__", _TE_CURSOR_KEY)
        .replace("__IN_KEYS__", _TE_IN_KEYS)
    )


def _counting_cursor_key(watermark_label: str, carry: str) -> str:
    if watermark_label != "CountingConsolidationWatermark":
        return ""
    return _COUNTING_CURSOR_KEY.replace("__CARRY__", carry)


def _falkor_cursor_dirty_query(watermark_label: str, *, scalar_gated: bool = False) -> str:
    gate = _SCALAR_GATE.replace("__CARRY__", "t, ns, ck") if scalar_gated else ""
    return _falkor_silo_query(
        f"""
        MATCH (t:TurnEvidence)
        WHERE t.role = 'user' AND t.declarant = 'user'
              AND t.text IS NOT NULL AND t.text <> ''
              AND coalesce(t.origin, '') <> 'candidate_approval'
              AND {claim_reread_allowed_cypher('t')}
        WITH t, __SILO__ AS ns, __CKEY__ AS ck
        {gate}
        {_counting_cursor_key(watermark_label, "t, ns")}
        OPTIONAL MATCH (w:{watermark_label} {{group_id: ck}})
        WITH ns, w, t.recorded_at AS ckey, t.turn_id AS tuuid
        WITH ns,
             max(CASE
                 WHEN w IS NULL OR w.perceiver_version IS NULL
                      OR w.perceiver_version <> $pv OR w.cursor_at IS NULL
                      OR ckey > toString(w.cursor_at)
                      OR (ckey = w.cursor_at AND tuuid > toString(w.cursor_uuid))
                 THEN 1 ELSE 0 END) AS unprocessed
        WHERE unprocessed = 1
        RETURN ns AS namespace
        ORDER BY ns
        LIMIT $limit
        """
    )


def _falkor_cursor_batch_query(watermark_label: str, *, scalar_gated: bool = False) -> str:
    gate = _SCALAR_GATE.replace("__CARRY__", "t, ck") if scalar_gated else ""
    return _falkor_silo_query(
        f"""
        MATCH (t:TurnEvidence)
        WHERE __IN_KEYS__
              AND t.role = 'user' AND t.declarant = 'user' AND t.text IS NOT NULL AND t.text <> ''
              AND coalesce(t.origin, '') <> 'candidate_approval'
              AND {claim_reread_allowed_cypher('t')}
        WITH t, __CKEY__ AS ck
        {gate}
        {_counting_cursor_key(watermark_label, "t")}
        OPTIONAL MATCH (w:{watermark_label} {{group_id: ck}})
        WITH t, w, (w IS NULL OR w.perceiver_version IS NULL OR w.perceiver_version <> $pv) AS reset
        WITH t, t.recorded_at AS ckey,
             CASE WHEN reset THEN null ELSE w.cursor_at END AS cca,
             CASE WHEN reset THEN null ELSE w.cursor_uuid END AS cu
        WHERE cca IS NULL OR ckey > cca OR (ckey = cca AND toString(t.turn_id) > cu)
        RETURN t.turn_id AS uuid,
               toString(coalesce(t.occurred_at, t.recorded_at)) AS valid_at,
               toString(ckey) AS cursor_at,
               t.text AS content
        ORDER BY ckey, t.turn_id
        LIMIT $limit
        """
    )


def _derive_turn_key(
    *,
    source_kind: str,
    session_id: str | None,
    text: str,
    cwd: str | None = None,
    prompt_id: str | None = None,
    namespace: str | None = None,
) -> str:
    h = hashlib.sha256()
    identity = (prompt_id or "").strip() or (text or "")
    for part in (source_kind or "", session_id or "", cwd or "", identity, namespace or ""):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


def _namespace_scoped_key(base_key: str, namespace: str | None) -> str:
    h = hashlib.sha256()
    h.update((namespace or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update((base_key or "").encode("utf-8", "replace"))
    return h.hexdigest()


def _silo_params(namespace: str | None = None) -> dict[str, Any]:
    return sanitize_silo_params_falkor(
        {
            "null_key": TURN_EVIDENCE_NULL_NAMESPACE_KEY,
            "keys": turn_evidence_cursor_keys(namespace),
            **tenant_scope_params(stamped_namespace(namespace)),
        }
    )


@graph_operations("turn_evidence")
class FalkorTurnEvidenceRepository:
    """Self-contained FalkorDBLite implementation of TurnEvidenceRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def record_turn_evidence(
        self,
        *,
        text: str,
        role: str = "user",
        declarant: str | None = None,
        session_id: str | None = None,
        occurred_at: str | None = None,
        namespace: str | None = None,
        source_kind: str = "unknown",
        source_id: str | None = None,
        source_client: str | None = None,
        hook_version: str | None = None,
        cwd: str | None = None,
        transcript_path: str | None = None,
        triage_reason: list[str] | None = None,
        triage_version: str | None = None,
        metadata: dict[str, Any] | None = None,
        turn_key: str | None = None,
        prompt_id: str | None = None,
    ) -> dict[str, Any]:
        payload = TurnEvidencePayload(
            text=text, role=role, declarant=declarant, session_id=session_id,
            occurred_at=occurred_at, namespace=namespace, source_kind=source_kind,
            source_id=source_id, source_client=source_client, hook_version=hook_version,
            cwd=cwd, transcript_path=transcript_path, triage_reason=triage_reason,
            triage_version=triage_version, metadata=metadata, turn_key=turn_key, prompt_id=prompt_id,
        )
        provenance = payload.storage_provenance()
        clean = ensure_scrubbed((text or "").strip())
        if not clean:
            raise ValueError("record_turn_evidence requires non-empty text")
        if role not in EVIDENCE_ROLES:
            raise ValueError(f"role must be one of {EVIDENCE_ROLES}")
        occurred_at = _normalize_occurred_at(occurred_at)
        declarant = declarant or role
        namespace_key = normalize_namespace(namespace)
        key = (
            _namespace_scoped_key(turn_key, namespace)
            if turn_key
            else _derive_turn_key(
                source_kind=source_kind,
                session_id=session_id,
                text=clean,
                cwd=cwd,
                prompt_id=prompt_id,
                namespace=namespace,
            )
        )
        rows = record_turn_evidence_falkor(
            self._repo,
            {
                "turn_key": key,
                "operation_id": f"turn-evidence:{key}",
                "namespace_key": namespace_key,
                "role": role,
                "declarant": declarant,
                "text": clean[:MAX_STORED_CHARS],
                "session_id": session_id,
                "occurred_at": occurred_at,
                "namespace": stamped_namespace(namespace),
                "source_kind": source_kind,
                **provenance,
                "prompt_length": len(clean),
                "prompt_hash": hashlib.sha256(clean.encode("utf-8", "replace")).hexdigest(),
                "prompt_id": prompt_id or None,
            },
        )
        row = rows[0]
        return {
            "turn_id": str(row.get("turn_id") or ""),
            "created": bool(row.get("created")),
            "recorded_at": str(row.get("recorded_at") or ""),
            "occurred_at": str(row.get("occurred_at")) if row.get("occurred_at") else None,
        }

    def load_user_evidence(self, namespace: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return load_user_evidence_falkor(
            self._repo,
            te_in_keys=_TE_IN_KEYS,
            params={"limit": int(limit), **_silo_params(namespace)},
        )

    def claim_counting_namespace(
        self, namespace: str, *, run_id: str, lease_seconds: int, now: str
    ) -> dict[str, Any] | None:
        return claim_counting_namespace_falkor(
            self._repo, namespace=namespace, run_id=run_id, lease_seconds=lease_seconds, now=now
        )

    def renew_counting_claim(
        self,
        namespace: str,
        *,
        run_id: str,
        incarnation: str,
        epoch: int,
        lease_seconds: int,
        now: str,
    ) -> bool:
        return renew_counting_claim_falkor(
            self._repo,
            namespace=namespace,
            run_id=run_id,
            incarnation=incarnation,
            epoch=epoch,
            lease_seconds=lease_seconds,
            now=now,
        )

    def release_counting_claim(
        self,
        namespace: str,
        *,
        run_id: str,
        incarnation: str,
        rebuilt_subjects: list[str] | None = None,
    ) -> None:
        release_counting_claim_falkor(
            self._repo,
            namespace=namespace,
            run_id=run_id,
            incarnation=incarnation,
            rebuilt_subjects=rebuilt_subjects,
        )

    def advance_counting_cursor(
        self,
        namespace: str,
        *,
        cursor_at: str,
        cursor_uuid: str,
        perceiver_version: str,
        at: str,
        run_id: str,
        incarnation: str,
        epoch: int,
    ) -> None:
        rows = advance_counting_cursor_falkor(
            self._repo,
            namespace=namespace,
            cursor_at=cursor_at,
            cursor_uuid=cursor_uuid,
            perceiver_version=perceiver_version,
            at=at,
            run_id=run_id,
            incarnation=incarnation,
            epoch=epoch,
            silo_params=_silo_params(namespace),
        )
        if not rows or int(rows[0]["c"]) < 1:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during advance_counting_cursor"
            )

    def current_version_occurrence_spans(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        return current_version_occurrence_spans_falkor(
            self._repo,
            namespace=namespace,
            turn_ids=ids,
            perceiver_version=perceiver_version,
            include_ids=include_ids,
        )

    def retire_prior_version_occurrences(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_version: str,
        run_id: str,
        incarnation: str,
        epoch: int,
        keep_ids: list[str] | None = None,
        promote_ids: list[str] | None = None,
    ) -> list[str]:
        rows = retire_prior_version_occurrences_falkor(
            self._repo,
            namespace=namespace,
            turn_ids=[str(i) for i in (turn_ids or []) if i],
            perceiver_version=perceiver_version,
            run_id=run_id,
            incarnation=incarnation,
            epoch=epoch,
            keep_ids=keep_ids,
            promote_ids=promote_ids,
        )
        if not rows or not rows[0]["fence_ok"]:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during retire_prior_version_occurrences"
            )
        return [str(s) for s in (rows[0]["subjects"] or []) if s]

    def overlapping_version_occurrences(
        self, namespaces: list[str] | None
    ) -> list[dict[str, Any]]:
        # An erase can mark the turn or retire a row while this reads; the retire below re-checks.
        return overlapping_version_occurrences_falkor(self._repo, namespaces=namespaces)

    def retire_overlapping_version_occurrences(
        self,
        namespace: str,
        pairs: list[tuple[str, str]],
        *,
        run_id: str,
        incarnation: str,
        epoch: int,
    ) -> list[str]:
        if not pairs:
            return []
        rows = retire_overlapping_version_occurrences_falkor(
            self._repo,
            namespace=namespace,
            pairs=pairs,
            run_id=run_id,
            incarnation=incarnation,
            epoch=epoch,
        )
        if not rows or not rows[0]["fence_ok"]:
            raise CountingFenceLost(
                f"counting fence lost for namespace {namespace!r} during "
                "retire_overlapping_version_occurrences"
            )
        return [str(s) for s in (rows[0]["subjects"] or []) if s]

    def mark_counting_flag_state(
        self,
        namespace: str,
        *,
        enabled: bool,
        at: str,
        create_only: bool = False,
        match: bool = False,
    ) -> None:
        mark_counting_flag_state_falkor(
            self._repo,
            namespace=namespace,
            enabled=enabled,
            at=at,
            create_only=create_only,
            match=match,
        )

    def counting_flag_sweep_targets(
        self,
        *,
        enabled: bool,
        namespaces: list[str] | None,
        limit: int,
        match: bool = False,
    ) -> list[str]:
        return counting_flag_sweep_targets_falkor(
            self._repo, enabled=enabled, namespaces=namespaces, limit=limit, match=match
        )

    def count_namespace(self, namespace: str) -> int:
        rows = self._repo.execute(
            "MATCH (t:TurnEvidence {namespace: $ns}) RETURN count(t) AS c",
            params={"ns": namespace},
        )
        return int(rows[0]["c"]) if rows else 0

    def purge_namespace(self, namespace: str, *, attempt: ErasureAttempt | None = None) -> int:
        if attempt is None:
            return purge_namespace_falkor(self._repo, namespace)
        return purge_namespace_falkor(self._repo, namespace, attempt=attempt)

    def evidence_exists(self) -> bool:
        rows = self._repo.execute(
            "MATCH (t:TurnEvidence {role: 'user'}) RETURN count(t) AS c LIMIT 1"
        )
        return bool(rows and int(rows[0].get("c") or 0) > 0)

    def list_dirty_evidence_namespaces(self, *, limit: int = 200) -> list[str]:
        rows = self._repo.execute(
            _falkor_silo_query("""
            MATCH (t:TurnEvidence)
            WHERE t.role = 'user' AND t.declarant = 'user'
                  AND t.text IS NOT NULL AND t.text <> ''
                  AND coalesce(t.origin, '') <> 'candidate_approval'
                  AND """ + claim_reread_allowed_cypher("t") + """
            WITH __SILO__ AS ns, max(t.recorded_at) AS newest
            WHERE newest IS NOT NULL
            OPTIONAL MATCH (w:ConsolidationWatermark {group_id: ns})
            WITH ns, newest, w.last_run_at AS watermark
            WHERE watermark IS NULL OR newest > watermark
            RETURN ns AS namespace
            ORDER BY newest DESC
            LIMIT $limit
            """),
            params={"limit": int(limit)},
        )
        return [str(r["namespace"]) for r in rows if r.get("namespace") is not None]

    def fetch_by_uuid(self, turn_id: str) -> dict[str, Any] | None:
        rows = self._repo.execute(
            """
            MATCH (t:TurnEvidence {turn_id: $turn_id})
            """ + marker_native_match_cypher("t", "_em", id_prop="turn_id") + """
            """ + fence_idle_match_cypher("t") + """
            WITH t, _em, _ef
            WHERE _em IS NULL AND """ + fence_idle_cypher() + """
            RETURN t.turn_id AS turn_id, t.role AS role, t.declarant AS declarant,
                   t.text AS text, t.session_id AS session_id, t.namespace AS namespace,
                   t.source_kind AS source_kind,
                   toString(t.occurred_at) AS occurred_at, toString(t.recorded_at) AS recorded_at
            LIMIT 1
            """,
            params={"turn_id": turn_id},
        )
        return dict(rows[0]) if rows else None

    def load_preceding_context(
        self, turn_id: str, *, namespace: str, limit: int = 2
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 4))
        rows = self._repo.execute(
            preceding_turn_query(FALKOR),
            params={"turn_id": turn_id, "limit": safe_limit, "namespace": namespace},
        )
        return [dict(row) for row in reversed(rows)]

    def list_scalar_dirty_evidence_namespaces(
        self, *, perceiver_version: str, limit: int = 200
    ) -> list[str]:
        rows = self._repo.execute(
            _falkor_cursor_dirty_query("ScalarConsolidationWatermark"),
            params={"pv": str(perceiver_version), "limit": int(limit), **_silo_params()},
        )
        return [str(r["namespace"]) for r in rows if r.get("namespace") is not None]

    def load_next_scalar_evidence_batch(
        self, namespace: str, *, perceiver_version: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            _falkor_cursor_batch_query("ScalarConsolidationWatermark"),
            params={
                "pv": str(perceiver_version),
                "limit": int(limit),
                **_silo_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def list_counting_dirty_evidence_namespaces(
        self, *, perceiver_version: str, scalar_perceiver_version: str, limit: int = 200
    ) -> list[str]:
        rows = self._repo.execute(
            _falkor_cursor_dirty_query("CountingConsolidationWatermark", scalar_gated=True),
            params={
                "pv": str(perceiver_version),
                "spv": str(scalar_perceiver_version),
                "limit": int(limit),
                **_silo_params(),
            },
        )
        return [str(r["namespace"]) for r in rows if r.get("namespace") is not None]

    def list_counting_owed_namespaces(self, *, limit: int = 200) -> list[str]:
        rows = self._repo.execute(
            """
            MATCH (w:CountingConsolidationWatermark)
            WHERE size([s IN coalesce(w.rebuild_subjects, []) WHERE s <> '']) > 0
            RETURN w.group_id AS namespace
            ORDER BY w.last_claim_attempt_at, w.group_id
            LIMIT $limit
            """,
            params={"limit": int(limit)},
        )
        return [str(r["namespace"]) for r in rows if r.get("namespace") is not None]

    def load_next_counting_evidence_batch(
        self,
        namespace: str,
        *,
        perceiver_version: str,
        scalar_perceiver_version: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            _falkor_cursor_batch_query("CountingConsolidationWatermark", scalar_gated=True),
            params={
                "pv": str(perceiver_version),
                "spv": str(scalar_perceiver_version),
                "limit": int(limit),
                **_silo_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str
    ) -> list[dict[str, Any]]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        rows = self._repo.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE """
            + tenant_scope_cypher("a")
            + """
                  AND a.operation IN """
            + COUNTING_OCCURRENCE_OPS_CYPHER
            + """
                  AND coalesce(a.claim_ordinal, 0) = 1
                  AND a.episode_uuid IN $turn_ids
                  AND coalesce(a.perceiver_version, '') <> $pv
            RETURN a.assertion_id AS assertion_id, h.source_key AS source_key,
                   a.episode_uuid AS episode_uuid, a.span_start AS span_start,
                   a.span_end AS span_end, a.subject_uuid AS subject_uuid
            ORDER BY a.episode_uuid, a.span_start, a.assertion_id
            """,
            params={
                "turn_ids": ids,
                "pv": str(perceiver_version),
                **tenant_scope_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def counting_sweep_subjects(
        self, namespace: str, *, limit: int, after: str = ""
    ) -> list[str]:
        rows = self._repo.execute(
            """
            CALL {
                MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
                WHERE """
            + tenant_scope_cypher("a")
            + """
                      AND a.operation IN """
            + COUNTING_OCCURRENCE_OPS_CYPHER
            + """
                      AND coalesce(a.claim_ordinal, 0) = 1
                      AND a.subject_uuid IS NOT NULL
                RETURN DISTINCT a.subject_uuid AS subject_uuid
                UNION
                MATCH (n:Entity {view_kind: 'scalar_state', group_id: $ns})
                WHERE coalesce(n.view_current, true) AND n.scalar_basis = 'counted'
                      AND n.view_subject_uuid IS NOT NULL
                RETURN DISTINCT n.view_subject_uuid AS subject_uuid
            }
            WITH DISTINCT subject_uuid
            WHERE subject_uuid > $after
            RETURN subject_uuid
            ORDER BY subject_uuid
            LIMIT $limit
            """,
            params={
                "ns": namespace,
                "limit": int(limit),
                "after": str(after or ""),
                **tenant_scope_params(namespace),
            },
        )
        return [str(r["subject_uuid"]) for r in rows if r.get("subject_uuid")]

    def scalar_claims_for_turns(
        self, namespace: str, turn_ids: list[str], *, limit: int = 200
    ) -> list[dict[str, Any]]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return []
        rows = self._repo.execute(
            """
            MATCH (h:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE a.episode_uuid IN $ids AND """
            + tenant_scope_cypher("a")
            + """
                  AND coalesce(a.claim_ordinal, 0) = 0
                  AND a.operation IN """
            + VALUE_CLAIM_OPS_CYPHER
            + """
            RETURN a.episode_uuid AS episode_uuid, a.subject_display AS subject,
                   a.attribute AS attribute, a.scope AS scope, a.unit AS unit,
                   a.operation AS operation, a.value_json AS value_json,
                   a.stated_span AS stated_span
            ORDER BY a.episode_uuid, a.span_start, a.attribute
            LIMIT $limit
            """,
            params={"ids": ids, "limit": int(limit), **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def evidence_stats(self) -> dict[str, Any]:
        composite = self._repo.execute(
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
            version_counts[str(row["version"])] = (
                version_counts.get(str(row["version"]), 0) + count
            )
            row_latest = row["latest"]
            if row_latest is not None and (latest is None or str(row_latest) > latest):
                latest = str(row_latest)

        def _desc(counts: dict[str, int]) -> dict[str, int]:
            return dict(sorted(counts.items(), key=lambda kv: kv[1], reverse=True))

        by_source: dict[str, int] = {}
        for row in self._repo.execute(
            "MATCH (t:TurnEvidence) RETURN t.source_kind AS sk, count(t) AS c "
            "ORDER BY c DESC LIMIT 10"
        ):
            by_source[str(row["sk"])] = int(row["c"])

        by_reason: dict[str, int] = {}
        for row in self._repo.execute(
            "MATCH (t:TurnEvidence) UNWIND t.triage_reason AS reason "
            "RETURN reason AS reason, count(*) AS c ORDER BY c DESC"
        ):
            by_reason[str(row["reason"])] = int(row["c"])

        return {
            "turn_evidence_table_exists": total > 0,
            "total_turns": total,
            "latest_recorded_at": latest,
            "by_role": _desc(role_counts),
            "by_triage_version": _desc(version_counts),
            "by_source_kind": by_source,
            "by_triage_reason": by_reason,
        }


@graph_operations("build_reports")
class FalkorBuildReportQueries:
    """Self-contained FalkorDBLite implementation of BuildReportQueries."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        wanted = set(("state", "scalar", "integrity") if sections is None else sections)
        gid = namespace_to_group_id(namespace)
        out: dict[str, Any] = {"namespace": namespace}
        if "state" in wanted:
            rows = self._repo.execute(
                "MATCH (e:Episodic {namespace:$ns}) RETURN "
                "sum(CASE WHEN e.processing_state='PENDING' THEN 1 ELSE 0 END) AS pending, "
                "sum(CASE WHEN e.processing_state='READY' THEN 1 ELSE 0 END) AS ready, "
                "sum(CASE WHEN e.processing_state='ENRICHING' THEN 1 ELSE 0 END) AS enriching, "
                "sum(CASE WHEN e.processing_state='FAILED' THEN 1 ELSE 0 END) AS failed, "
                "sum(coalesce(toInteger(e.processing_llm_tasks_total), 0)) AS llm_tasks, "
                "sum(coalesce(toInteger(e.processing_attempts), 0)) AS processing_attempts, "
                "count(*) AS total",
                params={"ns": namespace},
            )
            row = rows[0] if rows else {}
            out["state"] = {
                k: int(row.get(k) or 0)
                for k in (
                    "pending",
                    "ready",
                    "enriching",
                    "failed",
                    "llm_tasks",
                    "processing_attempts",
                    "total",
                )
            }
        if "scalar" in wanted:
            scalar_queries = {
                "turn_evidence": ("MATCH (t:TurnEvidence {namespace:$ns}) RETURN count(t) AS c", {"ns": namespace}),
                "typed_assertions": ("MATCH (a:TypedAssertion {namespace:$ns}) RETURN count(a) AS c", {"ns": namespace}),
                "scalar_views": ("MATCH (v:Entity {group_id:$ns, view_kind:'scalar_state'}) WHERE coalesce(v.view_current, true) RETURN count(v) AS c", {"ns": gid}),
                "scalar_history_views": ("MATCH (v:Entity {group_id:$ns, view_kind:'scalar_history'}) WHERE coalesce(v.view_current, true) RETURN count(v) AS c", {"ns": gid}),
                "user_founded_scalar_views": (
                    "MATCH (t:TurnEvidence {namespace:$ns, declarant:'user'})-[:FOUNDS]->"
                    "(a:TypedAssertion {namespace:$ns})<-[:CURRENT_ANCHOR]-"
                    "(v:Entity {group_id:$gid, view_kind:'scalar_state'}) "
                    "WHERE coalesce(v.view_current, true) RETURN count(DISTINCT v) AS c",
                    {"ns": namespace, "gid": gid},
                ),
            }
            out["scalar"] = {
                k: int((self._repo.execute(q, params=p) or [{"c": 0}])[0].get("c") or 0)
                for k, (q, p) in scalar_queries.items()
            }
        if "integrity" in wanted:
            out["integrity"] = build_report_integrity_falkor(
                self._repo, namespace, submitted_epoch_millis
            )
        _ = EXTRACTION_MODE_STORE_ONLY
        return out

    def failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            "MATCH (e:Episodic {namespace:$ns}) WHERE e.processing_state='FAILED' "
            "AND coalesce(e.is_evidence_projection, false) "
            "RETURN e.uuid AS uuid, e.processing_error AS processing_error ORDER BY uuid",
            params={"ns": namespace},
        )
        return [
            {"uuid": r.get("uuid"), "processing_error": r.get("processing_error")}
            for r in rows
        ]

    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        gid = namespace_to_group_id(namespace)
        ent_rows = self._repo.execute(
            "MATCH (n:Entity {group_id:$ns}) WHERE coalesce(n.scope,'SESSION')='SESSION' "
            "SET n.scope='PERSISTENT' RETURN count(*) AS c",
            params={"ns": gid},
        )
        edge_rows = self._repo.execute(
            "MATCH ()-[r:RELATES_TO {group_id:$ns}]->() "
            "WHERE coalesce(r.scope,'SESSION')='SESSION' SET r.scope='PERSISTENT' RETURN count(*) AS c",
            params={"ns": gid},
        )
        return {
            "namespace": namespace,
            "entities_promoted": int(ent_rows[0].get("c") or 0) if ent_rows else 0,
            "edges_promoted": int(edge_rows[0].get("c") or 0) if edge_rows else 0,
        }


def read_snapshot_receipts_falkor(
    repo: Any,
    namespaces: list[str],
    *,
    max_embedding_failures: int,
    embedding_model: str | None = None,
) -> tuple[Any, Any]:
    return _read_snapshot_receipts_impl(
        repo,
        namespaces,
        max_embedding_failures=max_embedding_failures,
        embedding_model=embedding_model,
        source_capture_version=QUEUE_SOURCE_CAPTURE_VERSION,
    )
