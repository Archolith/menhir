"""Per-episode fingerprints of the Graphiti chat requests and causal prefix (ADR 0011, #469).

Dependency evidence for a future Graphiti replay receipt. Digests only: no prompt text, model
output or candidate list is kept. The receipt stays ``unavailable`` because the candidate
universe and the accepted observation are still not captured.

A log is bound to one ``add_episode`` call through a context variable. Tasks Graphiti spawns
copy the context, so they append to the same log; another episode's call binds its own log, so
concurrent episodes never mix. Only successful requests are recorded: their messages already
carry any retry prompt, and a failed attempt produced nothing the extraction used. Embedding
requests are not covered.

The anchored-time resolver and attach check run inside ``add_episode`` on the raw client, so
they record through ``record_chat_request``. A cache hit records the request that produced the
cached answer. Their failures do change the extraction (it proceeds without the answer), so a
timeout or error marks the log incomplete.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

#: Bumped when the digest inputs change, so old and new fingerprints never compare equal.
GRAPHITI_REQUEST_DIGEST_VERSION = "2"

_ACTIVE: ContextVar[GraphitiRequestLog | None] = ContextVar(
    "menhir_graphiti_request_log", default=None
)


def _sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _message_parts(message: Any) -> dict[str, str]:
    if isinstance(message, dict):
        return {"role": str(message.get("role", "")), "content": str(message.get("content", ""))}
    return {
        "role": str(getattr(message, "role", "")),
        "content": str(getattr(message, "content", "")),
    }


def request_digest(
    *,
    messages: Sequence[Any],
    model: str | None,
    prompt_name: str | None,
    max_tokens: int | None,
    model_size: Any,
    temperature: Any,
    structured_output_mode: str | None,
    response_schema: dict[str, Any] | None,
) -> str:
    """Digest of one request exactly as sent."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "messages": [_message_parts(m) for m in messages],
        "model": model,
        "prompt_name": prompt_name,
        "max_tokens": max_tokens,
        "model_size": str(model_size) if model_size is not None else None,
        "temperature": temperature,
        "structured_output_mode": structured_output_mode,
        "response_schema": response_schema,
    })


def causal_prefix_sha256(previous_episode_uuids: Sequence[str]) -> str:
    """Digest of the prior episodes in the order Graphiti presented them (duplicates kept)."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "previous_episode_uuids": [str(u) for u in previous_episode_uuids],
    })


@dataclass
class GraphitiRequestLog:
    """The successful chat requests of one ``add_episode`` call."""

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

    def summary(self) -> dict[str, Any] | None:
        """Count, combined digest and models, or None when nothing (or not everything) was
        recorded.

        Concurrent requests finish in any order, so the combined digest is over the sorted
        entries: it fingerprints which requests were made, not when.
        """
        with self._lock:
            entries = sorted(self._entries)
            incomplete = self._incomplete
        if not entries or incomplete:
            return None
        return {
            "request_count": len(entries),
            "requests_sha256": _sha256({"v": GRAPHITI_REQUEST_DIGEST_VERSION, "entries": entries}),
            "models": sorted({model for _, model, _ in entries if model}),
        }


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


def record_chat_request(
    *, prompt_name: str, model: str | None, request: dict[str, Any], base_url: Any
) -> None:
    """Record a chat request made outside the Graphiti client (before profile shaping)."""
    log = _ACTIVE.get()
    if log is None:
        return
    try:
        digest = _sha256({
            "v": GRAPHITI_REQUEST_DIGEST_VERSION,
            "request": request,
            "base_url": str(base_url or ""),
        })
    except Exception:  # noqa: BLE001 - a fingerprint failure must never fail the call
        log.mark_incomplete()
        return
    log.record(prompt_name=prompt_name, model=model, digest=digest)


def mark_active_incomplete() -> None:
    """A request inside the bound call failed in a way the extraction depends on."""
    log = _ACTIVE.get()
    if log is not None:
        log.mark_incomplete()
