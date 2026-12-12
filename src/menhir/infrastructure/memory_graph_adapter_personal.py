"""Personal-memory consolidation delegates over user turn evidence.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


class PersonalMemoryMixin:
    """Personal-memory consolidation delegates over user turn evidence."""

    # --- personal-memory consolidation (perception) ---
    # Discovery reads role=user :TurnEvidence only. The legacy `user:`-prefixed Episodic fallback
    # was removed (#271, as #95 did for the scalar path).
    def list_dirty_namespaces(self, *, limit: int = 200) -> list[str]:
        return self._turn_evidence.list_dirty_evidence_namespaces(limit=limit)

    def load_user_episodes(self, namespace: str, *, limit: int = 500) -> list[dict[str, Any]]:
        return self._turn_evidence.load_user_evidence(namespace, limit=limit)

    def mark_consolidated(self, namespace: str, *, at: str) -> None:
        self._personal_memory.mark_consolidated(namespace, at=at)

    def list_scalar_dirty_namespaces(
        self, *, perceiver_version: str, limit: int = 200
    ) -> list[str]:
        """Namespaces due for typed-scalar consolidation (ScalarStateView C.4.3) per the independent,
        version-stamped :ScalarConsolidationWatermark cursor — NOT the counter watermark. Dirty when
        never scalar-consolidated, consolidated by a different perceiver_version, or carrying episodes
        beyond the stored cursor.

        Reads canonical role=user :TurnEvidence ONLY — no Episodic `user:`-prefix fallback (issue #95).
        The work-discovery cursor is the SAME :ScalarConsolidationWatermark the legacy path used, so
        existing cursors remain valid."""
        return self._turn_evidence.list_scalar_dirty_evidence_namespaces(
            perceiver_version=perceiver_version, limit=limit)

    def load_next_scalar_batch(
        self, namespace: str, *, perceiver_version: str, limit: int = 500
    ) -> list[dict[str, Any]]:
        """The next bounded page of user :TurnEvidence AFTER the namespace's scalar cursor (C.4.3
        truncation-safe backfill), keyed by `turn_id` as the grounding anchor. Rows carry the same
        shape as the legacy Episodic path: `cursor_at` is the monotonic work-discovery key the caller
        advances the cursor with; `valid_at` is the assertion's world time."""
        return self._turn_evidence.load_next_scalar_evidence_batch(
            namespace, perceiver_version=perceiver_version, limit=limit)

    def advance_scalar_cursor(
        self, namespace: str, *, cursor_at: str, cursor_uuid: str,
        perceiver_version: str, at: str, evaluated: list[dict[str, str]] | None = None,
    ) -> None:
        """Advance the namespace's scalar cursor to the last processed episode's monotonic
        work-discovery key `cursor_at` (C.4.3, NOT world-time). Called only after a batch actually
        ran, so a partial backfill resumes without stranding the tail.

        Uses the SAME :ScalarConsolidationWatermark cursor store the evidence-path discovery/batch
        queries read, so load and advance stay consistent."""
        self._personal_memory.advance_scalar_cursor(
            namespace, cursor_at=cursor_at, cursor_uuid=cursor_uuid,
            perceiver_version=perceiver_version, at=at,
            **({"evaluated": evaluated} if evaluated else {}))

    def evidence_exists(self) -> bool:
        """Whether any user :TurnEvidence exists (scalar visibility gate only; counter discovery
        reads :TurnEvidence unconditionally since #271)."""
        return self._turn_evidence.evidence_exists()
