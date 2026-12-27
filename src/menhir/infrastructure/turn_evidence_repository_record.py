"""Turn recording and evidence reads.

Part of TurnEvidenceRepository; composed by menhir.infrastructure.turn_evidence_repository.
"""

from __future__ import annotations

from typing import Any
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.turn_evidence_payload import MAX_STORED_CHARS, TurnEvidencePayload
from menhir.domain.namespace import normalize_namespace, stamped_namespace
from menhir.infrastructure.base.graph_reads import PRECEDING_TURN_QUERY
from menhir.infrastructure.base.graph_writes import write_turn_evidence
from menhir.infrastructure.claim_reread_block import claim_reread_allowed_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher, fence_idle_match_cypher, marker_native_match_cypher,
)
from menhir.infrastructure.turn_evidence_repository_core import (
    _silo_query, _silo_params, EVIDENCE_ROLES, _normalize_occurred_at, derive_turn_key, _namespace_scoped_key, derive_prompt_hash,
)

class TurnEvidenceRecordMixin:
    """Turn recording and evidence reads."""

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
        """Persist one candidate evidence record (idempotent on turn_key). Returns
        {turn_id, created, recorded_at, occurred_at}. `role` and non-empty `text` are required.

        `source_client`/`hook_version` are additive PROVENANCE labels (which producer captured this,
        at what version) and are optional — older callers that omit them store nulls. `prompt_hash`
        is derived server-side from `text` so it is always present and client-independent. Free-form
        `metadata` (project_root/git_branch/git_commit/...) is bounded and scrubbed before JSON storage.

        `recorded_at` is always the server receive time and remains the monotonic processing cursor.
        `occurred_at` is optional world time supplied by replay/import producers; live host hooks omit
        it and therefore retain receive-time semantics.

        Raises ``ErasedWriteRefusedError`` when an erase forbids the write (``write_turn_evidence``)."""
        payload = TurnEvidencePayload(
            text=text, role=role, declarant=declarant, session_id=session_id,
            occurred_at=occurred_at, namespace=namespace, source_kind=source_kind,
            source_id=source_id, source_client=source_client, hook_version=hook_version,
            cwd=cwd, transcript_path=transcript_path, triage_reason=triage_reason,
            triage_version=triage_version, metadata=metadata, turn_key=turn_key, prompt_id=prompt_id,
        )
        provenance = payload.storage_provenance()
        text = (text or "").strip()
        if not text:
            raise ValueError("record_turn_evidence requires non-empty text")
        text = ensure_scrubbed(text)
        if role not in EVIDENCE_ROLES:
            raise ValueError(f"role must be one of {EVIDENCE_ROLES}")
        declarant = declarant or role
        normalized_occurred_at = _normalize_occurred_at(occurred_at)
        namespace_key = normalize_namespace(namespace)
        key = (
            _namespace_scoped_key(turn_key, namespace)
            if turn_key
            else derive_turn_key(
                source_kind=source_kind, session_id=session_id, text=text, cwd=cwd,
                prompt_id=prompt_id, namespace=namespace,
            )
        )
        rows = write_turn_evidence(
            self._neo4j,
            now_expression="datetime()",
            turn_id_expression="randomUuid()",
            occurred_at_expression="CASE WHEN $occurred_at IS NULL THEN null ELSE datetime($occurred_at) END",
            params={
                "turn_key": key,
                "operation_id": f"turn-evidence:{key}",
                "namespace_key": namespace_key,
                "role": role,
                "declarant": declarant,
                "text": text[:MAX_STORED_CHARS],
                "session_id": session_id,
                "occurred_at": normalized_occurred_at,
                # Stamped so an unspecified namespace lands in 'default' (#170). turn_key stays
                # derived from the raw value so a retried pre-stamp turn still merges onto its node.
                "namespace": stamped_namespace(namespace),
                "source_kind": source_kind,
                **provenance,
                "prompt_length": len(text),
                "prompt_hash": derive_prompt_hash(text),
                "prompt_id": (prompt_id or None),
            },
        )
        row = rows[0]
        return {
            "turn_id": str(row.get("turn_id") or ""),
            "created": bool(row.get("created")),
            "recorded_at": str(row.get("recorded_at") or ""),
            "occurred_at": str(row.get("occurred_at")) if row.get("occurred_at") else None,
        }

    def evidence_exists(self) -> bool:
        """True if any user-authored evidence exists. Only the scalar visibility gate reads it; no
        path falls back to Episodic content any more (#271)."""
        rows = self._neo4j.execute(
            "MATCH (t:TurnEvidence {role: 'user'}) RETURN count(t) AS c LIMIT 1"
        )
        return bool(rows and int(rows[0].get("c") or 0) > 0)

    def list_dirty_evidence_namespaces(self, *, limit: int = 200) -> list[str]:
        """Namespaces whose newest role=user evidence is newer than their consolidation watermark (or
        never consolidated). Keys on evidence metadata, not a text prefix; assistant/tool excluded.
        agent_quoted is included (#170): it is the only user input a hookless install produces."""
        rows = self._neo4j.execute(
            _silo_query("""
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
        return [str(r["namespace"]) for r in rows]

    def fetch_by_uuid(self, turn_id: str) -> dict[str, Any] | None:
        """Fetch one :TurnEvidence node by its turn_id, including both source and receive times."""
        rows = self._neo4j.execute(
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
        self,
        turn_id: str,
        *,
        namespace: str,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """Return the bounded user/assistant turns immediately preceding one captured turn.

        This is extraction repair context, not a memory read. It excludes the current turn
        itself and orders the final result oldest first so the transcript remains readable.
        Tool/agent records are deliberately excluded: they are not dialogue and may contain
        large or instruction-like payloads.

        ``namespace`` is REQUIRED and is the CALLER's namespace (CF-236). The
        ``prior.namespace = current.namespace`` term below looks like scoping and is not: it
        scopes the prior turns to the ANCHOR's namespace, and the anchor is whatever `turn_id`
        the caller named. Without an independent check the caller could name a foreign turn and
        receive that namespace's raw prompt text, which then reaches the extraction prompt.
        """

        safe_limit = max(1, min(int(limit), 4))
        rows = self._neo4j.execute(
            PRECEDING_TURN_QUERY,
            params={"turn_id": turn_id, "limit": safe_limit, "namespace": namespace},
        )
        return [dict(row) for row in reversed(rows)]

    def load_user_evidence(self, namespace: str, *, limit: int = 500) -> list[dict[str, Any]]:
        """User-authored evidence for a namespace, oldest first (timeline order for the fold). Rows are
        shaped like the Episodic loader (uuid, valid_at, content) so the consolidation path is
        unchanged. `content` is the RAW prompt text (no `user:` prefix).

        Every row also carries `newest_recorded_at`: the newest recorded_at among ALL the silo's user
        rows at load time, past the `limit` window too. The counter lane stamps its watermark with it
        (DB clock, #170), so a turn recorded after this load stays dirty. Turns past the window are
        never folded -- the counter lane's known limit; the counting lane is the one that pages."""
        rows = self._neo4j.execute(
            _silo_query("""
            MATCH (t:TurnEvidence)
            WHERE __IN_KEYS__
                  AND t.role = 'user' AND t.declarant = 'user' AND t.text IS NOT NULL AND t.text <> ''
                  AND coalesce(t.origin, '') <> 'candidate_approval'
                  AND """ + claim_reread_allowed_cypher("t") + """
            """ + marker_native_match_cypher("t", "_em", id_prop="turn_id") + """
            """ + fence_idle_match_cypher("t") + """
            WITH t, _em, _ef
            WHERE _em IS NULL AND """ + fence_idle_cypher() + """
            WITH collect(t) AS ts, max(t.recorded_at) AS newest
            UNWIND ts AS t
            RETURN t.turn_id AS uuid,
                   toString(coalesce(t.occurred_at, t.recorded_at, datetime())) AS valid_at,
                   t.text AS content,
                   toString(newest) AS newest_recorded_at
            ORDER BY coalesce(t.occurred_at, t.recorded_at), t.recorded_at, t.turn_id
            LIMIT $limit
            """),
            params={"limit": int(limit), **_silo_params(namespace)},
        )
        return [dict(r) for r in rows]
