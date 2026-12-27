"""Read access to previously saved Recall and Extraction Lab runs; neither lab saves new ones."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


class _EventStoreLabRunsMixin:
    def record_recall_lab_run(
        self,
        *,
        request_payload: dict[str, Any],
        result_payload: dict[str, Any],
    ) -> int | None:
        """Skip saving a Recall Lab run and return no run id.

        This boundary does not receive independent ownership evidence for every retained
        contribution. Neither payload can supply that proof. Refuse before inspecting
        content, initializing SQLite, or saving even a metadata-only row.
        """
        return None

    def fetch_recall_lab_runs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent Recall Lab run summaries, newest first."""

        self._ensure_ready()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, recorded_at, query, preset, namespace, judge_enabled,
                       judge_ok, judge_model, winner_id, tied_ids_json, arms_json
                FROM recall_lab_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["judge_enabled"] = bool(item["judge_enabled"])
            item["judge_ok"] = None if item["judge_ok"] is None else bool(item["judge_ok"])
            item["tied_ids"] = json.loads(item.pop("tied_ids_json"))
            item["arms"] = json.loads(item.pop("arms_json"))
            results.append(item)
        return results

    def fetch_recall_lab_run(self, run_id: int) -> dict[str, Any] | None:
        """Return the complete stored request and result for one Recall Lab run."""

        self._ensure_ready()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT id, recorded_at, request_json, result_json
                FROM recall_lab_runs
                WHERE id = ?
                """,
                (int(run_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "recorded_at": row["recorded_at"],
            "request": json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]),
        }

    def fetch_extraction_lab_runs(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent Extraction Lab run summaries, newest first."""

        self._ensure_ready()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT id, recorded_at, current_message, arms_json
                FROM extraction_lab_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["arms"] = json.loads(item.pop("arms_json"))
            results.append(item)
        return results

    def fetch_extraction_lab_run(self, run_id: int) -> dict[str, Any] | None:
        """Return the complete stored request and result for one Extraction Lab run."""

        self._ensure_ready()
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT id, recorded_at, request_json, result_json
                FROM extraction_lab_runs
                WHERE id = ?
                """,
                (int(run_id),),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "recorded_at": row["recorded_at"],
            "request": json.loads(row["request_json"]),
            "result": json.loads(row["result_json"]),
        }
