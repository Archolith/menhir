"""CandidateRepository - direct Neo4j reads/writes for CANDIDATE :Entity nodes.

CANDIDATE nodes are :Entity nodes with scope='CANDIDATE'. They are pre-structured
signals (e.g. recurring-friction clusters emitted by cth.painscan) written directly
via Cypher, bypassing the Graphiti enrichment pipeline - exactly like TEMPORAL nodes.

A CANDIDATE is the low-trust "review tier": it is NOT recalled and NOT scored into
context until a human approves it, at which point it is promoted to PERSISTENT scope
(via the normal contradiction-checked promotion path). Rejection deletes it; nothing
records the rejection, so re-emitting the same signal creates a new candidate.

Writes are idempotent on (source, cluster_id): re-emitting the same cluster refreshes
its provenance (evidence strength, distinct-session count, last_seen, notes) instead of
creating a duplicate node. user_flagged is always False - a flagged node would hit the
lifecycle auto-promote shortcut, which skips the contradiction check we require here.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.erased_keys import CANDIDATE_KEY, candidate_stored_key
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.preference import Preference, preference_key
from menhir.domain.structured_candidate import StructuredCandidate
from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.infrastructure.erase_refusal import refusing_erased_promotion, refusing_erased_writes
from menhir.infrastructure.departed_subjects import (
    KIND_NODE,
    Departure,
    record_departures,
)
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.erasure_fence_cypher import (
    WITHHELD_REASON,
    episode_erasure_lookup_cypher,
    fence_key_cypher,
    row_erasure_gate_cypher,
)
from menhir.infrastructure.publish_fence import NEW_TEXT, CopyFenced, execute_copy_fenced
from menhir.infrastructure.withheld_memory import withhold_row
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

# A candidate's stored notes are capped to keep the node compact and the review
# surface readable; painscan clusters can accrue dozens of evidence rows.
_MAX_NOTES = 12
_MAX_NOTE_LEN = 280

# The MATCH above it reads without a lock, and Neo4j does not re-check a WHERE after a later
# write waits for one. Without this, a reject queued behind an approve deletes the memory the
# approve just made PERSISTENT. Writing a throwaway property takes the node's write lock; the
# scope is then read again under it. tests/test_candidate_review_431.py races both orders.
_REVIEW_LOCK = """SET n._candidate_review_lock = true
            REMOVE n._candidate_review_lock
            WITH n
            WHERE n.scope = 'CANDIDATE'"""


def pending_candidate_refresh(*, falkor: bool) -> str:
    """Re-push only a pending, plain candidate. Never re-create a deleted rejection."""
    lock = "WITH n WHERE n.scope = 'CANDIDATE'" if falkor else _REVIEW_LOCK
    from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J

    now = (FALKOR if falkor else NEO4J).instant_parameter("now")
    return f"""
        MATCH (n:Entity {{source: $source, candidate_cluster_id: $cluster_id, namespace: $stamped_namespace}})
        WHERE n.scope = 'CANDIDATE'
        {lock}
          AND n.candidate_structured IS NULL
          AND $structured_json IS NULL
          AND coalesce(n.approval_state, '') <> 'done'
        WITH n, CASE
            WHEN $expected_revision IS NOT NULL
                THEN coalesce(n.candidate_revision, n.uuid) = $expected_revision
                     AND (n.preference_json IS NULL OR $preference_json IS NOT NULL)
                     AND (n.content = $content OR ($preference_json IS NOT NULL
                          AND (coalesce(n.preference_explicit, false) = false OR $preference_explicit = true)))
            ELSE n.candidate_revision IS NULL AND n.content = $content AND n.preference_json IS NULL
            END AS allowed
        FOREACH (_ IN CASE WHEN allowed THEN [1] ELSE [] END |
            SET n.candidate_evidence_strength = $evidence_strength,
                n.candidate_distinct_sessions = $distinct_sessions,
                n.candidate_last_seen = $last_seen,
                n.candidate_notes = $notes,
                n.last_accessed = {now},
                n.candidate_revision = CASE WHEN $preference_json IS NULL THEN n.candidate_revision ELSE $uuid END,
                n.content = $content,
                n.preference_json = CASE WHEN n.preference_explicit = true AND $preference_explicit = false
                                         THEN n.preference_json ELSE coalesce($preference_json, n.preference_json) END,
                n.preference_key = coalesce($preference_key, n.preference_key),
                n.preference_explicit = coalesce(n.preference_explicit, false) OR coalesce($preference_explicit, false),
                n.type = CASE WHEN $preference_json IS NULL THEN n.type ELSE 'PREFERENCE' END,
                n.candidate_projects = coalesce($candidate_projects, n.candidate_projects))
        RETURN n.uuid AS uuid, n.scope AS scope, n.candidate_cluster_id AS cluster_id,
               n.candidate_evidence_strength AS evidence_strength,
               n.candidate_distinct_sessions AS distinct_sessions,
               n.created_at AS created_at, n.candidate_last_seen AS last_seen,
               n.candidate_revision AS candidate_revision, allowed AS refreshed,
               n.preference_json AS stored_preference
    """


def review_params(handle: str) -> dict[str, str]:
    """Keep the graph identity stable while checking the version shown for review."""
    uuid, _, revision = handle.partition("@")
    return {"uuid": uuid, "review_revision": revision or uuid}


def preference_result(row: dict[str, Any], preference: Preference | None) -> None:
    stored = row.pop("stored_preference", None)
    refreshed = row.pop("refreshed", None)
    # An initial replay can reuse the same scope JSON for entirely different text.
    matches = row.pop("content_matches", None)
    if refreshed is False:
        row["preference_conflict"] = True
    elif refreshed is None and not row["created"] and (stored or preference) and (
        matches is not True or preference is None
    ):
        row["preference_conflict"] = True
    elif preference and not row["created"] and stored != preference.to_json():
        if refreshed and stored and Preference.from_json(stored).explicit and not preference.explicit:
            row["explicit_retained"] = True
        else:
            row["preference_conflict"] = True


def _cap_notes(notes: list[str] | None) -> list[str]:
    out: list[str] = []
    for note in (notes or [])[:_MAX_NOTES]:
        text = str(note).strip()
        if text:
            out.append(text[:_MAX_NOTE_LEN])
    return out


def _with_structured(row: dict[str, Any]) -> dict[str, Any]:
    """Add the parsed ``structured`` payload and ``approval_state`` to a fetched candidate row.

    The store keeps the payload as its canonical JSON string; reads expose it parsed as a dict
    (or None). An unreadable payload reads as None, so one bad row cannot fail a whole list; the
    promote and approve statements check the stored property themselves.
    """
    if row.get("candidate_revision"):
        row["review_id"] = f"{row['uuid']}@{row['candidate_revision']}"
    for stored, field in (("preference_json", "preference"), ("candidate_projects", "source_projects")):
        raw = row.pop(stored, None)
        if raw:
            try:
                row[field] = json.loads(raw)
            except ValueError:
                logger.warning("Candidate %s has unreadable %s", row.get("uuid"), stored)
    # Source counts can change after the user has fixed the scope. The
    # immutable statement and target remain on the original preference.
    if row.get("preference") and "source_projects" in row:
        row["preference"]["source_projects"] = row["source_projects"]
    raw = row.pop("structured_json", None)
    row["structured"] = None
    if raw:
        try:
            row["structured"] = json.loads(raw)
        except ValueError:
            logger.warning("Candidate %s has an unreadable structured payload", row.get("uuid"))
    row.setdefault("approval_state", None)
    return row


#: What a candidate fetched by uuid still says while an erase covers it: which one it is, and what
#: a reviewer needs to reject it. None of these fields holds its text.
_WITHHELD_KEEP = frozenset({
    "uuid", "review_id", "candidate_revision", "namespace", "cluster_id", "approval_state", "created_at",
})


def withheld_candidate(row: dict[str, Any]) -> dict[str, Any]:
    """``row`` as it may be served; a withheld structured payload keeps only that it exists."""
    served = withhold_row(row, _WITHHELD_KEEP)
    if row.get("withheld") and row.get("structured"):
        served["structured"] = {"withheld": row["withheld"]}
    return served


#: Node name is the (scrubbed) label, falling back to content, truncated for storage.
_MAX_NAME_LEN = 120


@dataclass(frozen=True)
class NormalizedCandidate:
    """Candidate inputs normalized identically by the Neo4j and Falkor writers."""

    content: str
    source: str
    cluster_id: str
    label: str
    name: str
    kind: str
    candidate_type: str
    type: str
    evidence_strength: str
    distinct_sessions: int
    first_seen: str
    last_seen: str
    notes: list[str]
    source_confidence: float
    namespace: str
    stamped_namespace: str
    group_id: str


def normalize_candidate_inputs(
    *,
    content: str,
    source: str,
    cluster_id: str,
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
    now: str | None = None,
) -> NormalizedCandidate:
    """Normalize candidate inputs identically for Neo4j and FalkorDBLite.

    Scrubs content and label (the label becomes the stored node name), caps and truncates
    notes, resolves the namespace to its stamped/group_id spellings, and applies the shared
    review-tier defaults. ``now`` is injected so offline tests stay deterministic.
    """
    resolved_now = now or datetime.now(timezone.utc).isoformat()
    content = ensure_scrubbed(content)
    source = str(ensure_scrubbed(source) or "")
    label = ensure_scrubbed(label) if label else label
    kind = str(ensure_scrubbed(kind) or "memory")
    candidate_type = str(ensure_scrubbed(candidate_type) or "other")
    type = str(ensure_scrubbed(type) or "SEMANTIC")
    evidence_strength = str(ensure_scrubbed(str(evidence_strength)) or "REPEATED")
    name = (label or content)[:_MAX_NAME_LEN]

    if isinstance(notes, str):
        notes_list = [notes]
    else:
        notes_list = list(notes or [])
    capped_notes = _cap_notes([ensure_scrubbed(str(note)) for note in notes_list])

    raw_namespace = str(namespace).strip() if namespace is not None else ""
    stamped = stamped_namespace(raw_namespace or None)
    return NormalizedCandidate(
        content=content,
        source=source,
        cluster_id=cluster_id,
        label=label,
        name=name,
        kind=kind,
        candidate_type=candidate_type,
        type=type,
        evidence_strength=str(evidence_strength),
        distinct_sessions=int(distinct_sessions),
        first_seen=first_seen or resolved_now,
        last_seen=last_seen or resolved_now,
        notes=capped_notes,
        source_confidence=float(source_confidence),
        namespace=raw_namespace,
        stamped_namespace=stamped,
        group_id=namespace_to_group_id(raw_namespace or None),
    )


@graph_operations("candidates")
class CandidateRepository:
    """Direct Neo4j CRUD for CANDIDATE :Entity nodes (the review tier)."""

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
        structured: StructuredCandidate | None = None,
        preference: Preference | None = None,
        source_projects: list[dict[str, Any]] | None = None,
        update_only: bool = False,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Create or refresh a CANDIDATE :Entity node (idempotent on source+cluster_id).

        Args:
            content:           Human-readable memory/friction text shown on recall after approval.
            source:            Origin identifier (e.g. 'painscan-friction').
            cluster_id:        Stable cluster id from the emitter; the idempotency key with source.
            label:             Short display label for the review surface.
            kind:              'friction' or 'memory' - what the candidate represents.
            candidate_type:    Emitter-side cluster type tag (free-form, e.g. 'tooling').
            type:              MemoryType used after promotion (default SEMANTIC).
            evidence_strength: Ladder value (ANECDOTAL/REPEATED/COMMON).
            distinct_sessions: Number of distinct sessions backing the cluster.
            first_seen/last_seen: ISO timestamps; default to now.
            notes:             Evidence note strings (capped/truncated for storage).
            source_confidence: Prior confidence; candidates stay low-trust until approved.
            namespace:         Silo for the candidate. Opt-in: omitted keeps the historical
                               unscoped behavior exactly, including the '' group_id.
            structured:        Optional structured payload (subject + typed rows). Stored immutable
                               as ``candidate_structured`` JSON with ``approval_state='pending'``.

        The namespace joins the MERGE KEY, not just the properties, and that is the point.
        The key was (source, cluster_id) alone, so two silos emitting the same cluster id from
        the same source landed on ONE node -- and `ON MATCH SET` then let each rewrite the
        other's `candidate_evidence_strength`, `candidate_distinct_sessions` and
        `candidate_notes`. Those are the fields a promotion decision reads, so the collision
        was not merely untidy: one silo's activity could push another silo's candidate up the
        evidence ladder toward approval.

        It is always in the key (unspecified resolves to the stamped default silo). An absent
        key would match every silo's node. Pre-stamping nodes with no `namespace` property no
        longer match; there is no migration here.

        Returns:
            Dict with uuid, scope, cluster_id, evidence_strength, distinct_sessions,
            created_at, last_seen, created (True if a new node was written), and
            structured_conflict (True when an existing node's stored payload differs).
        """
        node_uuid = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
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
        # The label becomes the node name, which approval embeds and recall returns (#431).
        node_name = normalized.name
        capped_notes = normalized.notes
        ns = normalized.namespace
        structured_json = structured.to_json() if structured is not None else None
        # Always keyed on the stamped namespace: an absent key would match every silo's node.
        merge_key = (
            "{source: $source, candidate_cluster_id: $cluster_id, namespace: $stamped_namespace}"
        )
        query = f"""
            MERGE (n:Entity {merge_key})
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
                n.created_at = datetime($now),
                n.last_accessed = datetime($now),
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
                         AND coalesce(n.approval_state, '') <> 'done' THEN datetime($now)
                         ELSE n.last_accessed END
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
            "namespace": ns,
            "group_id": normalized.group_id,
            "stamped_namespace": normalized.stamped_namespace,
            "uuid": node_uuid,
            "expected_revision": expected_revision,
            "name": node_name,
            "content": normalized.content,
            "type": "PREFERENCE" if preference is not None else normalized.type,
            "kind": normalized.kind,
            "candidate_type": normalized.candidate_type,
            "label": normalized.label,
            "evidence_strength": normalized.evidence_strength,
            "distinct_sessions": normalized.distinct_sessions,
            "first_seen": normalized.first_seen,
            "last_seen": normalized.last_seen,
            "notes": capped_notes,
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
            query = pending_candidate_refresh(falkor=False)

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            return list(tx.execute(query, params=write_params))

        retry_key = candidate_stored_key(
            normalized.stamped_namespace, normalized.source, normalized.cluster_id
        )
        with refusing_erased_writes():
            rows = execute_copy_fenced(
                self.neo4j,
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

    # ------------------------------------------------------------------
    # Approve / reject (review-tier transitions)
    # ------------------------------------------------------------------

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool:
        """Approve: flip a CANDIDATE node to PERSISTENT scope (now recallable).

        Guarded on scope='CANDIDATE' so this never touches SESSION/PERSISTENT nodes, and on
        ``candidate_structured IS NULL`` so a structured candidate cannot be promoted by this
        plain path at all (``services/candidate_approval.py`` approves those). Candidate provenance (source,
        cluster_id, evidence_strength, ...) is retained for traceability. The caller is
        responsible for running the contradiction check first - this method only performs the
        scope transition.

        ``namespace`` (opt-in) is checked in the same statement as the write, so a scoped caller
        cannot promote another silo's candidate. ``name_embedding`` is written with the scope flip:
        candidates are created without one, the property vector recall reads (#431). An empty
        ``summary`` takes the candidate's content (first 1000 chars): Graphiti's full-text index
        covers ``name`` and ``summary`` only, and recall shows the summary.

        Runs under the write admission: raises ``ErasedWriteRefusedError``, with nothing changed,
        while an erase covers the candidate.
        """
        now = datetime.now(timezone.utc).isoformat()
        ns = str(namespace).strip() if namespace is not None else ""
        query = f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND n.candidate_structured IS NULL
              AND {tenant_scope_cypher("n")}
            {_REVIEW_LOCK}
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
            SET n.scope = 'PERSISTENT',
                n.freshness = 'ACTIVE',
                n.promoted_at = datetime(),
                n.last_accessed = datetime($now),
                n.summary = CASE WHEN trim(coalesce(n.summary, '')) = ''
                                 THEN left(coalesce(n.content, ''), 1000) ELSE n.summary END
            FOREACH (_ IN CASE WHEN $emb IS NULL THEN [] ELSE [1] END |
                SET n.name_embedding = $emb)
            RETURN count(n) AS promoted
            """
        params = {
            **review_params(uuid), "now": now, "emb": name_embedding, **tenant_scope_params(ns or None),
        }

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            return list(tx.execute(query, params=params))

        node_uuid = uuid.partition("@")[0]
        with refusing_erased_promotion():
            try:
                rows = execute_copy_fenced(
                    self.neo4j, None, NEW_TEXT, (node_uuid,), work, key_from_uuid=node_uuid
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
        whose episode another reject is erasing, is never deleted out from under it. Suppression
        bookkeeping (so a rejected signal does not silently reappear) is the caller's
        responsibility.
        """
        ns = str(namespace).strip() if namespace is not None else ""
        # Read the candidate's fence key under the caller's tenant scope BEFORE the delete, and
        # record which namespace it belonged to (#895). A missing node records nothing and is
        # never guessed as 'default'; a recording failure propagates, so nothing is deleted
        # without the durable record.
        fence_rows = self.neo4j.execute(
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
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid}})
            WHERE n.scope = 'CANDIDATE'
              AND (n.candidate_structured IS NULL
                   OR (coalesce(n.approval_state, 'pending') IN ['pending', 'failed']
                       AND n.approval_episode_uuid IS NULL
                       AND size(coalesce(n.approval_episode_uuids, [])) = 0)
                   OR (n.approval_state = 'rejecting'
                       AND $reject_token IS NOT NULL
                       AND n.approval_reject_token = $reject_token))
              AND {tenant_scope_cypher("n")}
            {_REVIEW_LOCK}
              AND coalesce(n.candidate_revision, n.uuid) = $review_revision
              AND (n.candidate_structured IS NULL
                   OR (coalesce(n.approval_state, 'pending') IN ['pending', 'failed']
                       AND n.approval_episode_uuid IS NULL
                       AND size(coalesce(n.approval_episode_uuids, [])) = 0)
                   OR (n.approval_state = 'rejecting'
                       AND $reject_token IS NOT NULL
                       AND n.approval_reject_token = $reject_token))
            WITH n, n.uuid AS removed
            DETACH DELETE n
            RETURN count(removed) AS rejected
            """,
            {**review_params(uuid), "reject_token": reject_token, **tenant_scope_params(ns or None)},
        )
        return bool(rows and int(rows[0].get("rejected", 0)) > 0)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Return CANDIDATE nodes for the review surface, newest activity first.

        ``namespace`` is opt-in per the namespace contract: ``None``/empty/whitespace does not
        filter, so every existing caller reads every silo exactly as before. Supplied, it narrows
        to that silo through the shared ``tenant_scope_cypher`` predicate. Each row reports the
        silo it belongs to, so an unscoped reviewer can tell them apart.
        """
        safe_limit = max(1, min(int(limit), 500))
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self.neo4j.execute(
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
        return [_with_structured(row) for row in rows]

    def fetch_candidate(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any] | None:
        """Return a single CANDIDATE node by uuid, or None if not a candidate.

        ``namespace`` is opt-in: supplied, a candidate in another silo reads as None.
        """
        ns = str(namespace).strip() if namespace is not None else ""
        rows = self.neo4j.execute(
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
