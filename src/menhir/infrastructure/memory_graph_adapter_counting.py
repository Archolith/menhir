"""Counting lane delegates: dirty namespaces, batches, cursors, claims, prior versions, count decisions.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


class CountingMixin:
    """Counting lane delegates: dirty namespaces, batches, cursors, claims, prior versions, count decisions."""

    # --- counting-consolidation cursor (counting lane; never reads past the scalar cursor) ---
    def list_counting_dirty_namespaces(
        self, *, perceiver_version: str, scalar_perceiver_version: str, limit: int = 200,
    ) -> list[str]:
        return self._turn_evidence.list_counting_dirty_evidence_namespaces(
            perceiver_version=perceiver_version,
            scalar_perceiver_version=scalar_perceiver_version, limit=limit)

    def list_counting_owed_namespaces(self, *, limit: int = 200) -> list[str]:
        return self._turn_evidence.list_counting_owed_namespaces(limit=limit)

    def load_next_counting_batch(
        self, namespace: str, *, perceiver_version: str, scalar_perceiver_version: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.load_next_counting_evidence_batch(
            namespace, perceiver_version=perceiver_version,
            scalar_perceiver_version=scalar_perceiver_version, limit=limit)

    def advance_counting_cursor(
        self, namespace: str, *, cursor_at: str, cursor_uuid: str,
        perceiver_version: str, at: str, run_id: str, incarnation: str, epoch: int,
    ) -> None:
        self._turn_evidence.advance_counting_cursor(
            namespace, cursor_at=cursor_at, cursor_uuid=cursor_uuid,
            perceiver_version=perceiver_version, at=at,
            run_id=run_id, incarnation=incarnation, epoch=epoch)

    def claim_counting_namespace(
        self, namespace: str, *, run_id: str, lease_seconds: int, now: str,
    ) -> dict[str, Any] | None:
        return self._turn_evidence.claim_counting_namespace(
            namespace, run_id=run_id, lease_seconds=lease_seconds, now=now)

    def renew_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str, epoch: int,
        lease_seconds: int, now: str,
    ) -> bool:
        return self._turn_evidence.renew_counting_claim(
            namespace, run_id=run_id, incarnation=incarnation, epoch=epoch,
            lease_seconds=lease_seconds, now=now)

    def release_counting_claim(
        self, namespace: str, *, run_id: str, incarnation: str,
        rebuilt_subjects: list[str] | None = None,
    ) -> None:
        self._turn_evidence.release_counting_claim(
            namespace, run_id=run_id, incarnation=incarnation, rebuilt_subjects=rebuilt_subjects)

    def current_version_occurrence_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.current_version_occurrence_spans(
            namespace, turn_ids, perceiver_version=perceiver_version, include_ids=include_ids)

    def prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.prior_version_occurrences(
            namespace, turn_ids, perceiver_version=perceiver_version)

    def retire_prior_version_occurrences(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        run_id: str, incarnation: str, epoch: int,
        keep_ids: list[str] | None = None, promote_ids: list[str] | None = None,
    ) -> list[str]:
        return self._turn_evidence.retire_prior_version_occurrences(
            namespace, turn_ids, perceiver_version=perceiver_version,
            run_id=run_id, incarnation=incarnation, epoch=epoch,
            keep_ids=keep_ids, promote_ids=promote_ids)

    def overlapping_version_occurrences(
        self, namespaces: list[str] | None,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.overlapping_version_occurrences(namespaces)

    def retire_overlapping_version_occurrences(
        self, namespace: str, pairs: list[tuple[str, str]], *, run_id: str,
        incarnation: str, epoch: int,
    ) -> list[str]:
        return self._turn_evidence.retire_overlapping_version_occurrences(
            namespace, pairs, run_id=run_id, incarnation=incarnation, epoch=epoch)

    # --- prior-version retirement, scalar + event lanes (#170 D1; reversion_repository) ---
    def scalar_prior_version_rows(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[dict[str, Any]]:
        return self._reversion.scalar_prior_version_rows(
            namespace, turn_ids, perceiver_rank=perceiver_rank)

    def scalar_current_version_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return self._reversion.scalar_current_version_spans(
            namespace, turn_ids, perceiver_version=perceiver_version, include_ids=include_ids)

    def scalar_owed_subjects(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[str]:
        return self._reversion.scalar_owed_subjects(
            namespace, turn_ids, perceiver_rank=perceiver_rank)

    def retire_scalar_prior_version(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
        perceiver_version: str, keep_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._reversion.retire_scalar_prior_version(
            namespace, turn_ids, perceiver_rank=perceiver_rank,
            perceiver_version=perceiver_version, keep_ids=keep_ids)

    def mark_counting_flag_state(
        self, namespace: str, *, enabled: bool, at: str, create_only: bool = False,
        match: bool = False,
    ) -> None:
        self._turn_evidence.mark_counting_flag_state(
            namespace, enabled=enabled, at=at, create_only=create_only, match=match)

    def counting_flag_sweep_targets(
        self, *, enabled: bool, namespaces: list[str] | None, limit: int, match: bool = False,
    ) -> list[str]:
        return self._turn_evidence.counting_flag_sweep_targets(
            enabled=enabled, namespaces=namespaces, limit=limit, match=match)

    # ---- unit 4R count decisions -> GraphBackend.count_decisions() ----

    def count_occurrences_by_ids(
        self, namespace: str, assertion_ids: list[str], *, perceiver_version: str,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.occurrences_by_ids(
            namespace, assertion_ids, perceiver_version=perceiver_version)

    def counted_occurrences_for_subjects(
        self, namespace: str, subject_uuids: list[str], *, limit: int,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.counted_occurrences_for_subjects(
            namespace, subject_uuids, limit=limit)

    def related_counted_occurrences(
        self, namespace: str, probes: list[dict[str, Any]], *, limit: int,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.related_counted_occurrences(
            namespace, probes, limit=limit)

    def undecided_count_occurrences(
        self, namespace: str, *, perceiver_version: str, limit: int,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.undecided_occurrences(
            namespace, perceiver_version=perceiver_version, limit=limit)

    def cosine_related_counted(
        self, namespace: str, probes: list[dict[str, Any]], *, embed_version: str,
        min_cosine: float, per_probe: int,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.cosine_related_counted(
            namespace, probes, embed_version=embed_version, min_cosine=min_cosine,
            per_probe=per_probe)

    def redecide_count_occurrences(
        self, namespace: str, *, perceiver_version: str, max_attempts: int, limit: int,
        exclude_run_id: str = "", cooldown_s: int | None = None,
    ) -> list[dict[str, Any]]:
        return self._count_decisions.redecide_occurrences(
            namespace, perceiver_version=perceiver_version, max_attempts=max_attempts,
            limit=limit, exclude_run_id=exclude_run_id, cooldown_s=cooldown_s)

    def pending_decision_namespaces(
        self, *, perceiver_version: str, max_attempts: int, limit: int, cooldown_s: int,
    ) -> list[str]:
        return self._count_decisions.pending_decision_namespaces(
            perceiver_version=perceiver_version, max_attempts=max_attempts, limit=limit,
            cooldown_s=cooldown_s)

    def record_count_decisions(
        self, namespace: str, decisions: list[dict[str, Any]], *, perceiver_version: str,
        run_id: str, incarnation: str, epoch: int,
        swaps: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self._count_decisions.record_count_decisions(
            namespace, decisions, perceiver_version=perceiver_version,
            run_id=run_id, incarnation=incarnation, epoch=epoch, swaps=swaps)

    def counting_sweep_subjects(
        self, namespace: str, *, limit: int, after: str = "",
    ) -> list[str]:
        return self._turn_evidence.counting_sweep_subjects(namespace, limit=limit, after=after)

    def scalar_claims_for_turns(
        self, namespace: str, turn_ids: list[str], *, limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self._turn_evidence.scalar_claims_for_turns(namespace, turn_ids, limit=limit)
