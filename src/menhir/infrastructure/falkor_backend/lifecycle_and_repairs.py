"""Self-contained FalkorDBLite repositories for Candidate, Verifier, Reversion, and EpisodeMaintenance."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import (
    namespace_to_group_id,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.infrastructure.falkor_backend.clock import falkor_cutoff, falkor_now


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
        kind: str = "fact",
        candidate_type: str = "SEMANTIC",
        type: str = "SEMANTIC",
        evidence_strength: float | str = 1.0,
        distinct_sessions: int = 1,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | str | None = None,
        source_confidence: float = 0.65,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        now = falkor_now()
        ns = stamped_namespace(namespace)
        gid = namespace_to_group_id(ns)
        if isinstance(notes, list):
            scrubbed_notes: Any = [ensure_scrubbed(str(n)) for n in notes]
        elif notes is None:
            scrubbed_notes = []
        else:
            scrubbed_notes = ensure_scrubbed(str(notes))
        rows = self._repo.execute(
            """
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
                n.candidate_kind = $kind,
                n.candidate_type = $candidate_type,
                n.candidate_label = $label,
                n.candidate_evidence_strength = $evidence_strength,
                n.candidate_distinct_sessions = $distinct_sessions,
                n.candidate_first_seen = $first_seen,
                n.candidate_last_seen = $last_seen,
                n.candidate_notes = $notes,
                n.source_confidence = $source_confidence,
                n.user_flagged = false,
                n.created_at = $now,
                n.last_accessed = $now,
                n.freshness = 'ACTIVE',
                n.edge_count = 0,
                n.sharpness = 0.0
            ON MATCH SET
                n.candidate_evidence_strength = $evidence_strength,
                n.candidate_distinct_sessions = $distinct_sessions,
                n.candidate_last_seen = $last_seen,
                n.candidate_notes = $notes,
                n.last_accessed = $now
            RETURN
                n.uuid AS uuid,
                n.scope AS scope,
                n.candidate_cluster_id AS cluster_id,
                n.candidate_evidence_strength AS evidence_strength,
                n.candidate_distinct_sessions AS distinct_sessions,
                n.created_at AS created_at,
                n.candidate_last_seen AS last_seen
            """,
            {
                "source": source,
                "cluster_id": cluster_id,
                "stamped_namespace": ns,
                "group_id": gid,
                "uuid": (node_uuid := str(uuid4())),
                "name": label[:200],
                "content": ensure_scrubbed(content),
                "type": type,
                "kind": kind,
                "candidate_type": candidate_type,
                "label": label,
                "evidence_strength": evidence_strength,
                "distinct_sessions": int(distinct_sessions),
                "first_seen": first_seen or now,
                "last_seen": last_seen or now,
                "notes": scrubbed_notes,
                "source_confidence": float(source_confidence),
                "now": now,
            },
        )
        row = dict(rows[0]) if rows else {"uuid": node_uuid, "scope": "CANDIDATE"}
        row["created"] = row.get("uuid") == node_uuid
        return row

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND {tenant_scope_cypher("n")}
            SET n.scope = 'PERSISTENT',
                n.freshness = 'ACTIVE',
                n.promoted_at = $now,
                n.last_accessed = $now,
                n.summary = CASE WHEN trim(coalesce(n.summary, '')) = ''
                                 THEN left(coalesce(n.content, ''), 1000) ELSE n.summary END
            FOREACH (_ IN CASE WHEN $emb IS NULL THEN [] ELSE [1] END |
                SET n.name_embedding = $emb)
            RETURN count(n) AS promoted
            """,
            {
                "uuid": uuid,
                "now": now,
                "emb": name_embedding,
                **tenant_scope_params(namespace),
            },
        )
        return bool(rows and int(rows[0].get("promoted", 0)) > 0)

    def reject_candidate(self, uuid: str, *, namespace: str | None = None) -> bool:
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND {tenant_scope_cypher("n")}
            WITH n, n.uuid AS removed
            DETACH DELETE n
            RETURN count(removed) AS rejected
            """,
            {"uuid": uuid, **tenant_scope_params(ns or None)},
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
              AND {tenant_scope_cypher("n")}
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
                n.created_at AS created_at
            ORDER BY coalesce(n.candidate_last_seen, n.created_at) DESC
            LIMIT $limit
            """,
            {"source": source, "limit": safe_limit, **tenant_scope_params(ns or None)},
        )
        return [dict(r) for r in rows]

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self._repo.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND {tenant_scope_cypher("n")}
            RETURN
                n.uuid AS uuid,
                n.name AS name,
                n.content AS content,
                n.source AS source,
                coalesce(n.namespace, n.group_id) AS namespace,
                n.candidate_cluster_id AS cluster_id,
                n.candidate_kind AS kind,
                n.candidate_type AS type,
                n.candidate_label AS label,
                n.candidate_evidence_strength AS evidence_strength,
                n.candidate_distinct_sessions AS distinct_sessions,
                n.candidate_first_seen AS first_seen,
                n.candidate_last_seen AS last_seen,
                n.candidate_notes AS notes,
                n.created_at AS created_at
            """,
            {"uuid": uuid, **tenant_scope_params(ns or None)},
        )
        return dict(rows[0]) if rows else None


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
        namespace: str | None = None,
    ) -> str:
        params_json = json.dumps(params, sort_keys=True, separators=(",", ":"))
        ns = stamped_namespace(namespace)
        key_raw = f"{ns}|{kind}|{register_subject}|{register_counter}|{params_json}"
        vkey = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()
        now = falkor_now()
        rows = self._repo.execute(
            """
            MERGE (v:Verifier {verifier_key: $vkey})
            ON CREATE SET
                v.uuid = $uuid,
                v.kind = $kind,
                v.params_json = $params_json,
                v.register_subject = $subject,
                v.register_counter = $counter,
                v.namespace = $ns,
                v.group_id = $gid,
                v.created_at = $now
            SET v.updated_at = $now
            RETURN v.uuid AS uuid
            """,
            {
                "vkey": vkey,
                "uuid": uuid4().hex,
                "kind": kind,
                "params_json": params_json,
                "subject": register_subject,
                "counter": register_counter,
                "ns": ns,
                "gid": namespace_to_group_id(ns),
                "now": now,
            },
        )
        return str(rows[0]["uuid"]) if rows else ""

    def link_reference(self, *, belief_uuid: str, register_uuid: str) -> bool:
        now = falkor_now()
        rows = self._repo.execute(
            """
            MATCH (b:Entity {uuid: $b}), (r:Entity {uuid: $r})
            MERGE (b)-[rel:REFERENCES_REGISTER]->(r)
            ON CREATE SET rel.created_at = $now
            RETURN count(rel) AS c
            """,
            {"b": belief_uuid, "r": register_uuid, "now": now},
        )
        return bool(rows and int(rows[0].get("c") or 0) > 0)

    def list_verifiers(self) -> list[dict[str, Any]]:
        rows = self._repo.execute(
            """
            MATCH (v:Verifier)
            RETURN v.uuid AS uuid,
                   v.kind AS verifier_kind,
                   v.params_json AS verifier_params,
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
            """
            MATCH (r:Entity {uuid: $r}), (v:Verifier {uuid: $v})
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
            MATCH (v:Verifier {uuid: $v})
            SET v.last_value = $value,
                v.last_display = $display,
                v.last_verified_at = $at
            """,
            {"v": verifier_uuid, "value": float(value), "display": display, "at": at},
        )

    def stamp_probe(self, *, verifier_uuid: str, status: str, at: str) -> None:
        self._repo.execute(
            """
            MATCH (v:Verifier {uuid: $v})
            SET v.last_probe_status = $status,
                v.last_probe_at = $at
            """,
            {"v": verifier_uuid, "status": status, "at": at},
        )

    def flag_referencing_beliefs(
        self, *, verifier_uuid: str, new_value: float, display: str, at: str
    ) -> int:
        rows = self._repo.execute(
            """
            MATCH (b:Entity)-[:REFERENCES_REGISTER]->(r:Entity)-[:VERIFIED_BY]->(v:Verifier {uuid: $v})
            SET b.verifier_stale = true,
                b.verifier_observed_value = $val,
                b.verifier_observed_display = $display,
                b.verifier_flagged_at = $at
            RETURN count(DISTINCT b) AS flagged
            """,
            {"v": verifier_uuid, "val": float(new_value), "display": display, "at": at},
        )
        return int(rows[0].get("flagged") or 0) if rows else 0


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
            MERGE (m:TypedReadMarker {{marker_key: 'scalar:' + tid}})
              ON CREATE SET m.rank = -1, m.turn_id = tid
            SET m.read_at = $now
            WITH m, coalesce(m.rank, -1) AS old
            SET m.rank = CASE WHEN old < $rank THEN $rank ELSE old END,
                m.perceiver_version = CASE WHEN old <= $rank THEN $pv ELSE m.perceiver_version END
            WITH count(m) AS marked
            OPTIONAL MATCH (h:TypedAssertionHead)-[cr:CURRENT]->(a:TypedAssertion)
            WHERE {tenant_scope_cypher("a")}
              AND coalesce(a.claim_ordinal, 0) = 0
              AND a.episode_uuid IN $turn_ids
              AND coalesce(a.perceiver_rank, 0) < $rank
              AND NOT (a.assertion_id IN $keep)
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
              AND NOT coalesce(e.is_view, false)
              AND NOT coalesce(e.is_quantstate, false)
              AND e.view_kind IS NULL
              AND NOT coalesce(e.is_artifact, false)
              AND coalesce(e.type, '') <> 'TEMPORAL'
              AND ({non_structural_memory_cypher("e")})
            WITH DISTINCT e
            OPTIONAL MATCH (e)-[fact:RELATES_TO]-(:Entity)
            WHERE fact.fact IS NOT NULL
            WITH e,
                 max(CASE WHEN fact IS NOT NULL AND size(coalesce(fact.episodes, [])) = 0
                          THEN 1 ELSE 0 END) AS unknown,
                 max(CASE WHEN any(uuid IN coalesce(fact.episodes, []) WHERE NOT (uuid IN $erased))
                          THEN 1 ELSE 0 END) AS shared_fact
            OPTIONAL MATCH (other:Episodic)-[:MENTIONS|RETENTION_SOURCE]->(e)
            WHERE NOT (other.uuid IN $erased)
            RETURN e.uuid AS uuid, unknown > 0 AS unknown, shared_fact > 0 OR count(other) > 0 AS shared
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
        rows = self._repo.execute(
            """
            MATCH (n:Episodic)
            WHERE n.processing_state = 'READY'
              AND coalesce(toInteger(n.enriched_nodes_touched), 0) <= 1
              AND coalesce(toInteger(n.enriched_edges_touched), 0) = 0
              AND n.policy_empty_reason IS NULL
              AND NOT (n.processing_substage = 'verbatim_skipped'
                       AND n.extraction_skipped_for IS NOT NULL)
              AND coalesce(n.extraction_mode, '') <> 'store_only'
            OPTIONAL MATCH (n)-[]-(e:Entity)
            OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid})
            WITH n, count(e) AS entity_edges, count(_em) AS markers
            WHERE entity_edges = 0 AND markers = 0
            SET n.processing_state = 'PENDING',
                n.processing_stage = 'queued',
                n.processing_progress = 0.0,
                n.processing_steps_completed = 0,
                n.processing_llm_tasks_attempt = 0,
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = $now,
                n.processing_error = 'zero_extraction_reset',
                n.processing_attempts = 0
            RETURN count(n) AS reset
            """,
            params={"now": falkor_now()},
        )
        return int(rows[0].get("reset", 0)) if rows else 0

    def fetch_orphan_episode_uuids(
        self, *, session_id: str | None = None, min_age_days: int = 7
    ) -> list[str]:
        rows = self._orphan_query(session_id=session_id, min_age_days=min_age_days, delete=False)
        return [str(r["uuid"]) for r in rows if r.get("uuid")]

    def cleanup_orphan_episodes(
        self, *, session_id: str | None = None, min_age_days: int = 7, dry_run: bool = True
    ) -> int:
        if dry_run:
            return len(self.fetch_orphan_episode_uuids(session_id=session_id, min_age_days=min_age_days))
        rows = self._orphan_query(session_id=session_id, min_age_days=min_age_days, delete=True)
        return int(rows[0].get("deleted", 0)) if rows else 0

    def _orphan_query(
        self, *, session_id: str | None, min_age_days: int, delete: bool
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"cutoff": falkor_cutoff(days=min_age_days)}
        session_clause = ""
        if session_id is not None:
            params["session_id"] = session_id
            session_clause = "AND n.session_id = $session_id"
        tail = "DETACH DELETE n RETURN count(n) AS deleted" if delete else "RETURN n.uuid AS uuid"
        return self._repo.execute(
            f"""
            MATCH (n:Episodic)
            WHERE n.scope = 'SESSION'
              AND n.processing_state = 'READY'
              AND coalesce(n.user_flagged, false) = false
              AND coalesce(trim(n.content), '') = ''
              AND n.created_at IS NOT NULL AND n.created_at < $cutoff
              {session_clause}
            OPTIONAL MATCH (n)-[]-(e:Entity)
            WITH n, count(e) AS entity_edges
            WHERE entity_edges = 0
            {tail}
            """,
            params=params,
        )
