"""View delegates: counters, scalar state/history, timelines, metrics, and view listing.

Part of MemoryGraphAdapter; composed by menhir.infrastructure.memory_graph_adapter.
"""

from __future__ import annotations

from typing import Any


class ViewMixin:
    """View delegates: counters, scalar state/history, timelines, metrics, and view listing."""

    # -------------------------------------------------------------------------
    # VIEW delegates → ViewRepository (one supersedable View shape, many kinds)
    #   kind='counter' (QuantState): record/fetch/list/history_counter
    #   kind='timeline'            : record/fetch_timeline
    # -------------------------------------------------------------------------

    def record_counter(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_counter(**kwargs)

    def fetch_counter(self, *, subject: str, counter: str, namespace: str | None = None
                      ) -> dict[str, Any] | None:
        return self._views.fetch_counter(subject=subject, counter=counter, namespace=namespace)

    def list_counters(self, *, namespace: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_counters(namespace=namespace, limit=limit)

    def counter_history(self, *, subject: str, counter: str, namespace: str | None = None
                        ) -> list[dict[str, Any]]:
        return self._views.history(subject=subject, counter=counter, namespace=namespace)

    def record_scalar_state(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_scalar_state(**kwargs)

    def fetch_scalar_state(self, **kwargs: Any) -> dict[str, Any] | None:
        return self._views.fetch_scalar_state(**kwargs)

    def fetch_current_scalar_view_for_slot(self, **kwargs: Any) -> dict[str, Any] | None:
        """Slot-keyed current scalar_state View for deterministic recall injection (Phase 4a.4)."""
        return self._views.fetch_current_scalar_view_for_slot(**kwargs)

    def fetch_scalar_authority_contributors(self, **kwargs: Any) -> dict[str, Any]:
        """Bounded labeled provenance for the structured authority layer (Phase 4c/7.J)."""
        # Counting off: occurrence contributors stay hidden on every read (kill switch).
        kwargs.setdefault("include_occurrences", bool(self.counting_enabled))
        return self._views.fetch_scalar_authority_contributors(**kwargs)

    def scalar_view_has_user_foundation(self, **kwargs: Any) -> bool:
        """True if the View's head traces to a declarant='user' :TurnEvidence foundation (G14/10.G)."""
        return self._views.scalar_view_has_user_foundation(**kwargs)

    def verify_scalar_observation_sources(
        self, observations: list[dict[str, object]], *, namespace: str,
    ) -> set[str]:
        """Same-slot freshness proof without modifying ordinary observation retrieval."""
        return self._views.verify_scalar_observation_sources(observations, namespace=namespace)

    def newer_subject_assertions(self, **kwargs: Any) -> list[dict[str, Any]]:
        """Newer materializable assertions for one subject and value kind (stale-lead check)."""
        return self._views.newer_subject_assertions(**kwargs)

    def draw_scalar_state_provenance_edges(self, **kwargs: Any) -> dict[str, int]:
        """Draw a scalar_state View's CURRENT_ANCHOR/CONTRIBUTED_TO/SUPERSEDED_ANCHOR edges (Phase 3).

        REQUIRED: `scalar_state_service()` injects THIS adapter as the View sink, and
        ScalarStateService.rebuild_scalar_state only draws edges when
        `hasattr(self._views, "draw_scalar_state_provenance_edges")`. Without this passthrough the guard
        is False and the edges are SILENTLY skipped in the production consolidation path (they were only
        ever drawn by tests that injected a ViewRepository directly), so a View can never trace to its
        anchor and the G14/10.G foundation gate can never let it lead."""
        return self._views.draw_scalar_state_provenance_edges(**kwargs)

    def assertions_have_user_foundation(self, **kwargs: Any) -> bool:
        """True if any given assertion has a declarant='user' :TurnEvidence FOUNDS (G13 expiry basis)."""
        return self._views.assertions_have_user_foundation(**kwargs)

    def list_scalar_state_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_scalar_state_views(**kwargs)

    def retire_scalar_state(self, **kwargs: Any) -> bool:
        return self._views.retire_scalar_state(**kwargs)

    def retire_counters_superseded_by_scalar(self, *, namespace: str) -> int:
        return self._views.retire_counters_superseded_by_scalar(namespace=namespace)

    # --- scalar_history (advisory ordered assertion history per slot) ---

    def record_scalar_history(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_scalar_history(**kwargs)

    def fetch_scalar_history(self, **kwargs: Any) -> dict[str, Any] | None:
        return self._views.fetch_scalar_history(**kwargs)

    def list_scalar_history_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_scalar_history_views(**kwargs)

    def list_recall_visible_scalar_history_views(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._views.list_recall_visible_scalar_history_views(**kwargs)

    def list_scalar_history_views_for_namespace(
        self, **kwargs: Any
    ) -> list[dict[str, Any]]:
        return self._views.list_scalar_history_views_for_namespace(**kwargs)

    def retire_scalar_history(self, **kwargs: Any) -> bool:
        return self._views.retire_scalar_history(**kwargs)

    def draw_scalar_history_entries(self, **kwargs: Any) -> dict[str, int]:
        return self._views.draw_scalar_history_entries(**kwargs)

    def list_scalar_history_entries(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("include_occurrences", bool(self.counting_enabled))  # kill switch
        return self._views.list_scalar_history_entries(**kwargs)

    def record_timeline(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_timeline(**kwargs)

    def fetch_timeline(self, *, subject: str, namespace: str | None = None
                       ) -> dict[str, Any] | None:
        return self._views.fetch_timeline(subject=subject, namespace=namespace)

    def list_views(self, *, kind: str | None = None, namespace: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_views(kind=kind, namespace=namespace, limit=limit)

    # --- Metric class (operator-only instrumentation; :Metric label, Metric plan A3) ---

    def record_metric(self, **kwargs: Any) -> dict[str, Any]:
        return self._views.record_metric(**kwargs)

    def fetch_metric(self, *, subject: str, counter: str, namespace: str | None = None
                     ) -> dict[str, Any] | None:
        return self._views.fetch_metric(subject=subject, counter=counter, namespace=namespace)

    def fetch_metric_state(self, *, view_key: str) -> dict[str, Any] | None:
        return self._views.fetch_metric_state(view_key=view_key)

    def metric_history(self, *, subject: str, counter: str, namespace: str | None = None
                       ) -> list[dict[str, Any]]:
        return self._views.metric_history(subject=subject, counter=counter, namespace=namespace)

    def list_metrics(self, *, namespace: str | None = None, source: str | None = None,
                     current_only: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        return self._views.list_metrics(
            namespace=namespace, source=source, current_only=current_only, limit=limit
        )
