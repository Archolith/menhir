"""Replay serving for Graphiti observations (#469 Phase 4b).

A ``ReplayContext`` bound on a ContextVar makes the provider choke points answer from a retained
observation: chat by (request digest, ordinal), embeddings by input sha256, and the fork's BM25 lane
rankings by (key digest, ordinal). In ``verify`` mode any call that would leave the process, and
any ranking the observation does not hold, raises ``ReplayMiss`` and is counted. Every hook here is a no-op
unless a context is bound, so non-replay paths are unchanged.
"""

from __future__ import annotations

import struct
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ReplayContext",
    "ReplayDiverged",
    "ReplayMiss",
    "active_replay_context",
    "bound_replay_context",
    "fulltext_ranking_unavailable",
    "replay_context_bound",
    "serve_chat",
    "serve_embeddings",
    "serve_fulltext_ranking",
    "trip_network",
]

MODE_VERIFY = "verify"
MODE_PAY = "pay"


class ReplayMiss(BaseException):
    """A replay needed a model or embedding answer it does not hold.

    Derives from ``BaseException`` so the best-effort ``except Exception`` blocks on the job path
    cannot swallow it. The worker loop releases the claim as failed (``replay_miss``); the circuit
    breaker releases a half-open probe without counting a failure.
    """


class ReplayDiverged(BaseException):
    """The replay produced a candidate universe that differs from the source's.

    A ``BaseException`` for the same reason as ``ReplayMiss``: a best-effort handler must not turn a
    divergence into a published episode. The runner reads ``ReplayContext.diverged``.
    """

    def __init__(self, outcome: str, reason: str) -> None:
        super().__init__(f"{outcome}: {reason}")
        self.outcome = outcome
        self.reason = reason


@dataclass
class ReplayContext:
    """One replayed job: the authorized observation plus its sticky counters."""

    mode: str = MODE_VERIFY
    #: (request_sha256, ordinal) -> (outcome, response JSON)
    attempts: dict[tuple[str, int], tuple[str, Any]] = field(default_factory=dict)
    #: input_sha256 -> (model, dimensions, float32 little-endian bytes)
    vectors: dict[str, tuple[str, int, bytes]] = field(default_factory=dict)
    #: (fulltext key sha256, ordinal) -> ranked uuids
    rankings: dict[tuple[str, int], tuple[str, ...]] = field(default_factory=dict)
    #: Chat ordinals per request digest; their sum is the number of chat requests served.
    ordinals: dict[str, int] = field(default_factory=dict)
    #: Ranking ordinals per key digest, kept apart from the chat count.
    ranking_ordinals: dict[str, int] = field(default_factory=dict)
    served_rankings: set[tuple[str, int]] = field(default_factory=set)
    served_vectors: set[str] = field(default_factory=set)
    misses: int = 0
    network_calls: int = 0
    miss_reasons: list[str] = field(default_factory=list)
    diverged: ReplayDiverged | None = None
    #: The source's ``GraphitiReplayReceipt``; the two verification points compare against it.
    receipt: Any = None
    #: ``{store_id, observation_sha256, replayed_from}`` written into the target's reference receipt.
    reference: dict[str, Any] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_observation(
        cls, observation: Any, vectors: Mapping[str, bytes], *, mode: str = MODE_VERIFY
    ) -> ReplayContext:
        """Build from a parsed ``GraphitiObservation`` and the vector bytes keyed by input sha."""
        ctx = cls(mode=mode)
        for attempt in observation.chat_attempts:
            ctx.attempts[(attempt.request_sha256, int(attempt.ordinal))] = (
                attempt.outcome, attempt.response,
            )
        for ranking in getattr(observation, "fulltext_rankings", ()):
            ctx.rankings[(ranking.key_sha256, int(ranking.ordinal))] = tuple(ranking.uuids)
        for ref in observation.vectors:
            blob = vectors.get(ref.input_sha256)
            if blob is not None:
                ctx.vectors[ref.input_sha256] = (ref.model, int(ref.dimensions), blob)
        return ctx

    def miss(self, reason: str) -> ReplayMiss:
        with self._lock:
            self.misses += 1
            self.miss_reasons.append(reason)
        return ReplayMiss(reason)

    def next_ordinal(self, digest: str) -> int:
        with self._lock:
            ordinal = self.ordinals.get(digest, 0)
            self.ordinals[digest] = ordinal + 1
            return ordinal

    def note_divergence(self, outcome: str, reason: str) -> ReplayDiverged:
        exc = ReplayDiverged(outcome, reason)
        with self._lock:
            if self.diverged is None:
                self.diverged = exc
        return exc

    def check_universe(
        self, section: str, universe_sha256: str, candidate_scope: str, prefix_sha256: str | None
    ) -> None:
        """Verification points 1 (``add_episode``) and 2 (``finalize``): raise on a difference."""
        from menhir.domain.graphiti_replay_receipt import (
            ObservedUniverse,
            ReplayBlocked,
            verify_candidate_universe,
        )

        observed = ObservedUniverse(
            candidate_scope=candidate_scope,
            universe_sha256=universe_sha256,
            causal_prefix_sha256=prefix_sha256 if section == "add_episode" else None,
        )
        try:
            verify_candidate_universe(self.receipt, observed, section)  # type: ignore[arg-type]
        except ReplayBlocked as exc:
            outcome = "candidates" if section == "add_episode" else "finalize_candidates"
            raise self.note_divergence(outcome, str(exc)) from exc

    @property
    def verify(self) -> bool:
        return self.mode == MODE_VERIFY


_ACTIVE: ContextVar[ReplayContext | None] = ContextVar("menhir_graphiti_replay", default=None)


@contextmanager
def bound_replay_context(context: ReplayContext) -> Iterator[ReplayContext]:
    token = _ACTIVE.set(context)
    try:
        yield context
    finally:
        _ACTIVE.reset(token)


def active_replay_context() -> ReplayContext | None:
    return _ACTIVE.get()


def replay_context_bound() -> bool:
    return _ACTIVE.get() is not None


def trip_network(what: str) -> None:
    """Called where a provider call would leave the process. No-op unless verifying a replay."""
    ctx = _ACTIVE.get()
    if ctx is None or not ctx.verify:
        return
    with ctx._lock:
        ctx.network_calls += 1
    raise ctx.miss(f"network:{what}")


def serve_chat(request: Mapping[str, Any], base_url: Any) -> Any:
    """The retained completion for this request, or None when no replay context is bound.

    A miss in verify mode raises ``ReplayMiss``; in pay mode it returns None so the caller pays.
    """
    ctx = _ACTIVE.get()
    if ctx is None:
        return None
    from menhir.infrastructure.graphiti_request_log import sent_request_digest

    digest = sent_request_digest(request, base_url)
    ordinal = ctx.next_ordinal(digest)
    held = ctx.attempts.get((digest, ordinal))
    if held is None or held[1] is None:
        if ctx.verify:
            raise ctx.miss(f"chat:{digest[:12]}#{ordinal}")
        return None
    from openai.types.chat import ChatCompletion

    return ChatCompletion.model_validate(held[1])


def serve_embeddings(texts: Sequence[str], dimensions: int | None) -> list[list[float]] | None:
    """Vectors for ``texts`` from the observation, or None when no replay context is bound."""
    ctx = _ACTIVE.get()
    if ctx is None:
        return None
    out: list[list[float]] = []
    for text in texts:
        from menhir.infrastructure.graphiti_request_log import text_sha256

        sha = text_sha256(text)
        held = ctx.vectors.get(sha)
        if held is None or (dimensions and held[1] != int(dimensions)):
            if ctx.verify:
                raise ctx.miss(f"embed:{sha[:12]}")
            return None
        _model, dims, blob = held
        ctx.served_vectors.add(sha)
        out.append(list(struct.unpack(f"<{len(blob) // 4}f", blob)))
    return out


def serve_fulltext_ranking(lane: str, key_sha256: str) -> tuple[str, ...] | None:
    """The source's ranked uuids for this BM25 lane call, or None when no replay context is bound.

    A ranking the observation does not hold raises ``ReplayMiss`` in verify mode; in pay mode it
    returns None so the search runs live.
    """
    ctx = _ACTIVE.get()
    if ctx is None:
        return None
    with ctx._lock:
        ordinal = ctx.ranking_ordinals.get(key_sha256, 0)
        ctx.ranking_ordinals[key_sha256] = ordinal + 1
    held = ctx.rankings.get((key_sha256, ordinal))
    if held is None:
        if ctx.verify:
            raise ctx.miss(f"fulltext:{lane}:{key_sha256[:12]}#{ordinal}")
        return None
    with ctx._lock:
        ctx.served_rankings.add((key_sha256, ordinal))
    return held


def fulltext_ranking_unavailable(lane: str, key_sha256: str, missing: int) -> None:
    """A served ranking names items the target does not hold: the target's candidates differ."""
    ctx = _ACTIVE.get()
    if ctx is None:
        return
    raise ctx.note_divergence(
        "candidates", f"fulltext {lane} ranking {key_sha256[:12]} names {missing} items the target lacks"
    )
