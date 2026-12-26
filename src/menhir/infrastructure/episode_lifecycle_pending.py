"""Pending-episode creation, ingest-key lookup, and content-embedding writes.

Part of EpisodeLifecycleRepository; composed by menhir.infrastructure.episode_lifecycle.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.erased_keys import INGEST_KEY
from menhir.domain.ingest import CopySource
from menhir.domain.preference import Preference, preference_key
from menhir.domain.namespace import normalize_namespace
from menhir.domain.secret_scrub import (
    SOURCE_EMBEDDING_INPUT_VERSION,
    ensure_scrubbed,
)
from menhir.domain.verbatim_skip_status import skip_projection_map_cypher
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.cypher import (
    EPISODE_NOT_ERASED,
    EPISODE_NOT_MARKED,
)
from menhir.infrastructure.erasure_fence import (
    fence_key_cypher,
    fence_lock_cypher,
)
from menhir.infrastructure.episode_lifecycle_core import (
    QUEUE_SOURCE_CAPTURE_VERSION,
    UNCHECKED,
)


class PendingEpisodeMixin:
    """Pending-episode creation, ingest-key lookup, and content-embedding writes."""

    def create_pending_episode(
        self,
        *,
        episode_uuid: str,
        name: str,
        content: str,
        session_id: str,
        user_id: str,
        source: str,
        source_confidence: float,
        diff: str | None = None,
        user_flagged: bool = False,
        bootstrap_scope: str | None = None,
        namespace: str = "default",
        reference_time: datetime | None = None,
        turn_role: str | None = None,
        ingest_key: str | None = None,
        ingest_request_sha256: str | None = None,
        extraction_mode: str | None = None,
        copy_source: CopySource | None = None,
        preference: Preference | None = None,
    ) -> str:
        """Create the PENDING episode under the erasure write admission (ADR 0028 decision 1).

        Raises ``CopyFenced``, having written nothing, while an erase holds the namespace or when an
        erase recorded ``ingest_key``. ``copy_source`` is set when the text was copied from another
        row: the write is then also refused if that row or its namespace was erased since.
        """
        name = str(ensure_scrubbed(name))
        content = ensure_scrubbed(content)
        diff = ensure_scrubbed(diff)
        ingest_key_set = (
            "            , n.ingest_key = $ingest_key,\n"
            "                n.ingest_request_sha256 = $ingest_request_sha256\n"
            if ingest_key is not None
            else ""
        )
        params: dict[str, Any] = {
            "episode_uuid": episode_uuid,
            "name": name,
            "content": content,
            "diff": diff,
            "session_id": session_id,
            "user_id": user_id,
            "source": source,
            "turn_role": turn_role,
            "source_confidence": source_confidence,
            "user_flagged": user_flagged,
            "bootstrap_scope": bootstrap_scope,
            "namespace": namespace,
            "reference_time": reference_time,
            "extraction_mode": extraction_mode,
            "source_capture_version": QUEUE_SOURCE_CAPTURE_VERSION,
        }
        params["episode_type"] = "PREFERENCE" if preference else "EPISODIC"
        if preference is not None:
            params["preference_key"] = preference_key(content)
            params["preference_json"] = preference.to_json()
            ingest_key_set += ", n.preference_key = $preference_key, n.preference_json = $preference_json"
        if ingest_key is not None:
            params["ingest_key"] = ingest_key
            params["ingest_request_sha256"] = ingest_request_sha256
        query = (
            f"""
            // CF-158 criterion 1, sibling label. `:Episodic.uuid` has no uniqueness constraint
            // either -- the duplicate census in that finding counted BOTH labels -- so this
            // carries the identical hazard as the TEMPORAL `:Entity` writes. Fixing one and
            // leaving this one is trap T26 exactly: the instance gets fixed, the class does not.
            MERGE (n:Episodic {{uuid: $episode_uuid}})
            ON CREATE SET
                n.name = $name,
                n.type = $episode_type,
                n.scope = 'SESSION',
                n.content = $content,
                n.diff = $diff,
                n.source = $source,
                n.turn_role = $turn_role,
                n.source_confidence = $source_confidence,
                n.user_flagged = $user_flagged,
                n.bootstrap_scope = $bootstrap_scope,
                n.session_id = $session_id,
                n.user_id = $user_id,
                n.namespace = $namespace,
                n.created_at = {self._clock_expression},
                n.last_accessed = {self._clock_expression},
                n.sharpness = 0.0,
                n.edge_count = 0,
                n.processing_state = 'PENDING',
                n.processing_stage = 'queued',
                n.processing_progress = 0.0,
                n.processing_steps_total = 5,
                n.processing_steps_completed = 0,
                n.processing_llm_tasks_attempt = 0,
                n.processing_llm_tasks_total = 0,
                n.processing_llm_last_task_at = null,
                n.processing_attempts = 0,
                n.queued_at = {self._clock_expression},
                n.reference_time = $reference_time,
                n.processing_owner = null,
                n.processing_lease_expires_at = null,
                n.processing_heartbeat_at = {self._clock_expression},
                n.processing_error = null,
                n.resolved_episode_uuid = null,
                n.enrichment_priority = 'P1',
                n.enriched_nodes_touched = 0,
                n.enriched_edges_touched = 0,
                n.ingest_source_capture_version = $source_capture_version,
                n.extraction_mode = $extraction_mode
            """
            + ingest_key_set
        )
        from menhir.infrastructure.publish_fence import (
            NEW_TEXT,
            _TxExecutor,
            execute_copy_fenced,
        )

        execute_copy_fenced(
            self.neo4j,
            normalize_namespace(namespace),
            NEW_TEXT if copy_source is None else copy_source.erasure_epoch,
            () if copy_source is None else copy_source.source_uuids,
            # _execute reads the FalkorDB clock when it is called, so it is read under the lock.
            lambda tx: self._execute(query, params=params, executor=_TxExecutor(tx)),
            retry_keys=[(INGEST_KEY, ingest_key)] if ingest_key is not None else (),
        )
        return episode_uuid

    def find_episode_by_ingest_key(
        self, ingest_key: str, *, admitted_namespace: str | None = None
    ) -> dict | None:
        """The anchor `:Episodic` stamped with this ingest key, or None (unique by constraint).

        With ``admitted_namespace`` the read runs under that namespace's write admission and raises
        ``CopyFenced`` while an erase holds it, so a node that erase may still delete is never
        reported as stored.
        """
        # The replay REPORTS the anchor's status, so it carries what effective_processing_row
        # needs to project a verbatim-skipped client onto its evidence projection.
        query = (
            f"""
            MATCH (n:Episodic {{ingest_key: $ingest_key}})
            OPTIONAL MATCH (p:Episodic {{uuid: n.extraction_skipped_for}})
            RETURN n.uuid AS uuid,
                   n.processing_state AS processing_state,
                   n.processing_substage AS processing_substage,
                   n.extraction_skipped_for AS extraction_skipped_for,
                   {skip_projection_map_cypher("p")} AS skip_projection,
                   n.namespace AS namespace,
                   n.ingest_request_sha256 AS ingest_request_sha256
            LIMIT 1
            """
        )
        params = {"ingest_key": ingest_key}
        if admitted_namespace is None:
            rows = self._execute(query, params=params)
        else:
            from menhir.infrastructure.publish_fence import (
                NEW_TEXT,
                _TxExecutor,
                execute_copy_fenced,
            )

            rows = execute_copy_fenced(
                self.neo4j,
                admitted_namespace,
                NEW_TEXT,
                (),
                lambda tx: self._execute(query, params=params, executor=_TxExecutor(tx)),
            )
        if not rows:
            return None
        row = rows[0]
        return {
            "uuid": row["uuid"],
            "processing_state": row["processing_state"],
            "processing_substage": row.get("processing_substage"),
            "extraction_skipped_for": row.get("extraction_skipped_for"),
            "skip_projection": row.get("skip_projection"),
            "namespace": row["namespace"],
            "ingest_request_sha256": row["ingest_request_sha256"],
        }

    def episode_has_content_embedding(self, episode_uuid: str, model: str | None = None) -> bool:
        """Whether this Menhir-owned `:Episodic` node already carries a content embedding.

        With ``model``, an embedding stamped by a DIFFERENT model does not count, so the ingest
        step re-embeds it instead of keeping a vector from another space (audit F2).
        """
        if model is None:
            rows = self._execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                RETURN n.content_embedding IS NOT NULL AS has_embedding
                """,
                params={"uuid": episode_uuid},
            )
        else:
            rows = self._execute(
                """
                MATCH (n:Episodic {uuid: $uuid})
                RETURN n.content_embedding IS NOT NULL
                       AND coalesce(n.content_embedding_model, '') = $model AS has_embedding
                """,
                params={"uuid": episode_uuid, "model": model},
            )
        return bool(rows and rows[0].get("has_embedding"))

    def set_episode_content_embedding(
        self,
        episode_uuid: str,
        embedding: list[float],
        model: str,
        *,
        expected_content: str | None = None,
        embedding_input_sha256: str | None = None,
        expected_embedding_at: Any = UNCHECKED,
    ) -> bool:
        """Stamp a content embedding onto Menhir's own `:Episodic` queue node.

        ``expected_embedding_at`` (``toString`` of the listed ``content_embedding_at``, or None for
        no vector) makes the write conditional on the vector being the one the caller listed, so a
        replacement written by another process after listing is never overwritten.

        The evidence-projection guard in the WHERE clause is the backstop: evidence
        projections are an entity source, not memory (ADR 0001), and must never be
        embedded into the source-memory lane. With ``expected_content``, the write happens only
        while the node still holds exactly that content, so a vector computed from text read
        earlier is never stamped onto changed text. A worker-supplied prepared-input digest
        is recorded with the vector only when that comparison is present. A replacement
        without a digest removes the preceding vector's receipt. The receipt carries the
        vector's write time, so a pre-receipt writer that replaces the vector without
        touching the receipt leaves a receipt that no longer matches ``content_embedding_at``.
        """
        native = isinstance(self.neo4j, FalkorLiteRepository)
        marker_lookup = (
            "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: n.uuid})\n"
            "            WITH n, f, _em"
            if native else ""
        )
        not_marked_expr = "_em IS NULL" if native else EPISODE_NOT_MARKED
        rows = self._execute(
            f"""
            MATCH (n:Episodic {{uuid: $uuid}})
            WITH n
            {fence_lock_cypher(fence_key_cypher("n"), now_expression=self._clock_expression)}
            WITH n, f
            {marker_lookup}
            WHERE NOT coalesce(n.is_evidence_projection, false)
              AND {menhir_queue_episode_cypher()}
              AND coalesce(size(f.erasing_ops), 0) = 0
              AND {EPISODE_NOT_ERASED}
              AND {not_marked_expr}
              AND ($expected_content IS NULL OR n.content = $expected_content)
              AND ($check_embedding_at = false
                   OR coalesce(toString(n.content_embedding_at), '')
                      = coalesce($expected_embedding_at, ''))
            WITH n, {self._clock_expression} AS embedded_at
            SET n.content_embedding = $embedding,
                n.content_embedding_model = $model,
                n.content_embedding_at = embedded_at,
                n.ingest_embedding_input_version = $embedding_input_version,
                n.ingest_embedding_input_sha256 = $embedding_input_sha256,
                n.ingest_embedding_input_at = CASE
                    WHEN $embedding_input_version IS NULL THEN null ELSE embedded_at END
            REMOVE n.source_embedding_failures, n.source_embedding_last_failed_at
            RETURN n.uuid AS uuid
            """,
            params={
                "uuid": episode_uuid,
                "fence_nonce": uuid.uuid4().hex,
                "embedding": embedding,
                "model": model,
                "expected_content": expected_content,
                "check_embedding_at": expected_embedding_at is not UNCHECKED,
                "expected_embedding_at": (
                    None if expected_embedding_at is UNCHECKED else expected_embedding_at
                ),
                "embedding_input_version": (
                    SOURCE_EMBEDDING_INPUT_VERSION
                    if expected_content is not None and embedding_input_sha256 is not None
                    else None
                ),
                "embedding_input_sha256": (
                    embedding_input_sha256 if expected_content is not None else None
                ),
            },
        )
        return bool(rows)

    def record_source_embedding_failures(
        self, episode_uuids: list[str], limit: int | None = None,
    ) -> dict[str, int]:
        """Bump the repair-failure count and stamp the attempt time on each episode (#921).

        Read by ``list_episodes_missing_content_embedding(max_failures=...)``; cleared by a
        successful ``set_episode_content_embedding``. Returns ``{uuid: new count}`` for the episodes whose
        count reached ``limit`` (just excluded from the listing); empty when ``limit`` is None.
        """
        if not episode_uuids:
            return {}
        if isinstance(self.neo4j, FalkorLiteRepository):
            rows = self._execute(
                f"""
                MATCH (n:Episodic)
                WHERE n.uuid IN $uuids
                SET n.source_embedding_failures = coalesce(n.source_embedding_failures, 0) + 1,
                    n.source_embedding_last_failed_at = {self._clock_expression}
                RETURN n.uuid AS uuid, n.source_embedding_failures AS failures
                """,
                params={"uuids": list(episode_uuids)},
            )
        else:
            rows = self.neo4j.execute(
                """
                MATCH (n:Episodic)
                WHERE n.uuid IN $uuids
                SET n.source_embedding_failures = coalesce(n.source_embedding_failures, 0) + 1,
                    n.source_embedding_last_failed_at = datetime()
                RETURN n.uuid AS uuid, n.source_embedding_failures AS failures
                """,
                params={"uuids": list(episode_uuids)},
            )
        if limit is None:
            return {}
        return {str(r["uuid"]): int(r["failures"]) for r in rows
                if int(r.get("failures") or 0) >= limit}
