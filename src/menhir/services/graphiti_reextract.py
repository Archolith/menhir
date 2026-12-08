"""Ordered namespace rebuild for re-extraction (#469).

Plan: ``.agent/plans/menhir-469-namespace-rebuild-plan-2026-12-05.md`` (workspace root).

Per namespace: plan every published episode, persist the plan in the run store, erase the
namespace's Graphiti layer in one fenced transaction, then replay every episode in old
publish order with its original twin uuid. The order is the capture-time order: resolution
prompts render the live graph, so only an ordered rebuild reproduces the captured requests.

A resume finds every planned queue node stamped with the rebuild run id: PENDING continues,
FAILED is reset, READY linked to the original twin is finished, and any other state is
reported.

Entity scope is capture-time state too: the rebuild creates SESSION entities, so a namespace
whose entities were all PERSISTENT at plan time is promoted again once every episode is rebuilt.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from menhir.domain.graphiti_replay_receipt import FINALIZE_INTERRUPTED
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.graphiti_replay_serving import MODE_MIGRATE
from menhir.infrastructure.namespace_rebuild_erase import NamespaceEraseResult
from menhir.services.graphiti_replay import (
    UNAVAILABLE,
    MigrationRun,
    ReplayBlocked,
    ReplayRefused,
    ReplayResult,
    SourceEpisode,
    classify_blocked,
    migrate_episode,
    prepare,
)

#: Longest reason recorded for an outcome (the same cut ``graphiti_replay`` applies).
REASON_MAX = 120

#: Entity scopes the rebuild can reproduce: SESSION is what extraction writes, PERSISTENT is
#: what ``promote_namespace_scope`` writes.
SESSION = "SESSION"
PERSISTENT = "PERSISTENT"


def plan_entity_scope(namespace: str, counts: Mapping[str, int]) -> str:
    """The entity scope to restore after rebuilding ``namespace``, from its scope counts.

    The rebuild mints new entity uuids, so only a namespace-wide scope can be restored.
    """
    scopes = {scope for scope, n in counts.items() if n}
    if not scopes:
        return SESSION
    if len(scopes) > 1:
        detail = ", ".join(f"{scope} {counts[scope]}" for scope in sorted(scopes))
        raise ReplayRefused(
            f"namespace {namespace} mixes entity scopes ({detail}); the rebuild mints new "
            "entities and can only restore one namespace-wide scope"
        )
    (scope,) = scopes
    if scope not in (SESSION, PERSISTENT):
        raise ReplayRefused(f"namespace {namespace} has entity scope {scope}, which a rebuild cannot restore")
    return scope


class _PromotesScope(Protocol):
    def promote_namespace_scope(self, namespace: str) -> dict[str, Any]: ...


async def restore_entity_scope(
    graph: _PromotesScope, namespace: str, entity_scope: str,
) -> dict[str, Any] | None:
    """Promote a rebuilt namespace back to PERSISTENT. Idempotent; None when nothing to do.

    Call only once every planned episode of the namespace is rebuilt: an episode rebuilt later
    would add SESSION entities after the promotion.
    """
    if entity_scope != PERSISTENT:
        return None
    return await asyncio.to_thread(graph.promote_namespace_scope, normalize_namespace(namespace))


def queue_access_probe(backend: Any, queue_uuid: str) -> Callable[[], str]:
    """``erased`` once the queue node is erased or gone. The twin is not checked: the
    namespace erase removes it, and a resume has only the queue node."""

    def probe() -> str:
        row = backend.replay_source_access(queue_uuid, queue_uuid)
        if row.get("tu") is None:
            return "erased"
        if row.get("qe") or row.get("qs") == "deleted_by_user":
            return "erased"
        return "allowed"

    return probe


def twin_receipt(twin: Mapping[str, Any]) -> dict[str, Any]:
    """The twin's ingest receipt: its ``ingest_graphiti_*`` properties and its uuid."""
    receipt = {key: value for key, value in twin.items() if key.startswith("ingest_graphiti_")}
    receipt["uuid"] = twin["uuid"]
    return receipt


def source_episode(
    namespace: str,
    queue: dict[str, Any],
    receipt: dict[str, Any],
    *,
    store_id: str,
    backend: Any,
) -> SourceEpisode:
    """One published episode: its queue node and the twin's receipt."""
    seq = receipt.get("ingest_graphiti_publish_seq")
    return SourceEpisode(
        namespace=namespace,
        queue_uuid=str(queue["uuid"]),
        twin_uuid=str(receipt["uuid"]),
        queue=queue,
        twin_row={**receipt, "namespace": namespace, "episode_id": queue["uuid"]},
        store_id=store_id,
        seq=int(seq) if seq is not None else None,
        access=queue_access_probe(backend, str(queue["uuid"])),
    )


def plan_namespace(backend: Any, namespace: str, *, store_id: str) -> list[SourceEpisode]:
    """Every published episode of ``namespace``, in old publish order.

    A published twin must have a READY queue node linked to it; otherwise the namespace
    cannot be rebuilt from its capture.
    """
    sources: list[SourceEpisode] = []
    for row in backend.replay_published_sources(namespace):
        twin = row["twin"]
        queue = row["queue"] or {}
        twin_uuid = str(twin["uuid"])
        if not queue:
            raise ReplayRefused(f"twin {twin_uuid} has no queue node")
        queue_uuid = str(queue["uuid"])
        state = queue.get("processing_state")
        if state != "READY" or str(queue.get("resolved_episode_uuid")) != twin_uuid:
            raise ReplayRefused(
                f"namespace {namespace} is not ready to rebuild: queue {queue_uuid} {state}"
            )
        sources.append(
            source_episode(
                namespace, dict(queue), twin_receipt(twin), store_id=store_id, backend=backend
            )
        )
    return sorted(sources, key=lambda source: (source.seq is None, source.seq or 0, source.queue_uuid))


def plan_rows(sources: list[SourceEpisode]) -> list[dict[str, Any]]:
    """The run store rows of a namespace plan."""
    rows: list[dict[str, Any]] = []
    for source in sources:
        twin_row = {
            key: value
            for key, value in source.twin_row.items()
            if key not in ("namespace", "episode_id")
        }
        rows.append(
            {
                "queue_uuid": source.queue_uuid,
                "twin_uuid": source.twin_uuid,
                "seq": source.seq,
                "observation_sha256": source.twin_row["ingest_graphiti_observation_sha256"],
                "twin_row": twin_row,
            }
        )
    return rows


def plan_from_rows(
    backend: Any,
    namespace: str,
    rows: list[dict[str, Any]],
    run_id: str,
    *,
    store_id: str,
) -> list[SourceEpisode]:
    """The saved plan, in row order, with the queue nodes read live.

    The queue nodes survive the erase and hold the content the source revision hashes.
    """
    queues: dict[str, dict[str, Any]] = {}
    for row in backend.replay_published_sources(namespace):
        queue = row["queue"] or {}
        if queue:
            queues[str(queue["uuid"])] = dict(queue)
    for queue in backend.reextract_run_queues(namespace, run_id):
        queues[str(queue["uuid"])] = dict(queue)
    sources: list[SourceEpisode] = []
    for row in rows:
        queue_uuid = str(row["queue_uuid"])
        queue = queues.get(queue_uuid)
        if queue is None:
            raise ReplayRefused(f"queue {queue_uuid} of the saved plan is gone")
        sources.append(
            source_episode(
                namespace, queue, dict(row["twin_row"]), store_id=store_id, backend=backend
            )
        )
    return sources


def namespace_erased(
    backend: Any, namespace: str, queue_uuids: Iterable[str], run_id: str
) -> bool:
    """True when every planned queue node carries this run's erase stamp.

    The erase is one transaction, so the stamp proves it committed.
    """
    planned = {str(queue_uuid) for queue_uuid in queue_uuids}
    if not planned:
        return False
    stamped = {str(queue["uuid"]) for queue in backend.reextract_run_queues(namespace, run_id)}
    return planned <= stamped


async def erase_namespace(
    graph: Any,
    namespace: str,
    sources: list[SourceEpisode],
    *,
    run_id: str,
    max_unknown: int,
) -> NamespaceEraseResult:
    """Erase the namespace's Graphiti layer in one fenced transaction."""
    planned = [(source.queue_uuid, source.twin_uuid) for source in sources]
    return await asyncio.to_thread(
        graph.erase_namespace_for_rebuild,
        normalize_namespace(namespace),
        planned,
        run_id=run_id,
        max_unknown=max_unknown,
    )


def rebuild_done(backend: Any, queue_uuid: str, twin_uuid: str, run_id: str) -> bool:
    """True when run ``run_id`` already rebuilt this episode (READY, linked to its twin)."""
    st = backend.reextract_queue_state(queue_uuid)
    return bool(
        st
        and st.get("state") == "READY"
        and st.get("resolved") == twin_uuid
        and st.get("run_id") == run_id
    )


def _no_seed(_graph: object, _source: SourceEpisode) -> None:
    """The queue node is already in the graph, reset to PENDING by the erase."""


async def rebuild_episode(
    source: SourceEpisode,
    *,
    worker: Any,
    graph: Any,
    source_sidecar: Path | str,
    run: MigrationRun,
    run_id: str,
) -> ReplayResult:
    """Rebuild one episode of an erased namespace, reusing its captured answers."""
    backend = graph.backend
    queue_uuid = source.queue_uuid
    st = backend.reextract_queue_state(queue_uuid)
    if st is None:
        return ReplayResult(UNAVAILABLE, "queue_node_missing")
    try:
        prepare(source, source_sidecar, mode=MODE_MIGRATE, migration=run.setup(source.namespace))
    except ReplayBlocked as exc:
        outcome, reason = classify_blocked(str(exc))
        return ReplayResult(outcome, reason)
    if st.get("run_id") != run_id:
        return ReplayResult(UNAVAILABLE, "not_erased_by_run")
    state, resolved = st.get("state"), st.get("resolved")
    if resolved is None:
        if state == "FAILED":
            if not graph.force_reset_failed_episode(queue_uuid):
                return ReplayResult(UNAVAILABLE, "reset_refused")
        elif state != "PENDING":
            return ReplayResult(UNAVAILABLE, f"in_place_state: {state}"[:REASON_MAX])
    elif state != "READY":
        return ReplayResult(UNAVAILABLE, f"{FINALIZE_INTERRUPTED}: {state}"[:REASON_MAX])
    else:
        return ReplayResult(UNAVAILABLE, "already_linked")
    return await migrate_episode(
        source,
        worker=worker,
        target_graph=graph,
        source_sidecar=source_sidecar,
        run=run,
        seed=_no_seed,
    )
