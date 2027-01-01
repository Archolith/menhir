"""Self-contained FalkorDBLite repositories for publication intents, count decisions, and retire nomination."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import math
import re
from typing import Any
import uuid as uuidlib

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.assertion_operations import COUNTING_OCCURRENCE_OPS_CYPHER
from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import destructive_retention_allowed_cypher
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.cypher import memory_recency_cypher, non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import FALKOR
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.evidence_publication_intents_cypher import (
    BEGIN_INTENT_CYPHER,
    DISCOVER_EXACT_REMOTE_UUIDS_CYPHER,
    FETCH_EPISODE_ARTIFACT_CYPHER,
    FINALIZE_REMOTE_OUTCOME_CYPHER,
    GET_INTENT_CYPHER,
    RELEASE_PENDING_CYPHER,
    claim_pending_cypher,
)
from menhir.infrastructure.evidence_publication_intents_models import (
    CLAIMED,
    QUARANTINED,
    EpisodeArtifact,
    EvidenceTombstoneDigestService,
    GraphitiArtifactManifestService,
    PublicationActivationBlocked,
    PublicationActivationStatus,
    PublicationIntent,
    PublicationIntentError,
    PublicationTransition,
    _KEY_ID_PATTERN,
    _OPAQUE_DIGEST_PATTERN,
    _intent_from_row,
    _now,
    publication_intent_key,
    publication_operation_id,
)
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_evidence import counting_namespace_key
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_future, falkor_now

_DATETIME_PARAM_RE = re.compile(r"\bdatetime\(\s*(\$[A-Za-z_][A-Za-z0-9_]*)\s*\)")

_OCCURRENCE_FIELDS = """
       a.assertion_id AS assertion_id, a.subject_uuid AS subject_uuid,
       a.attribute AS attribute, a.value_kind AS value_kind, a.unit AS unit,
       a.value AS value, toString(a.valid_at) AS valid_at,
       a.episode_uuid AS episode_uuid, a.perceiver_version AS perceiver_version,
       coalesce(a.stated_span, '') AS stated_span,
       coalesce(a.count_object, '') AS count_object, coalesce(a.count_item, '') AS count_item,
       coalesce(a.count_action, '') AS count_action, coalesce(a.count_status, '') AS count_status,
       coalesce(a.count_target_id, '') AS count_target_id,
       coalesce(a.count_family, '') AS count_family,
       coalesce(a.count_attempts, 0) AS count_attempts
"""


def _live(v: str) -> str:
    return (
        f" {v}.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER} AND coalesce({v}.claim_ordinal, 0) = 1"
        f" AND NOT coalesce({v}.superseded, false)"
        f" AND NOT coalesce({v}.binding_pending, false) "
    )


def _current(v: str) -> str:
    return _live(v) + f" AND {v}.perceiver_version = $pv "


def _decidable(v: str, *carried: str) -> str:
    """The rows a counting decision reads: a live occurrence of the counting version in effect
    ($pv), or an older one whose turn is re-read blocked (never re-read again, so it keeps its
    old version) and that is not an undecided pre-match row (`_counted`'s rule). Spelled
    OPTIONAL MATCH ... WITH ... WHERE rather than an existential subquery, which FalkorDB
    has not; `carried` names the variables the WITH must keep, and the WHERE is left open so the
    caller appends its own conditions with AND."""
    grouping = ", ".join((v, "count(blocked_turn) AS blocked", *carried))
    return (
        f"OPTIONAL MATCH (blocked_turn:TurnEvidence {{turn_id: {v}.episode_uuid}})"
        " WHERE blocked_turn.claim_reread_blocked = true\n"
        f"WITH {grouping}\n"
        f"WHERE ( {v}.perceiver_version = $pv"
        f" OR (blocked > 0 AND NOT ({v}.count_status IS NULL"
        f" AND NOT coalesce({v}.perceiver_version, '+m') ENDS WITH '+m')) ) "
    )


def _counted(v: str) -> str:
    return (
        f" ({v}.count_status = 'counted' OR ({v}.count_status IS NULL"
        f" AND NOT coalesce({v}.perceiver_version, '+m') ENDS WITH '+m')) "
    )


_SET_DECISION_FALKOR = """
    a.projection_pending = true,
    a.count_status = d.status, a.count_target_id = d.target_id,
    a.count_family = d.family, a.count_vote = d.vote, a.count_reason = d.reason,
    a.count_truncated = d.truncated, a.count_decided_at = $now,
    a.count_attempts = coalesce(a.count_attempts, 0) + 1,
    a.count_run_id = $run_id,
    a.count_key_embedding = coalesce(d.key_embedding, a.count_key_embedding),
    a.count_key_embed_version = CASE WHEN d.key_embedding IS NULL
                                     THEN a.count_key_embed_version ELSE d.embed_version END
"""


def _payload(d: dict[str, Any]) -> dict[str, Any]:
    vec = d.get("key_embedding")
    return {
        "status": str(d["status"]),
        "target_id": str(d.get("target_id") or "") or None,
        "family": str(d.get("family") or "") or None,
        "vote": str(d.get("vote") or "") or None,
        "reason": str(d.get("reason") or "") or None,
        "truncated": bool(d.get("truncated", False)),
        "redecide": bool(d.get("redecide", False)),
        "key_embedding": [float(x) for x in vec] if vec else None,
        "embed_version": str(d.get("embed_version") or "") or None,
        "subject": str(d.get("subject_uuid") or "") or None,
    }


@dataclass(frozen=True)
@graph_operations("publication_intents")
class FalkorEvidencePublicationIntentRepository:
    """Self-contained FalkorDBLite persistence boundary for Graphiti publication intents."""

    repo: Any
    tombstone_digests: EvidenceTombstoneDigestService | None = None
    artifact_manifests: GraphitiArtifactManifestService | None = None

    def _exec(self, cypher: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        adapted = _DATETIME_PARAM_RE.sub(r"\1", cypher).replace("datetime()", "$now")
        out_params = dict(params)
        if "$now" in adapted and "now" not in out_params:
            out_params["now"] = falkor_now()
        return self.repo.execute(adapted, params=out_params)

    def activation_status(self) -> PublicationActivationStatus:
        blockers: list[str] = []
        if self.tombstone_digests is None:
            blockers.append("managed evidence-tombstone HMAC key ring is unavailable")
        elif not self.tombstone_digests.active_key_ids():
            blockers.append("evidence-tombstone HMAC key ring has no active keys")
        if self.artifact_manifests is None:
            blockers.append("created-only Graphiti artifact manifest is unavailable")
        return PublicationActivationStatus(enabled=not blockers, blockers=tuple(blockers))

    def require_activation(self) -> None:
        status = self.activation_status()
        if not status.enabled:
            raise PublicationActivationBlocked(
                "evidence publication intent activation blocked: " + "; ".join(status.blockers)
            )

    def begin(
        self,
        *,
        episode_uuid: str,
        namespace: str | None,
        expected_name: str,
        source_description: str,
        reference_time: datetime,
    ) -> PublicationIntent:
        self.require_activation()
        intent_key = publication_intent_key(episode_uuid)
        operation_id = publication_operation_id(episode_uuid)
        namespace_key = normalize_namespace(namespace)
        group_id = namespace_to_group_id(namespace_key)
        rows = self._exec(
            BEGIN_INTENT_CYPHER,
            params={
                "intent_key": intent_key,
                "operation_id": operation_id,
                "episode_uuid": episode_uuid,
                "namespace_key": namespace_key,
                "group_id": group_id,
                "expected_name": expected_name,
                "source_description": source_description,
                "reference_time": reference_time.isoformat(),
                "dispatch_token": str(uuidlib.uuid4()),
                "now": _now(),
            },
        )
        if len(rows) != 1:
            raise PublicationIntentError(
                f"publication intent {intent_key!r} was not uniquely persisted"
            )
        row = rows[0]
        return _intent_from_row(row, dispatch_allowed=bool(row.get("dispatch_allowed", False)))

    def get(self, episode_uuid: str) -> PublicationIntent | None:
        intent_key = publication_intent_key(episode_uuid)
        rows = self._exec(GET_INTENT_CYPHER, params={"intent_key": intent_key})
        if not rows:
            return None
        return _intent_from_row(rows[0], dispatch_allowed=False)

    def finalize_remote_outcome(
        self,
        intent: PublicationIntent,
        *,
        remote_episode_uuid: str | None,
    ) -> PublicationTransition:
        self.require_activation()
        assert self.tombstone_digests is not None
        assert self.artifact_manifests is not None
        active_key_ids = self.tombstone_digests.active_key_ids()
        probes = self.tombstone_digests.probes_for_publication(
            namespace_key=intent.namespace_key,
            queued_episode_uuid=intent.episode_uuid,
            remote_episode_uuid=remote_episode_uuid,
            operation_id=intent.operation_id,
        )
        probe_key_ids = {probe.key_id for probe in probes}
        raw_identities = {
            intent.episode_uuid,
            intent.operation_id,
            intent.intent_key,
            remote_episode_uuid or "",
        }
        probes_are_opaque = all(
            _OPAQUE_DIGEST_PATTERN.fullmatch(probe.digest) is not None
            and _KEY_ID_PATTERN.fullmatch(probe.key_id) is not None
            and probe.digest not in raw_identities
            for probe in probes
        )
        if not probes or probe_key_ids != set(active_key_ids) or not probes_are_opaque:
            raise PublicationActivationBlocked(
                "evidence publication intent activation blocked: tombstone probes do not "
                "cover every active HMAC key"
            )
        manifest = self.artifact_manifests.created_artifacts(
            intent=intent,
            remote_episode_uuid=remote_episode_uuid,
        )
        if not manifest.complete or not manifest.quarantine_safe:
            raise PublicationActivationBlocked(
                "evidence publication intent activation blocked: Graphiti artifact manifest "
                "does not prove complete created-only quarantine coverage"
            )
        if remote_episode_uuid is not None and remote_episode_uuid not in manifest.node_uuids:
            raise PublicationActivationBlocked(
                "evidence publication intent activation blocked: remote episode is absent "
                "from the created-artifact manifest"
            )
        rows = self._exec(
            FINALIZE_REMOTE_OUTCOME_CYPHER,
            params={
                "intent_key": intent.intent_key,
                "operation_id": intent.operation_id,
                "episode_uuid": intent.episode_uuid,
                "namespace_key": intent.namespace_key,
                "group_id": intent.group_id,
                "expected_name": intent.expected_name,
                "source_description": intent.source_description,
                "reference_time": intent.reference_time,
                "generation": intent.generation,
                "remote_episode_uuid": remote_episode_uuid,
                "tombstone_probes": [
                    {"digest": probe.digest, "key_id": probe.key_id} for probe in probes
                ],
                "artifact_node_uuids": list(manifest.node_uuids),
                "artifact_edge_uuids": list(manifest.edge_uuids),
                "lease_owner": intent.lease_owner,
                "lease_token": intent.lease_token,
                "lease_generation": intent.lease_generation,
                "now": falkor_now(),
                **tenant_scope_params(intent.namespace_key),
            },
        )
        if len(rows) != 1:
            raise PublicationIntentError(
                f"publication intent {intent.intent_key!r} could not transition under its fence"
            )
        row = rows[0]
        return PublicationTransition(
            intent_key=str(row.get("intent_key") or intent.intent_key),
            status=str(row.get("status") or QUARANTINED),
            resolved_episode_uuid=str(row.get("resolved_episode_uuid") or "") or None,
            candidate_count=int(row.get("candidate_count") or 0),
            tombstone_count=int(row.get("tombstone_count") or 0),
            reason=str(row.get("reason") or "") or None,
        )

    def claim_pending(
        self,
        *,
        owner_id: str,
        limit: int = 25,
        lease_seconds: int = 60,
    ) -> list[PublicationIntent]:
        self.require_activation()
        safe_limit = max(1, min(int(limit), 200))
        safe_lease_seconds = max(5, min(int(lease_seconds), 3600))
        lease_token = str(uuidlib.uuid4())
        now = falkor_now()
        lease_expires_at = falkor_future(seconds=safe_lease_seconds)
        query = claim_pending_cypher(FALKOR).replace(
            "datetime($now) + duration({seconds: $lease_seconds})", "$lease_expires_at"
        )
        rows = self._exec(
            query,
            params={
                "owner_id": owner_id,
                "lease_token": lease_token,
                "lease_expires_at": lease_expires_at,
                "limit": safe_limit,
                "now": now,
            },
        )
        return [_intent_from_row(row) for row in rows]

    def discover_exact_remote_uuids(self, intent: PublicationIntent) -> tuple[str, ...]:
        rows = self._exec(
            DISCOVER_EXACT_REMOTE_UUIDS_CYPHER,
            params={
                "episode_uuid": intent.episode_uuid,
                "expected_name": intent.expected_name,
                "group_id": intent.group_id,
                "source_description": intent.source_description,
                "reference_time": intent.reference_time,
                **tenant_scope_params(intent.namespace_key),
            },
        )
        values = rows[0].get("episode_uuids", []) if rows else []
        return tuple(sorted(str(value) for value in values if str(value)))

    def release_pending(self, intent: PublicationIntent) -> bool:
        rows = self._exec(
            RELEASE_PENDING_CYPHER,
            params={
                "intent_key": intent.intent_key,
                "lease_owner": intent.lease_owner,
                "lease_token": intent.lease_token,
                "lease_generation": intent.lease_generation,
                "now": falkor_now(),
            },
        )
        return bool(rows and int(rows[0].get("released") or 0) == 1)

    def reconcile_claim(self, intent: PublicationIntent) -> PublicationTransition | None:
        if intent.status != CLAIMED or not intent.lease_token:
            raise PublicationIntentError("reconcile_claim requires an active claimed lease")
        remote_uuids = self.discover_exact_remote_uuids(intent)
        if not remote_uuids:
            self.release_pending(intent)
            return None
        return self.finalize_remote_outcome(
            intent,
            remote_episode_uuid=remote_uuids[0] if len(remote_uuids) == 1 else None,
        )

    def fetch_episode_artifact(
        self,
        intent: PublicationIntent,
        remote_episode_uuid: str,
    ) -> EpisodeArtifact | None:
        rows = self._exec(
            FETCH_EPISODE_ARTIFACT_CYPHER,
            params={
                "remote_episode_uuid": remote_episode_uuid,
                "group_id": intent.group_id,
                "intent_key": intent.intent_key,
                **tenant_scope_params(intent.namespace_key),
            },
        )
        if len(rows) != 1:
            return None
        row = rows[0]
        resolved = str(row.get("resolved_episode_uuid") or "")
        if not resolved:
            return None
        return EpisodeArtifact(
            resolved_episode_uuid=resolved,
            entity_uuids=tuple(
                dict.fromkeys(
                    str(value) for value in (row.get("entity_uuids") or []) if value is not None and str(value)
                )
            ),
            edge_uuids=tuple(
                dict.fromkeys(
                    str(value) for value in (row.get("edge_uuids") or []) if value is not None and str(value)
                )
            ),
        )


@graph_operations("count_decisions")
class FalkorCountDecisionRepository:
    """Self-contained FalkorDBLite implementation of CountDecisionRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def occurrences_by_ids(
        self, namespace: str, assertion_ids: list[str], *, perceiver_version: str
    ) -> list[dict[str, Any]]:
        ids = [str(i) for i in assertion_ids if i]
        if not ids:
            return []
        rows = self._repo.execute(
            "MATCH (a:TypedAssertion) WHERE a.assertion_id IN $ids AND "
            + tenant_scope_cypher("a")
            + " AND "
            + _current("a")
            + " RETURN "
            + _OCCURRENCE_FIELDS
            + " ORDER BY a.valid_at ASC, a.assertion_id ASC",
            params={"ids": ids, "pv": str(perceiver_version), **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def counted_occurrences_for_subjects(
        self, namespace: str, subject_uuids: list[str], *, limit: int
    ) -> list[dict[str, Any]]:
        subjects = [str(s) for s in subject_uuids if s]
        if not subjects:
            return []
        rows = self._repo.execute(
            "MATCH (a:TypedAssertion) WHERE a.subject_uuid IN $subjects AND "
            + tenant_scope_cypher("a")
            + " AND "
            + _live("a")
            + " AND "
            + _counted("a")
            + " RETURN "
            + _OCCURRENCE_FIELDS
            + " ORDER BY a.valid_at ASC, a.assertion_id ASC LIMIT $limit",
            params={"subjects": subjects, "limit": int(limit), **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def related_counted_occurrences(
        self, namespace: str, probes: list[dict[str, Any]], *, limit: int
    ) -> list[dict[str, Any]]:
        payload = [
            {
                "id": str(p["id"]),
                "subject": str(p.get("subject_uuid") or ""),
                "kind": str(p.get("value_kind") or "").strip().lower(),
                "needles": [str(n).lower() for n in (p.get("needles") or []) if n],
            }
            for p in probes
        ]
        payload = [p for p in payload if p["subject"] and p["needles"]]
        if not payload:
            return []
        by_id: dict[str, dict[str, Any]] = {}
        probe_map: dict[str, list[str]] = {}
        for p in payload:
            rows = self._repo.execute(
                "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $subject AND "
                + tenant_scope_cypher("a")
                + " AND "
                + _live("a")
                + " AND "
                + _counted("a")
                + """ AND toLower(trim(coalesce(a.value_kind, ''))) = $kind
                  AND any(n IN $needles WHERE toLower(coalesce(a.count_family, '')) CONTAINS n
                          OR toLower(coalesce(a.count_object, '')) CONTAINS n
                          OR toLower(coalesce(a.attribute, '')) CONTAINS n)
                RETURN """
                + _OCCURRENCE_FIELDS
                + " ORDER BY a.valid_at DESC, a.assertion_id DESC LIMIT $limit",
                params={
                    "subject": p["subject"],
                    "kind": p["kind"],
                    "needles": p["needles"],
                    "limit": int(limit),
                    **tenant_scope_params(namespace),
                },
            )
            for r in rows:
                aid = str(r.get("assertion_id") or "")
                if aid not in by_id:
                    by_id[aid] = dict(r)
                    probe_map[aid] = []
                if p["id"] not in probe_map[aid]:
                    probe_map[aid].append(p["id"])
        out = [
            {"probe_ids": probe_map[aid], **row}
            for aid, row in by_id.items()
        ]
        out.sort(key=lambda r: (str(r.get("valid_at") or ""), str(r.get("assertion_id") or "")))
        return out

    def cosine_related_counted(
        self,
        namespace: str,
        probes: list[dict[str, Any]],
        *,
        embed_version: str,
        min_cosine: float,
        per_probe: int,
    ) -> list[dict[str, Any]]:
        payload = [
            {
                "id": str(p["id"]),
                "subject": str(p["subject_uuid"]),
                "kind": str(p.get("value_kind") or ""),
                "vec": [float(x) for x in p["vector"]],
            }
            for p in probes
            if p.get("vector")
        ]
        if not payload:
            return []

        def _cosine(a: list[float], b: list[float]) -> float | None:
            if len(a) != len(b) or not a:
                return None
            dot = sum(x * y for x, y in zip(a, b, strict=True))
            na = math.sqrt(sum(x * x for x in a))
            nb = math.sqrt(sum(y * y for y in b))
            if na <= 0.0 or nb <= 0.0:
                return None
            # Match Neo4j vector.similarity.cosine(): (1 + raw_cosine) / 2 in [0.0, 1.0].
            score = max(0.0, min(1.0, (1.0 + (dot / (na * nb))) / 2.0))
            # Round half away from zero like Cypher's round() on this non-negative score, so
            # ties match the graph queries instead of breaking on ~1e-8 float noise.
            return math.floor(score * 1000000.0 + 0.5) / 1000000.0

        out: list[dict[str, Any]] = []
        for p in payload:
            rows = self._repo.execute(
                "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $subject AND "
                + tenant_scope_cypher("a")
                + " AND "
                + _live("a")
                + """
                  AND a.count_status = 'counted' AND a.value_kind = $kind
                  AND a.assertion_id <> $pid AND a.count_key_embedding IS NOT NULL
                  AND a.count_key_embed_version = $ev
                RETURN a.count_key_embedding AS _emb, """
                + _OCCURRENCE_FIELDS,
                params={
                    "subject": p["subject"],
                    "kind": p["kind"],
                    "pid": p["id"],
                    "ev": str(embed_version),
                    **tenant_scope_params(namespace),
                },
            )
            hits: list[tuple[float, str, dict[str, Any]]] = []
            for r in rows:
                rec = dict(r)
                emb = rec.pop("_emb", None)
                if not isinstance(emb, list):
                    continue
                cos = _cosine([float(x) for x in emb], p["vec"])
                if cos is not None and cos >= float(min_cosine):
                    hits.append((cos, str(rec.get("assertion_id") or ""), rec))
            hits.sort(key=lambda item: (-item[0], item[1]))
            for cos, _aid, rec in hits[: int(per_probe)]:
                out.append({"probe_id": p["id"], "cosine": cos, **rec})
        return out

    def undecided_occurrences(
        self, namespace: str, *, perceiver_version: str, limit: int
    ) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            "MATCH (a:TypedAssertion) WHERE "
            + tenant_scope_cypher("a")
            + " AND "
            + _live("a")
            + "\n"
            + _decidable("a")
            + "AND a.count_status IS NULL RETURN "
            + _OCCURRENCE_FIELDS
            + " ORDER BY a.valid_at ASC, a.assertion_id ASC LIMIT $limit",
            params={
                "pv": str(perceiver_version),
                "limit": int(limit),
                **tenant_scope_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def redecide_occurrences(
        self,
        namespace: str,
        *,
        perceiver_version: str,
        max_attempts: int,
        limit: int,
        exclude_run_id: str = "",
        cooldown_s: int | None = None,
    ) -> list[dict[str, Any]]:
        cooled = cooldown_s is not None
        cooled_clause = (
            " AND (a.count_decided_at IS NULL OR a.count_decided_at < $cutoff) "
            if cooled
            else ""
        )
        params: dict[str, Any] = {
            "pv": str(perceiver_version),
            "exclude_run_id": str(exclude_run_id or ""),
            "max": int(max_attempts),
            "limit": int(limit),
            **tenant_scope_params(namespace),
        }
        if cooled and cooldown_s is not None:
            params["cutoff"] = falkor_cutoff(seconds=int(cooldown_s))
        rows = self._repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")} AND {_live("a")}
            {_decidable("a")}AND coalesce(a.count_run_id, '') <> $exclude_run_id
              AND coalesce(a.count_attempts, 0) < $max {cooled_clause}
              AND a.count_status IN ['uncertain', 'repeat', 'same_event']
            OPTIONAL MATCH (t:TypedAssertion {{assertion_id: a.count_target_id}})
            WHERE {_counted("t")} AND t.subject_uuid = a.subject_uuid
              AND {tenant_scope_cypher("t")} AND {_live("t")}
            WITH a, count(t) AS live_targets
            WHERE a.count_status = 'uncertain'
               OR (a.count_status IN ['repeat', 'same_event'] AND live_targets = 0)
            RETURN {_OCCURRENCE_FIELDS}
            ORDER BY a.valid_at ASC, a.assertion_id ASC
            LIMIT $limit
            """,
            params=params,
        )
        return [dict(r) for r in rows]

    def pending_decision_namespaces(
        self,
        *,
        perceiver_version: str,
        max_attempts: int,
        cooldown_s: int,
        limit: int,
    ) -> list[str]:
        rows = self._repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {_live("a")}
            {_decidable("a")}AND (a.count_status IS NULL
                  OR a.count_status IN ['uncertain', 'repeat', 'same_event'])
            OPTIONAL MATCH (t:TypedAssertion {{assertion_id: a.count_target_id}})
            WHERE {_counted("t")} AND t.subject_uuid = a.subject_uuid
              AND coalesce(t.namespace, t.group_id, '') = coalesce(a.namespace, a.group_id, '')
              AND {_live("t")}
            WITH a, count(t) AS live_targets
            WHERE a.count_status IS NULL
               OR (coalesce(a.count_attempts, 0) < $max
                   AND (a.count_decided_at IS NULL OR a.count_decided_at < $cutoff)
                   AND (a.count_status = 'uncertain'
                        OR (a.count_status IN ['repeat', 'same_event'] AND live_targets = 0)))
            RETURN DISTINCT a.namespace AS namespace
            ORDER BY namespace
            LIMIT $limit
            """,
            params={
                "pv": str(perceiver_version),
                "max": int(max_attempts),
                "cutoff": falkor_cutoff(seconds=int(cooldown_s)),
                "limit": int(limit),
            },
        )
        return [str(r["namespace"]) for r in rows if r.get("namespace") is not None]

    def record_count_decisions(
        self,
        namespace: str,
        decisions: list[dict[str, Any]],
        *,
        perceiver_version: str,
        run_id: str,
        incarnation: Any,
        epoch: int,
        swaps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        dec_payloads = [
            {"assertion_id": str(d["assertion_id"]), **_payload(d)} for d in decisions
        ]
        swap_payloads = [
            {
                "candidate_id": str(s["candidate_id"]),
                "target_id": str(s["target_id"]),
                **_payload(s),
            }
            for s in (swaps or [])
        ]
        rows = self._repo.execute(
            f"""
            OPTIONAL MATCH (w:CountingConsolidationWatermark {{group_id: $ns}})
            WHERE w.owner = $run_id AND w.incarnation = $inc AND w.epoch = $epoch
            WITH w IS NOT NULL AS fence_ok
            CALL {{
                WITH fence_ok
                UNWIND CASE WHEN fence_ok THEN $decisions ELSE [] END AS d
                MATCH (a:TypedAssertion {{assertion_id: d.assertion_id}})
                WHERE {tenant_scope_cypher("a")} AND {_live("a")}
                {_decidable("a", "fence_ok", "d")}AND (a.count_status IS NULL OR d.redecide)
                      AND (d.subject IS NULL OR a.subject_uuid = d.subject)
                SET {_SET_DECISION_FALKOR}
                RETURN count(a) AS written
            }}
            CALL {{
                WITH fence_ok
                UNWIND CASE WHEN fence_ok THEN $swaps ELSE [] END AS d
                MATCH (a:TypedAssertion {{assertion_id: d.candidate_id}})
                WHERE {tenant_scope_cypher("a")} AND {_live("a")}
                {_decidable("a", "fence_ok", "d")}AND (a.count_status IS NULL OR d.redecide)
                      AND (d.subject IS NULL OR a.subject_uuid = d.subject)
                MATCH (t:TypedAssertion {{assertion_id: d.target_id}})
                WHERE {tenant_scope_cypher("t")} AND {_current("t")}
                      AND t.count_status = 'counted' AND t.subject_uuid = a.subject_uuid
                      AND t.assertion_id <> a.assertion_id
                SET t.count_status = d.status, t.count_target_id = a.assertion_id,
                    t.count_vote = d.vote, t.count_reason = 'swapped_later',
                    t.count_decided_at = $now, t.count_run_id = $run_id
                WITH a, d, {{status: 'counted', target_id: null, family: d.family, vote: d.vote,
                            reason: d.reason, truncated: false, key_embedding: d.key_embedding,
                            embed_version: d.embed_version}} AS d2
                WITH a, d2 AS d
                SET {_SET_DECISION_FALKOR}
                RETURN count(a) AS swapped
            }}
            RETURN fence_ok, written, swapped
            """,
            params={
                "ns": counting_namespace_key(namespace),
                "pv": str(perceiver_version),
                "run_id": str(run_id),
                "inc": str(incarnation),
                "epoch": int(epoch),
                "decisions": dec_payloads,
                "swaps": swap_payloads,
                "now": falkor_now(),
                **tenant_scope_params(namespace),
            },
        )
        if not rows:
            return {"fence_ok": False, "written": 0, "swapped": 0}
        return {
            "fence_ok": bool(rows[0].get("fence_ok")),
            "written": int(rows[0].get("written") or 0),
            "swapped": int(rows[0].get("swapped") or 0),
        }


# Retire guards for one node. ``v`` must be a MATCH/WITH/UNWIND-bound node, never the iteration
# variable of a list-predicate lambda: FalkorDB does not bind a lambda variable inside the pattern
# comprehensions of the retention terms (#1229). Project per node first, then fold.
def _retire_guards_falkor(v: str) -> str:
    return (
        f"({non_derived_view_cypher(v)} "
        f"AND {non_structural_memory_cypher(v)} "
        f"AND {destructive_retention_allowed_cypher(v, native=True)} "
        f"AND ({v}['erased_at'] IS NULL "
        f"AND coalesce({v}.processing_substage, '') <> 'deleted_by_user') "
        f"AND NOT coalesce({v}.user_flagged, false) "
        f"AND coalesce({v}.scope, 'PERSISTENT') <> 'CANDIDATE' "
        f"AND NOT ({v}:Episodic AND coalesce({v}.processing_state, '') IN ['PENDING', 'ENRICHING']))"
    )


def nominate_retire_candidates_falkor(
    execute: Any,
    *,
    episode_pair_match: str,
    tenant_params: dict[str, Any],
    idle_days: int,
    max_edge_count: int,
    scan_cap: int,
) -> list[dict[str, Any]]:
    recency = memory_recency_cypher("n", native=True)
    query = f"""
    MATCH (n)
    WHERE (n:Entity OR n:Episodic)
      AND {tenant_scope_cypher("n")}
    WITH n,
         (NOT {memory_retired_cypher("n", native=True)} AND {_retire_guards_falkor("n")}) AS _n_ok
    WHERE _n_ok
    {row_erasure_gate_cypher("n", "n")}
    {episode_pair_match}
    OPTIONAL MATCH (_em:ErasureMarker)
    WHERE _em.subject_uuid IN [x IN nodes | x.uuid]
    WITH n, nodes, count(_em) AS _em_cnt
    UNWIND nodes AS x
    WITH n, nodes, _em_cnt, x, ({_retire_guards_falkor("x")}) AS _x_ok
    WITH n, nodes, _em_cnt, collect(_x_ok) AS _x_oks
    WHERE _em_cnt = 0 AND all(ok IN _x_oks WHERE ok)
    RETURN n.uuid AS uuid, [x IN nodes | x.uuid] AS pair_uuids, labels(n) AS labels, n.type AS type,
           n.content AS content, n.summary AS summary, n.name AS name,
           toString(n.created_at) AS created_at,
           ({recency} IS NOT NULL AND {recency} < $idle_cutoff
            AND coalesce(toInteger(n.edge_count), 0) < $max_edge_count) AS idle,
           CASE WHEN n.target_date IS NOT NULL AND n.target_date < $today
                THEN true ELSE false END AS target_date_passed
    ORDER BY {recency} ASC, n.uuid
    LIMIT $scan_cap
    """
    return execute(
        query,
        {
            **tenant_params,
            "idle_cutoff": falkor_cutoff(days=idle_days),
            "today": datetime.now(UTC).date().isoformat(),
            "max_edge_count": int(max_edge_count),
            "scan_cap": int(scan_cap),
        },
    )
