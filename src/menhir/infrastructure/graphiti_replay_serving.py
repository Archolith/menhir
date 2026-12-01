"""Replay serving for Graphiti observations (#469). Phase 4a holds only ``ReplayMiss``."""

from __future__ import annotations

__all__ = ["ReplayMiss"]


class ReplayMiss(BaseException):
    """A replay needed a model or embedding answer it does not hold.

    Derives from ``BaseException`` so the best-effort ``except Exception`` blocks on the job path
    cannot swallow it. The worker loop releases the claim as failed (``replay_miss``); the circuit
    breaker releases a half-open probe without counting a failure.
    """
