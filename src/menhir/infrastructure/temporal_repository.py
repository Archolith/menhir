"""TemporalRepository — direct graph reads/writes for TEMPORAL :Entity nodes.

TEMPORAL nodes are :Entity nodes with type='TEMPORAL' and a target_date property.
They bypass the Graphiti enrichment pipeline and are written directly via Cypher.

They surface in hook output within a ±30-day window around target_date, and
auto-decay via lifecycle once target_date has passed (compress after 7 days idle,
delete after 30 days idle). Closing a TEMPORAL node sets status='completed',
suppressing it from hook output and triggering fast compress.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from menhir.domain.bootstrap_scope import normalize_bootstrap_scope_for_flag
from menhir.domain.namespace import (
    optional_recall_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.reminder_date import normalize_reminder_date
from menhir.infrastructure.cypher import target_day_cypher
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erase_refusal import refusing_erased_writes
from menhir.infrastructure.erasure_fence_attempts import FenceExecutor
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.infrastructure.publish_fence import (
    NEW_TEXT,
    CopyFenced,
    execute_copy_fenced,
)


@graph_operations("temporal")
class TemporalRepository:
    """TEMPORAL CRUD with typed Neo4j instants or canonical UTC strings on Falkor."""

    def __init__(self, neo4j: Any) -> None:
        self.neo4j = neo4j

    def _instant_parameter(self, name: str) -> str:
        return dialect_for(self.neo4j).instant_parameter(name)

    def _now_instant(self) -> object:
        return dialect_for(self.neo4j).instant_value(datetime.now(timezone.utc).isoformat())

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def create_temporal(
        self,
        *,
        content: str,
        target_date: str,
        source: str = "claude-code",
        name: str | None = None,
        user_flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str | None = None,
        turn_evidence_uuid: str | None = None,
        turn_evidence_repo: Any | None = None,
        audit_recorder: Any | None = None,
    ) -> dict[str, Any]:
        """Create an open TEMPORAL :Entity node.

        Args:
            content:     The reminder/fact text.
            target_date: ISO date string (YYYY-MM-DD), e.g. "2027-02-16".
            source:      Origin identifier (default: claude-code).
            name:        Short display name; defaults to first 60 chars of content.
            user_flagged: If True, mark as permanently retained (exempt from decay).
            bootstrap_scope: Optional startup pin scope for a flagged memory.
            namespace:   Optional silo to scope this node to. None/"default" resolve
                         to the shared default group, matching the behavior of every
                         other ingestion path (see domain.namespace).
            turn_evidence_uuid: Optional UUID of a :TurnEvidence node for user-tier grounding.
            turn_evidence_repo: Optional TurnEvidenceRepository for fetching evidence (testing).
            audit_recorder: Optional callable to record admission audit (from memory_graph_adapter).

        Returns:
            Dict with uuid, content, target_date, status, created_at.
        """
        import logging

        from menhir.domain.namespace import (
            namespace_to_group_id,
            normalize_namespace,
            stamped_namespace,
        )
        from menhir.domain.secret_scrub import ensure_scrubbed

        content = ensure_scrubbed(content)
        name = ensure_scrubbed(name)
        from menhir.domain.truth.admission_gate import evaluate_user_tier_claim

        logger_temp = logging.getLogger(__name__)

        # Gate user-tier claims: fetch turn evidence and evaluate.
        # Rewrite source BEFORE persistence so it's never stored at ungrounded high tier.
        # Wrap in try/except so any gate evaluation errors fail closed (downgrade to agent_inference).
        effective_source = source
        verdict = None
        if source.strip().lower() in ("user", "manual"):
            try:
                turn_evidence = None
                if turn_evidence_uuid and turn_evidence_repo:
                    turn_evidence = turn_evidence_repo.fetch_by_uuid(turn_evidence_uuid)
                verdict = evaluate_user_tier_claim(
                    requested_source=source,
                    turn_evidence=turn_evidence,
                    claimed_text=content,
                    session_id=None,  # TEMPORAL has no session_id; rely on namespace only
                    namespace=namespace,
                )
                effective_source = verdict.effective_source
            except Exception as e:  # noqa: BLE001 -- any evidence failure downgrades the source
                # Fail closed: any gate evaluation error downgrades to agent_inference
                logger_temp.warning(
                    "Admission gate evaluation failed for TEMPORAL (namespace=%s): %s; downgrading to agent_inference",
                    namespace, type(e).__name__,
                )
                effective_source = "agent_inference"
                verdict = evaluate_user_tier_claim(
                    requested_source=source,
                    turn_evidence=None,
                    claimed_text=content,
                    session_id=None,
                    namespace=namespace,
                )

        node_uuid = str(uuid4())

        # Validate and normalise the target date on both dialects before anything is written.
        target_date = normalize_reminder_date(target_date, field="target_date")

        # A bootstrap pin is a retained startup pin; it requires flagged=true.
        bootstrap_scope = normalize_bootstrap_scope_for_flag(bootstrap_scope, user_flagged)

        now = self._now_instant()
        node_name = (name or content)[:60]
        group_id = namespace_to_group_id(namespace)
        node_namespace = stamped_namespace(namespace)

        query = f"""
            // CF-158 criterion 1: MERGE on the uuid, not CREATE. `:Entity.uuid` carries no
            // uniqueness constraint and cannot be given one (graphiti owns a plain index on that
            // property and recreates it every startup), so a re-executed CREATE leaves TWO nodes
            // sharing one uuid. MERGE makes re-execution of this exact statement a no-op instead.
            // ON CREATE SET, never a bare SET: a match means the node already exists, and
            // overwriting it would reset `status`, `last_accessed` and any later edit back to the
            // values this call was born with.
            MERGE (n:Entity {{uuid: $uuid}})
            ON CREATE SET
                n.name         = $name,
                n.summary      = '',
                n.content      = $content,
                n.group_id     = $group_id,
                n.namespace    = $namespace,
                n.type         = 'TEMPORAL',
                n.target_date  = $target_date,
                n.status       = 'open',
                n.source       = $source,
                n.scope        = 'PERSISTENT',
                n.user_flagged = $user_flagged,
                n.bootstrap_scope = $bootstrap_scope,
                n.created_at   = {self._instant_parameter('now')},
                n.last_accessed = {self._instant_parameter('now')},
                n.freshness    = 'ACTIVE',
                n.edge_count   = 0,
                n.sharpness    = 1.0
            """
        write_params = {
            "uuid": node_uuid,
            "name": node_name,
            "content": content,
            "group_id": group_id,
            "namespace": node_namespace,
            "target_date": target_date,
            "source": effective_source,
            "user_flagged": user_flagged,
            "bootstrap_scope": bootstrap_scope,
            "now": now,
        }

        def work(tx: FenceExecutor) -> list[dict[str, Any]]:
            return list(tx.execute(query, params=write_params))

        # ADR 0028: a first write of new text, refused while its namespace has an erase open or
        # when the turn evidence it cites is marked. The anchor is the caller-given uuid.
        anchors = [turn_evidence_uuid] if turn_evidence_uuid else []
        with refusing_erased_writes():
            execute_copy_fenced(
                self.neo4j,
                normalize_namespace(node_namespace),
                NEW_TEXT,
                (),
                work,
                anchor_uuids=anchors,
            )

        # Audit trail (best-effort): record admission verdict. Never block on audit write.
        if verdict is not None and audit_recorder is not None:
            try:
                audit_recorder(
                    subject="temporal",
                    namespace=namespace,
                    requested_source=source,
                    effective_source=verdict.effective_source,
                    granted=verdict.granted,
                    turn_evidence_uuid=verdict.turn_evidence_uuid,
                    reason=verdict.reason,
                )
            except CopyFenced as fenced:
                logger_temp.info(
                    "Admission audit refused for TEMPORAL (namespace=%s): %s",
                    namespace, fenced.reason,
                )
            except Exception as exc:  # noqa: BLE001 -- the temporal write is already durable
                # WARNING, not DEBUG: a dropped verdict is a gap in the audit trail (#604).
                logger_temp.warning(
                    "Failed to record admission audit for TEMPORAL (namespace=%s, reason=%s); "
                    "the audit record may be missing (non-fatal, %s)",
                    namespace, verdict.reason, type(exc).__name__,
                )

        return {
            "uuid": node_uuid,
            "name": node_name,
            "content": content,
            "target_date": target_date,
            "status": "open",
            "created_at": now,
        }

    def complete_temporal(self, uuid: str) -> bool:
        """Mark a TEMPORAL node as completed. Returns True if it was open."""
        now = self._now_instant()
        rows = self.neo4j.execute(
            f"""
            MATCH (n:Entity {{uuid: $uuid, type: 'TEMPORAL'}})
            WHERE n.status = 'open'
            SET n.status = 'completed', n.last_accessed = {self._instant_parameter('now')}
            RETURN count(n) AS updated
            """,
            {"uuid": uuid, "now": now},
        )
        return bool(rows and int(rows[0].get("updated", 0)) > 0)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    def list_in_window(
        self, *, window_days: int = 30, namespace: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return open TEMPORAL nodes whose target_date is within ±window_days of today.

        ``namespace`` is opt-in: omitting it lists every silo, as in ``TodoRepository.list_todos``.
        The shared namespace predicate decides membership: a reminder with no
        namespace property belongs to its ``group_id``, and one with neither reads as ``default``
        rather than being stranded. A blank scope means the default silo here, not every silo.

        A stored ``target_date`` that names no day is left out instead of failing the query
        (``target_day_cypher``, #1979). ``target_date`` is returned as it was stored.
        """
        safe_window = max(1, min(window_days, 365))
        # CF-44: unbounded before. Every returned row becomes a line in the hook block, so the
        # bound belongs in the query -- trimming in the formatter still pays for transporting
        # and parsing rows nobody will read. `None` keeps the unbounded form for callers that
        # genuinely want the whole window (the reminder tooling), so this narrows the hook, not
        # everything that lists reminders.
        safe_limit = None if limit is None else max(1, min(int(limit), 500))
        bound = "" if safe_limit is None else "\n            LIMIT $limit"
        read_scope = optional_recall_namespace(namespace)
        scope = (
            "" if read_scope is None else f"              AND {tenant_scope_cypher('n')}\n"
        )
        date_predicate = (
            "target_day >= toString(date() - duration({days: $window})) "
            "AND target_day <= toString(date() + duration({days: $window}))"
        )
        params: dict[str, Any] = {
            "window": safe_window, "limit": safe_limit, **tenant_scope_params(read_scope),
        }
        if dialect_for(self.neo4j).native:
            today = datetime.now(timezone.utc).date()
            params.update(
                window_start=(today - timedelta(days=safe_window)).isoformat(),
                window_end=(today + timedelta(days=safe_window)).isoformat(),
            )
            date_predicate = "target_day >= $window_start AND target_day <= $window_end"
        return self.neo4j.execute(
            f"""
            MATCH (n:Entity)
            WHERE n.type = 'TEMPORAL'
              AND n.status = 'open'
              AND n.target_date IS NOT NULL
{scope}            WITH n, {target_day_cypher("n")} AS target_day
            WHERE {date_predicate}
            {row_erasure_gate_cypher("n", "n, target_day")}
            RETURN
                n.uuid        AS uuid,
                n.name        AS name,
                n.content     AS content,
                n.target_date AS target_date,
                n.status      AS status
            ORDER BY target_day ASC{bound}
            """,
            params,
        )
