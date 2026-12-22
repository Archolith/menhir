"""Turn-evidence capture and load delegates.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any

from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt


class TurnEvidenceMixin:
    """Turn-evidence capture and load delegates."""

    # --- selective :TurnEvidence capture (ADR 0001) ---
    def record_turn_evidence(self, **kwargs: Any) -> dict[str, Any]:
        return self._turn_evidence.record_turn_evidence(**kwargs)

    def fetch_turn_evidence(self, turn_id: str) -> dict[str, Any] | None:
        """Fetch one :TurnEvidence node by its turn_id for admission gating."""
        return self._turn_evidence.fetch_by_uuid(turn_id)

    def load_preceding_turn_evidence_context(
        self,
        turn_id: str,
        *,
        namespace: str,
        limit: int = 2,
    ) -> list[dict[str, Any]]:
        """Load adjacent dialogue turns for a bounded relationless-extraction repair.

        ``namespace`` is the CALLER's namespace and is required: `turn_id` is caller-supplied,
        so without it a foreign turn's text reaches this namespace's extraction (CF-236).
        """
        return self._turn_evidence.load_preceding_context(
            turn_id, namespace=namespace, limit=limit
        )

    def load_preceding_turn_evidence_context_with_ids(
        self,
        turn_id: str,
        *,
        namespace: str,
        limit: int = 2,
    ) -> list[tuple[str, str]]:
        """Same selection and order as `load_preceding_turn_evidence_context`, as (turn_id, text).

        The publish fence records these turn ids so the repair context's READ_CONTEXT edges can be
        written in the publish transaction.
        """
        rows = self._turn_evidence.load_preceding_context(
            turn_id, namespace=namespace, limit=limit
        )
        return [(str(row["turn_id"]), str(row["text"])) for row in rows]

    def turn_evidence_stats(self) -> dict[str, Any]:
        return self._turn_evidence.evidence_stats()

    def count_turn_evidence(self, namespace: str) -> int:
        return self._turn_evidence.count_namespace(namespace)

    def fetch_namespace_build_counts(
        self,
        namespace: str,
        submitted_epoch_millis: list[int] | None = None,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._build_report.namespace_build_counts(
            namespace, submitted_epoch_millis, sections
        )

    def list_failed_evidence_projections(self, namespace: str) -> list[dict[str, Any]]:
        return self._build_report.failed_evidence_projections(namespace)

    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]:
        return self._build_report.promote_namespace_scope(namespace)

    def purge_turn_evidence(self, namespace: str, *, attempt: ErasureAttempt | None = None) -> int:
        """Delete `:TurnEvidence` for a namespace (not covered by group_id-keyed delete_namespace)."""
        if attempt is None:
            return self._turn_evidence.purge_namespace(namespace)
        return self._turn_evidence.purge_namespace(namespace, attempt=attempt)
