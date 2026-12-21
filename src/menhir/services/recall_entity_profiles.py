"""Additive entity-profile section for ranked recall results.

For the top few ranked recall results that name a typed entity, build a small
compact profile of that entity (bounded, single-pass graph reads) and return the
payload list. Entirely additive and best-effort: HP is opt-in behind
``RecallService.entity_profile_recall_enabled``; one total wall-clock budget caps
the fan-out; a full concurrency semaphore makes an entity wait at most
``PROFILE_RECALL_SLOT_WAIT_S`` for a free slot before it is skipped; and any
per-entity failure is skipped rather than raised.

No OpenAI call is made here: the only work is bounded graph reads through the
entity-profile service, so the two ``asyncio.wait_for`` calls (the fan-out budget
and the bounded wait for a profile slot) are listed in the openai-call-discipline
guard as "graph reads and a wait for a profile slot, no OpenAI call".
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from menhir.domain.compact_profile import CompactProfile, compact_payload, compact_profile
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.services.entity_profile_service import run_entity_profile_recall

logger = logging.getLogger(__name__)

#: Most entity profiles attached to one recall result.
PROFILE_RECALL_MAX_ENTITIES = 3
#: Most profile builds in flight at once, process-wide.
PROFILE_RECALL_MAX_CONCURRENT = 4
#: One total wall-clock budget (seconds) for the whole profile fan-out.
PROFILE_RECALL_BUDGET_S = 1.5
#: Longest one profile waits for a free slot, inside the total budget.
PROFILE_RECALL_SLOT_WAIT_S = 0.5

#: Synthetic rows that are never an ordinary typed entity worth a profile.
_SYNTHETIC_MEMORY_TYPES = frozenset({"OBSERVATION", "SCALAR_STATE", "SCALAR_HISTORY"})

_semaphore: asyncio.Semaphore | None = None
_semaphore_loop: asyncio.AbstractEventLoop | None = None
#: Strong references to in-flight profile builds, so a shielded build is never collected.
_build_tasks: set[asyncio.Task[None]] = set()


def _get_semaphore() -> asyncio.Semaphore:
    """Return the process-wide concurrency semaphore, creating it lazily per event loop.

    ``asyncio.Semaphore`` binds to the running loop on first use, so the module-level
    instance is rebuilt when the loop changes (a fresh loop or a fresh test run).
    """
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop is not loop:
        _semaphore = asyncio.Semaphore(PROFILE_RECALL_MAX_CONCURRENT)
        _semaphore_loop = loop
    return _semaphore


@dataclass(frozen=True)
class _Candidate:
    """One ranked result that names a typed entity to profile."""

    result: object
    uuid: str
    subject: str
    namespace: str
    ordinal: int


def _field(source: object, name: str) -> object:
    """Read ``name`` from a mapping or attribute object, else ``None``."""
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _metadata(result: object) -> Mapping[str, object]:
    """The result's ``metadata`` mapping, or an empty mapping when absent."""
    meta = _field(result, "metadata")
    return meta if isinstance(meta, Mapping) else {}


def _entity_namespace(meta: Mapping[str, object]) -> str | None:
    """The entity's own namespace from candidate metadata, else ``None``."""
    for key in ("namespace", "entity_namespace"):
        value = meta.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _is_profile_candidate(result: object, meta: Mapping[str, object]) -> str | None:
    """Return the entity uuid to profile, or ``None`` when the result is not one.

    Skips synthetic rows (observations / scalar state / scalar history) and Views
    (``is_view`` in metadata); requires a non-empty ``entity_kind`` in metadata.
    """
    memory_type = str(_field(result, "memory_type") or "").upper()
    if memory_type in _SYNTHETIC_MEMORY_TYPES:
        return None
    if meta.get("is_view"):
        return None
    kind = meta.get("entity_kind")
    if not isinstance(kind, str) or not kind.strip():
        return None
    uuid = str(_field(result, "uuid") or "")
    return uuid or None


def _candidates(
    results: Iterable[object], *, namespace: str | None,
) -> list[_Candidate]:
    """The ranked-order profile candidates: first ``PROFILE_RECALL_MAX_ENTITIES``, deduped.

    The self entity of a candidate's resolved namespace (anchored or inferred) is never a
    candidate, so it never takes one of the ``PROFILE_RECALL_MAX_ENTITIES`` slots.
    """
    found: list[_Candidate] = []
    seen: set[str] = set()
    for result in results:
        meta = _metadata(result)
        uuid = _is_profile_candidate(result, meta)
        if uuid is None or uuid in seen:
            continue
        resolved = namespace or _entity_namespace(meta)
        if not resolved:
            continue
        if uuid in (self_uuid_for_namespace(resolved), inferred_self_uuid_for_namespace(resolved)):
            continue
        seen.add(uuid)
        found.append(_Candidate(
            result=result, uuid=uuid, subject=uuid, namespace=resolved, ordinal=len(found),
        ))
        if len(found) >= PROFILE_RECALL_MAX_ENTITIES:
            break
    return found


async def _run_in_slot(
    sem: asyncio.Semaphore, build_fn: Callable[[], Coroutine[Any, Any, None]], *, uuid: str,
) -> None:
    """Run ``build_fn`` holding one permit, or skip it when no slot frees up in time.

    The build runs in its own task and is awaited through ``shield``: the graph read runs in
    a thread, which keeps running when its awaiter is cancelled, so the permit is released
    when the BUILD ends, not when the recall stops waiting for it. ``build_fn`` handles its
    own errors.
    """
    try:
        await asyncio.wait_for(sem.acquire(), PROFILE_RECALL_SLOT_WAIT_S)
    except TimeoutError:
        logger.debug("entity profile recall: semaphore saturated; skipping uuid=%s", uuid)
        return
    build = asyncio.create_task(build_fn())
    _build_tasks.add(build)

    def _done(task: asyncio.Task[None]) -> None:
        _build_tasks.discard(task)
        sem.release()

    build.add_done_callback(_done)
    await asyncio.shield(build)


async def build_recall_profiles(
    adapter: object,
    results: Iterable[object],
    *,
    namespace: str | None,
    now: datetime | None = None,
    budget_s: float = PROFILE_RECALL_BUDGET_S,
) -> list[CompactProfile]:
    """Build compact profiles for the top typed entities in ``results`` (ranked order).

    ``results`` is the ranked recall result list ( ``ScoredMemory`` objects or the
    equivalent dicts): ``uuid``, ``memory_type`` and ``metadata`` (with ``entity_kind``
    and, when the recall is global, the entity's own ``namespace``). At most
    ``PROFILE_RECALL_MAX_ENTITIES`` distinct typed entities are profiled; the whole
    fan-out shares one ``budget_s`` wall-clock deadline and a process-wide semaphore
    that an entity waits on for at most ``PROFILE_RECALL_SLOT_WAIT_S`` before it is
    skipped. A ValueError, a missing/erased entity, a saturated semaphore or any other
    per-entity failure skips that entity and never raises; output order is the ranked
    order of the candidates that produced a profile.
    """
    candidates = _candidates(results, namespace=namespace)
    if not candidates:
        return []
    sem = _get_semaphore()
    finished: list[tuple[int, CompactProfile]] = []

    async def _build(candidate: _Candidate) -> None:
        try:
            profile = await run_entity_profile_recall(
                adapter, subject=candidate.subject,
                namespace=candidate.namespace, now=now,
            )
            finished.append((candidate.ordinal, compact_profile(profile)))
        except Exception:  # noqa: BLE001 - one entity never breaks recall
            logger.debug(
                "entity profile recall: skipped uuid=%s", candidate.uuid, exc_info=True)

    tasks = [
        asyncio.ensure_future(_run_in_slot(sem, partial(_build, candidate), uuid=candidate.uuid))
        for candidate in candidates
    ]
    try:
        # One total wall-clock budget; ``finished`` collects each profile as its task completes,
        # so profiles that already landed survive the deadline.
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), budget_s)
    except TimeoutError:
        logger.debug(
            "entity profile recall: budget %.2fs elapsed; %d of %d profile(s) finished",
            budget_s, len(finished), len(tasks),
        )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()

    finished.sort(key=lambda item: item[0])
    return [profile for _ordinal, profile in finished]


def compact_payloads(profiles: Iterable[CompactProfile]) -> list[dict[str, Any]]:
    """Plain-dict payloads for a list of compact profiles (or ``[]`` for none)."""
    return [compact_payload(profile) for profile in profiles]


__all__ = [
    "PROFILE_RECALL_BUDGET_S",
    "PROFILE_RECALL_MAX_CONCURRENT",
    "PROFILE_RECALL_MAX_ENTITIES",
    "PROFILE_RECALL_SLOT_WAIT_S",
    "build_recall_profiles",
    "compact_payloads",
]
