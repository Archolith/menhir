"""Evidence projections, admission linking, pending lists, and retry parking.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

import uuid
from typing import Any

from menhir.domain.namespace import (
    normalize_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.utils import source_confidence_for
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
    Cypher,
    EPISODE_RETRY_FIELDS,
    LLM_RESET_SET,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    fence_lock_cypher,
    warn_if_on_event_loop,
    marker_absent_for_param_cypher,
)
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.episode_lifecycle_core import (
    RETRY_PARK_RECHECK_S,
    TRANSIENT_RETRY_CAP,
    _FAILED_AT,
    _RETRY_TIER,
    _TWIN_LINK_MATCH,
    _TWIN_LINK_OUTCOME_OK,
    _TWIN_LINK_SET,
)


class EvidenceProjectionMixin:
    """Evidence projections, admission linking, pending lists, and retry parking."""

    def create_evidence_projection(
        self, *, turn_evidence_uuid: str, projection_uuid: str, name: str,
        session_id: str, user_id: str, namespace: str | None,
    ) -> str | None:
        # No scrub here: content is copied from :TurnEvidence.text in-query, already scrubbed at record_turn_evidence (#577).
        """Mint a NON-RECALLABLE `:Episodic` carrying a captured turn's VERBATIM text, so entities
        exist in the user's own vocabulary. Returns the projection uuid, or None when nothing was
        created (turn absent, not user-declared, or already projected).

        WHY THIS EXISTS. A typed scalar assertion is extracted from the USER's words while the
        entities it must bind to come from the AGENT's memory text -- a paraphrase. The two
        vocabularies need not agree, so the bind fails. `:TurnEvidence` holds the user's actual words
        but is deliberately never enriched (ADR 0001), so it yields no entities to bind to. This
        projection is the missing step: the turn's text, enriched like any episode, kept out of recall.

        NOT A PROMOTION TO MEMORY. ADR 0001 rejected mixing raw turns into `:Episodic` memory
        (Option A) because raw chat would pollute recall and decay. This carries
        `is_evidence_projection: true` so lifecycle and listing paths can exclude it; semantic recall
        needs no change, because recall candidates are `:Entity`, not `:Episodic`.

        FAIL-CLOSED ON DECLARANT. Projects ONLY a turn that is BOTH `role='user'` and
        `declarant='user'`. The declarant boundary is load-bearing (ADR 0001): an assistant restating
        a user's fact must never become evidence for it. Anything else projects nothing.

        THE TEXT is not caller-chosen: `content` is copied from `t.text` inside this query, so a
        caller cannot choose the words that land in the node. That is the specific guarantee, and it
        is worth having.

        THE SOURCE LABEL FOLLOWS THE TURN, not the caller. A turn whose `source_kind` is
        `agent_quoted` (in any spelling: case, padding, `-` for `_`) holds words an AGENT supplied
        about the user, so the projection is stamped `source='agent_quoted'` with that label's tier
        from `source_confidence_for`. Every other turn keeps `source='user'` at the user tier. The
        label is decided inside the statement, from `t.source_kind`, so a caller cannot pick it.

        IT IS NOT PROOF A HUMAN SPOKE. `/api/turn-evidence` accepts `role` and `declarant` FROM THE
        CALLER (`api/routes_support.py:256`), so anyone holding the agent key can post a turn
        claiming `declarant='user'` and have it projected here. The chain is producer-trust end to
        end; the governance ledger's "convention-sound, not adversarially-sound" verdict still
        applies. An earlier version of this docstring claimed the link was unforgeable -- retracted,
        see the CORRECTION in `.agent/archive/plans/menhir-evidence-projection-episodes.md`.

        IDEMPOTENT on the turn: `MERGE` keys on `evidence_projection_of`, so N memories citing one
        turn yield ONE projection, not N.

        THE PROJECTION INHERITS THE TURN'S NAMESPACE, and `namespace` is a FILTER on which turns
        this caller may reach -- two separate things that were previously one.

        It used to stamp the CALLER's namespace on a turn matched globally. That is a content
        EXFILTRATION, not merely a mis-scoped link: it copies another tenant's verbatim user text
        into a node in the caller's own silo, where their recall then enriches and surfaces it.
        Worse than the admission link it accompanies, because it moves content across the
        boundary rather than drawing an edge across it.

        Stamping from `t.namespace` is what makes the fix correct rather than merely restrictive.
        A projection is a COPY OF THE TURN, so its home is wherever the turn lives; deriving it
        from the caller meant an unpinned caller projecting a turn in namespace X produced a
        projection in the default silo -- the content separated from its own tenant, a latent
        mis-filing that predates the tenancy work and that a caller-derived value could never fix.
        `namespace=None` does not filter, so an unpinned deployment reaches every turn exactly as
        before and each projection lands in the right silo. A blank namespace means `default`. The
        stamped silo is the canonical spelling (`fence_key_cypher`): a legacy `''` or missing turn
        namespace yields `'default'`, never `''`.
        """
        warn_if_on_event_loop("create_evidence_projection")
        # G-create: lock the turn's namespace fence in the same statement; refuse while an erase holds
        # it or when the turn or projection uuid is marked. A refusal creates nothing (returns None).
        native = self._dialect.native
        marker_lookup = (
            "OPTIONAL MATCH (_em_t:ErasureMarker {subject_uuid: $turn_evidence_uuid})\n"
            "            OPTIONAL MATCH (_em_p:ErasureMarker {subject_uuid: $projection_uuid})\n"
            "            WITH t, f, _em_t, _em_p"
            if native else ""
        )
        marker_guard = (
            "_em_t IS NULL AND _em_p IS NULL"
            if native
            else f"{marker_absent_for_param_cypher('turn_evidence_uuid')}\n"
            f"              AND {marker_absent_for_param_cypher('projection_uuid')}"
        )
        rows = self._execute(
            f"""
            MATCH (t:TurnEvidence {{turn_id: $turn_evidence_uuid}})
            WHERE t.role = 'user' AND t.declarant = 'user'
              AND t.text IS NOT NULL AND trim(t.text) <> ''
              AND ($namespace_key IS NULL OR {fence_key_cypher("t")} = $namespace_key)
            WITH t
            {fence_lock_cypher(fence_key_cypher("t"), now_expression=self._clock_expression)}
            WITH t, f
            {marker_lookup}
            WHERE coalesce(size(f.erasing_ops), 0) = 0
              AND {marker_guard}
            WITH t, f, replace(toLower(trim(coalesce(t.source_kind, ''))), '-', '_') = 'agent_quoted' AS agent_quoted
            MERGE (p:Episodic {{evidence_projection_of: t.turn_id}})
            ON CREATE SET
                p.created_epoch = coalesce(f.erasure_epoch, 0),
                p.uuid = $projection_uuid,
                p.name = $name,
                p.type = 'EPISODIC',
                p.scope = 'SESSION',
                p.content = t.text,
                p.is_evidence_projection = true,
                p.source = CASE WHEN agent_quoted THEN 'agent_quoted' ELSE 'user' END,
                p.source_confidence = CASE WHEN agent_quoted THEN $source_confidence_agent_quoted ELSE $source_confidence END,
                p.diff = null,
                p.user_flagged = false,
                p.bootstrap_scope = null,
                p.session_id = $session_id,
                p.user_id = $user_id,
                p.namespace = {fence_key_cypher("t")},
                p.created_at = {self._clock_expression},
                p.last_accessed = {self._clock_expression},
                p.sharpness = 0.0,
                p.edge_count = 0,
                p.processing_state = 'PENDING',
                p.processing_stage = 'queued',
                p.processing_progress = 0.0,
                p.processing_steps_total = 5,
                p.processing_steps_completed = 0,
                p.processing_llm_tasks_attempt = 0,
                p.processing_llm_tasks_total = 0,
                p.processing_llm_last_task_at = null,
                p.processing_attempts = 0,
                p.queued_at = {self._clock_expression},
                p.reference_time = coalesce(t.occurred_at, t.recorded_at),
                p.processing_owner = null,
                p.processing_lease_expires_at = null,
                p.processing_heartbeat_at = {self._clock_expression},
                p.processing_error = null,
                p.resolved_episode_uuid = null,
                p.enrichment_priority = 'P1',
                p.enriched_nodes_touched = 0,
                p.enriched_edges_touched = 0
            MERGE (p)-[:ADMITTED_ON]->(t)
            // `created` WITHOUT a flag property: our uuid is written only ON CREATE, so it comes back
            // only when this call is the one that made the node. A stored `created = true` would
            // survive on the node and report true forever, defeating the idempotency check.
            RETURN p.uuid AS uuid, (p.uuid = $projection_uuid) AS created
            """,
            params={
                "fence_nonce": uuid.uuid4().hex,
                "turn_evidence_uuid": turn_evidence_uuid,
                "projection_uuid": projection_uuid,
                "name": name,
                "session_id": session_id,
                "user_id": user_id,
                # A FILTER on which turns this caller may reach -- NOT the value stamped on the
                # projection, which is inherited from the turn itself. None means "do not
                # filter" and keeps an unpinned caller's reach exactly as it was.
                "namespace_key": None if namespace is None else normalize_namespace(namespace),
                # From the SSOT, never a literal. `source_confidence_for`'s own docstring records
                # that hardcoding this value here was drift (SSOT-09), and the tier ladder is the
                # kind of thing that gets tuned -- a literal would keep passing tests while silently
                # disagreeing with every other writer.
                "source_confidence": source_confidence_for("user"),
                # The same SSOT, for the other label this writer can stamp: an agent_quoted turn is
                # the agent's claim about what the user said, not a captured turn, so it must not
                # carry the apex user tier.
                "source_confidence_agent_quoted": source_confidence_for("agent_quoted"),
            },
        )
        if not rows:
            return None
        row = rows[0]
        if not row.get("created"):
            return None  # already projected on an earlier memory citing the same turn
        return str(row["uuid"])

    def link_episode_admission(
        self, *, episode_uuid: str, turn_evidence_uuid: str, namespace: str | None = None
    ) -> bool:
        """Record WHICH `:TurnEvidence` an apex-tier memory was admitted on:
        `(:Episodic)-[:ADMITTED_ON]->(:TurnEvidence)`.

        The admission gate already resolves this pair to decide the claim's tier, then drops it, so the
        same user turn lived in the graph twice under two identities with nothing joining them: a
        scalar View could prove a human said something (`:TurnEvidence-[:FOUNDS]->(:TypedAssertion)`)
        but could not reach the memory built from that turn, and recall could return the memory without
        knowing a View existed about it. This edge closes that traversal.

        It does NOT merge the two stores (ADR 0001): `:TurnEvidence` stays raw evidence, out of normal
        recall, and stays independently writable — the hook captures triaged prompts whether or not
        anyone calls `add_memory`, so most evidence has no memory and the edge is legitimately absent.

        MATCH-only on both sides: never MERGE a node, so a bad uuid draws nothing rather than creating a
        stub that would later read as evidence that does not exist. Idempotent on the relationship, so a
        replayed ingest does not fan out duplicates. Returns True when the edge exists after the call.

        ``namespace`` scopes BOTH endpoints and is opt-in (``None`` does not filter). Both ids come
        from the caller, and matching them globally meant a caller could join ANY episode to ANY
        turn -- including two nodes neither of which was its own, drawing a permanent provenance
        edge inside another tenant's graph. The predicate is on both MATCHes rather than one,
        because scoping only the episode would still let a caller's own memory be joined to
        someone else's captured turn, which is the direction that leaks.

        The two endpoints must always be in the same silo: ``fence_key(e) = fence_key(t)``, so
        ``''``/null/``'default'`` are one silo and a cross-silo pair is refused even when
        ``namespace=None``. A caller scope is normalized (blank -> ``'default'``) and bound as
        ``$namespace_key``; the old ``$namespace``/coalesce predicates are gone.

        The statement takes the turn's namespace fence lock and refuses while an erase holds it
        (``coalesce(size(f.erasing_ops), 0) = 0``) or while either endpoint carries an
        ErasureMarker. A refusal yields no linked row -> False.
        """
        warn_if_on_event_loop("link_episode_admission")
        native = self._dialect.native
        marker_lookup = (
            "OPTIONAL MATCH (_em_e:ErasureMarker {subject_uuid: $episode_uuid})\n"
            "            OPTIONAL MATCH (_em_t:ErasureMarker {subject_uuid: $turn_evidence_uuid})\n"
            "            WITH e, t, f, _em_e, _em_t"
            if native else ""
        )
        marker_guard = (
            "_em_e IS NULL AND _em_t IS NULL"
            if native
            else f"{marker_absent_for_param_cypher('episode_uuid')}\n"
            f"              AND {marker_absent_for_param_cypher('turn_evidence_uuid')}"
        )
        namespace_key = None if namespace is None else normalize_namespace(namespace)
        rows = self._execute(
            f"""
            MATCH (e:Episodic {{uuid: $episode_uuid}})
            MATCH (t:TurnEvidence {{turn_id: $turn_evidence_uuid}})
            WHERE {fence_key_cypher("e")} = {fence_key_cypher("t")}
              AND ($namespace_key IS NULL OR {fence_key_cypher("e")} = $namespace_key)
            WITH e, t
            {fence_lock_cypher(fence_key_cypher("t"), now_expression=self._clock_expression)}
            WITH e, t, f
            {marker_lookup}
            WHERE coalesce(size(f.erasing_ops), 0) = 0
              AND {marker_guard}
            MERGE (e)-[:ADMITTED_ON]->(t)
            RETURN count(*) AS linked
            """,
            params={
                "episode_uuid": episode_uuid,
                "turn_evidence_uuid": turn_evidence_uuid,
                "namespace_key": namespace_key,
                "fence_nonce": uuid.uuid4().hex,
            },
        )
        return bool(rows and int(rows[0].get("linked") or 0) > 0)

    def find_pending_evidence_projection_uuid(
        self, *, turn_evidence_uuid: str, namespace: str | None = None
    ) -> str | None:
        """Return the existing pending projection for an idempotent admission retry."""

        rows = self._execute(
            """
            MATCH (p:Episodic {evidence_projection_of: $turn_evidence_uuid})
            WHERE coalesce(p.is_evidence_projection, false)
              AND p.processing_state = 'PENDING'
              AND """ + tenant_scope_cypher("p") + """
            RETURN p.uuid AS uuid
            ORDER BY coalesce(p.queued_at, p.created_at) ASC, p.uuid ASC
            LIMIT 1
            """,
            params={
                "turn_evidence_uuid": turn_evidence_uuid,
                **tenant_scope_params(namespace),
            },
        )
        if not rows or not str(rows[0].get("uuid") or "").strip():
            return None
        return str(rows[0]["uuid"])

    def list_pending_episode_uuids(self, *, max_attempts: int, limit: int = 100) -> list[str]:
        safe_limit = max(1, min(limit, 500))
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.processing_attempts), 0) < $max_attempts",
                "coalesce(toInteger(n.transient_retries), 0) < $transient_max",
                f"coalesce(properties(n)['retry_after'], {self._clock_expression}) <= {self._clock_expression}",
                EPISODE_NOT_MARKED,
            )
            .return_raw("n.uuid AS uuid")
            .order_by("coalesce(n.queued_at, n.created_at) ASC, n.uuid")
            .limit()
            .build()
        )
        rows = self._execute(
            query,
            params={
                "limit": safe_limit,
                "max_attempts": max(1, max_attempts),
                "transient_max": TRANSIENT_RETRY_CAP,
            },
        )
        return [str(row["uuid"]) for row in rows if row.get("uuid")]

    def fail_transient_exhausted_pending_episodes(
        self, *, transient_max: int = TRANSIENT_RETRY_CAP
    ) -> int:
        """Park PENDING episodes whose transient requeues hit the cap (#79/#70).

        The genuine-failure sibling (`fail_exhausted_pending_episodes`) can never fire on a
        purely transient history because those attempts are refunded; without this arm a
        permanently dead provider would leave episodes bouncing PENDING forever.
        """
        query = (
            Cypher()
            .match("(n:Episodic)")
            .where(
                "n.processing_state = 'PENDING'",
                "coalesce(toInteger(n.transient_retries), 0) >= $transient_max",
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    "n.processing_state = 'FAILED'",
                    "n.processing_stage = 'failed'",
                    "n.processing_substage = 'pending_transient_exhausted'",
                    f"n.processing_substage_started_at = {self._clock_expression}",
                    "n.processing_progress = 100.0",
                    "n.processing_steps_completed = coalesce("
                    " toInteger(n.processing_steps_total),"
                    " coalesce(toInteger(n.processing_steps_completed), 5))",
                    *LLM_RESET_SET,
                    "n.processing_owner = null",
                    "n.processing_lease_expires_at = null",
                    f"n.processing_heartbeat_at = {self._clock_expression}",
                    "n.processing_started_at = null",
                    f"n.processing_completed_at = {self._clock_expression}",
                    "n.processing_error = CASE"
                    " WHEN n.processing_error IS NULL OR trim(toString(n.processing_error)) = ''"
                    " THEN 'pending_transient_exhausted'"
                    " ELSE n.processing_error END",
                )
            )
            .return_raw("count(n) AS failed")
            .build()
        )
        rows = self._execute(query, params={"transient_max": max(1, transient_max)})
        return int(rows[0].get("failed", 0)) if rows else 0

    def fetch_failed_episode_retry_candidates(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 500))
        if self._dialect.native:
            retry_tier = (
                "CASE WHEN (properties(n)['retry_parked_for'] IS NULL"
                f" OR properties(n)['retry_parked_for'] <> toString({_FAILED_AT})) THEN 0"
                f" WHEN ({_TWIN_LINK_SET} AND g IS NOT NULL"
                f" AND ({_TWIN_LINK_OUTCOME_OK} OR twin_has_entity))"
                " AND coalesce(properties(n)['retry_parked_reason'], '') <> 'exhausted' THEN 1"
                f" WHEN properties(n)['retry_parked_at'] < {self._park_recheck_cutoff_expression} THEN 2"
                " ELSE 3 END"
            )
            query = (
                Cypher()
                .match("(n:Episodic)")
                .where("n.processing_state = 'FAILED'", EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
                .optional_match(f"{_TWIN_LINK_MATCH}")
                .optional_match("(g)-[:MENTIONS]->(ge:Entity)")
                .with_clause("n, g, count(ge) > 0 AS twin_has_entity")
                .with_clause(f"n, {retry_tier} AS retry_tier")
                .where("retry_tier < 3")
                .return_fields(EPISODE_RETRY_FIELDS)
                .order_by(f"retry_tier ASC, {_FAILED_AT} ASC")
                .limit()
                .build()
            )
        else:
            query = (
                Cypher()
                .match("(n:Episodic)")
                .where("n.processing_state = 'FAILED'", EPISODE_NOT_ERASED, EPISODE_NOT_MARKED)
                # #925: skip a row parked for THIS failure. The marker names the failure it was
                # parked for, so a later failure (new timestamp) is a candidate again even if no
                # requeue path cleared the marker. #1007: a parked row with a twin link is re-admitted.
                .with_clause(f"n, {_RETRY_TIER} AS retry_tier")
                .where("retry_tier < 3")
                .return_fields(EPISODE_RETRY_FIELDS)
                .order_by(f"retry_tier ASC, {_FAILED_AT} ASC")
                .limit()
                .build()
            )
        return self._execute(
            query, params={"limit": safe_limit, "park_recheck_s": RETRY_PARK_RECHECK_S}
        )

    def park_failed_episode_retry(self, episode_uuid: str, *, failed_at: str, reason: str) -> bool:
        """Mark a FAILED episode the retry job judged not retryable for this failure (#925).

        Only the retry candidate query reads the marker; the episode stays FAILED for every
        other reader. `failed_at` is the candidate row's `processing_completed_at` (the ordering
        timestamp as a string): the write is a no-op if the episode has failed again since.
        """
        query = (
            Cypher()
            .match("(n:Episodic {uuid: $episode_uuid})")
            .where(
                "n.processing_state = 'FAILED'",
                f"toString({_FAILED_AT}) = $failed_at",
                EPISODE_NOT_MARKED,
            )
            .set(
                (
                    f"n.retry_parked_at = {self._clock_expression}",
                    "n.retry_parked_for = $failed_at",
                    "n.retry_parked_reason = $reason",
                )
            )
            .return_raw("count(n) AS parked")
            .build()
        )
        rows = self._execute(
            query,
            params={"episode_uuid": episode_uuid, "failed_at": failed_at, "reason": reason},
        )
        return bool(rows and int(rows[0].get("parked", 0)) > 0)

    def fetch_failed_error_signatures(self, limit: int = 25) -> list[dict[str, Any]]:
        """Group FAILED episodes by their error text, most common first.

        Feeds the queue-health job's stuck-backlog warning. Grouping first keeps the
        classification cost proportional to the number of DISTINCT causes (small) rather
        than to the size of the backlog, which can be hundreds of episodes.

        Classification itself deliberately stays in Python (`classify_enrichment_failure`)
        rather than being reimplemented in Cypher, so the marker lists cannot drift apart.
        """
        safe_limit = max(1, min(limit, 200))
        return self._execute(
            f"""
            MATCH (e:Episodic) WHERE e.processing_state = 'FAILED'
            {row_erasure_gate_cypher("e", "e")}
            WITH coalesce(e.processing_error, '(no error recorded)') AS error,
                 count(*) AS count,
                 min(coalesce(e.processing_completed_at, e.created_at)) AS oldest
            RETURN error, count, toString(oldest) AS oldest_at
            ORDER BY count DESC, error ASC
            LIMIT $limit
            """,
            params={"limit": safe_limit},
        )
