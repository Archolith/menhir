"""Stage-local embeddings repair for ``menhir ingest-apply`` (ADR 0011 phase 4).

Authority. The re-embed brings each in-scope vector to the episode's CURRENT stored content and
records a receipt bound to that content. It claims nothing about upstream stages, so it needs no
plan approval of them. What it needs is an operator approval of the exact target set: the dry run
prints a manifest SHA over the snapshot identity, scope, model and target uuids, and ``--apply``
refuses unless the live listing reproduces that SHA (first run) or the journal holds it (resume).

Per write, ``set_episode_content_embedding`` re-checks the erasure fence, the erase marker, the
stored content and the vector the listing saw, so a concurrent erasure, edit or writer refuses the
write instead of being overwritten. Each embed call is journaled before it is made under a token
lease. A run is APPLIED only when a recount finds no approved target still needing work.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any

from menhir.domain.secret_scrub import SOURCE_EMBEDDING_INPUT_VERSION
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore, LeaseLost
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.send_guard import (
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.services.source_embedding_write import (
    EmbedFailed,
    embed_and_write,
    prepared_input,
    write_embedding,
)

logger = logging.getLogger(__name__)

MANIFEST_KIND = "menhir-ingest-apply/1"
STAGE = "embeddings"
MODE = "repair_to_current_content"
#: Targets listed per page during apply.
PAGE_SIZE = 200
#: Per-call bound, as in the scheduler repair.
EMBED_TIMEOUT_S = 30.0
#: Consecutive embedder failures that end a run (embedder down); a resume continues.
MAX_CONSECUTIVE_FAILURES = 5
#: Inputs per embeddings request (OpenAI allows 2048).
BATCH_MAX_INPUTS = PAGE_SIZE
#: Prepared-input characters per request, to stay under the provider's per-request token cap
#: (OpenAI: 300k tokens); inputs are cut at 8,000 characters each.
BATCH_MAX_CHARS = 600_000
#: Bound on one batch request.
BATCH_TIMEOUT_S = 120.0


def take_batch(rows: list[dict[str, Any]], room: int) -> list[dict[str, Any]]:
    """The leading rows for one request: within the budget left and both batch caps."""
    chunk: list[dict[str, Any]] = []
    chars = 0
    for row in rows[: min(room, BATCH_MAX_INPUTS)]:
        size = len(prepared_input(row))
        if chunk and chars + size > BATCH_MAX_CHARS:
            break
        chunk.append(row)
        chars += size
    return chunk


class ApplyRefused(RuntimeError):
    """A precondition failed before any embed call or write."""


def _digest(value: object) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def snapshot_identity(graph: Any, *, generation: str, dataset_sha256: str, database: str) -> dict:
    """The declared snapshot plus the store's own id, so a different graph cannot resume a run."""
    identity = build_graph_backend(graph).snapshot_store_identity()
    if identity is None or identity[1] is None:
        raise ApplyRefused("could not read the snapshot store identity (db.info)")
    store_id, store_created = identity
    return {
        "generation": generation,
        "dataset_sha256": dataset_sha256,
        "database": database,
        "store_id": store_id,
        "store_created": store_created,
    }


def list_all_targets(repo: Any, namespaces: list[str], model: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    after: str | None = None
    while True:
        page = repo.list_episodes_needing_reembed(
            namespaces, model=model, after_uuid=after, limit=1000
        )
        if not page:
            return rows
        rows.extend(page)
        after = str(page[-1]["uuid"])


def build_manifest(
    *, snapshot: dict, namespaces: list[str], model: str, targets: list[str],
    dimension: int | None = None,
) -> dict[str, Any]:
    return {
        "kind": MANIFEST_KIND,
        "stage": STAGE,
        "mode": MODE,
        "snapshot": snapshot,
        "namespaces": sorted(set(namespaces)),
        "model": model,
        "embedding_input_version": SOURCE_EMBEDDING_INPUT_VERSION,
        "embedding_dimension": dimension,
        "targets": sorted(set(targets)),
    }


def run_identity(*, snapshot: dict, namespaces: list[str], dimension: int | None) -> str:
    """What a resume must match besides the model: a build or config change refuses it."""
    return _digest({
        "snapshot": snapshot,
        "namespaces": sorted(set(namespaces)),
        "embedding_input_version": SOURCE_EMBEDDING_INPUT_VERSION,
        "embedding_dimension": dimension,
    })


def embeddings_inputs_sha256(*, model: str, dimension: int) -> str:
    """The embeddings stage ``inputs_sha256`` a target declares to approve this embedder."""
    return _digest({
        "stage": STAGE,
        "model": model,
        "embedding_input_version": SOURCE_EMBEDDING_INPUT_VERSION,
        "embedding_dimension": int(dimension),
    })


def release_on_error(store: IngestApplyRunStore, approval_sha256: str, owner_token: str) -> None:
    """Leave a run that failed unexpectedly INCOMPLETE and unleased, so it can be resumed now."""
    try:
        store.finish(approval_sha256, owner_token, complete=False)
    except Exception:  # noqa: BLE001 - the original error is what the caller must see
        logger.warning("ingest-apply: could not release run %s", approval_sha256[:12],
                       exc_info=True)


def manifest_sha256(manifest: dict[str, Any]) -> str:
    return _digest(manifest)


def check_scope(repo: Any, namespaces: list[str]) -> dict[str, dict[str, int]]:
    """Refuse a namespace under erasure, or one where a worker may still write vectors."""
    state = repo.reembed_scope_state(namespaces)
    if set(state) != set(namespaces):
        raise ApplyRefused("scope state read returned an incomplete namespace set")
    erasing = sorted(ns for ns, s in state.items() if s["erasing"])
    in_flight = sorted(ns for ns, s in state.items() if s["in_flight"])
    if erasing:
        raise ApplyRefused(f"erasure in progress in {erasing}")
    if in_flight:
        raise ApplyRefused(f"episodes still PENDING/ENRICHING in {in_flight}")
    return state


def dry_run(
    repo: Any, *, snapshot: dict, namespaces: list[str], model: str,
    dimension: int | None = None,
) -> dict[str, Any]:
    """List the targets and price the run. Writes nothing and calls no embedder."""
    state = repo.reembed_scope_state(namespaces)
    rows = list_all_targets(repo, namespaces, model)
    manifest = build_manifest(
        snapshot=snapshot, namespaces=namespaces, model=model,
        targets=[str(r["uuid"]) for r in rows], dimension=dimension,
    )
    by_namespace: dict[str, int] = {}
    for row in rows:
        by_namespace[str(row["namespace"])] = by_namespace.get(str(row["namespace"]), 0) + 1
    return {
        "dry_run": True,
        "stage": STAGE,
        "mode": MODE,
        "model": model,
        "embedding_dimension": dimension,
        "manifest_sha256": manifest_sha256(manifest),
        "targets": len(rows),
        "targets_by_namespace": dict(sorted(by_namespace.items())),
        "estimated_embed_calls": len(rows),
        "scope_state": state,
    }


def _remaining(
    repo: Any, namespaces: list[str], model: str, targets: list[str],
    beat: Callable[[], None] | None = None,
) -> int:
    remaining = 0
    for start in range(0, len(targets), 1000):
        if beat is not None:
            beat()  # a long recount must not outlive the lease
        remaining += len(repo.list_episodes_needing_reembed(
            namespaces, model=model, uuids=targets[start:start + 1000], limit=1000
        ))
    return remaining


def _reapplied_message(approval_sha256: str, remaining: int) -> str:
    return (
        f"run {approval_sha256[:12]} is APPLIED in this journal, but {remaining} approved "
        "target(s) still need work in this graph (a re-restored or changed snapshot); "
        "pass a new --journal-db to apply it again"
    )


@dataclass
class ApplyReport:
    manifest_sha256: str
    state: str = "APPLYING"
    stopped: str | None = None
    embed_calls: int = 0
    written: int = 0
    refused: int = 0
    empty: int = 0
    failed: int = 0
    excluded_namespaces: list[str] = field(default_factory=list)
    remaining: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


async def apply(
    repo: Any,
    store: IngestApplyRunStore,
    *,
    approval_sha256: str,
    snapshot: dict,
    namespaces: list[str],
    model: str,
    embed: Callable[[str], Awaitable[list[float] | None]],
    max_embed_calls: int,
    owner_token: str,
    progress: Callable[[ApplyReport], None] | None = None,
    dimension: int | None = None,
    embed_batch: Callable[[list[str]], Awaitable[list[list[float] | None]]] | None = None,
) -> ApplyReport:
    """Re-embed the approved targets. ``max_embed_calls`` counts inputs sent to the embedder.

    With ``embed_batch``, each page's inputs go out in requests of up to ``BATCH_MAX_INPUTS``
    (and ``BATCH_MAX_CHARS``); a failed request is retried one input at a time with ``embed``.
    """
    if max_embed_calls < 0:
        raise ApplyRefused("--max-embed-calls must be zero or more")
    check_scope(repo, namespaces)
    # The journal binds the scope too: a resume over fewer namespaces would recount less. It binds
    # the input version and dimension as well, so a resume under another build or config refuses.
    snapshot_sha = run_identity(snapshot=snapshot, namespaces=namespaces, dimension=dimension)
    existing = store.get(approval_sha256)
    if existing is None:
        rows = list_all_targets(repo, namespaces, model)
        manifest = build_manifest(
            snapshot=snapshot, namespaces=namespaces, model=model,
            targets=[str(r["uuid"]) for r in rows], dimension=dimension,
        )
        if manifest_sha256(manifest) != approval_sha256:
            raise ApplyRefused(
                "the live targets, scope, model or snapshot differ from the approved manifest; "
                "re-run the dry run and approve its SHA"
            )
        targets = manifest["targets"]
    else:
        targets = list(existing["targets"])
    run = store.begin(
        manifest_sha256=approval_sha256, snapshot_sha256=snapshot_sha, stage=STAGE,
        model=model, targets=targets, owner_token=owner_token,
    )
    report = ApplyReport(manifest_sha256=approval_sha256)
    if run.get("state") == "APPLIED":
        # The journal is not proof: a re-restored copy keeps the store identity and the SHA.
        remaining = _remaining(repo, namespaces, model, targets)
        if remaining:
            raise ApplyRefused(_reapplied_message(approval_sha256, remaining))
        report.state, report.remaining = "APPLIED", 0
        return report

    consecutive = 0
    erasure_epochs: dict[str, int] = {}  # from before the current page was listed

    def count(outcome: str) -> None:
        setattr(report, outcome, getattr(report, outcome) + 1)
        store.record_outcome(approval_sha256, owner_token, outcome)

    async def embed_one(row: dict[str, Any]) -> None:
        nonlocal consecutive
        store.record_call(approval_sha256, owner_token)  # spend is journaled before the call
        report.embed_calls += 1
        try:
            outcome = await embed_and_write(
                repo, row, embed=embed, model=model, since=erasure_epochs, timeout_s=EMBED_TIMEOUT_S,
                expected_embedding_at=row.get("content_embedding_at"),
            )
        except EmbedFailed as failure:
            logger.warning("ingest-apply embed failed episode_id=%s: %s", row.get("uuid"), failure)
            count("failed")
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                report.stopped = "embedder_failing"
            return
        consecutive = 0
        count(outcome)

    async def embed_chunk(chunk: list[dict[str, Any]]) -> None:
        nonlocal consecutive
        assert embed_batch is not None
        readable = await asyncio.to_thread(
            repo.readable_ids, [str(row["uuid"]) for row in chunk], since=erasure_epochs
        )
        for _ in range(sum(str(row["uuid"]) not in readable for row in chunk)):
            count("refused")  # an erase covers it: never sent, so not journaled as a call
        chunk = [row for row in chunk if str(row["uuid"]) in readable]
        if not chunk:
            return
        texts = [prepared_input(row) for row in chunk]
        store.record_calls(approval_sha256, owner_token, len(chunk))
        report.embed_calls += len(chunk)
        guard = ids_readable_guard(
            repo.readable_ids, [str(row["uuid"]) for row in chunk], since=erasure_epochs
        )
        try:
            with bind_send_guard(guard):
                vectors = await await_with_backoff_aware_timeout(
                    embed_batch(texts), timeout_s=BATCH_TIMEOUT_S
                )
            if len(vectors) != len(chunk):
                raise RuntimeError(f"{len(vectors)} vectors for {len(chunk)} inputs")
        except SendRefused:
            # The refused batch is not resent whole; each row is checked alone.
            for row in chunk:
                if report.stopped:
                    return
                if report.embed_calls >= max_embed_calls:
                    report.stopped = "call_budget"
                    return
                await embed_one(row)
            return
        except Exception as failure:  # noqa: BLE001 - retried one at a time below
            # One bad input must not sink the page: retry each, under the same budget.
            logger.warning("ingest-apply batch of %d failed, retrying singly: %s",
                           len(chunk), failure)
            for row in chunk:
                if report.stopped:
                    return
                if report.embed_calls >= max_embed_calls:
                    report.stopped = "call_budget"
                    return
                await embed_one(row)
            return
        consecutive = 0
        for row, vector in zip(chunk, vectors):
            count(await write_embedding(
                repo, row, vector, model=model,
                expected_embedding_at=row.get("content_embedding_at"),
            ))

    try:
        excluded: set[str] = set()
        try:
            for start in range(0, len(targets), PAGE_SIZE):
                if report.stopped:
                    break
                # Pages that need no calls renew nothing else; keep the lease alive here.
                store.heartbeat(approval_sha256, owner_token)
                erasure_epochs = dict(repo.namespace_erasure_epochs())
                # The embed and the write re-check; this only skips a scope that is sealed already.
                state = repo.reembed_scope_state(namespaces)
                excluded |= {ns for ns, s in state.items() if s["erasing"]}
                live = [ns for ns in namespaces if ns not in excluded]
                if not live:
                    report.stopped = "erasure"
                    break
                rows = repo.list_episodes_needing_reembed(
                    live, model=model, uuids=targets[start:start + PAGE_SIZE], limit=PAGE_SIZE
                )
                pending = list(rows)
                while pending and not report.stopped:
                    room = max_embed_calls - report.embed_calls
                    if room <= 0:
                        report.stopped = "call_budget"
                        break
                    if embed_batch is None:
                        chunk, pending = pending[:1], pending[1:]
                        await embed_one(chunk[0])
                        continue
                    chunk = take_batch(pending, room)
                    pending = pending[len(chunk):]
                    await embed_chunk(chunk)
                if progress is not None:
                    progress(report)
        except LeaseLost:
            # Another owner holds the run now; leave the journal to it.
            report.stopped, report.state = "lease_lost", "LEASE_LOST"
            report.excluded_namespaces = sorted(excluded)
            return report

        # Done only when a recount over every approved target finds nothing left to do.
        report.excluded_namespaces = sorted(excluded)
        try:
            remaining = _remaining(
                repo, namespaces, model, targets,
                beat=lambda: store.heartbeat(approval_sha256, owner_token),
            )
            report.remaining = remaining
            complete = remaining == 0 and not excluded
            store.finish(approval_sha256, owner_token, complete=complete)
        except LeaseLost:
            report.stopped, report.state = report.stopped or "lease_lost", "LEASE_LOST"
            return report
        report.state = "APPLIED" if complete else "INCOMPLETE"
        return report
    except LeaseLost:
        raise
    except BaseException:
        # Anything unexpected (a graph error mid-write, Ctrl-C): release now, then surface it.
        release_on_error(store, approval_sha256, owner_token)
        raise
