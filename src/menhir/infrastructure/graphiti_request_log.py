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

Graphiti's own requests: every attempt that returned a response counts (a retried attempt's
error is also in the retry prompt). The anchored-time resolver and attach check, which call the raw
client inside ``add_episode``, record the same way; a cache hit records the digest stored with
the cached answer. Their timeouts and errors mark the log incomplete, because the extraction
then proceeds without the answer.

Attempts: every attempt that returned a response is an entry with an ordinal (how many earlier
entries had the same digest in this log) and an outcome, ``ok`` or ``invalid_response``. An
attempt that ended without a response (timeout, connection error, HTTP error) is harmless only
when a later attempt sends the identical request; otherwise the log is incomplete.

Embeddings: the one choke point (``BreakerGuardedEmbedder``) records every input with the vector
after the dimension cut, whether it came from the cache or the network. They have their own
status, ``embed_status``, so a chat gap and an embedding gap stay distinguishable.
"""

from __future__ import annotations

import hashlib
import json
import struct
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

#: Bumped when the digest inputs change, so old and new fingerprints never compare equal.
#: 3: the shaped request as sent plus the endpoint (was selected fields before shaping).
#: 4: the combined digest is a sorted set over (digest, ordinal); embeddings are fingerprinted.
#: Library versions are not in the request digest: a retry prompt's exception text is already in
#: it, and versions belong in the receipt's effective inputs (Phase 4), checked before a replay.
#: 5: the answer-neutral transport fields (``ANSWER_NEUTRAL_REQUEST_FIELDS``) are left out, so a
#: snapshot built on one service tier is reused on another (#469 version migration, M1).
GRAPHITI_REQUEST_DIGEST_VERSION = "5"

#: Request kwargs that never change the model's answer: the service tier and the client-side
#: transport timeout. These are the only answer-neutral names Menhir sends (#469 migration
#: Phase 0: every call site sends ``max_completion_tokens, messages, model, response_format,
#: service_tier``, and ``timeout`` on the Flex tier). Anything not listed stays in the digest.
ANSWER_NEUTRAL_REQUEST_FIELDS = frozenset({"service_tier", "timeout"})

#: Request ``outcome`` values.
OUTCOME_OK = "ok"
OUTCOME_INVALID_RESPONSE = "invalid_response"

#: Embedding entry ``source`` values.
EMBED_SOURCE_NETWORK = "network"
EMBED_SOURCE_CACHE = "cache"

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
    """Digest of one request as handed to the provider, with its endpoint, without the
    answer-neutral transport fields. A recorded answer is reused when this digest matches."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "base_url": str(base_url or ""),
        "request": {k: v for k, v in request.items() if k not in ANSWER_NEUTRAL_REQUEST_FIELDS},
    })


def text_sha256(text: str) -> str:
    """Digest of one embedding input."""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def vector_sha256(vector: Sequence[float]) -> str:
    """Digest of a vector as little-endian float32, the width the vectors are stored at."""
    return hashlib.sha256(struct.pack(f"<{len(vector)}f", *(float(v) for v in vector))).hexdigest()


def causal_prefix_sha256(previous_episode_uuids: Sequence[str]) -> str:
    """Digest of the prior episodes in the order Graphiti presented them (duplicates kept)."""
    return _sha256({
        "v": GRAPHITI_REQUEST_DIGEST_VERSION,
        "previous_episode_uuids": [str(u) for u in previous_episode_uuids],
    })


def _response_json(response: Any) -> Any:
    """The response as JSON data: a dict is kept as returned, an SDK object is dumped."""
    try:
        dump = getattr(response, "model_dump", None)
        value = dump(mode="json") if callable(dump) else response
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return None


@dataclass
class SentRequest:
    """The last request sent inside one ``capture_sent_request`` block."""

    request: dict[str, Any] | None = None
    base_url: Any = None
    #: The raw completion ``openai_calls`` got back for ``request`` (#469 Phase 3 retention).
    response: Any = None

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
        slot.response = None


def note_sent_response(response: Any) -> None:
    """Called by ``openai_calls`` with the raw completion, before any caller parses it."""
    slot = _SENT.get()
    if slot is not None:
        slot.response = response


@dataclass
class GraphitiRequestLog:
    """The chat requests of one ``add_episode`` call whose results it used."""

    _entries: list[tuple[str, str, str]] = field(default_factory=list)
    _attempts: list[tuple[str, int, str]] = field(default_factory=list)
    _ordinals: dict[str, int] = field(default_factory=dict)
    _dangling: list[str] = field(default_factory=list)
    _incomplete: bool = False
    _embeds: list[tuple[str, int, str, str, str, str]] = field(default_factory=list)
    _embed_dangling: list[tuple[str, int, str, str]] = field(default_factory=list)
    _embed_incomplete: bool = False
    #: Opt-in (#469 Phase 3): also keep each attempt's response JSON and each embedded vector, for
    #: the retained observation. Off by default; off changes nothing about entries or summaries.
    retain_bodies: bool = False
    _responses: dict[tuple[str, int], Any] = field(default_factory=dict, repr=False)
    _prompt_names: dict[tuple[str, int], str] = field(default_factory=dict, repr=False)
    _vectors: dict[str, tuple[str, int, bytes]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def record(
        self,
        *,
        prompt_name: str | None,
        model: str | None,
        digest: str,
        outcome: str = OUTCOME_OK,
        response: Any = None,
    ) -> int:
        """Record one attempt that returned a response; returns its ordinal for ``digest``."""
        body = _response_json(response) if self.retain_bodies and response is not None else None
        with self._lock:
            ordinal = self._ordinals.get(digest, 0)
            self._ordinals[digest] = ordinal + 1
            self._entries.append((str(prompt_name or ""), str(model or ""), digest))
            self._attempts.append((digest, ordinal, outcome))
            self._prompt_names[(digest, ordinal)] = str(prompt_name or "")
            if body is not None:
                self._responses[(digest, ordinal)] = body
            if digest in self._dangling:
                self._dangling.remove(digest)  # the identical resend answered it
            return ordinal

    def note_no_response(self, digest: str) -> None:
        """An attempt ended without a response; incomplete unless an identical one follows."""
        with self._lock:
            self._dangling.append(digest)

    def attempts(self) -> list[tuple[str, int, str]]:
        """``(digest, ordinal, outcome)`` of every recorded attempt, in arrival order."""
        with self._lock:
            return list(self._attempts)

    def retained_attempts(self) -> list[dict[str, Any]]:
        """Every attempt with its retained response JSON (None when not kept), sorted."""
        with self._lock:
            return [
                {"request_sha256": d, "ordinal": o, "outcome": out,
                 "prompt_name": self._prompt_names.get((d, o), ""),
                 "response": self._responses.get((d, o))}
                for d, o, out in sorted(self._attempts)
            ]

    def retained_embeds(self) -> list[dict[str, Any]]:
        """One row per distinct input: ``input_sha256, model, dimensions, vector_sha256`` and the
        retained float32 bytes (None when not kept), sorted by input digest."""
        with self._lock:
            rows = sorted(self._embeds)
            kept = dict(self._vectors)
        out: dict[str, dict[str, Any]] = {}
        for model, dims, _base, input_sha, _source, vec_sha in rows:
            if input_sha in out:
                continue
            blob = kept.get(input_sha)
            out[input_sha] = {
                "input_sha256": input_sha, "model": model, "dimensions": dims,
                "vector_sha256": vec_sha, "vector": blob[2] if blob else None,
            }
        return [out[k] for k in sorted(out)]

    def mark_incomplete(self) -> None:
        """A request was made but could not be fingerprinted; the log proves nothing."""
        with self._lock:
            self._incomplete = True

    def record_embeds(
        self,
        *,
        model: str,
        dimensions: int | None,
        base_url: str,
        inputs: Sequence[str],
        vectors: Sequence[Sequence[float]],
        source: str,
    ) -> None:
        """One entry per input: ``(model, dimensions, base_url, input sha, source, vector sha)``."""
        if len(inputs) != len(vectors):
            self.mark_embed_incomplete()
            return
        rows = [
            (model, int(dimensions or 0), base_url, text_sha256(text), source, vector_sha256(vec))
            for text, vec in zip(inputs, vectors, strict=True)
        ]
        packed = (
            [struct.pack(f"<{len(v)}f", *(float(x) for x in v)) for v in vectors]
            if self.retain_bodies else []
        )
        with self._lock:
            for i, row in enumerate(rows):
                self._embeds.append(row)
                if packed:
                    self._vectors.setdefault(row[3], (model, int(dimensions or 0), packed[i]))
                key = row[:4]
                if key in self._embed_dangling:
                    self._embed_dangling.remove(key)

    def note_embed_no_response(
        self, *, model: str, dimensions: int | None, base_url: str, inputs: Sequence[str]
    ) -> None:
        """An embedding call failed; incomplete unless the same input is embedded afterwards."""
        keys = [(model, int(dimensions or 0), base_url, text_sha256(t)) for t in inputs]
        with self._lock:
            self._embed_dangling.extend(keys)

    def mark_embed_incomplete(self) -> None:
        """An embedding was made that this log cannot fingerprint."""
        with self._lock:
            self._embed_incomplete = True

    def summary(self) -> dict[str, Any]:
        """Status, count, combined digest and models, plus the embedding status and digests.

        ``complete`` with a count of zero means no request was made. ``incomplete`` carries no
        count or digest. Concurrent requests finish in any order, so the combined digest is over
        the sorted ``(digest, ordinal)`` pairs: it fingerprints which requests were made, not
        when. The embedding digests are over the sorted per-input entries, so batching does not
        change them, and ``source`` is left out so a cache hit equals a miss.
        """
        with self._lock:
            entries = sorted(self._entries)
            pairs = sorted((d, o) for d, o, _ in self._attempts)
            incomplete = self._incomplete or bool(self._dangling)
            embeds = sorted(self._embeds)
            embed_incomplete = self._embed_incomplete or bool(self._embed_dangling)
        if embed_incomplete:
            embed = {"embed_status": LOG_INCOMPLETE, "embed_count": None,
                     "embed_inputs_sha256": None, "embed_vectors_sha256": None}
        else:
            base = {"v": GRAPHITI_REQUEST_DIGEST_VERSION}
            embed = {
                "embed_status": LOG_COMPLETE,
                "embed_count": len(embeds),
                "embed_inputs_sha256": _sha256(
                    {**base, "inputs": sorted(row[:4] for row in embeds)}
                ),
                "embed_vectors_sha256": _sha256(
                    {**base, "vectors": sorted(row[:4] + row[5:] for row in embeds)}
                ),
            }
        if incomplete:
            return {"status": LOG_INCOMPLETE, "request_count": None,
                    "requests_sha256": None, "models": None, **embed}
        return {
            "status": LOG_COMPLETE,
            "request_count": len(entries),
            "requests_sha256": _sha256({"v": GRAPHITI_REQUEST_DIGEST_VERSION, "entries": pairs}),
            "models": sorted({model for _, model, _ in entries if model}),
            **embed,
        }


def record_sent_request(
    *, prompt_name: str, slot: SentRequest, outcome: str = OUTCOME_OK
) -> str | None:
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
    log.record(
        prompt_name=prompt_name, model=str(model) if model else None, digest=digest,
        outcome=outcome, response=slot.response,
    )
    return digest


def record_failed_attempt(*, prompt_name: str, slot: SentRequest, got_response: bool) -> None:
    """An attempt inside ``slot``'s block raised.

    With a response (it failed validation) it is an ``invalid_response`` entry. Without one
    (timeout, connection or HTTP error) it is remembered, and the log is incomplete unless an
    identical request is recorded later. A request that was never sent leaves nothing.
    """
    if slot.request is None:
        return
    if got_response:
        record_sent_request(prompt_name=prompt_name, slot=slot, outcome=OUTCOME_INVALID_RESPONSE)
        return
    log = _ACTIVE.get()
    if log is None:
        return
    try:
        digest = slot.digest()
    except Exception:  # noqa: BLE001
        digest = None
    if digest is None:
        log.mark_incomplete()
    else:
        log.note_no_response(digest)


def record_digest(*, prompt_name: str, model: str | None, digest: str | None) -> None:
    """Record an already-computed digest (a cache hit) in the bound log."""
    log = _ACTIVE.get()
    if log is None:
        return
    if digest is None:
        log.mark_incomplete()
        return
    log.record(prompt_name=prompt_name, model=model, digest=digest)


def record_embedding(
    *,
    model: str,
    dimensions: int | None,
    base_url: str,
    inputs: Sequence[str],
    vectors: Sequence[Sequence[float]],
    source: str,
) -> None:
    """Record embedded ``inputs`` and their vectors (after the dimension cut) in the bound log."""
    log = _ACTIVE.get()
    if log is None:
        return
    try:
        log.record_embeds(
            model=model, dimensions=dimensions, base_url=base_url,
            inputs=inputs, vectors=vectors, source=source,
        )
    except Exception:  # noqa: BLE001 - a fingerprint failure must never fail the call
        log.mark_embed_incomplete()


def record_embedding_failure(
    *, model: str, dimensions: int | None, base_url: str, inputs: Sequence[str]
) -> None:
    """An embedding call raised: incomplete unless the same input is embedded afterwards."""
    log = _ACTIVE.get()
    if log is None:
        return
    try:
        log.note_embed_no_response(
            model=model, dimensions=dimensions, base_url=base_url, inputs=inputs
        )
    except Exception:  # noqa: BLE001
        log.mark_embed_incomplete()


def mark_embed_incomplete_active() -> None:
    """An embedding the bound log cannot fingerprint was (or will be) made."""
    log = _ACTIVE.get()
    if log is not None:
        log.mark_embed_incomplete()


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
