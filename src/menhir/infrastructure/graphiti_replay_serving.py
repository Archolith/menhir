"""Replay serving for Graphiti observations (#469 Phase 4b).

A ``ReplayContext`` bound on a ContextVar makes the provider choke points answer from a retained
observation: chat by (request digest, ordinal), embeddings by input sha256, and the fork's BM25 lane
rankings by (key digest, ordinal). In ``verify`` mode any call that would leave the process, and
any ranking the observation does not hold, raises ``ReplayMiss`` and is counted. Every hook here is a no-op
unless a context is bound, so non-replay paths are unchanged.

``migrate`` mode (#469 version migration, Phase 3) runs the current code over a source snapshot and
pays only for what the snapshot cannot answer:

- A chat request is served when its match key (the request digest) and ordinal are held. A miss
  is paid: its cost bound is reserved against the run's ``MigrationBudget`` first
  (``ReplayBudgetExhausted`` when the cap would be passed), the reservation is settled from the
  response's usage, and the answer goes to ``paid_sink`` so a resumed run never pays twice.
- Embeddings are served per text when the held vector has the current model and dimensions;
  only the missing texts are paid.
- BM25 rankings are served only while the namespace is *source-identical*: the target holds what
  the source held when it ran. Any paid call, any ranking the source did not run, and a
  verification-point mismatch under changed code leave that state for good; searches then run
  live against the target.
- A verification-point mismatch with unchanged code is still a divergence (fail closed), and so
  is a served ranking that names items the target lacks.
"""

from __future__ import annotations

import asyncio
import struct
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "MODE_MIGRATE",
    "MODE_PAY",
    "MODE_VERIFY",
    "MigrationBudget",
    "PaidChat",
    "ReplayBudgetExhausted",
    "ReplayContext",
    "ReplayDiverged",
    "ReplayMiss",
    "active_replay_context",
    "attach_received_answer",
    "begin_chat",
    "charge_embedding_request",
    "charge_embedding_texts",
    "received_answer",
    "release_paid_chat",
    "serve_embeddings_partial",
    "settle_paid_chat",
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
MODE_MIGRATE = "migrate"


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


class ReplayBudgetExhausted(BaseException):
    """A migration would pass its spend cap. A ``BaseException`` like ``ReplayMiss``: no
    best-effort handler may pay anyway. Paid answers already persisted stay; a resume with a
    higher cap continues from them."""

    def __init__(self, needed_usd: float, remaining_usd: float) -> None:
        super().__init__(
            f"needs ${needed_usd:.6f}, ${max(remaining_usd, 0.0):.6f} left under the cap"
        )
        self.needed_usd = needed_usd
        self.remaining_usd = remaining_usd


@dataclass
class MigrationBudget:
    """One migration run's hard cap. Each paid call reserves its cost bound before it is sent
    and settles to its real cost after, so concurrent calls can never pass the cap together."""

    cap_usd: float
    #: Spend carried in from earlier attempts of the same run (a resume).
    spent_usd: float = 0.0
    reserved_usd: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reserve(self, amount_usd: float) -> float:
        amount = max(float(amount_usd), 0.0)
        with self._lock:
            remaining = self.cap_usd - self.spent_usd - self.reserved_usd
            if amount > remaining:
                raise ReplayBudgetExhausted(amount, remaining)
            self.reserved_usd += amount
        return amount

    def settle(self, reserved_usd: float, actual_usd: float) -> None:
        with self._lock:
            self.reserved_usd = max(self.reserved_usd - reserved_usd, 0.0)
            self.spent_usd += max(float(actual_usd), 0.0)

    def release(self, reserved_usd: float) -> None:
        with self._lock:
            self.reserved_usd = max(self.reserved_usd - reserved_usd, 0.0)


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
    #: The uuid the new twin takes; None reuses the source twin's (``replayed_from``, D5). In-place
    #: re-extraction sets a fresh one: the fork seeds extracted uuids from it, and a reused seed
    #: can collide with an entity or edge that survived the detach (#469).
    twin_uuid: str | None = None
    # -- migrate mode --------------------------------------------------------------------------
    #: The run's spend cap; a migrate context without one refuses to pay.
    budget: MigrationBudget | None = None
    #: The namespace still holds what the source held (seeded by the runner, read back after).
    source_identical: bool = True
    #: Why the namespace left the source-identical state (the first reason only).
    left_source_identical: str | None = None
    #: The gate saw a different build, prompt bundle, effective inputs or settings fingerprint.
    code_changed: bool = False
    #: Called with (request digest, ordinal, response JSON, cost) for each paid chat answer,
    #: before the caller sees the answer. It must persist durably or raise.
    paid_sink: Callable[[str, int, Any, float], None] | None = None
    paid_chat_calls: int = 0
    paid_embedding_texts: int = 0
    paid_usd: float = 0.0
    #: The last paid call that failed after retries (M9: the namespace stops, paid answers stay).
    paid_failure: str | None = None
    #: Keys loaded by ``add_paid_answers``: answers this run paid for, not the source's.
    paid_keys: set[tuple[str, int]] = field(default_factory=set)
    #: How many of ``paid_keys`` were served (a resumed episode re-serving its own paid answers).
    paid_served: int = 0
    #: Called with the reason when the namespace leaves the source-identical state (journal).
    on_leave: Callable[[str], None] | None = None
    #: Called with (kind, usd) right after every charge, so a crash cannot lose spend. Kinds:
    #: ``chat``, ``chat_unsettled`` (cancelled or timed out), ``embedding``.
    spend_sink: Callable[[str, float], None] | None = None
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

    def add_paid_answers(self, rows: Iterable[tuple[str, int, Any]]) -> int:
        """Load answers an earlier attempt of this run paid for. A source answer with a body wins
        a tie; a source attempt without one (it was paid for again) yields to the paid answer.
        Serving a loaded answer leaves the source-identical state, as paying for it did."""
        added = 0
        for digest, ordinal, response in rows:
            key = (str(digest), int(ordinal))
            held = self.attempts.get(key)
            if response is None or (held is not None and held[1] is not None):
                continue
            self.attempts[key] = ("ok", response)
            self.paid_keys.add(key)
            added += 1
        return added

    def leave_source_identical(self, reason: str) -> None:
        with self._lock:
            if not self.source_identical:
                return
            self.source_identical = False
            self.left_source_identical = reason
        if self.on_leave is not None:
            self.on_leave(reason)

    def reserve(self, amount_usd: float, what: str) -> float:
        """Reserve against the budget; a migrate context without one refuses to pay."""
        if self.budget is None:
            raise self.miss(f"unbudgeted:{what}")
        return self.budget.reserve(amount_usd)

    def charged(self, kind: str, usd: float) -> None:
        """Count a charge and journal it through ``spend_sink`` (a failure stops the job)."""
        with self._lock:
            self.paid_usd += usd
        if self.spend_sink is None:
            return
        try:
            self.spend_sink(kind, usd)
        except Exception as exc:  # noqa: BLE001 - re-raised as a ReplayMiss
            with self._lock:
                self.paid_failure = f"spend_sink:{type(exc).__name__}"
            raise self.miss(f"spend_sink:{kind}") from exc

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
        """Verification points 1 (``add_episode``) and 2 (``finalize``): raise on a difference.

        Migrate: skipped once the namespace has left the source-identical state. While it is
        source-identical, a difference under changed code leaves that state; under unchanged
        code it is a divergence, as in verify.
        """
        if self.migrate and not self.source_identical:
            return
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
            if self.migrate and self.code_changed:
                self.leave_source_identical(f"{section}_universe:{exc}")
                return
            outcome = "candidates" if section == "add_episode" else "finalize_candidates"
            raise self.note_divergence(outcome, str(exc)) from exc

    @property
    def verify(self) -> bool:
        return self.mode == MODE_VERIFY

    @property
    def migrate(self) -> bool:
        return self.mode == MODE_MIGRATE


@dataclass(frozen=True)
class PaidChat:
    """A chat request a migration is paying for: settle or release it once the call ends."""

    context: ReplayContext
    digest: str
    ordinal: int
    model: str
    reserved_usd: float


_ACTIVE: ContextVar[ReplayContext | None] = ContextVar("menhir_graphiti_replay", default=None)
_RECEIVED_ANSWER = "_menhir_received_answer"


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
    A migration must settle what it pays for, so it goes through ``begin_chat``; here a migrate
    miss is refused.
    """
    served, paid = begin_chat(request, base_url)
    if paid is not None:
        release_paid_chat(paid, None)
        raise paid.context.miss("migrate_requires_begin_chat")
    return served


def begin_chat(request: Mapping[str, Any], base_url: Any) -> tuple[Any, PaidChat | None]:
    """``(served completion, None)``; ``(None, PaidChat)`` when a migration pays for this call;
    ``(None, None)`` when no replay context is bound or pay mode lets the caller pay.

    After a ``PaidChat`` the caller sends the request and must end it with ``settle_paid_chat``
    or ``release_paid_chat``.
    """
    ctx = _ACTIVE.get()
    if ctx is None:
        return None, None
    from menhir.infrastructure.graphiti_request_log import sent_request_digest

    digest = sent_request_digest(request, base_url)
    ordinal = ctx.next_ordinal(digest)
    held = ctx.attempts.get((digest, ordinal))
    what = f"chat:{digest[:12]}#{ordinal}"
    if held is not None and held[1] is not None:
        from openai.types.chat import ChatCompletion

        if (digest, ordinal) in ctx.paid_keys:
            with ctx._lock:
                ctx.paid_served += 1
            ctx.leave_source_identical(f"paid_{what}")  # this run paid for it before a resume
        return ChatCompletion.model_validate(held[1]), None
    if ctx.verify:
        raise ctx.miss(what)
    if not ctx.migrate:
        return None, None
    if ctx.paid_sink is None:
        raise ctx.miss(f"unkept:{what}")  # a paid answer that cannot be kept would be paid again
    from menhir.infrastructure.model_prices import UnknownModelPrice, chat_reservation_usd

    model = str(request.get("model") or "")
    try:
        bound = chat_reservation_usd(dict(request))
    except UnknownModelPrice:
        raise ctx.miss(f"unpriced:{model}") from None
    # Leave first: no search may be served a source ranking while this call is in flight.
    ctx.leave_source_identical(what)
    reserved = ctx.reserve(bound, what)
    return None, PaidChat(ctx, digest, ordinal, model, reserved)


def _usage(response: Any) -> Any:
    if isinstance(response, Mapping):
        return response.get("usage")
    return getattr(response, "usage", None)


def attach_received_answer(cancelled: asyncio.CancelledError, response: object) -> None:
    """Mark a cancel that arrived after the provider had answered.

    An attribute, not a subclass: ``asyncio.timeout`` converts only an exact ``CancelledError``.
    """
    setattr(cancelled, _RECEIVED_ANSWER, response)


def received_answer(error: BaseException) -> object | None:
    """The answer ``attach_received_answer`` left on ``error``, or None."""
    return getattr(error, _RECEIVED_ANSWER, None)


def settle_paid_chat(paid: PaidChat | None, response: Any) -> None:
    """Settle a paid chat call from its usage and persist the answer through ``paid_sink``.

    A response without usage settles at its reservation (an upper bound). A sink failure is
    raised as a ``ReplayMiss`` (a ``BaseException``, so no best-effort handler can swallow it)
    and noted as the paid failure: an answer that cannot be kept is not used.
    """
    if paid is None:
        return
    from menhir.infrastructure.graphiti_request_log import response_json
    from menhir.infrastructure.model_prices import chat_cost_usd

    ctx = paid.context
    cost = chat_cost_usd(paid.model, _usage(response))
    cost = paid.reserved_usd if cost is None else cost
    if ctx.budget is not None:
        ctx.budget.settle(paid.reserved_usd, cost)
    with ctx._lock:
        ctx.paid_chat_calls += 1
    try:
        if ctx.paid_sink is not None:
            ctx.paid_sink(paid.digest, paid.ordinal, response_json(response), cost)
    except Exception as exc:  # noqa: BLE001 - re-raised as a ReplayMiss below
        with ctx._lock:
            ctx.paid_failure = f"paid_sink:{type(exc).__name__}"
        raise ctx.miss(f"paid_sink:{paid.digest[:12]}#{paid.ordinal}") from exc
    finally:
        ctx.charged("chat", cost)  # spent whether or not the answer could be kept


def _maybe_billed(error: BaseException) -> bool:
    """A failure after the request may have reached the provider: a cancellation or timeout."""
    import asyncio

    if isinstance(error, (asyncio.CancelledError, TimeoutError)):
        return True
    try:
        from openai import APITimeoutError
    except ImportError:  # pragma: no cover - openai is a dependency
        return False
    return isinstance(error, APITimeoutError)


def release_paid_chat(paid: PaidChat | None, error: BaseException | None) -> None:
    """A paid call that did not return. Notes the failure (M9) and gives the ordinal back when
    it is still the latest for its digest, so the retry takes the same key a resume will use.

    A cancellation or timeout may have been billed, so it is settled at its reservation (the
    cap must hold); any other failure frees the reservation.
    """
    if paid is None:
        return
    ctx = paid.context
    if ctx.budget is not None:
        if error is not None and _maybe_billed(error):
            ctx.budget.settle(paid.reserved_usd, paid.reserved_usd)
            billed = True
        else:
            ctx.budget.release(paid.reserved_usd)
            billed = False
    else:
        billed = False
    with ctx._lock:
        if ctx.ordinals.get(paid.digest) == paid.ordinal + 1:
            ctx.ordinals[paid.digest] = paid.ordinal
        if error is not None:
            ctx.paid_failure = f"{type(error).__name__}:{paid.digest[:12]}#{paid.ordinal}"
    if billed:
        ctx.charged("chat_unsettled", paid.reserved_usd)


def serve_embeddings(texts: Sequence[str], dimensions: int | None) -> list[list[float]] | None:
    """Vectors for ``texts`` from the observation, or None when no replay context is bound."""
    ctx = _ACTIVE.get()
    if ctx is None:
        return None
    if ctx.migrate:
        # The embedder serves a migration per text first; only inputs it cannot key reach here.
        raise ctx.miss("embed:unkeyable_input")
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


def serve_embeddings_partial(
    texts: Sequence[str], model: str, dimensions: int | None
) -> list[list[float] | None] | None:
    """Migrate only: a held vector per text, None where the snapshot cannot answer.

    A held vector answers only for the same model and dimensions. Returns None when no migrate
    context is bound. The caller pays for the gaps after ``charge_embedding_texts``.
    """
    ctx = _ACTIVE.get()
    if ctx is None or not ctx.migrate:
        return None
    from menhir.infrastructure.graphiti_request_log import text_sha256

    out: list[list[float] | None] = []
    for text in texts:
        sha = text_sha256(text)
        held = ctx.vectors.get(sha)
        if held is None or held[0] != model or (dimensions and held[1] != int(dimensions)):
            out.append(None)
            continue
        with ctx._lock:
            ctx.served_vectors.add(sha)
        out.append(list(struct.unpack(f"<{len(held[2]) // 4}f", held[2])))
    return out


def charge_embedding_texts(model: str, texts: Sequence[str]) -> None:
    """Migrate only: charge the cost bound of embedding ``texts`` before they are sent.

    Embeddings report no per-input usage, so the bound is the charge. The namespace leaves the
    source-identical state. Paid vectors are not kept for a resume (they cost a fraction of a
    chat call): a resumed episode pays its embedding gaps again, and the charge counts again.
    A no-op outside a migration.
    """
    ctx = _ACTIVE.get()
    if ctx is None or not ctx.migrate or not texts:
        return
    from menhir.infrastructure.model_prices import UnknownModelPrice, embedding_cost_usd

    try:
        cost = embedding_cost_usd(model, list(texts))
    except UnknownModelPrice:
        raise ctx.miss(f"unpriced:{model}") from None
    what = f"embed:{len(texts)}"
    ctx.leave_source_identical(what)
    reserved = ctx.reserve(cost, what)
    if ctx.budget is not None:
        ctx.budget.settle(reserved, cost)
    with ctx._lock:
        ctx.paid_embedding_texts += len(texts)
    ctx.charged("embedding", cost)


def charge_embedding_request(request: Mapping[str, Any]) -> None:
    """``charge_embedding_texts`` for a raw embeddings request (``model`` and ``input``)."""
    ctx = _ACTIVE.get()
    if ctx is None or not ctx.migrate:
        return
    raw = request.get("input")
    texts = [raw] if isinstance(raw, str) else [str(t) for t in (raw or [])]
    charge_embedding_texts(str(request.get("model") or ""), texts)


def serve_fulltext_ranking(lane: str, key_sha256: str) -> tuple[str, ...] | None:
    """The source's ranked uuids for this BM25 lane call, or None when no replay context is bound.

    A ranking the observation does not hold raises ``ReplayMiss`` in verify mode; in pay mode it
    returns None so the search runs live. Migrate serves only while the namespace is
    source-identical; a ranking the source did not run leaves that state.
    """
    ctx = _ACTIVE.get()
    if ctx is None:
        return None
    if ctx.migrate and not ctx.source_identical:
        return None
    with ctx._lock:
        ordinal = ctx.ranking_ordinals.get(key_sha256, 0)
        ctx.ranking_ordinals[key_sha256] = ordinal + 1
    held = ctx.rankings.get((key_sha256, ordinal))
    if held is None:
        if ctx.verify:
            raise ctx.miss(f"fulltext:{lane}:{key_sha256[:12]}#{ordinal}")
        if ctx.migrate:
            ctx.leave_source_identical(f"fulltext:{lane}:{key_sha256[:12]}#{ordinal}")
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
