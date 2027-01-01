"""MCP event, failure, and episode-task telemetry operations."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from menhir.infrastructure.telemetry.event_store_episodes import _EventStoreEpisodesMixin
from menhir.infrastructure.telemetry.event_store_failures import (
    _EventStoreFailuresMixin,
    _clamp_fetch_limit,
)

logger = logging.getLogger(__name__)


# Cohesive method families live in the event_store_* sibling modules beside this facade.
class TelemetryEventStoreMixin(
    _EventStoreFailuresMixin,
    _EventStoreEpisodesMixin,
):
    def record(
        self,
        *,
        kind: str,
        operation: str,
        started_at: str,
        completed_at: str,
        duration_ms: int,
        success: bool,
        error: str | None,
        input_size: int | None,
        result_size: int | None,
        payload_preview: str | None,
        namespace: str | None = None,
        node_uuid: str | None = None,
        client_name: str | None = None,
        client_id: str | None = None,
        session_id: str | None = None,
        tier: str | None = None,
        stage: str | None = None,
    ) -> None:
        """Persist a single MCP event.

        CF-29: the identity columns (`client_name`, `client_id`, `session_id`, `tier`) and `stage`
        are resolved by the caller from the request context, not read here -- this layer has no
        request scope. All five default to None so background/internal writers that have no caller
        are unaffected.
        """

        self._insert_events([{
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_ms": duration_ms,
            "operation": operation,
            "kind": kind,
            "success": 1 if success else 0,
            "error": error,
            "input_size": input_size,
            "result_size": result_size,
            "payload_preview": payload_preview,
            "namespace": namespace,
            "node_uuid": node_uuid,
            "client_name": client_name,
            "client_id": client_id,
            "session_id": session_id,
            "tier": tier,
            "stage": stage,
        }], wait_for_commit=False)

    def _record_batch(self, events: list[dict[str, Any]]) -> None:
        """Preserve the synchronous worker's durability for acknowledged calls."""
        self._insert_events(events, wait_for_commit=True)

    def _insert_events(self, events: list[dict[str, Any]], *, wait_for_commit: bool) -> None:
        self._ensure_ready()
        with self._connect() as conn:
            if wait_for_commit:
                # Ordinary off-loop observations use NORMAL. These callers previously
                # used a worker connection with FULL and still await its commit.
                conn.execute("PRAGMA synchronous=FULL")
            conn.executemany(
                """
                INSERT INTO mcp_events (
                    started_at, completed_at, duration_ms, operation, kind, success, error,
                    input_size, result_size, payload_preview, namespace, node_uuid,
                    client_name, client_id, session_id, tier, stage
                ) VALUES (
                    :started_at, :completed_at, :duration_ms, :operation, :kind, :success, :error,
                    :input_size, :result_size, :payload_preview, :namespace, :node_uuid,
                    :client_name, :client_id, :session_id, :tier, :stage
                )
                """,
                events,
            )

    def fetch_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch the most recent MCP events newest first, up to 500."""

        self._ensure_ready()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, started_at, completed_at, duration_ms, operation, kind,
                       success, error, input_size, result_size, payload_preview
                FROM mcp_events
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (_clamp_fetch_limit(limit),),
            ).fetchall()
            return [dict(row) for row in rows]
