"""In-place re-extraction of READY episodes (#469), bench only.

Plan: ``.agent/plans/menhir-469-inplace-reextraction-plan-2026-12-06.md`` (workspace root), 3.3-3.4.

Each episode: check the observation (``prepare``) before touching the graph, detach it
(``episode_reextract_detach``), then run ``migrate_episode`` on the same graph with no seed. The
replay context serves captured answers by request digest and pays misses under the run's cap.
Every namespace starts outside the source-identical state, so BM25 rankings run live against the
current graph rather than being served from the capture.

The new twin gets a fresh uuid, not the old one. The fork seeds every extracted node and edge
uuid from the twin uuid and the extraction index, before resolution; a node that resolves to no
candidate is saved with ``MERGE ... SET n = node``. With the old seed, a changed extraction could
put another entity at an index whose uuid belongs to a shared entity that survived the detach,
and overwrite it. Uuids do not enter the model requests (the prompts use integer ids), so a
fresh seed does not lower answer reuse.

State per queue node (``reextract_run_id`` names the run that detached it):
* READY, linked to its twin, another run (or none): detach, then extract.
* detached by this run, unlinked: a resume. PENDING continues; FAILED (a miss or divergence
  released it) is reset with ``force_reenrich``'s reset first; ENRICHING is reported (a stale
  claim is recovered by the lease reset, not here).
* linked by this run but not READY: its publish committed without READY (finalize interrupted).
* READY, linked, this run: finished; ``reextract_done`` skips it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

from menhir.domain.graphiti_replay_receipt import FINALIZE_INTERRUPTED
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.episode_reextract_detach import SOURCE_RECEIPT_PREFIX, DetachRefused
from menhir.infrastructure.graphiti_replay_serving import MODE_MIGRATE
from menhir.services.graphiti_replay import (
    UNAVAILABLE,
    MigrationRun,
    ReplayBlocked,
    ReplayResult,
    SourceEpisode,
    classify_blocked,
    migrate_episode,
    prepare,
)

#: Why every namespace of an in-place run is outside the source-identical state.
IN_PLACE = "in_place"

#: Longest reason recorded for an outcome (the same cut ``graphiti_replay`` applies).
REASON_MAX = 120


def queue_access_probe(backend: Any, queue_uuid: str) -> Callable[[], str]:
    """``erased`` once the queue node is erased or gone. The twin is not checked: the detach
    deletes it, and a resume has only the queue node."""

    def probe() -> str:
        row = backend.replay_source_access(queue_uuid, queue_uuid)
        if row.get("tu") is None:
            return "erased"
        if row.get("qe") or row.get("qs") == "deleted_by_user":
            return "erased"
        return "allowed"

    return probe


def _last_twin(reextracted_from: Iterable[str]) -> str | None:
    items = [str(x) for x in reextracted_from or []]
    return items[-1].rsplit(":", 1)[0] if items else None


def _source(
    namespace: str, queue: dict[str, Any], twin_row: dict[str, Any], *, store_id: str,
    backend: Any,
) -> SourceEpisode:
    seq = twin_row.get("ingest_graphiti_publish_seq")
    return SourceEpisode(
        namespace=namespace,
        queue_uuid=str(queue["uuid"]),
        twin_uuid=str(twin_row["uuid"]),
        queue=queue,
        twin_row={**twin_row, "namespace": namespace, "episode_id": queue["uuid"]},
        store_id=store_id,
        seq=int(seq) if seq is not None else None,
        access=queue_access_probe(backend, str(queue["uuid"])),
    )


def plan_sources(
    backend: Any, namespace: str, run_id: str, *, store_id: str,
    only: set[str] | None = None,
) -> list[SourceEpisode]:
    """The namespace's episodes for run ``run_id``, in old publish order.

    READY episodes with a captured twin, plus those this run detached and has not finished
    (their receipt is read from the ``reextract_src_*`` copy on the queue node).
    """
    out: dict[str, SourceEpisode] = {}
    for row in backend.replay_published_sources(namespace):
        twin, queue = dict(row["twin"]), dict(row["queue"] or {})
        if not queue or queue.get("processing_state") != "READY":
            continue
        if queue.get("reextract_run_id") == run_id:
            continue  # finished in this run
        out[str(queue["uuid"])] = _source(
            namespace, queue, twin, store_id=store_id, backend=backend
        )
    for queue in backend.reextract_run_queues(namespace, run_id):
        q = str(queue["uuid"])
        if queue.get("processing_state") == "READY" and queue.get("resolved_episode_uuid"):
            continue  # finished in this run
        twin_uuid = _last_twin(queue.get("reextracted_from") or [])
        if twin_uuid is None:
            continue
        n = len(SOURCE_RECEIPT_PREFIX)
        twin_row = {k[n:]: v for k, v in queue.items() if k.startswith(SOURCE_RECEIPT_PREFIX)}
        twin_row["uuid"] = twin_uuid
        out[q] = _source(namespace, queue, twin_row, store_id=store_id, backend=backend)
    picked = [s for q, s in out.items() if only is None or q in only]
    return sorted(picked, key=lambda s: (s.seq is None, s.seq or 0, s.queue_uuid))


def open_in_place_run(
    run_id: str, store: Any, scope: Iterable[str], *, max_spend_usd: float, **identity: Any
) -> MigrationRun:
    """A ``MigrationRun`` whose namespaces start outside the source-identical state."""
    run = MigrationRun.open(run_id, store, max_spend_usd=max_spend_usd, **identity)
    for namespace in scope:
        run.mark_left(namespace, IN_PLACE)  # journaled, so a resume keeps it
    return run


def reextract_done(backend: Any, queue_uuid: str, run_id: str) -> bool:
    """True when run ``run_id`` already re-extracted this episode (READY, relinked)."""
    st = backend.reextract_queue_state(queue_uuid)
    return bool(
        st and st.get("state") == "READY" and st.get("resolved") is not None
        and st.get("run_id") == run_id
    )


def _no_seed(_graph: Any, _source: SourceEpisode) -> None:
    """In place: the queue node is already in the graph, detached and PENDING."""


async def reextract_episode(
    source: SourceEpisode,
    *,
    worker: Any,
    graph: Any,
    source_sidecar: Path | str,
    run: MigrationRun,
    run_id: str,
    max_unknown: int = 0,
) -> ReplayResult:
    """Detach (or resume) one episode, then extract it again reusing its captured answers."""
    backend = graph.backend
    q = source.queue_uuid
    st = backend.reextract_queue_state(q)
    if st is None:
        return ReplayResult(UNAVAILABLE, "queue_node_missing")
    # Fail before the detach when the captured observation cannot be used.
    try:
        prepare(source, source_sidecar, mode=MODE_MIGRATE, migration=run.setup(source.namespace))
    except ReplayBlocked as exc:
        outcome, reason = classify_blocked(str(exc))
        return ReplayResult(outcome, reason)
    state, resolved, ours = st.get("state"), st.get("resolved"), st.get("run_id") == run_id
    if state == "READY" and resolved == source.twin_uuid and not ours:
        try:
            await asyncio.to_thread(
                graph.detach_ready_episode_for_reextraction,
                q, namespace_key=normalize_namespace(source.namespace),
                max_unknown=max_unknown, run_id=run_id,
            )
        except DetachRefused as exc:
            return ReplayResult(UNAVAILABLE, f"detach_refused: {exc.reason}"[:REASON_MAX])
    elif ours and resolved is None and _last_twin(st.get("reextracted_from")) == source.twin_uuid:
        if state == "FAILED":
            if not graph.force_reset_failed_episode(q):
                return ReplayResult(UNAVAILABLE, "reset_refused")
        elif state != "PENDING":
            return ReplayResult(UNAVAILABLE, f"in_place_state: {state}")
    elif ours and resolved is not None and state != "READY":
        return ReplayResult(UNAVAILABLE, f"{FINALIZE_INTERRUPTED}: {state}"[:REASON_MAX])
    else:
        return ReplayResult(UNAVAILABLE, f"in_place_state: {state}")
    return await migrate_episode(
        source, worker=worker, target_graph=graph, source_sidecar=source_sidecar, run=run,
        seed=_no_seed, twin_uuid=str(uuid4()),
    )
