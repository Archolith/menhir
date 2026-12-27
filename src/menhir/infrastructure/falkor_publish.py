"""The fenced FalkorDBLite publish as ONE native command (#1483).

FalkorDBLite has no multi-statement transaction, but it makes one query atomic: a runtime error
rolls back every change the query made, and only one write query runs at a time on a graph. So a
fenced publish runs Graphiti's bulk write and Menhir's fence hooks against a ``PublishCapture``
instead of the graph: every statement is recorded on a typed ``falkor_atomic.FalkorCommandPlan``
and nothing is sent until the whole publish is one composed command. That command

* re-checks the claim in a guard (``publish_fence.publish_guard``) and, on a veto, writes nothing
  and returns the reason;
* writes everything else, with Graphiti MENTIONS and saved-fact link counts, the pending-finalize
  count and the commit count as postconditions whose failure rolls the whole command back;
* carries a per-dispatch token guard, so an outcome can be settled after an interrupted dispatch.

This module is the publish adapter: it owns the publish-specific limits and the settling of an
uncertain commit. Claim checks live in ``publish_fence``; the namespace lock that orders the
publish against an erase is taken by the Falkor session in ``falkor``. It imports neither, so it
stays outside their import cycle.

Graphiti's Falkor fact save replaces the stored edge outright, so a publish holding an old copy
would revive a fact another writer ended or deleted (#258). The capture sends Menhir's guarded
form of that save instead (``fact_save_cypher``).

Graphiti never reads the rows of its saves on Falkor, so capturing them needs no fork change.
A statement whose rows a caller does inspect fails closed through ``DeferredRows``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field

from menhir.infrastructure.falkor_atomic import (
    MAX_ATOMIC_WRITE_STEPS,
    CommandLimits,
    CommandOutcome,
    DeferredRows,
    FalkorCommandAborted,
    FalkorCommandPlan,
    FalkorCommandTooLarge,
)
from menhir.infrastructure.own_thread import on_own_thread

logger = logging.getLogger(__name__)

#: Explicit bounds on one publish. FalkorDB buffers a command's pending writes without a quota
#: (FalkorDB#1482) and other writes to the graph wait while it runs, so a publish over these is
#: refused before anything is sent. The live probe on issue 1483 measured 250 entities and 250
#: edges with 1536-dimension vectors at about 15 MB of command text and one second of run time.
MAX_PUBLISH_ENTITY_NODES = 256
MAX_PUBLISH_ENTITY_EDGES = 512
MAX_PUBLISH_COMMAND_BYTES = 32 * 1024 * 1024
PUBLISH_LIMITS = CommandLimits(max_steps=MAX_ATOMIC_WRITE_STEPS, max_bytes=MAX_PUBLISH_COMMAND_BYTES)

#: How long the settle barrier may wait for an in-flight publish before the outcome is unknown.
SETTLE_TIMEOUT_S = 60.0

#: Settles an interrupted dispatch. It is a write, so it never overlaps the publish command; it
#: reads whether the claim links this twin. It can run before a command the server has already
#: received. When the claim is not linked it leaves this dispatch's token on the queue node, and
#: the dispatch guard refuses that command when it runs. Either way the answer cannot change
#: afterwards.
SETTLE_CYPHER = (
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) "
    "WITH q, coalesce(q.resolved_episode_uuid = $episode_uuid, false) AS linked "
    "FOREACH (_ IN CASE WHEN q IS NOT NULL AND NOT linked THEN [1] ELSE [] END | "
    "SET q.publish_abandoned_dispatch = $dispatch_id) "
    "RETURN linked"
)

DISPATCH_GUARD_CYPHER = (
    "OPTIONAL MATCH (q:Episodic {uuid: $q_uuid}) "
    "RETURN CASE WHEN q.publish_abandoned_dispatch = $dispatch_id "
    "THEN 'dispatch_abandoned' ELSE null END AS veto"
)

#: A committed publish removes any token an earlier interrupted dispatch left, so a linked queue
#: node carries no settle state (replay reads queue-node properties).
CLEAR_DISPATCH_TOKEN_CYPHER = (
    "MATCH (q:Episodic {uuid: $q_uuid}) WHERE q.publish_abandoned_dispatch IS NOT NULL "
    "REMOVE q.publish_abandoned_dispatch"
)

#: Graphiti's Falkor fact save plus the two rules its Neo4j save has: a stored expiry is never
#: undone (the earliest ``expired_at`` and the earliest non-null ``invalid_at`` win once the stored
#: edge is expired), and an edge loaded from the store is not recreated when no copy of its uuid is
#: left. No lock is needed: only one write command runs at a time. Instants are stored as UTC ISO
#: text, so ``<`` orders them. A skipped edge still returns its row, because the link count checks
#: endpoints and a deleted fact is not a failed publish.
_FACT_SAVE_CYPHER = """
UNWIND $entity_edges AS edge
MATCH (source:Entity {uuid: edge.source_node_uuid})
MATCH (target:Entity {uuid: edge.target_node_uuid})
CALL {
    WITH edge
    OPTIONAL MATCH (a)-[s:RELATES_TO {uuid: edge.uuid}]->(b)
    WITH s, s.expired_at IS NOT NULL AND a.uuid = edge.source_node_uuid
        AND b.uuid = edge.target_node_uuid AS ended
    RETURN count(s) AS copies,
        min(CASE WHEN ended THEN s.expired_at ELSE null END) AS stored_expired_at,
        min(CASE WHEN ended THEN s.invalid_at ELSE null END) AS stored_invalid_at
}
FOREACH (_ IN CASE WHEN __SAVE_WHEN__ THEN [1] ELSE [] END |
    MERGE (source)-[r:RELATES_TO {uuid: edge.uuid}]->(target)
    SET r = edge
    SET r.fact_embedding = vecf32(edge.fact_embedding)
    SET r.expired_at = CASE
            WHEN stored_expired_at IS NULL THEN edge.expired_at
            WHEN edge.expired_at IS NULL OR stored_expired_at < edge.expired_at
            THEN stored_expired_at ELSE edge.expired_at END,
        r.invalid_at = CASE
            WHEN stored_invalid_at IS NULL THEN edge.invalid_at
            WHEN edge.invalid_at IS NULL OR stored_invalid_at < edge.invalid_at
            THEN stored_invalid_at ELSE edge.invalid_at END
)
RETURN edge.uuid AS uuid
"""


def fact_save_cypher(*, loaded: bool) -> str:
    """The guarded fact save; ``loaded`` rows are skipped when their edge was deleted."""
    return _FACT_SAVE_CYPHER.replace("__SAVE_WHEN__", "copies > 0" if loaded else "true")


#: The only captured statements that may hold a `CALL { }` block.
_GUARDED_FACT_SAVES = frozenset(fact_save_cypher(loaded=loaded) for loaded in (False, True))


def _is_graphiti_fact_save(query: str) -> bool:
    from graphiti_core.driver.driver import GraphProvider
    from graphiti_core.models.edges.edge_db_queries import get_entity_edge_save_bulk_query

    return query == get_entity_edge_save_bulk_query(GraphProvider.FALKORDB)


def loaded_edge_uuids(values: Iterable[object]) -> frozenset[str]:
    """Uuids of the edges Graphiti read from the store, among a bulk write's arguments.

    The rows Graphiti sends no longer say which edges those are. A uuid counts as loaded when any
    copy of it was.
    """
    return frozenset(
        str(getattr(item, "uuid"))
        for value in values
        if isinstance(value, (list, tuple))
        for item in value
        if getattr(item, "_loaded_from_store", False) is True
    )


#: The words ``enrichment_failures`` grades as an unknown remote outcome (parked for review).
OUTCOME_UNKNOWN_TEXT = "remote completion status unknown"

SETTLED_COMMITTED = "committed"
SETTLED_NOT_COMMITTED = "not_committed"
SETTLED_UNKNOWN = "unknown"


class FalkorPublishTooLarge(FalkorCommandTooLarge):
    """A publish over an explicit size limit; nothing was sent.

    Deterministic: a retry re-extracts the same episode to the same size, so its text carries no
    retryable words and the failure classifier parks it for review.
    """

    def __init__(self, what: str) -> None:
        super().__init__(f"falkor publish exceeds its size limit: {what}")
        self.what = what


class FalkorPublishOutcomeUnknown(RuntimeError):
    """The dispatch was interrupted and its outcome could not be settled.

    The command may still commit, so the episode must not be treated as unpublished and retried.
    """

    def __init__(self) -> None:
        super().__init__(
            "falkor publish interrupted and its settle barrier failed; " + OUTCOME_UNKNOWN_TEXT
        )


class FalkorPublishNotComposed(RuntimeError):
    """A fenced Falkor publish hook ran outside the one-command publish."""


class _CapturedResult:
    """Graphiti awaits ``tx.run`` and ignores the result; reading it is a hard error."""

    def data(self) -> DeferredRows:
        return DeferredRows()


def _merged_entity_saves(
    statements: Sequence[tuple[str, dict[str, object]]],
) -> list[tuple[str, dict[str, object]]]:
    """Fold Graphiti's per-node entity saves into one save per label expression.

    Graphiti's Falkor entity save is one ``UNWIND $nodes`` statement per node, differing only in
    the label expression. Saves of distinct uuids are independent, so one statement per distinct
    text over all its nodes writes the same graph in fewer steps. A uuid saved more than once
    keeps its order: its later saves go into later waves, each folded the same way. Anything
    that is not this shape is kept as sent.
    """
    waves: list[dict[str, list[object]]] = []
    seen: dict[object, int] = {}
    for query, params in statements:
        nodes = params.get("nodes")
        if set(params) != {"nodes"} or not isinstance(nodes, list) or len(nodes) != 1:
            return list(statements)
        node = nodes[0]
        if not isinstance(node, dict) or not node.get("uuid"):
            return list(statements)
        wave = seen.get(node["uuid"], -1) + 1
        seen[node["uuid"]] = wave
        if wave == len(waves):
            waves.append({})
        waves[wave].setdefault(query, []).append(node)
    return [(query, {"nodes": nodes}) for wave in waves for query, nodes in wave.items()]


def _link_rows(params: dict[str, object], key: str) -> list[object] | None:
    """The rows of one Graphiti link save statement, or None for another statement."""
    if set(params) != {key}:
        return None
    rows = params[key]
    return rows if isinstance(rows, list) else None


def _link_endpoints_saved(row: object, saved_uuids: set[str]) -> bool:
    """Whether both endpoints of a saved-fact row are entity nodes saved in this command."""
    if not isinstance(row, dict):
        return False
    source = row.get("source_node_uuid")
    target = row.get("target_node_uuid")
    return (
        isinstance(source, str)
        and isinstance(target, str)
        and source in saved_uuids
        and target in saved_uuids
    )


@dataclass
class PublishCapture:
    """The transaction Graphiti and the publish fence see during a fenced Falkor publish.

    ``run`` records statements; the fence adds its guard and typed steps to ``plan``. The
    ``_falkor_repo`` attribute is what ``publish_fence`` and the dialect checks look for.
    """

    _falkor_repo: object
    clean: Callable[[dict[str, object]], dict[str, object]]
    plan: FalkorCommandPlan = field(default_factory=lambda: FalkorCommandPlan(PUBLISH_LIMITS))
    entity_nodes: int = 0
    entity_edges: int = 0
    fenced: bool = False
    #: Facts Graphiti read from the store: a deleted one is not saved again.
    loaded_edges: frozenset[str] = frozenset()
    callbacks: list[Callable[[CommandOutcome | None], None]] = field(default_factory=list)
    _captured: int = 0
    _saved_entity_uuids: set[str] = field(default_factory=set)

    async def run(self, query: str | list[tuple[str, dict[str, object]]], **params: object) -> _CapturedResult:
        statements = _merged_entity_saves(list(query)) if isinstance(query, list) else [(query, params)]
        for _cypher, statement_params in statements:
            self._remember_entity_uuids(statement_params)
        for cypher, statement_params in statements:
            self._capture_statement(str(cypher), statement_params)
        return _CapturedResult()

    def _remember_entity_uuids(self, params: dict[str, object]) -> None:
        nodes = params.get("nodes")
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if isinstance(node, dict) and isinstance(node.get("uuid"), str):
                self._saved_entity_uuids.add(node["uuid"])

    def _capture_statement(self, query: str, params: dict[str, object]) -> None:
        episodic = _link_rows(params, "episodic_edges")
        if episodic is not None:
            self._capture_link_steps(query, "episodic_edges", episodic, [])
            return
        entity = _link_rows(params, "entity_edges")
        if entity is not None:
            self._capture_fact_saves(query, entity)
            return
        self.capture(query, params)

    def _capture_fact_saves(self, query: str, rows: list[object]) -> None:
        batches = [(query, rows)]
        if rows and _is_graphiti_fact_save(query):
            loaded = [row for row in rows if self._is_loaded(row)]
            new = [row for row in rows if not self._is_loaded(row)]
            batches = [
                (fact_save_cypher(loaded=stored), batch)
                for stored, batch in ((False, new), (True, loaded))
                if batch
            ]
        for save, batch in batches:
            checked = [row for row in batch if _link_endpoints_saved(row, self._saved_entity_uuids)]
            rest = [
                row for row in batch if not _link_endpoints_saved(row, self._saved_entity_uuids)
            ]
            self._capture_link_steps(save, "entity_edges", checked, rest)

    def _is_loaded(self, row: object) -> bool:
        return isinstance(row, dict) and row.get("uuid") in self.loaded_edges

    def _capture_link_steps(
        self, query: str, key: str, checked: list[object], unchecked: list[object]
    ) -> None:
        if not checked and not unchecked:
            self.capture(query, {key: []})
            return
        if checked:
            self.capture(
                query,
                {key: checked},
                at_least=len(checked),
                failure="links_not_written",
                retryable=True,
            )
        if unchecked:
            self.capture(query, {key: unchecked})

    def capture(
        self,
        query: str,
        params: dict[str, object] | None = None,
        *,
        at_least: int | None = None,
        failure: str | None = None,
        retryable: bool = False,
    ) -> None:
        """Record one blind write; its rows are never available to the caller."""
        try:
            self.plan.write(
                query,
                self.clean(dict(params or {})),
                label=f"captured_{self._captured}",
                at_least=at_least,
                failure=failure,
                retryable=retryable,
                subqueries=query in _GUARDED_FACT_SAVES,
            )
        except FalkorPublishTooLarge:
            raise
        except FalkorCommandTooLarge as exc:
            raise FalkorPublishTooLarge("too many statements") from exc
        self._captured += 1

    def note_size(self, *, entity_nodes: int, entity_edges: int) -> None:
        self.entity_nodes = max(self.entity_nodes, int(entity_nodes))
        self.entity_edges = max(self.entity_edges, int(entity_edges))

    def on_commit(self, callback: Callable[[CommandOutcome | None], None]) -> None:
        """Run ``callback`` after the command commits; ``None`` when the commit was settled
        after an interrupted dispatch and the result columns were never read."""
        self.callbacks.append(callback)

    def check_limits(self) -> None:
        if self.entity_nodes > MAX_PUBLISH_ENTITY_NODES:
            logger.warning("Falkor publish refused: %d entity nodes > %d", self.entity_nodes, MAX_PUBLISH_ENTITY_NODES)
            raise FalkorPublishTooLarge("too many entity nodes")
        if self.entity_edges > MAX_PUBLISH_ENTITY_EDGES:
            logger.warning("Falkor publish refused: %d entity edges > %d", self.entity_edges, MAX_PUBLISH_ENTITY_EDGES)
            raise FalkorPublishTooLarge("too many entity edges")


def publish_capture_of(tx: object) -> PublishCapture | None:
    """The capture ``tx`` is, when a fenced Falkor publish is being composed."""
    return tx if isinstance(tx, PublishCapture) else None


@dataclass(frozen=True)
class PublishDispatch:
    """What the session supplies to send and settle one composed publish."""

    q_uuid: str
    episode_uuid: str
    dispatch_id: str
    send: Callable[[str, dict[str, object]], Awaitable[list[dict[str, object]]]]
    settle: Callable[[str, dict[str, object]], list[dict[str, object]]]
    veto: Callable[[str], Exception]


def _compose(capture: PublishCapture, dispatch: PublishDispatch) -> tuple[str, dict[str, object]]:
    if not capture.fenced:
        raise FalkorPublishNotComposed("the publish fence did not add its guard to the command")
    capture.check_limits()
    capture.plan.guard(
        DISPATCH_GUARD_CYPHER, {"q_uuid": dispatch.q_uuid, "dispatch_id": dispatch.dispatch_id}
    )
    try:
        capture.plan.write(CLEAR_DISPATCH_TOKEN_CYPHER, {"q_uuid": dispatch.q_uuid}, label="clear_dispatch_token")
        return capture.plan.compose()
    except FalkorPublishTooLarge:
        raise
    except FalkorCommandTooLarge as exc:
        raise FalkorPublishTooLarge("the composed command is too large") from exc


async def settle_outcome(dispatch: PublishDispatch) -> str:
    """Settle an interrupted dispatch: committed, not committed, or unknown."""
    params: dict[str, object] = {
        "q_uuid": dispatch.q_uuid,
        "episode_uuid": dispatch.episode_uuid,
        "dispatch_id": dispatch.dispatch_id,
    }
    try:
        # Its own thread: the publish still holds the namespace fence lock, and the writers
        # waiting for that lock can fill the default pool.
        settling = on_own_thread("menhir-publish-settle", dispatch.settle, SETTLE_CYPHER, params)
        rows = await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(settling)),
            timeout=SETTLE_TIMEOUT_S,
        )
    except Exception:
        logger.exception("Falkor publish settle barrier failed q_uuid=%s", dispatch.q_uuid)
        return SETTLED_UNKNOWN
    if len(rows) != 1:
        return SETTLED_UNKNOWN
    return SETTLED_COMMITTED if rows[0].get("linked") is True else SETTLED_NOT_COMMITTED


def _finish(capture: PublishCapture, outcome: CommandOutcome | None) -> None:
    for callback in capture.callbacks:
        callback(outcome)


def _settled_error(exc: BaseException, settled: str) -> BaseException | None:
    """What to raise after an interrupted dispatch; None when the publish committed."""
    if not isinstance(exc, Exception):
        return exc  # a cancellation (or exit) is the caller's, whatever the outcome
    if settled == SETTLED_COMMITTED:
        return None
    if settled == SETTLED_NOT_COMMITTED:
        return exc
    return FalkorPublishOutcomeUnknown()


async def dispatch_publish(capture: PublishCapture, dispatch: PublishDispatch) -> CommandOutcome | None:
    """Send the composed publish once and map its reply.

    A guard veto raises ``dispatch.veto(reason)`` with nothing written. A failed postcondition is
    rolled back by the server: one failed name raises ``dispatch.veto(failure)``, several raise
    the aborted error. Any other server error also left nothing behind and is raised as it is. An
    interrupted dispatch (cancellation, a broken connection) is settled first: a commit returns, a
    settled non-commit raises the original error, and a failed settle raises
    ``FalkorPublishOutcomeUnknown`` (a cancellation is always re-raised, after it is settled). A
    cancellation that arrives during the settle wait is the caller's: the outcome is recorded as
    unknown, no commit callbacks run, and the cancellation is re-raised.
    """
    query, params = _compose(capture, dispatch)
    try:
        rows = await dispatch.send(query, params)
    except Exception as exc:
        if type(exc).__name__ == "ResponseError":
            aborted = capture.plan.abort_for(exc)
            if aborted is None:
                raise  # the server refused the command: a single query leaves nothing behind
            logger.warning(
                "Falkor publish command aborted q_uuid=%s reason=%s",
                dispatch.q_uuid, ", ".join(sorted(aborted.failures)),
            )
            raise _abort_error(dispatch, aborted) from exc
        await _raise_settled(capture, dispatch, exc)
        return None
    except BaseException as exc:
        await _raise_settled(capture, dispatch, exc)
        return None
    outcome = capture.plan.interpret(rows)
    if outcome.veto is not None:
        raise dispatch.veto(outcome.veto)
    _finish(capture, outcome)
    return outcome


def _abort_error(dispatch: PublishDispatch, aborted: FalkorCommandAborted) -> Exception:
    if len(aborted.failures) == 1:
        [failure] = aborted.failures
        return dispatch.veto(failure)
    return aborted


async def _raise_settled(capture: PublishCapture, dispatch: PublishDispatch, exc: BaseException) -> None:
    try:
        settled = await settle_outcome(dispatch)
    except asyncio.CancelledError as cancelled:
        # The caller cancelled the settle wait: record the unknown outcome and run no callbacks.
        _record_settled(dispatch, exc, SETTLED_UNKNOWN)
        raise cancelled from exc
    _record_settled(dispatch, exc, settled)
    if settled == SETTLED_COMMITTED:
        _finish(capture, None)  # committed, even when the caller's cancel is re-raised below
    error = _settled_error(exc, settled)
    if error is None:
        return
    if error is exc:
        raise exc
    raise error from exc


def _record_settled(dispatch: PublishDispatch, exc: BaseException, settled: str) -> None:
    logger.warning(
        "Falkor publish dispatch interrupted q_uuid=%s twin=%s error=%s settled=%s",
        dispatch.q_uuid, dispatch.episode_uuid, type(exc).__name__, settled,
    )
    try:
        from menhir.infrastructure.telemetry import record_lifecycle_event

        record_lifecycle_event(
            component="falkor_publish",
            event="publish_dispatch_interrupted",
            state=settled,
            episode_uuid=dispatch.q_uuid,
            details={"twin_uuid": dispatch.episode_uuid, "error": type(exc).__name__},
        )
    except Exception:  # telemetry is advisory
        logger.debug("falkor publish settle telemetry failed", exc_info=True)
