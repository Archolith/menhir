"""Candidate-universe capture for one Graphiti replay unit (#469, Phase 2).

A replay needs to know what each resolution step could see: the candidate pools Graphiti read
(node pools, edge duplicate and invalidation pools, exact-name and endpoint lookups, context
episodes) and the reads Menhir's own hooks and the correlation step made around them.

Only digests are kept. Each candidate is fingerprinted when it is recorded, from the content that
reaches a prompt or a decision (name, labels, summary, attributes for a node; name, fact, endpoints,
validity times and attributes for an edge). Embeddings are excluded. Node uuids are excluded too, so
two stores holding the same content compare equal; an edge digest carries its endpoint uuids, which
are part of the decision. A pool keeps its order, and an empty pool is recorded.

Items are keyed by ``(kind, key, ordinal)``. Concurrent resolution calls finish in any order, so the
ordinal is assigned at summary time, over the entries of one ``(kind, key)`` sorted by content
digest, and the universe digest is over the sorted entries: it fingerprints what was read, not when.

D7: a View or structural-label node in any pool the filter hook sees marks the capture incomplete.
The query is not changed.

Fulltext rankings: BM25 scores use statistics over the whole fulltext index, so another database
ranks near-ties differently. The capture binds the fork's ``FulltextRanking`` hook and keeps the
ranked uuids of every BM25 lane call by key digest and arrival ordinal; a replay serves them. They
are inputs, not reads of content, so the universe digest does not cover them.

The capture is bound through a context variable. Tasks Graphiti spawns copy the context, so they
append to the same capture; another replay unit binds its own.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

try:  # the installed fork may predate the trace seam
    from graphiti_core.ingestion.change_set import ResolutionTrace as _TraceBase
except ImportError:  # pragma: no cover - exercised only against an old fork

    @dataclass
    class _TraceBase:  # type: ignore[no-redef]
        def record_context_episodes(self, episodes: list[Any]) -> None:
            return None

        def record_endpoint_lookup(self, requested_uuids: list[str], found: list[Any]) -> None:
            return None

        def record_name_lookup(self, names: list[str], group_ids: list[str], found: list[Any]) -> None:
            return None

        def record_node_candidates(self, node_uuid: str, candidates: list[Any]) -> None:
            return None

        def record_edge_candidates(
            self, edge_uuid: str, duplicate_candidates: list[Any], invalidation_candidates: list[Any]
        ) -> None:
            return None


#: Bumped when the digest inputs change, so old and new fingerprints never compare equal.
#: 2 (#469 Phase 4b): wall-clock row stamps are reduced to null-ness.
#: 3 (#469): conflict flagger ids and stamps are reduced to null-ness too.
#: 4 (#469): ``expired_at`` (Graphiti stamps ``utc_now()`` when it invalidates an edge) too.
CANDIDATE_DIGEST_VERSION = "4"

#: Twin ``ingest_graphiti_candidate_status`` values.
CANDIDATE_COMPLETE = "complete"
CANDIDATE_INCOMPLETE = "incomplete"
CANDIDATE_NOT_CAPTURED = "not_captured"

_ACTIVE: ContextVar[CandidateCapture | None] = ContextVar("menhir_graphiti_candidate_capture", default=None)


#: Presence-only: random or clock values (``created_at``; the conflict flagger's group id and stamps;
#: the ``expired_at`` Graphiti sets to ``utc_now()`` on invalidation), so a digest keeps only whether
#: each is set. Applies to every mapping, so also to the edge digest's own ``expired_at``. ``valid_at``
#: and ``invalid_at`` come from model output and stay by value. Never read on the resolution
#: decision path (guard test: test_presence_only_keys_are_not_read_by_the_policy).
_PRESENCE_ONLY_KEYS = frozenset({
    "created_at", "last_accessed", "expired_at",
    "conflict_group_id", "conflict_created_at", "conflict_confirmed_at", "conflict_pending_since",
})


def _canonical(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    if isinstance(value, Mapping):
        return {
            str(k): (v is not None) if str(k) in _PRESENCE_ONLY_KEYS else _canonical(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical(v) for v in value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _sha256(value: object) -> str:
    return hashlib.sha256(
        json.dumps(_canonical(value), sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def node_content_digest(node: Any) -> str:
    """Digest of what a node shows a prompt or a decision. No uuid, no embedding."""
    return _sha256({
        "v": CANDIDATE_DIGEST_VERSION,
        "k": "node",
        "name": getattr(node, "name", None),
        "labels": sorted(str(x) for x in (getattr(node, "labels", None) or [])),
        "summary": getattr(node, "summary", None),
        "attributes": getattr(node, "attributes", None) or {},
        "group_id": getattr(node, "group_id", None),
    })


def edge_content_digest(edge: Any) -> str:
    """Digest of what an edge shows a prompt or a decision. Endpoint uuids in, embedding out."""
    return _sha256({
        "v": CANDIDATE_DIGEST_VERSION,
        "k": "edge",
        "name": getattr(edge, "name", None),
        "fact": getattr(edge, "fact", None),
        "source": getattr(edge, "source_node_uuid", None),
        "target": getattr(edge, "target_node_uuid", None),
        "valid_at": getattr(edge, "valid_at", None),
        "invalid_at": getattr(edge, "invalid_at", None),
        "expired_at": getattr(edge, "expired_at", None),
        "attributes": getattr(edge, "attributes", None) or {},
        "group_id": getattr(edge, "group_id", None),
    })


def episode_content_digest(episode: Any) -> str:
    return _sha256({
        "v": CANDIDATE_DIGEST_VERSION,
        "k": "episode",
        "name": getattr(episode, "name", None),
        "content": getattr(episode, "content", None),
        "source": getattr(episode, "source", None),
        "source_description": getattr(episode, "source_description", None),
        "valid_at": getattr(episode, "valid_at", None),
        "group_id": getattr(episode, "group_id", None),
    })


def _item_digest(item: Any) -> str:
    if item is None or isinstance(item, (str, int, float, bool, bytes, Mapping, list, tuple)) or hasattr(
        item, "isoformat"
    ):
        return _sha256({"v": CANDIDATE_DIGEST_VERSION, "k": "value", "value": item})
    if hasattr(item, "fact") or hasattr(item, "source_node_uuid"):
        return edge_content_digest(item)
    if hasattr(item, "content") and hasattr(item, "source_description"):
        return episode_content_digest(item)
    return node_content_digest(item)


@dataclass
class CandidateCapture(_TraceBase):  # type: ignore[misc]
    """The fork's ``ResolutionTrace`` plus per-candidate content digests taken at record time."""

    _entries: list[tuple[str, str, tuple[tuple[str, ...], ...]]] = field(default_factory=list)
    _reasons: list[str] = field(default_factory=list)
    _not_captured: bool = False
    #: ``(role, uuid)`` of every record a read returned or asked for. Only the erasure subject
    #: index uses it; no digest includes it.
    _uuids: list[tuple[str, str]] = field(default_factory=list)
    #: Ranked uuids of the fork's BM25 lane calls, in arrival order: ``(key_sha256, uuids)``.
    _rankings: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    #: Index into ``_entries`` where the finalization section starts (None: all ``add_episode``).
    _finalize_from: int | None = None
    #: Stable random id of this capture; the publish writes it to the twin, the READY write
    #: checks it, so a finalization under another claim never makes a reusable receipt.
    capture_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    #: Callbacks for ``record_node_resolution`` (mention surfaces). Not part of any digest.
    _resolution_observers: list[Callable[[Any, str], None]] = field(
        default_factory=list, repr=False, compare=False
    )

    # -- recording -----------------------------------------------------------------------------

    def _add(
        self,
        kind: str,
        key: str,
        pools: Sequence[Iterable[Any]],
        *,
        role: str = "candidate",
        extra_uuids: Iterable[tuple[str, str]] = (),
    ) -> None:
        try:
            digests = tuple(tuple(_item_digest(item) for item in pool) for pool in pools)
        except Exception:  # noqa: BLE001 - a fingerprint failure must never fail the call
            self.mark_incomplete(f"digest_failed:{kind}")
            return
        seen: list[tuple[str, str]] = list(extra_uuids)
        for pool in pools:
            for item in pool:
                value = getattr(item, "uuid", None)
                if isinstance(value, str) and value:
                    seen.append((role, value))
        with self._lock:
            self._entries.append((kind, str(key), digests))
            self._uuids.extend(seen)

    def begin_finalize(self) -> None:
        """Reads recorded from now on belong to the finalization section of the observation."""
        with self._lock:
            if self._finalize_from is None:
                self._finalize_from = len(self._entries)

    def read_uuids(self) -> list[tuple[str, str]]:
        """Distinct ``(role, uuid)`` pairs the capture recorded a read of, sorted."""
        with self._lock:
            return sorted(set(self._uuids))

    def record_read(self, kind: str, key: str, items: Iterable[Any] = ()) -> None:
        """A read Menhir made (hook lookup, correlation search): its key and the items it returned."""
        self._add(kind, key, [list(items)])

    def record_ranking(self, key_sha256: str, uuids: Sequence[str]) -> None:
        """A BM25 lane call's ranked uuids, best first. Arrival order sets the ordinal per key."""
        ranked = tuple(str(u) for u in uuids)
        with self._lock:
            self._rankings.append((str(key_sha256), ranked))
            self._uuids.extend(("candidate", u) for u in ranked if u)

    def ranking_items(self) -> list[dict[str, Any]]:
        """Rankings as ``{key_sha256, ordinal, uuids}``, sorted by key and ordinal."""
        with self._lock:
            rankings = list(self._rankings)
        seen: dict[str, int] = {}
        items: list[dict[str, Any]] = []
        for key, uuids in rankings:
            ordinal = seen.get(key, 0)
            seen[key] = ordinal + 1
            items.append({"key_sha256": key, "ordinal": ordinal, "uuids": list(uuids)})
        items.sort(key=lambda i: (i["key_sha256"], i["ordinal"]))
        return items

    def mark_not_captured(self) -> None:
        """The installed Graphiti cannot report its pools (no ``resolution_trace`` parameter)."""
        with self._lock:
            self._not_captured = True

    def mark_incomplete(self, reason: str) -> None:
        with self._lock:
            if reason not in self._reasons:
                self._reasons.append(reason)

    def note_filtered(self, candidate: Any, excluded_reason: str) -> None:
        """D7: the filter hook saw a View or structural node in a pool."""
        if excluded_reason in ("view", "structural"):
            self.mark_incomplete(f"{excluded_reason}_node_in_pool")

    def record_context_episodes(self, episodes: list[Any]) -> None:
        super().record_context_episodes(episodes)
        self._add("context_episodes", "context", [list(episodes)], role="context_episode")

    def record_endpoint_lookup(self, requested_uuids: list[str], found: list[Any]) -> None:
        super().record_endpoint_lookup(requested_uuids, found)
        self._add(
            "endpoint_lookup", _sha256(sorted(requested_uuids)), [list(found)],
            extra_uuids=[("lookup", str(u)) for u in requested_uuids],
        )

    def record_name_lookup(self, names: list[str], group_ids: list[str], found: list[Any]) -> None:
        super().record_name_lookup(names, group_ids, found)
        self._add("name_lookup", _sha256([sorted(names), sorted(group_ids)]), [list(found)])

    def add_resolution_observer(self, observer: Callable[[Any, str], None]) -> None:
        """Call ``observer(extracted_node, resolved_uuid)`` on every node resolution."""
        with self._lock:
            self._resolution_observers.append(observer)

    def remove_resolution_observer(self, observer: Callable[[Any, str], None]) -> None:
        with self._lock:
            if observer in self._resolution_observers:
                self._resolution_observers.remove(observer)

    def record_node_resolution(self, extracted_node: object, resolved_uuid: str) -> None:
        base = getattr(super(), "record_node_resolution", None)
        if base is not None:
            base(extracted_node, resolved_uuid)
        with self._lock:
            observers = list(self._resolution_observers)
        for observer in observers:
            observer(extracted_node, resolved_uuid)

    def record_node_candidates(self, node_uuid: str, candidates: list[Any]) -> None:
        super().record_node_candidates(node_uuid, candidates)
        self._add(
            "node_pool", node_uuid, [list(candidates)], extra_uuids=[("lookup", str(node_uuid))]
        )

    def record_edge_candidates(
        self, edge_uuid: str, duplicate_candidates: list[Any], invalidation_candidates: list[Any]
    ) -> None:
        super().record_edge_candidates(edge_uuid, duplicate_candidates, invalidation_candidates)
        self._add(
            "edge_pools", edge_uuid, [list(duplicate_candidates), list(invalidation_candidates)],
            extra_uuids=[("lookup", str(edge_uuid))],
        )

    # -- summary -------------------------------------------------------------------------------

    def keyed_items(self, section: str | None = None) -> list[dict[str, Any]]:
        """Entries as ``{kind, key, ordinal, pools}``, sorted; the ordinal counts within (kind, key).

        ``section`` (``add_episode`` or ``finalize``) keeps only that part of the reads; the
        default is all of them, which is what the universe digest covers.
        """
        with self._lock:
            entries = list(self._entries)
            cut = self._finalize_from
        if section == "add_episode" and cut is not None:
            entries = entries[:cut]
        elif section == "finalize":
            entries = entries[cut:] if cut is not None else []
        entries.sort(key=lambda e: (e[0], e[1], _sha256(e[2])))
        seen: dict[tuple[str, str], int] = {}
        items: list[dict[str, Any]] = []
        for kind, key, pools in entries:
            ordinal = seen.get((kind, key), 0)
            seen[(kind, key)] = ordinal + 1
            items.append({"kind": kind, "key": key, "ordinal": ordinal, "pools": [list(p) for p in pools]})
        return items

    def summary(self) -> dict[str, Any]:
        """Status, item count and universe digest. ``incomplete`` carries no digest."""
        with self._lock:
            reasons = list(self._reasons)
            not_captured = self._not_captured
        if not_captured:
            return not_captured_summary()
        if reasons:
            return {
                "status": CANDIDATE_INCOMPLETE,
                "item_count": None,
                "universe_sha256": None,
                "incomplete_reasons": sorted(reasons),
            }
        items = self.keyed_items()
        return {
            "status": CANDIDATE_COMPLETE,
            "item_count": len(items),
            "universe_sha256": _sha256({"v": CANDIDATE_DIGEST_VERSION, "items": items}),
            "incomplete_reasons": [],
        }


def not_captured_summary() -> dict[str, Any]:
    return {
        "status": CANDIDATE_NOT_CAPTURED,
        "item_count": None,
        "universe_sha256": None,
        "incomplete_reasons": [],
    }


# -- binding and reporting ---------------------------------------------------------------------


def fulltext_ranking_key_sha256(key: Mapping[str, Any]) -> str:
    """Digest of the fork's fulltext ranking key. Only the digest is kept: the key holds query text."""
    return _sha256({"v": 1, "key": dict(key)})


class _FulltextRankingHook:
    """The fork's ``FulltextRanking`` for one capture: serve in a replay, record otherwise."""

    def __init__(self, capture: CandidateCapture) -> None:
        self._capture = capture

    def ranking(self, lane: str, key: Mapping[str, Any]) -> Sequence[str] | None:
        from menhir.infrastructure.graphiti_replay_serving import (
            active_replay_context,
            serve_fulltext_ranking,
        )

        key_sha256 = fulltext_ranking_key_sha256(key)
        served = serve_fulltext_ranking(lane, key_sha256)
        replay = active_replay_context()
        if served is not None and replay is not None and replay.migrate:
            # A migration's output is a full snapshot (F-A): the fork does not call ``observed``
            # for a served ranking, so record it here or the target cannot be replayed.
            self._capture.record_ranking(key_sha256, served)
        return served

    def observed(self, lane: str, key: Mapping[str, Any], uuids: Sequence[str]) -> None:
        self._capture.record_ranking(fulltext_ranking_key_sha256(key), uuids)

    def unavailable(self, lane: str, key: Mapping[str, Any], missing: Sequence[str]) -> None:
        from menhir.infrastructure.graphiti_replay_serving import fulltext_ranking_unavailable

        fulltext_ranking_unavailable(lane, fulltext_ranking_key_sha256(key), len(missing))


@contextmanager
def capture_candidates(capture: CandidateCapture | None) -> Iterator[CandidateCapture | None]:
    """Bind ``capture`` for the calls made inside this block (and tasks they spawn).

    Also binds the fork's fulltext ranking hook for it. A fork without that seam cannot record the
    BM25 rankings a replay needs, so the capture is marked incomplete.
    """
    token = _ACTIVE.set(capture)
    try:
        if capture is None:
            yield capture
            return
        try:
            from graphiti_core.fulltext_ranking import fulltext_ranking
        except ImportError:
            capture.mark_incomplete("fork_lacks_fulltext_ranking")
            yield capture
            return
        with fulltext_ranking(_FulltextRankingHook(capture)):
            yield capture
    finally:
        _ACTIVE.reset(token)


@asynccontextmanager
async def bound_candidate_capture(capture: CandidateCapture | None) -> AsyncIterator[CandidateCapture | None]:
    """``async with`` form of ``capture_candidates``; ``None`` binds nothing."""
    if capture is None:
        yield None
        return
    with capture_candidates(capture):
        yield capture


def active_candidate_capture() -> CandidateCapture | None:
    return _ACTIVE.get()


def report_read(kind: str, key: str, items: Iterable[Any] = ()) -> None:
    """Report a read to the bound capture. A no-op without one."""
    capture = _ACTIVE.get()
    if capture is not None:
        capture.record_read(kind, key, items)


def report_filtered(candidate: Any, excluded_reason: str) -> None:
    capture = _ACTIVE.get()
    if capture is not None:
        capture.note_filtered(candidate, excluded_reason)


def mark_capture_incomplete(reason: str) -> None:
    capture = _ACTIVE.get()
    if capture is not None:
        capture.mark_incomplete(reason)
