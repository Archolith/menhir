"""Self-contained FalkorDBLite repositories for Candidate, Verifier, Reversion, and EpisodeMaintenance."""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import uuid4

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.infrastructure.claim_reread_block import (
    claim_reread_blocked_turn_filter,
    claim_reread_blocked_turns_block,
)
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.namespace import (
    namespace_to_group_id,
    silo_key_cypher,
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.erased_keys import CANDIDATE_KEY, candidate_stored_key
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.preference import Preference, preference_key
from menhir.domain.structured_candidate import StructuredCandidate
from menhir.infrastructure.candidate_repository import (
    normalize_candidate_inputs, pending_candidate_refresh, _with_structured, review_params, preference_result, withheld_candidate,
)
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    RETRY_STATE_RESET_SET,
    non_derived_view_cypher,
)
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    Departure,
    departures_for_rows,
    record_departures,
)
from menhir.infrastructure.erasure_fence import fence_key_cypher
from menhir.infrastructure.erase_refusal import refusing_erased_promotion, refusing_erased_writes
from menhir.infrastructure.erasure_fence_cypher import (
    WITHHELD_REASON, episode_erasure_lookup_cypher, row_erasure_gate_cypher,
)
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.publish_fence import NEW_TEXT, CopyFenced, execute_copy_fenced
from menhir.infrastructure.episode_maintenance import _ORPHAN_EPISODE_MIN_AGE_DAYS
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now
from menhir.infrastructure.verifier_repository import (
    legacy_verifier_keys_for,
    select_verifier_candidate,
    verifier_candidate_cypher,
    verifier_key_for,
    verifier_namespace_cypher,
)


@graph_operations("candidates")
class FalkorCandidateRepository:
    """Self-contained FalkorDBLite implementation of CandidateRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def create_candidate(
        self,
        *,
        source: str,
        cluster_id: str,
        content: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | str | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
        structured: StructuredCandidate | None = None,
        preference: Preference | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        now = falkor_now()
        normalized = normalize_candidate_inputs(
            content=content,
            source=source,
            cluster_id=cluster_id,
            label=label,
            kind=kind,
            candidate_type=candidate_type,
            type=type,
            evidence_strength=evidence_strength,
            distinct_sessions=distinct_sessions,
            first_seen=first_seen,
            last_seen=last_seen,
            notes=notes,
            source_confidence=source_confidence,
            namespace=namespace,
            now=now,
        )
        structured_json = structured.to_json() if structured is not None else None
        node_uuid = str(uuid4())
        query = """
            MERGE (n:Entity {
                source: $source,
                candidate_cluster_id: $cluster_id,
                namespace: $stamped_namespace
            })
            ON CREATE SET
                n.uuid = $uuid,
                n.name = $name,
                n.summary = '',
                n.content = $content,
                n.group_id = $group_id,
                n.namespace = $stamped_namespace,
                n.type = $type,
                n.scope = 'CANDIDATE',
                n.candidate_source = $source,
                n.candidate_kind = $kind,
                n.candidate_type = $candidate_type,
                n.candidate_label = $label,
                n.candidate_evidence_strength = $evidence_strength,
                n.candidate_distinct_sessions = $distinct_sessions,
                n.candidate_first_seen = $first_seen,
                n.candidate_last_seen = $last_seen,
                n.candidate_notes = $notes,
                n.candidate_structured = $structured_json,
                n.preference_json = $preference_json,
                n.preference_key = $preference_key,
                n.preference_explicit = $preference_explicit,
                n.candidate_projects = $candidate_projects,
                n.approval_state = CASE WHEN $structured_json IS NULL THEN null ELSE 'pending' END,
                n.source_confidence = $source_confidence,
                n.user_flagged = false,
                n.created_at = $now,
                n.last_accessed = $now,
                n.freshness = 'ACTIVE',
                n.edge_count = 0,
                n.sharpness = 0.0
            ON MATCH SET
                n.candidate_source = coalesce(n.candidate_source, $source),
                n.candidate_projects = CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL
                    AND $preference_json IS NULL THEN coalesce($candidate_projects, n.candidate_projects)
                    ELSE n.candidate_projects END,
                n.candidate_evidence_strength =
                    CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL AND $preference_json IS NULL
                         AND coalesce(n.approval_state, '') <> 'done' THEN $evidence_strength
                         ELSE n.candidate_evidence_strength END,
                n.candidate_distinct_sessions =
                    CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL AND $preference_json IS NULL
                         AND coalesce(n.approval_state, '') <> 'done' THEN $distinct_sessions
                         ELSE n.candidate_distinct_sessions END,
                n.candidate_last_seen =
                    CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL AND $preference_json IS NULL
                         AND coalesce(n.approval_state, '') <> 'done' THEN $last_seen
                         ELSE n.candidate_last_seen END,
                n.candidate_notes =
                    CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL AND $preference_json IS NULL
                         AND coalesce(n.approval_state, '') <> 'done' THEN $notes ELSE n.candidate_notes END,
                n.last_accessed =
                    CASE WHEN n.scope = 'CANDIDATE' AND n.preference_json IS NULL AND $preference_json IS NULL
                         AND coalesce(n.approval_state, '') <> 'done' THEN $now ELSE n.last_accessed END
            RETURN
                n.uuid AS uuid,
                n.scope AS scope,
                n.candidate_cluster_id AS cluster_id,
                n.candidate_evidence_strength AS evidence_strength,
                n.candidate_distinct_sessions AS distinct_sessions,
                n.created_at AS created_at,
                n.candidate_last_seen AS last_seen,
                n.candidate_structured AS stored_structured,
                n.candidate_revision AS candidate_revision,
                n.content = $content AS content_matches,
                n.preference_json AS stored_preference,
                n.approval_state AS approval_state
            """
        write_params = {
            "source": normalized.source,
            "cluster_id": cluster_id,
            "stamped_namespace": normalized.stamped_namespace,
            "group_id": normalized.group_id,
            "uuid": node_uuid,
            "expected_revision": expected_revision,
            "name": normalized.name,
            "content": normalized.content,
            "type": "PREFERENCE" if preference is not None else normalized.type,
            "kind": normalized.kind,
            "candidate_type": normalized.candidate_type,
            "label": normalized.label,
            "evidence_strength": normalized.evidence_strength,
            "distinct_sessions": normalized.distinct_sessions,
            "first_seen": normalized.first_seen,
            "last_seen": normalized.last_seen,
            "notes": normalized.notes,
            "structured_json": structured_json,
            "preference_json": preference.to_json() if preference is not None else None,
            "preference_key": preference_key(normalized.content) if preference is not None else None,
            "preference_explicit": preference.explicit if preference is not None else None,
            "candidate_projects": (
                json.dumps(preference.source_projects) if preference and preference.source_projects is not None
                else json.dumps(source_projects) if source_projects is not None else None
            ),
            "source_confidence": normalized.source_confidence,
            "now": now,
        }

        if update_only:
            query = pending_candidate_refresh(falkor=True)

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            return list(tx.execute(query, params=write_params))

        retry_key = candidate_stored_key(
            normalized.stamped_namespace, normalized.source, normalized.cluster_id
        )
        with refusing_erased_writes():
            rows = execute_copy_fenced(
                self._repo,
                normalize_namespace(normalized.stamped_namespace),
                NEW_TEXT,
                (),
                work,
                retry_keys=[(CANDIDATE_KEY, retry_key)],
            )
        if update_only and not rows:
            return {"skipped": True, "created": False, "cluster_id": cluster_id}
        row = dict(rows[0]) if rows else {"uuid": node_uuid, "scope": "CANDIDATE"}
        row["created"] = row.get("uuid") == node_uuid
        preference_result(row, preference)
        stored_structured = row.pop("stored_structured", None)
        row["structured_conflict"] = bool(
            not row["created"] and stored_structured != structured_json
        )
        return row

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool:
        now = falkor_now()
        ns = str(namespace).strip() if namespace is not None else ""
        # FalkorDBLite is an embedded store: a single process holds the exclusive file lock, and
        # every write dispatches through one RLock-guarded client, so writes are serialized per
        # process and no per-node review lock (Neo4j's _REVIEW_LOCK) is needed here.
        # vecf32 is required: a list-typed name_embedding fails vec.cosineDistance for the whole
        # name-vector search, not just this node (#1225).
        query = f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
              AND n.candidate_structured IS NULL
              AND {tenant_scope_cypher("n")}
            SET n.scope = 'PERSISTENT',
                n.freshness = 'ACTIVE',
                n.promoted_at = $now,
                n.last_accessed = $now,
                n.summary = CASE WHEN trim(coalesce(n.summary, '')) = ''
                                 THEN left(coalesce(n.content, ''), 1000) ELSE n.summary END
            FOREACH (_ IN CASE WHEN $emb IS NULL THEN [] ELSE [1] END |
                SET n.name_embedding = vecf32($emb))
            RETURN count(n) AS promoted
            """
        params = {
            **review_params(uuid),
            "now": now,
            "emb": name_embedding,
            **tenant_scope_params(ns or None),
        }

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            return list(tx.execute(query, params=params))

        node_uuid = uuid.partition("@")[0]
        with refusing_erased_promotion():
            try:
                rows = execute_copy_fenced(
                    self._repo, None, NEW_TEXT, (node_uuid,), work, key_from_uuid=node_uuid
                )
            except CopyFenced as fenced:
                if fenced.reason != "key_node_missing":
                    raise
                return False
        return bool(rows and int(rows[0].get("promoted", 0)) > 0)

    def reject_candidate(
        self, uuid: str, *, namespace: str | None = None, reject_token: str | None = None
    ) -> bool:
        """Reject: DETACH DELETE a CANDIDATE node. Returns True if one was removed.

        Guarded on scope='CANDIDATE' so only review-tier nodes can be deleted here, and on the
        caller's silo when ``namespace`` is supplied. A non-structured candidate is always
        rejectable. A structured one is rejectable only while it owns no evidence episode
        (``approval_episode_uuid`` null and ``approval_episode_uuids`` empty) and its
        ``approval_state`` is 'pending'/'failed' (or unset), or while it is 'rejecting' under the
        ``reject_token`` this caller began the reject with - so a candidate mid-approval, or one
        whose episode another reject is erasing, is never deleted out from under it.
        """
        ns = str(namespace).strip() if namespace is not None else ""
        # Read the node's fence key under the caller's tenant scope BEFORE the delete, and record
        # the namespace it belonged to (#895). A missing node records nothing and deletes
        # nothing, and a recording failure propagates rather than deleting without a record.
        fence_rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE {tenant_scope_cypher("n")}
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
            RETURN {fence_key_cypher("n")} AS fence_key
            """,
            {**review_params(uuid), **tenant_scope_params(ns or None)},
        )
        fence_key = str(fence_rows[0].get("fence_key") or "").strip() if fence_rows else ""
        if not fence_key:
            return False
        record_departures([Departure(uuid.partition("@")[0], fence_key, KIND_NODE)])
        # Falkor writes are serialized per process (embedded store + exclusive file lock), so no
        # Neo4j-style _REVIEW_LOCK is needed here.
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
              AND (n.candidate_structured IS NULL
                   OR (coalesce(n.approval_state, 'pending') IN ['pending', 'failed']
                       AND n.approval_episode_uuid IS NULL
                       AND size(coalesce(n.approval_episode_uuids, [])) = 0)
                   OR (n.approval_state = 'rejecting'
                       AND $reject_token IS NOT NULL
                       AND n.approval_reject_token = $reject_token))
              AND {tenant_scope_cypher("n")}
            WITH n, n.uuid AS removed
            DETACH DELETE n
            RETURN count(removed) AS rejected
            """,
            {**review_params(uuid), "reject_token": reject_token, **tenant_scope_params(ns or None)},
        )
        return bool(rows and int(rows[0].get("rejected", 0)) > 0)

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.scope = 'CANDIDATE'
              AND ($source IS NULL OR n.source = $source)
              AND coalesce(n.approval_state, '') <> 'done'
              AND {tenant_scope_cypher("n")}
            {row_erasure_gate_cypher("n", "n")}
            RETURN
                n.uuid AS uuid,
                n.name AS name,
                n.content AS content,
                n.source AS source,
                coalesce(n.namespace, n.group_id) AS namespace,
                n.candidate_cluster_id AS cluster_id,
                n.candidate_kind AS kind,
                n.candidate_type AS type,
                n.type AS memory_type,
                n.candidate_label AS label,
                n.candidate_evidence_strength AS evidence_strength,
                n.candidate_distinct_sessions AS distinct_sessions,
                n.candidate_first_seen AS first_seen,
                n.candidate_last_seen AS last_seen,
                n.candidate_notes AS notes,
                n.candidate_structured AS structured_json,
                n.candidate_revision AS candidate_revision,
                n.preference_json AS preference_json,
                n.candidate_projects AS candidate_projects,
                n.approval_state AS approval_state,
                n.approval_error AS approval_error,
                n.created_at AS created_at
            ORDER BY coalesce(n.candidate_last_seen, n.created_at) DESC
            LIMIT $limit
            """,
            {"source": source, "limit": safe_limit, **tenant_scope_params(ns or None)},
        )
        return [_with_structured(dict(r)) for r in rows]

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
              AND {tenant_scope_cypher("n")}
            {episode_erasure_lookup_cypher("n")}
            RETURN
                {WITHHELD_REASON} AS withheld,
                n.uuid AS uuid,
                n.name AS name,
                n.content AS content,
                n.source AS source,
                coalesce(n.namespace, n.group_id) AS namespace,
                n.candidate_cluster_id AS cluster_id,
                n.candidate_kind AS kind,
                n.candidate_type AS type,
                n.type AS memory_type,
                n.candidate_label AS label,
                n.candidate_evidence_strength AS evidence_strength,
                n.candidate_distinct_sessions AS distinct_sessions,
                n.candidate_first_seen AS first_seen,
                n.candidate_last_seen AS last_seen,
                n.candidate_notes AS notes,
                n.candidate_structured AS structured_json,
                n.candidate_revision AS candidate_revision,
                n.preference_json AS preference_json,
                n.candidate_projects AS candidate_projects,
                n.approval_state AS approval_state,
                n.approval_error AS approval_error,
                n.created_at AS created_at
            """,
            {**review_params(uuid), **tenant_scope_params(ns or None)},
        )
        return withheld_candidate(_with_structured(dict(rows[0]))) if rows else None


@graph_operations("verifiers")
class FalkorVerifierRepository:
    """Self-contained FalkorDBLite implementation of VerifierRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def upsert_verifier(
        self,
        *,
        kind: str,
        params: dict[str, Any],
        register_subject: str,
        register_counter: str,
        namespace: str = "agent-status",
    ) -> str:
        """Canonical Neo4j-shaped verifier node (#1252), with guarded legacy adoption.

        Selection is decided in Python from a phase-1 read
        (:func:`select_verifier_candidate`, shared with the Neo4j repository): a
        stored conflicting key disqualifies (even an old ``:Verifier``), keyless
        nodes need the complete normalized binding, an existing canonical node is
        returned untouched, and ambiguity fails before any mutation. A legacy
        ``:Verifier`` is relabelled in place only when its edges are safe.
        """
        key = verifier_key_for(kind, params, register_subject, register_counter)
        legacy_keys = legacy_verifier_keys_for(
            namespace, kind, params, register_subject, register_counter
        )
        normalized = normalize_namespace(namespace)
        stamped = stamped_namespace(normalized)
        now = falkor_now()
        write_params: dict[str, Any] = {
            "key": key,
            "uuid": str(uuid4()),
            "kind": kind,
            "params": json.dumps(params, sort_keys=True),
            "subject": register_subject,
            "counter": register_counter,
            "ns": normalized,
            "ns_stamped": stamped,
            "group_id": namespace_to_group_id(normalized),
            "name": f"verifier: {register_subject}.{register_counter} <- {kind}",
            "now": now,
        }
        candidates = self._repo.execute(
            verifier_candidate_cypher(),
            {
                "key": key,
                "legacy_keys": legacy_keys,
                "kind": kind,
                "subject": register_subject,
                "counter": register_counter,
                "ns": normalized,
            },
        )
        decision, candidate = select_verifier_candidate(
            candidates,
            kind=kind,
            params=params,
            register_subject=register_subject,
            register_counter=register_counter,
            key=key,
            legacy_keys=legacy_keys,
            ns_normalized=normalized,
            ns_stamped=stamped,
        )
        if candidate is not None:
            if decision == "canonical":
                # A previous copy-based migration may have stopped after CREATE.
                # Never report a split identity as successfully migrated.
                if sum(row.get("uuid") == candidate["uuid"] for row in candidates) != 1:
                    raise RuntimeError(f"duplicate verifier UUID: {candidate['uuid']}")
                return str(candidate["uuid"])
            return self._adopt_verifier(candidate, write_params)
        rows = self._repo.execute(
            """
            MERGE (v:Entity {is_verifier: true, verifier_key: $key, namespace: $ns_stamped})
            ON CREATE SET
                v.uuid = $uuid,
                v.verifier_kind = $kind,
                v.verifier_params = $params,
                v.register_subject = $subject,
                v.register_counter = $counter,
                v.group_id = $group_id,
                v.namespace = $ns_stamped,
                v.name = $name,
                v.created_at = $now
            RETURN v.uuid AS uuid
            """,
            write_params,
        )
        return str(rows[0]["uuid"]) if rows else ""

    def _adopt_verifier(self, candidate: dict[str, Any], params: dict[str, Any]) -> str:
        """Validate and relabel the original node in one native write.

        Recheck the selected identity and edge policy inside the write. No node or
        relationship is replaced, so a lost reply is safe to retry by binding key.
        """
        uuid = str(candidate["uuid"])
        rows = self._repo.execute(
            f"""
            MATCH (node {{uuid: $adopt_uuid}})
            WITH collect(node) AS matches
            WHERE size(matches) = 1
            WITH matches[0] AS v
            WHERE $expected_label IN labels(v)
              AND ({verifier_namespace_cypher('v')}) = $ns
              AND (v.verifier_key = $stored_key OR
                   (v.verifier_key IS NULL AND $stored_key IS NULL
                    AND coalesce(v.verifier_kind, v.kind) = $kind
                    AND v.register_subject = $subject
                    AND v.register_counter = $counter
                    AND coalesce(v.verifier_params, v.params_json) = $stored_params))
            OPTIONAL MATCH (peer:Entity {{verifier_key: $key, is_verifier: true}})
            WHERE peer <> v AND ({verifier_namespace_cypher('peer')}) = $ns
            WITH v, count(peer) AS competing
            WHERE competing = 0
            OPTIONAL MATCH (other)-[rel]->(v)
            WITH v, count(rel) AS incoming,
                 sum(CASE WHEN rel IS NULL THEN 0
                          WHEN type(rel) = 'VERIFIED_BY'
                          AND 'Entity' IN labels(other)
                          AND ({silo_key_cypher('other')}) = $ns
                     THEN 1 ELSE 0 END) AS allowed
            WHERE $expected_label = 'Entity' OR incoming = allowed
            OPTIONAL MATCH (v)-[outgoing]->()
            WITH v, count(outgoing) AS outgoing_count
            WHERE $expected_label = 'Entity' OR outgoing_count = 0
            SET v:Entity
            SET v.is_verifier = true,
                v.verifier_key = $key,
                v.verifier_kind = $kind,
                v.verifier_params = $params,
                v.register_subject = $subject,
                v.register_counter = $counter,
                v.group_id = $group_id,
                v.namespace = $ns_stamped,
                v.name = coalesce(v.name, $name),
                v.created_at = coalesce(v.created_at, $now)
            REMOVE v.kind, v.params_json
            REMOVE v:Verifier
            RETURN v.uuid AS uuid
            """,
            {
                **params,
                "adopt_uuid": uuid,
                "expected_label": "Verifier" if "Verifier" in candidate["labels"] else "Entity",
                "stored_key": candidate.get("verifier_key"),
                "stored_params": candidate.get("params_json"),
            },
        )
        if not rows or len(rows) != 1 or rows[0].get("uuid") != uuid:
            raise RuntimeError(
                f"refusing to adopt legacy verifier {uuid}: changed identity, competing binding or unsafe edges"
            )
        return uuid

    def link_reference(self, *, belief_uuid: str, register_uuid: str) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            f"""
            MATCH (b:Entity {{uuid: $b}}), (r:Entity {{uuid: $r}})
            WHERE ({verifier_namespace_cypher('b')}) = ({verifier_namespace_cypher('r')})
            MERGE (b)-[rel:REFERENCES]->(r)
            ON CREATE SET rel.created_at = $now
            RETURN count(rel) AS c
            """,
            {"b": belief_uuid, "r": register_uuid, "now": now},
        )
        return bool(rows and int(rows[0].get("c") or 0) > 0)

    def list_verifiers(self) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (v:Entity {is_verifier: true})
            RETURN v.uuid AS uuid,
                   v.verifier_kind AS verifier_kind,
                   v.verifier_params AS verifier_params,
                   v.register_subject AS register_subject,
                   v.register_counter AS register_counter,
                   v.namespace AS namespace
            """,
            params={},
        )
        return [dict(r) for r in rows]

    def ensure_verified_edge(self, *, register_uuid: str, verifier_uuid: str) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            f"""
            MATCH (r:Entity {{uuid: $r}}), (v:Entity {{uuid: $v}})
            WHERE ({verifier_namespace_cypher('r')}) = ({verifier_namespace_cypher('v')})
            MERGE (r)-[rel:VERIFIED_BY]->(v)
            ON CREATE SET rel.created_at = $now
            RETURN count(rel) AS c
            """,
            {"r": register_uuid, "v": verifier_uuid, "now": now},
        )
        return bool(rows and int(rows[0].get("c") or 0) > 0)

    def stamp_verifier(
        self, *, verifier_uuid: str, value: float, display: str, at: str
    ) -> None:
        self._repo.execute(
            """
            MATCH (v:Entity {uuid: $v})
            SET v.last_verified_at = $at,
                v.last_value = $value,
                v.last_display = $display,
                v.last_probe_at = $at,
                v.last_probe_status = 'refreshed'
            """,
            {"v": verifier_uuid, "value": float(value), "display": display, "at": at},
        )

    def stamp_probe(self, *, verifier_uuid: str, status: str, at: str) -> None:
        """Record an attempt independently of last successful verification; no values/errors."""
        if status not in {"pending", "error", "source_unavailable", "skipped_unknown_kind"}:
            raise ValueError("Probe status cannot assert successful verification")
        self._repo.execute(
            """
            MATCH (v:Entity {uuid: $v})
            SET v.last_probe_status = $status,
                v.last_probe_at = $at
            """,
            {"v": verifier_uuid, "status": status, "at": at},
        )

    def flag_referencing_beliefs(
        self, *, verifier_uuid: str, new_value: float, display: str, at: str
    ) -> int:
        rows = self._repo.execute(
            f"""
            MATCH (v:Entity {{uuid: $v}})<-[:VERIFIED_BY]-(reg:Entity)
                  <-[:REFERENCES|REFERENCES_REGISTER]-(b:Entity)
            WHERE {non_derived_view_cypher('b')}
              AND ({verifier_namespace_cypher('b')}) = ({verifier_namespace_cypher('v')})
              AND ({verifier_namespace_cypher('reg')}) = ({verifier_namespace_cypher('v')})
            SET b.needs_review = true,
                b.review_reason = ('verifier value changed to ' + $display),
                b.review_flagged_at = $at
            RETURN count(DISTINCT b) AS flagged
            """,
            {"v": verifier_uuid, "display": display, "at": at},
        )
        return int(rows[0].get("flagged") or 0) if rows else 0


@graph_operations("reversion")
class FalkorReversionRepository:
    """Self-contained FalkorDBLite implementation of PerceptionReversionRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def scalar_prior_version_rows(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int
    ) -> list[dict[str, Any]]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids or perceiver_rank <= 0:
            return []
        rows = self._repo.execute(
            f"""
            MATCH (:TypedAssertionHead)-[:CURRENT]->(a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")}
              AND coalesce(a.claim_ordinal, 0) = 0
              AND a.episode_uuid IN $turn_ids
              AND coalesce(a.evidence_tier, 'agent') = 'agent'
              AND coalesce(a.perceiver_rank, 0) < $rank
            RETURN a.assertion_id AS assertion_id, a.episode_uuid AS episode_uuid,
                   a.span_start AS span_start, a.span_end AS span_end,
                   a.subject_uuid AS subject_uuid,
                   coalesce(a.binding_pending, false) AS binding_pending
            ORDER BY a.episode_uuid, a.span_start, a.assertion_id
            """,
            params={
                "turn_ids": ids,
                "rank": int(perceiver_rank),
                **tenant_scope_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def scalar_owed_subjects(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int
    ) -> list[str]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids or perceiver_rank <= 0:
            return []
        rows = self._repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")}
              AND coalesce(a.claim_ordinal, 0) = 0
              AND a.episode_uuid IN $turn_ids
              AND a.retired_reason = 'scalar_reversion'
              AND a.retired_by_rank = $rank
              AND NOT coalesce(a.binding_pending, false)
            RETURN collect(DISTINCT a.subject_uuid) AS subjects
            """,
            params={
                "turn_ids": ids,
                "rank": int(perceiver_rank),
                **tenant_scope_params(namespace),
            },
        )
        return sorted({str(s) for s in ((rows[0]["subjects"] if rows else None) or []) if s})

    def scalar_current_version_spans(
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
        rows = self._repo.execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")}
              AND coalesce(a.claim_ordinal, 0) = 0
              AND a.episode_uuid IN $turn_ids
              AND a.perceiver_version = $pv
              AND NOT coalesce(a.binding_pending, false)
            OPTIONAL MATCH (h:TypedAssertionHead)-[:CURRENT]->(a)
            WITH a, count(h) AS current_heads
            WHERE current_heads > 0 OR a.assertion_id IN $include
            RETURN a.assertion_id AS assertion_id, a.episode_uuid AS episode_uuid,
                   a.span_start AS span_start, a.span_end AS span_end,
                   a.subject_uuid AS subject_uuid
            ORDER BY a.episode_uuid, a.span_start, a.assertion_id
            """,
            params={
                "turn_ids": ids,
                "pv": str(perceiver_version),
                "include": [str(i) for i in (include_ids or []) if i],
                **tenant_scope_params(namespace),
            },
        )
        return [dict(r) for r in rows]

    def retire_scalar_prior_version(
        self,
        namespace: str,
        turn_ids: list[str],
        *,
        perceiver_rank: int,
        perceiver_version: str,
        keep_ids: list[str] | None = None,
        reason: str = "scalar_reversion",
    ) -> dict[str, Any]:
        ids = [str(i) for i in (turn_ids or []) if i]
        if not ids:
            return {"retired": 0, "subjects": []}
        rows = self._repo.execute(
            f"""
            UNWIND $turn_ids AS tid
            WITH tid ORDER BY tid
            MERGE (m:TypedReadMarker {{marker_key: ('scalar:' + tid)}})
              ON CREATE SET m.rank = -1, m.turn_id = tid
            SET m.read_at = $now
            WITH m, coalesce(m.rank, -1) AS old
            SET m.rank = CASE WHEN old < $rank THEN $rank ELSE old END,
                m.perceiver_version = CASE WHEN old <= $rank THEN $pv ELSE m.perceiver_version END
            WITH count(m) AS marked
            {claim_reread_blocked_turns_block("marked")}
            OPTIONAL MATCH (h:TypedAssertionHead)-[cr:CURRENT]->(a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")}
              AND coalesce(a.claim_ordinal, 0) = 0
              AND a.episode_uuid IN $turn_ids
              AND coalesce(a.perceiver_rank, 0) < $rank
              AND NOT (a.assertion_id IN $keep)
              AND {claim_reread_blocked_turn_filter("a")}
            SET a.superseded = true, a.expired_at = $now, a.retired_reason = $reason,
                a.retired_by_rank = $rank
            DELETE cr
            RETURN count(a) AS retired,
                   collect(DISTINCT CASE WHEN coalesce(a.binding_pending, false) THEN null
                                         ELSE a.subject_uuid END) AS subjects
            """,
            params={
                "turn_ids": ids,
                "rank": int(perceiver_rank),
                "pv": str(perceiver_version),
                "keep": [str(k) for k in (keep_ids or []) if k],
                "reason": reason,
                "now": falkor_now(),
                **tenant_scope_params(namespace),
            },
        )
        if not rows:
            return {"retired": 0, "subjects": []}
        return {
            "retired": int(rows[0].get("retired") or 0),
            "subjects": [str(s) for s in (rows[0].get("subjects") or []) if s],
        }


@graph_operations("episode_maintenance")
class FalkorEpisodeMaintenanceRepository:
    """Self-contained FalkorDBLite implementation of EpisodeMaintenanceRepository."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def erasure_derived_preview(
        self, erased_uuids: list[str], *, twin_found: bool | None = None
    ) -> dict[str, Any]:
        """Classify derived entities and facts without writing to the graph."""
        erased = [str(uuid) for uuid in erased_uuids if uuid]
        preview: dict[str, Any] = {
            "entities_delete": [],
            "entities_flag": [],
            "edges_delete": [],
            "edges_flag": [],
            "unknown_provenance": 0,
            "twin_missing": False,
        }
        if not erased:
            return preview

        edges = self._repo.execute(
            """
            MATCH (:Entity)-[fact:RELATES_TO]->(:Entity)
            WHERE fact.fact IS NOT NULL
              AND any(uuid IN coalesce(fact.episodes, []) WHERE uuid IN $erased)
            RETURN coalesce(fact.uuid, toString(id(fact))) AS uuid,
                   any(uuid IN coalesce(fact.episodes, []) WHERE NOT (uuid IN $erased)) AS shared
            """,
            {"erased": erased},
        )
        for edge in edges:
            target = "edges_flag" if edge["shared"] else "edges_delete"
            preview[target].append(str(edge["uuid"]))

        entities = self._repo.execute(
            f"""
            MATCH (t:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e:Entity)
            WHERE t.uuid IN $erased AND NOT (e.uuid IN $erased)
              AND ({non_derived_view_cypher("e")})
              AND NOT coalesce(e.is_artifact, false)
              AND coalesce(e.type, '') <> 'TEMPORAL'
              AND ({non_structural_memory_cypher("e")})
            WITH DISTINCT e
            OPTIONAL MATCH (e)-[fact:RELATES_TO]-(:Entity)
            WHERE fact.fact IS NOT NULL
            WITH e,
                 coalesce(e.is_self, false) AS is_self,
                 max(CASE WHEN fact IS NOT NULL AND size(coalesce(fact.episodes, [])) = 0
                          THEN 1 ELSE 0 END) AS unknown,
                 max(CASE WHEN any(uuid IN coalesce(fact.episodes, []) WHERE NOT (uuid IN $erased))
                          THEN 1 ELSE 0 END) AS shared_fact
            OPTIONAL MATCH (other:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
            WHERE NOT (other.uuid IN $erased)
            // Count first: FalkorDB returns null when count() shares an expression with a grouped value.
            WITH e, is_self, unknown, shared_fact, count(other) AS other_sources
            RETURN e.uuid AS uuid, unknown > 0 AS unknown,
                   shared_fact > 0 OR other_sources > 0 OR is_self AS shared
            """,
            {"erased": erased},
        )
        for entity in entities:
            if entity["unknown"]:
                preview["unknown_provenance"] += 1
            else:
                target = "entities_flag" if entity["shared"] else "entities_delete"
                preview[target].append(str(entity["uuid"]))

        if twin_found is None:
            twin_found = len(erased) > 1
        if not twin_found:
            rows = self._repo.execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                WHERE n.processing_state = 'READY' AND n.resolved_episode_uuid IS NULL
                  AND (coalesce(toInteger(n.enriched_nodes_touched), 0) > 0
                       OR coalesce(toInteger(n.enriched_edges_touched), 0) > 0)
                RETURN count(n) AS count
                """,
                {"uuid": erased[0]},
            )
            preview["twin_missing"] = bool(rows and rows[0]["count"])
        return preview

    def reset_zero_extraction_episodes(self) -> int:
        set_assignments = [
            "n.processing_state = 'PENDING'",
            "n.processing_stage = 'queued'",
            "n.processing_progress = 0.0",
            "n.processing_steps_completed = 0",
            "n.processing_owner = null",
            "n.processing_lease_expires_at = null",
            "n.processing_heartbeat_at = $now",
            "n.processing_error = 'zero_extraction_reset'",
            *RETRY_STATE_RESET_SET,
        ]
        rows = self._repo.execute(
            f"""
            MATCH (n:Episodic)
            WHERE n.processing_state = 'READY'
              AND {menhir_queue_episode_cypher("n")}
              AND coalesce(toInteger(n.enriched_nodes_touched), 0) <= 1
              AND coalesce(toInteger(n.enriched_edges_touched), 0) = 0
              AND n.policy_empty_reason IS NULL
              AND NOT (n.processing_substage = 'verbatim_skipped'
                       AND n.extraction_skipped_for IS NOT NULL)
              AND coalesce(n.extraction_mode, '') <> 'store_only'
              AND {EPISODE_NOT_ERASED}
            OPTIONAL MATCH (n)-[]-(e:Entity)
            OPTIONAL MATCH (_em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH n, count(e) AS entity_edges, count(_em) AS markers
            WHERE entity_edges = 0 AND markers = 0
            SET {",\n    ".join(set_assignments)}
            RETURN count(n) AS reset
            """,
            params={"now": falkor_now()},
        )
        return int(rows[0].get("reset", 0)) if rows else 0

    def fetch_orphan_episode_uuids(
        self, session_id: str | None = None, *, min_age_days: int = _ORPHAN_EPISODE_MIN_AGE_DAYS
    ) -> list[str]:
        """Read-only: uuids ``cleanup_orphan_episodes`` would delete now (same predicate)."""
        rows = self._orphan_query(session_id=session_id, min_age_days=min_age_days, delete=False)
        return [str(r["uuid"]) for r in rows if r.get("uuid")]

    def cleanup_orphan_episodes(
        self, session_id: str | None = None, *, dry_run: bool = False,
        min_age_days: int = _ORPHAN_EPISODE_MIN_AGE_DAYS,
    ) -> int:
        """Delete SESSION episodes that are edgeless, empty, and old (#1255).

        Mirrors the Neo4j sweep: the seven-day floor is clamped in this backend (never
        trusting the caller), an :ErasureMarker-carrying episode is never eligible, and
        the deleted uuids are captured from the mutation itself and journalled at INFO
        rather than reported as a bare count. Dry runs delete nothing.
        """
        age_days = max(_ORPHAN_EPISODE_MIN_AGE_DAYS, int(min_age_days))
        if dry_run:
            return len(
                self.fetch_orphan_episode_uuids(session_id=session_id, min_age_days=age_days)
            )
        # Read the eligible rows with the SAME predicate, record where each departing node
        # belongs BEFORE deleting it (#895), then delete only still-matching rows whose uuid
        # was recorded. A recording failure deletes nothing.
        candidates = self._orphan_query(
            session_id=session_id, min_age_days=age_days, delete=False
        )
        departures = departures_for_rows(candidates or [])
        if not departures:
            return 0
        try:
            record_departures(departures)
        except Exception:  # noqa: BLE001 -- without a durable record nothing is deleted
            logging.getLogger(__name__).warning(
                "cleanup_orphan_episodes recorded no departures; deleting nothing", exc_info=True
            )
            return 0
        recorded = [d.subject_uuid for d in departures if d.kind == KIND_NODE]
        rows = self._orphan_query(
            session_id=session_id,
            min_age_days=age_days,
            delete=True,
            recorded_uuids=recorded,
        )
        if not rows:
            return 0
        deleted_uuids = [str(u) for u in (rows[0].get("deleted_uuids") or []) if u]
        deleted = int(rows[0].get("deleted", 0) or 0)
        if deleted:
            logging.getLogger(__name__).info(
                "cleanup_orphan_episodes deleted %d empty orphan episode(s) older than %d days: %s",
                deleted,
                age_days,
                deleted_uuids,
            )
        return deleted

    def _orphan_query(
        self,
        *,
        session_id: str | None,
        min_age_days: int,
        delete: bool,
        recorded_uuids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        # The eligibility floor lives in the backend, not the caller (#1255): a caller
        # asking for min_age_days=0 still cannot reach a just-processed episode.
        age_days = max(_ORPHAN_EPISODE_MIN_AGE_DAYS, int(min_age_days))
        params: dict[str, Any] = {"cutoff": falkor_cutoff(days=age_days)}
        session_clause = ""
        if session_id is not None:
            params["session_id"] = session_id
            session_clause = "AND n.session_id = $session_id"
        if delete:
            recorded_clause = "AND n.uuid IN $recorded_uuids"
            params["recorded_uuids"] = list(recorded_uuids or [])
            tail = (
                "WITH collect(n) AS doomed, collect(n.uuid) AS deleted_uuids\n"
                "            FOREACH (d IN doomed | DETACH DELETE d)\n"
                "            RETURN deleted_uuids, size(deleted_uuids) AS deleted"
            )
        else:
            recorded_clause = ""
            tail = (
                "RETURN n.uuid AS uuid, "
                f"{fence_key_cypher('n')} AS fence_key, "
                "n.reserved_twin_uuids AS reserved_twin_uuids, "
                "n.resolved_episode_uuid AS resolved_episode_uuid"
            )
        return self._repo.execute(
            f"""
            MATCH (n:Episodic)
            WHERE n.scope = 'SESSION'
              AND n.processing_state = 'READY'
              AND {menhir_queue_episode_cypher("n")}
              AND coalesce(n.user_flagged, false) = false
              AND coalesce(trim(n.content), '') = ''
              AND n.created_at IS NOT NULL AND n.created_at < $cutoff
              {session_clause}
              {recorded_clause}
            OPTIONAL MATCH (n)-[]-(e:Entity)
            OPTIONAL MATCH (_em:ErasureMarker {{subject_uuid: n.uuid}})
            WITH n, count(e) AS entity_edges, count(_em) AS markers
            WHERE entity_edges = 0 AND markers = 0
            {tail}
            """,
            params=params,
        )
