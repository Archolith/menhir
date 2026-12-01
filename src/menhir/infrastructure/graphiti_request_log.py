"""Per-episode fingerprints of the Graphiti chat requests and causal prefix (ADR 0011, #469).

Dependency evidence for a future Graphiti replay receipt. Digests only: no prompt text, model
output or candidate list is kept. The receipt stays ``unavailable`` because the candidate
universe and the accepted observation are still not captured.

A log is bound to one ``add_episode`` call through a context variable. Tasks Graphiti spawns
copy the context, so they append to the same log; another episode's call binds its own log, so
concurrent episodes never mix.

What is digested is the request as sent: ``openai_calls`` notes the shaped kwargs (model
profile, provider extras, service tier) into the caller's ``capture_sent_request`` slot just
before the provider call, and the caller digests them with the endpoint once the call succeeds.
A success with nothing noted, or a digest failure, marks the log incomplete.

Graphiti's own requests: only ones whose response was used count; a retried attempt's error is
already in the retry prompt. The anchored-time resolver and attach check, which call the raw
client inside ``add_episode``, record the same way; a cache hit records the digest stored with
the cached answer. Their timeouts and errors mark the log incomplete, because the extraction
then proceeds without the answer. Embedding requests are not covered.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

#: Bumped when the digest inputs change, so old and new fingerprints never compare equal.
#: 3: the shaped request as sent plus the endpoint (was selected fields before shaping).
GRAPHITI_REQUEST_DIGEST_VERSION = "3"

#: Twin ``ingest_graphiti_request_log_status`` values.
LOG_COMPLETE = "complete"
LOG_INCOMPLETE = "incomplete"
LOG_NOT_CAPTURED = "not_captured"

_ACTIVE: ContextVar[GraphitiRequestLog | None] = ContextVar(
    "menhir_graphiti_request_log", default=None
)
_SENT: ContextVar[SentRequest | None] = ContextVar("menhir_graphiti_sent_request", default=None)


def _canonical(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(_canonical(value), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def sent_request_digest(request: Mapping[str, Any], base_url: Any) -> str:
    """Digest of one request exactly as handed to the provider, with its endpoint."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "base_url": str(base_url or ""),
        "request": dict(request),
    })


def causal_prefix_sha256(previous_episode_uuids: Sequence[str]) -> str:
    """Digest of the prior episodes in the order Graphiti presented them (duplicates kept)."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "previous_episode_uuids": [str(u) for u in previous_episode_uuids],
    })


@dataclass
class SentRequest:
    """The last request sent inside one ``capture_sent_request`` block."""

    request: dict[str, Any] | None = None
    base_url: Any = None

    def digest(self) -> str | None:
        if self.request is None:
            return None
        return sent_request_digest(self.request, self.base_url)


@contextmanager
def capture_sent_request() -> Iterator[SentRequest]:
    """Collect the shaped request ``openai_calls`` sends inside this block."""
    slot = SentRequest()
    token = _SENT.set(slot)
    try:
        yield slot
    finally:
        _SENT.reset(token)


def note_sent_request(request: Mapping[str, Any], base_url: Any) -> None:
    """Called by ``openai_calls`` with the shaped kwargs, just before the provider call."""
    slot = _SENT.get()
    if slot is not None:
        slot.request = dict(request)
        slot.base_url = base_url


@dataclass
class GraphitiRequestLog:
    """The chat requests of one ``add_episode`` call whose results it used."""

    _entries: list[tuple[str, str, str]] = field(default_factory=list)
    _incomplete: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(self, *, prompt_name: str | None, model: str | None, digest: str) -> None:
        with self._lock:
            self._entries.append((str(prompt_name or ""), str(model or ""), digest))

    def mark_incomplete(self) -> None:
        """A request was made but could not be fingerprinted; the log proves nothing."""
        with self._lock:
            self._incomplete = True

    def summary(self) -> dict[str, Any]:
        """Status, count, combined digest and models.

        ``complete`` with a count of zero means no request was made. ``incomplete`` carries no
        count or digest. Concurrent requests finish in any order, so the combined digest is over
        the sorted entries: it fingerprints which requests were made, not when.
        """
        with self._lock:
            entries = sorted(self._entries)
            incomplete = self._incomplete
        if incomplete:
            return {"status": LOG_INCOMPLETE, "request_count": None,
                    "requests_sha256": None, "models": None}
        return {
            "status": LOG_COMPLETE,
            "request_count": len(entries),
            "requests_sha256": _sha256({"v": GRAPHITI_REQUEST_DIGEST_VERSION, "entries": entries}),
            "models": sorted({model for _, model, _ in entries if model}),
        }


def record_sent_request(*, prompt_name: str, slot: SentRequest) -> str | None:
    """Record ``slot``'s request in the bound log; returns its digest (None if not recorded)."""
    log = _ACTIVE.get()
    try:
        digest = slot.digest()
    except Exception:  # noqa: BLE001 - a fingerprint failure must never fail the call
        digest = None
    if log is None:
        return digest
    if digest is None:
        log.mark_incomplete()
        return None
    model = (slot.request or {}).get("model")
    log.record(prompt_name=prompt_name, model=str(model) if model else None, digest=digest)
    return digest


def record_digest(*, prompt_name: str, model: str | None, digest: str | None) -> None:
    """Record an already-computed digest (a cache hit) in the bound log."""
    log = _ACTIVE.get()
    if log is None:
        return
    if digest is None:
        log.mark_incomplete()
        return
    log.record(prompt_name=prompt_name, model=model, digest=digest)


@contextmanager
def capture_graphiti_requests(log: GraphitiRequestLog) -> Iterator[GraphitiRequestLog]:
    """Bind ``log`` for the calls made inside this block (and tasks they spawn)."""
    token = _ACTIVE.set(log)
    try:
        yield log
    finally:
        _ACTIVE.reset(token)


def active_request_log() -> GraphitiRequestLog | None:
    return _ACTIVE.get()


def mark_active_incomplete() -> None:
    """A request inside the bound call failed in a way the extraction depends on."""
    log = _ACTIVE.get()
    if log is not None:
        log.mark_incomplete()
