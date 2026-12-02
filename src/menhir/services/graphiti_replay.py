"""Replay one captured Graphiti episode into an empty target and classify the result (#469 4b).

The source store is only read (the sidecar through a ``mode=ro`` connection). The target runs the
real worker job with a ``ReplayContext`` bound, so every model and embedding answer is served from
the retained observation and nothing can reach a provider.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from menhir.domain.graphiti_observation import OBSERVATION_SCHEMA_ID, GraphitiObservation
from menhir.domain.graphiti_replay_receipt import (
    BlockedOutcome,
    GraphitiReplayContract,
    GraphitiReplayReceipt,
    PreExecutionState,
    ReplayBlocked,
    ReplaySource,
    ReusableOutcome,
    authorize_migration,
    authorize_observation,
    receipt_from_twin,
)
from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_receipt_fields import (
    MENHIR_VERSION,
    _prompt_bundle_sha256,
    _stage_contract_version,
    _version,
    effective_inputs_sha256,
    identifier,
    source_revision_sha256,
)
from menhir.infrastructure.graphiti_replay_serving import (
    MODE_MIGRATE,
    MigrationBudget,
    ReplayContext,
    ReplayDiverged,
    ReplayMiss,
    bound_replay_context,
)

UNCHANGED = "unchanged"
DIFFERS = "differs"
UNAVAILABLE = "unavailable"
MISS = "miss"
NOT_REACHED = "not_reached"

_ADAPTERS = {OBSERVATION_SCHEMA_ID: TypeAdapter(GraphitiObservation)}

#: ReplayBlocked message prefixes -> a ``differs`` reason.
_DIFFERS = (
    ("source identity", "source"),
    ("Graphiti, model, or prompt contract", "contract"),
    ("effective inputs", "inputs"),
    ("causal prefix", "causal_prefix"),
)


#: Migration outcomes: nothing paid, some answers paid, every answer paid; or the run stopped
#: (spend cap, a paid call that failed after retries). ``differs``/``unavailable``/``miss`` stop too.
REUSED = "reused"
PARTIAL = "partial"
PAID = "paid"
STOPPED = "stopped"
MIGRATED = frozenset({REUSED, PARTIAL, PAID})


@dataclass
class ReplayResult:
    outcome: str
    reason: str | None = None
    misses: int = 0
    network_calls: int = 0
    #: Migrate only: what the episode was charged and whether the namespace is still
    #: source-identical after it.
    paid_usd: float = 0.0
    source_identical: bool | None = None

    @property
    def clean(self) -> bool:
        return self.outcome == UNCHANGED and self.misses == 0 and self.network_calls == 0


@dataclass
class SourceEpisode:
    """What the replay reads from the source: the queue node and the twin's receipt row."""

    namespace: str
    queue_uuid: str
    twin_uuid: str
    queue: Mapping[str, Any]  # create_pending_episode fields plus ``reference_time``
    twin_row: Mapping[str, Any]  # ingest_graphiti_* props plus ``namespace`` and ``episode_id``
    store_id: str = ""
    seq: int | None = None
    turn_evidence: tuple[Mapping[str, Any], ...] = ()  # the queue node's ADMITTED_ON turns
    evidence_access: str = "allowed"
    #: Re-read at every authorization (before and after the artifact read); wins over the field.
    access: Callable[[], str] | None = None


@dataclass
class MigrationSetup:
    """What a migrate-mode ``prepare`` needs beyond a replay's inputs (#469 version migration)."""

    budget: MigrationBudget
    #: ``config.result_settings.result_settings_sha256`` of the running configuration.
    settings_sha256: str
    #: The embedder's model and dimensions; a held vector of another model is refused (M8).
    embedding_model: str
    embedding_dimensions: int | None
    #: ``configured_model_identities``: a source model outside it means the chat model changed.
    model_identities: frozenset[str] = frozenset()
    #: The namespace's state before this episode (the runner carries it between episodes).
    source_identical: bool = True
    #: ``(namespace, queue_uuid) -> paid-answer sink``. Without one a migration refuses to pay.
    paid_sink: Callable[[str, str], Callable[[str, int, Any, float], None]] | None = None
    #: ``(namespace, queue_uuid) -> answers an earlier attempt of this run paid for``.
    paid_answers: Callable[[str, str], list[tuple[str, int, Any]]] | None = None
    #: ``(namespace, queue_uuid) -> spend journal sink`` (every charge, crash-safe).
    spend_sink: Callable[[str, str], Callable[[str, float], None]] | None = None
    #: Called with the reason the moment the namespace leaves the source-identical state, so a
    #: crash before the episode ends cannot let a resume serve stale rankings.
    on_leave: Callable[[str], None] | None = None


@dataclass
class _Prepared:
    receipt: GraphitiReplayReceipt
    context: ReplayContext
    observation_sha256: str
    attempts: int = 0
    notes: list[str] = field(default_factory=list)
    #: Migrate: the contract fields that differ from the source's (empty: same code).
    changed: tuple[str, ...] = ()


class ReplayRefused(RuntimeError):
    """A dry run or apply the replay will not do."""


@dataclass(frozen=True)
class PlanEntry:
    namespace: str
    queue_uuid: str
    twin_uuid: str
    seq: int
    observation_sha256: str | None


def source_access_probe(source_graph: Any, queue_uuid: str, twin_uuid: str) -> Callable[[], str]:
    """Live check of one source episode: ``erased`` once its twin or queue node is erased."""

    def probe() -> str:
        rows = source_graph.execute(
            "OPTIONAL MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
            "RETURN q.erased_at AS qe, q.processing_substage AS qs, t.erased_at AS te, "
            "t.processing_substage AS ts, t.ingest_graphiti_publish_seq AS seq, t.uuid AS tu",
            params={"q": queue_uuid, "t": twin_uuid},
        )
        row = dict(rows[0]) if rows else {}
        if row.get("tu") is None or row.get("seq") is None:
            return "erased"
        if row.get("qe") or row.get("te") or "deleted_by_user" in (row.get("qs"), row.get("ts")):
            return "erased"
        return "allowed"

    return probe


def check_gaps(seqs: list[int], explained: set[int]) -> list[int]:
    """Seqs missing between the first and last captured one that nothing explains.

    The range below the first captured seq is the pre-capture range and is never a gap.
    """
    if not seqs:
        return []
    have = set(seqs)
    return [s for s in range(min(have), max(have) + 1) if s not in have and s not in explained]


def approval_sha(
    *, store_id: str, scope: list[str], entries: list[PlanEntry], build: Mapping[str, str],
    target_id: str,
) -> str:
    """The SHA the dry run prints and the apply must be given: it covers everything replayed."""
    import hashlib
    import json

    body = {
        "store_id": store_id,
        "scope": sorted(scope),
        "episodes": [
            [e.namespace, e.queue_uuid, e.twin_uuid, e.seq, e.observation_sha256] for e in entries
        ],
        "build": dict(sorted(build.items())),
        "target_id": target_id,
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def current_build() -> dict[str, str]:
    """The build and capture-profile tuple a replay runs under."""
    return {
        "graphiti_build": identifier(_version("archolith-graphiti-core")),
        "stage_contract_version": _stage_contract_version(),
        "effective_inputs_sha256": effective_inputs_sha256(),
        "prompt_bundle_sha256": _prompt_bundle_sha256(),
    }


def refuse_reference_source(twin_rows: list[Mapping[str, Any]]) -> None:
    """A replay target's receipts are references; replaying from one is refused."""
    for row in twin_rows:
        if row.get("ingest_graphiti_replayed_from"):
            raise ReplayRefused(
                "the source is itself a replay target (its receipts are references to "
                f"twin {row['ingest_graphiti_replayed_from']}); replay from the original source"
            )


def configured_model_identities(settings: Any) -> set[str]:
    """Receipt identities of every chat model this configuration can call during an ingest."""
    from menhir.infrastructure.providers import ProviderConfig

    chat = ProviderConfig.for_graphiti_llm(settings).chat_model
    models = {chat, ProviderConfig.for_graphiti_reranker(settings).chat_model}
    if getattr(settings, "anchored_time_resolver_enabled", False):
        resolver = getattr(settings, "anchored_time_resolver_model", "") or chat
        models |= {resolver, getattr(settings, "anchored_time_attach_model", "") or resolver}
    return {identifier(m) for m in models if m}


def refuse_model_mismatch(twin_rows: list[Mapping[str, Any]], configured: set[str]) -> None:
    """Refuse before any work when the source called a model this configuration would not.

    The model, provider and base URL are inside every request digest, so a replay with another
    provider's environment would only fail later on its first miss. Base URL is not on the
    receipt; a different endpoint for the same model still stops at that first miss.
    """
    held: set[str] = set()
    for row in twin_rows:
        held |= {str(m) for m in (row.get("ingest_graphiti_model_identities") or [])}
    held.discard("no_model_calls")
    missing = sorted(held - configured)
    if missing:
        raise ReplayRefused(
            f"the source episodes called model(s) {missing}, which this configuration does not "
            f"use (it calls {sorted(configured)}); run the replay with the build's provider "
            "and model environment"
        )


async def apply_replay(
    entries: list[PlanEntry],
    *,
    run_episode: Callable[[PlanEntry], Any],
    target_has_twin: Callable[[str], bool],
    record: Callable[[PlanEntry, str, str | None], None],
    heartbeat: Callable[[], None],
    semantic_digest_matches: Callable[[str], bool],
    migrate: bool = False,
) -> dict[str, Any]:
    """Run ``entries`` (already in publish_seq order per namespace).

    A namespace stops at its first non-``unchanged`` episode; later ones are ``not_reached``. An
    episode whose twin is already committed in the target is skipped (resume). ``APPLIED`` only
    when every episode is unchanged with 0 misses and 0 network calls and each namespace's
    semantic digest equals the source's.

    ``migrate``: an episode is clean when it migrated (``reused``, ``partial`` or ``paid``) with
    no miss. ``APPLIED`` when every episode migrated; the semantic digest comparison is reported,
    not required (a changed build may change the output).
    """

    def ok(result: ReplayResult) -> bool:
        if migrate:
            return result.outcome in MIGRATED and result.misses == 0
        return result.clean

    stopped: set[str] = set()
    tally: dict[str, int] = {}
    misses = network = 0
    for entry in entries:
        if entry.namespace in stopped:
            record(entry, NOT_REACHED, None)
            tally[NOT_REACHED] = tally.get(NOT_REACHED, 0) + 1
            continue
        if target_has_twin(entry.twin_uuid):
            tally[UNCHANGED] = tally.get(UNCHANGED, 0) + 1
            continue
        heartbeat()
        result = await run_episode(entry)
        misses += result.misses
        network += result.network_calls
        record(entry, result.outcome, result.reason)
        tally[result.outcome] = tally.get(result.outcome, 0) + 1
        if not ok(result):
            stopped.add(entry.namespace)
    namespaces = sorted({e.namespace for e in entries})
    if migrate:
        clean = all(k in MIGRATED or k == UNCHANGED for k in tally) and misses == 0
        digests = all(semantic_digest_matches(ns) for ns in namespaces)
        return {
            "state": "APPLIED" if clean else "INCOMPLETE",
            "outcomes": tally,
            "misses": misses,
            "semantic_digest_equal": bool(digests),
        }
    clean = all(k == UNCHANGED for k in tally) and misses == 0 and network == 0
    digests = clean and all(semantic_digest_matches(ns) for ns in namespaces)
    return {
        "state": "APPLIED" if digests else "INCOMPLETE",
        "outcomes": tally,
        "misses": misses,
        "network_calls": network,
        "semantic_digest_equal": bool(digests),
    }


def classify_blocked(message: str) -> tuple[str, str]:
    """Map a ``ReplayBlocked`` message to (outcome, reason)."""
    for prefix, reason in _DIFFERS:
        if message.startswith(prefix):
            return DIFFERS, reason
    return UNAVAILABLE, message[:120]


def _diverged_reason(exc: ReplayDiverged) -> str:
    """``outcome: reason`` for a divergence, so a journal row says which check failed."""
    return f"{exc.outcome}: {exc.reason}"[:120]


def _current_contract(receipt: GraphitiReplayReceipt) -> GraphitiReplayContract:
    old = receipt.contract
    return GraphitiReplayContract(
        stage_contract_version=_stage_contract_version(),
        graphiti_build=identifier(_version("archolith-graphiti-core")),
        model_identities=old.model_identities,  # known only after a run; the digest covers them
        model_contract_sha256=old.model_contract_sha256,
        prompt_bundle_sha256=_prompt_bundle_sha256(),
    )


def _migration_changes(
    source: SourceEpisode,
    receipt: GraphitiReplayReceipt,
    observation: GraphitiObservation,
    setup: MigrationSetup,
) -> list[str]:
    """The migrate gate rows that need the twin row or the observation.

    Refuses (``ReplayBlocked``) on another request digest version (the match keys cannot be
    compared: rebuild the snapshot) and on a held vector of another embedding model or
    dimensions (M8). Returns the pay-not-refuse differences: Menhir build, a source chat model
    this configuration does not call, and the settings fingerprint (an empty one is unknown and
    does not count as a change).
    """
    from menhir.infrastructure.graphiti_request_log import GRAPHITI_REQUEST_DIGEST_VERSION

    held_version = source.twin_row.get("ingest_graphiti_request_digest_version")
    if str(held_version) != GRAPHITI_REQUEST_DIGEST_VERSION:
        raise ReplayBlocked(
            f"request digest version changed ({held_version} -> {GRAPHITI_REQUEST_DIGEST_VERSION});"
            " rebuild the snapshot"
        )
    refuse_embedding_change(observation, setup.embedding_model, setup.embedding_dimensions)
    changed: list[str] = []
    # The contract's model fields cannot show a change: ``_current_contract`` copies them, since
    # the models are known only after a run. The configured set stands in for them here.
    if receipt.menhir_build != identifier(MENHIR_VERSION):
        changed.append("menhir_build")
    held_models = set(receipt.contract.model_identities) - {"no_model_calls"}
    if setup.model_identities and held_models - set(setup.model_identities):
        changed.append("chat_model")
    if observation.settings_sha256 and observation.settings_sha256 != setup.settings_sha256:
        changed.append("settings_sha256")
    return changed


def refuse_embedding_change(
    observation: GraphitiObservation, model: str, dimensions: int | None
) -> None:
    """M8: a held vector of another embedding model or dimensions refuses the migration."""
    for ref in observation.vectors:
        dims_differ = dimensions and int(ref.dimensions) != int(dimensions)
        if ref.model != model or dims_differ:
            raise ReplayBlocked(
                f"embedding model changed ({ref.model}/{ref.dimensions} -> "
                f"{model}/{dimensions}); a migration does not re-embed"
            )


def prepare(
    source: SourceEpisode,
    source_sidecar: Path | str,
    *,
    mode: str = "verify",
    migration: MigrationSetup | None = None,
) -> _Prepared:
    """Authorize the observation (twice around the read) and build the ReplayContext.

    ``migrate`` takes the migrate gate (``authorize_migration`` plus ``_migration_changes``) and
    needs a ``MigrationSetup``. Raises ``ReplayBlocked`` for anything that makes the observation
    unusable.
    """
    if (mode == MODE_MIGRATE) != (migration is not None):
        raise ValueError("migrate mode needs a MigrationSetup, and only migrate mode takes one")
    receipt = receipt_from_twin(source.twin_row)
    result = receipt.result
    if isinstance(result, BlockedOutcome):
        raise ReplayBlocked(result.reason or f"receipt outcome is {result.outcome}")
    assert isinstance(result, ReusableOutcome)
    vectors: dict[str, bytes] = {}

    def read_pre() -> PreExecutionState:
        return PreExecutionState(
            source=ReplaySource(
                namespace=source.namespace,
                episode_id=source.queue_uuid,
                source_revision_sha256=source_revision_sha256(source.queue),
                causal_scope=source.namespace,
                causal_position=receipt.source.causal_position,
            ),
            contract=_current_contract(receipt),
            effective_inputs_sha256=effective_inputs_sha256(),
            causal_prefix_sha256=result.dependencies.causal_prefix_sha256,
            observation_schema_id=OBSERVATION_SCHEMA_ID,
            evidence_access=(source.access() if source.access else source.evidence_access),  # type: ignore[arg-type]
        )

    def read_artifact(_src: ReplaySource, ref: Any) -> bytes | None:
        got = observation_store.read_readonly(
            source.namespace, source.twin_uuid, ref.sha256, db_path=source_sidecar
        )
        if got is None:
            return None
        vectors.update(got[1])
        return got[0]

    changed: list[str] = []
    if migration is not None:
        observation, contract_changes = authorize_migration(
            receipt, read_pre, read_artifact, _ADAPTERS
        )
        changed = [*contract_changes, *_migration_changes(source, receipt, observation, migration)]
    else:
        observation = authorize_observation(receipt, read_pre, read_artifact, _ADAPTERS)
    context = ReplayContext.from_observation(observation, vectors, mode=mode)
    context.receipt = receipt
    if migration is not None:
        key = (source.namespace, source.queue_uuid)
        context.budget = migration.budget
        context.code_changed = bool(changed)
        context.source_identical = migration.source_identical
        if migration.paid_answers is not None:
            context.add_paid_answers(migration.paid_answers(*key))
        if migration.paid_sink is not None:
            context.paid_sink = migration.paid_sink(*key)
        if migration.spend_sink is not None:
            context.spend_sink = migration.spend_sink(*key)
        context.on_leave = migration.on_leave
    context.reference = {
        "store_id": identifier(source.store_id or "unknown"),
        "observation_sha256": result.observation.sha256,
        "replayed_from": source.twin_uuid,
    }
    return _Prepared(
        receipt, context, result.observation.sha256, len(observation.chat_attempts),
        changed=tuple(changed),
    )


#: Queue-node fields beyond ``create_pending_episode``'s: the source vector and its receipt, the
#: projection lineage, and ``queued_at`` (the source revision falls back to it).
_CARRIED = (
    "queued_at", "is_evidence_projection", "evidence_projection_of", "extraction_mode",
    "content_embedding", "content_embedding_at", "content_embedding_model", "ingest_source_capture_version",
    "ingest_embedding_input_version", "ingest_embedding_input_sha256", "ingest_embedding_input_at",
)


def seed_target(target_graph: Any, source: SourceEpisode) -> None:
    """Copy the queue node into the (empty) target as PENDING."""
    q = dict(source.queue)
    # A crashed run can leave this queue node behind (its publish is atomic, so no twin): redo it.
    target_graph.neo4j.execute(
        "MATCH (n:Episodic {uuid: $u}) WHERE n.resolved_episode_uuid IS NULL DETACH DELETE n",
        params={"u": source.queue_uuid},
    )
    target_graph.create_pending_episode(
        episode_uuid=source.queue_uuid,
        name=q.get("name") or "",
        content=q.get("content") or "",
        session_id=q.get("session_id") or "",
        user_id=q.get("user_id") or "",
        source=q.get("source") or "",
        source_confidence=float(q.get("source_confidence") or 0.0),
        diff=q.get("diff"),
        user_flagged=bool(q.get("user_flagged")),
        bootstrap_scope=q.get("bootstrap_scope"),
        namespace=source.namespace,
        reference_time=q.get("reference_time"),
        turn_role=q.get("turn_role"),
    )
    carried = {k: q[k] for k in _CARRIED if q.get(k) is not None}
    if carried:
        target_graph.neo4j.execute(
            "MATCH (n:Episodic {uuid: $u}) SET n += $props",
            params={"u": source.queue_uuid, "props": carried},
        )
    for turn in source.turn_evidence:
        target_graph.neo4j.execute(
            "MATCH (n:Episodic {uuid: $u}) MERGE (t:TurnEvidence {turn_id: $turn_id}) "
            "SET t += $props MERGE (n)-[:ADMITTED_ON]->(t)",
            params={"u": source.queue_uuid, "turn_id": turn["turn_id"], "props": dict(turn)},
        )


def carry_verbatim(source_graph: Any, target_graph: Any, namespace: str) -> int:
    """Copy ``namespace``'s verbatim-skipped queue nodes and their turns from source to target.

    A verbatim-skipped node never reaches Graphiti, so migration does not replay it, but recall
    serves it as a source memory. It costs nothing to carry: its content embedding stays valid
    because migrate refuses an embedding change. A node is copied only once the projection it
    was skipped for is READY in the target, so a stopped namespace carries only the nodes of
    the episodes it migrated, and a resume carries the rest. Idempotent (MERGE by uuid and by
    ``turn_id``). Also copies the namespace's turns that no episode admitted (store-only context
    turns), which are evidence only. Returns the number of nodes copied or refreshed.
    """
    from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher

    loose = [
        r["turn"]
        for r in source_graph.execute(
            "MATCH (t:TurnEvidence {namespace: $ns}) WHERE NOT (t)<-[:ADMITTED_ON]-() "
            "AND t.turn_id IS NOT NULL RETURN properties(t) AS turn",
            params={"ns": namespace},
        ) or []
    ]
    if loose:
        target_graph.execute(
            "UNWIND $turns AS turn MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn",
            params={"turns": loose},
        )
    rows = source_graph.execute(
        f"MATCH (n:Episodic {{namespace: $ns}}) WHERE {verbatim_skipped_cypher('n')} "
        "OPTIONAL MATCH (n)-[:ADMITTED_ON]->(t:TurnEvidence) "
        "RETURN properties(n) AS node, [x IN collect(t) WHERE x IS NOT NULL | properties(x)] AS turns",
        params={"ns": namespace},
    ) or []
    if not rows:
        return len(loose)
    ready = {
        r["uuid"]
        for r in target_graph.execute(
            "UNWIND $us AS u MATCH (p:Episodic {uuid: u}) WHERE p.processing_state = 'READY' "
            "RETURN p.uuid AS uuid",
            params={"us": sorted({r["node"]["extraction_skipped_for"] for r in rows})},
        ) or []
    }
    batch = [
        {"node": r["node"], "turns": [t for t in r["turns"] if t.get("turn_id")]}
        for r in rows
        if r["node"].get("extraction_skipped_for") in ready
    ]
    if batch:
        target_graph.execute(
            "UNWIND $rows AS row MERGE (n:Episodic {uuid: row.node.uuid}) SET n = row.node "
            "WITH n, row UNWIND row.turns AS turn "
            "MERGE (t:TurnEvidence {turn_id: turn.turn_id}) SET t += turn "
            "MERGE (n)-[:ADMITTED_ON]->(t)",
            params={"rows": batch},
        )
    return len(batch) + len(loose)


def _target_output_sha(
    target_graph: Any, queue_uuid: str, twin_uuid: str
) -> tuple[str | None, str | None]:
    rows = target_graph.neo4j.execute(
        "MATCH (q:Episodic {uuid: $q}) OPTIONAL MATCH (t:Episodic {uuid: $t}) "
        "RETURN t.ingest_graphiti_output_sha256 AS out, q.processing_state AS state",
        params={"q": queue_uuid, "t": twin_uuid},
    )
    if not rows:
        return None, None
    return rows[0].get("out"), rows[0].get("state")


async def replay_episode(
    source: SourceEpisode,
    *,
    worker: Any,
    target_graph: Any,
    source_sidecar: Path | str,
    mode: str = "verify",
    seed: Callable[[Any, SourceEpisode], None] = seed_target,
) -> ReplayResult:
    """Replay one episode through ``worker._process_pending_episode`` and classify the outcome."""
    try:
        prepared = prepare(source, source_sidecar, mode=mode)
    except ReplayBlocked as exc:
        outcome, reason = classify_blocked(str(exc))
        return ReplayResult(outcome, reason)
    ctx = prepared.context
    seed(target_graph, source)
    try:
        with bound_replay_context(ctx):
            await worker._process_pending_episode(source.queue_uuid)
    except ReplayDiverged as exc:
        await worker._release_replay_failure(source.queue_uuid, "replay_diverged")
        return ReplayResult(DIFFERS, _diverged_reason(exc), ctx.misses, ctx.network_calls)
    except ReplayMiss:
        await worker._release_replay_failure(source.queue_uuid, "replay_miss")
    if ctx.diverged is not None:
        return ReplayResult(DIFFERS, _diverged_reason(ctx.diverged), ctx.misses, ctx.network_calls)
    if ctx.misses or ctx.network_calls:  # sticky: a swallowed miss still fails the episode
        reason = ctx.miss_reasons[0] if ctx.miss_reasons else "network"
        return ReplayResult(MISS, reason, ctx.misses, ctx.network_calls)
    served = sum(ctx.ordinals.values())
    if served != prepared.attempts:
        return ReplayResult(DIFFERS, "chat_requests")
    if ctx.served_vectors != set(ctx.vectors):
        return ReplayResult(DIFFERS, "embed_requests")
    if ctx.served_rankings != set(ctx.rankings):
        return ReplayResult(DIFFERS, "fulltext_rankings")
    result = prepared.receipt.result
    assert isinstance(result, ReusableOutcome)
    out, state = _target_output_sha(target_graph, source.queue_uuid, source.twin_uuid)
    if state != "READY" or out != result.output_sha256:
        return ReplayResult(DIFFERS, "output")
    return ReplayResult(UNCHANGED)


# --------------------------------------------------------------------------- migration (#469)


@dataclass
class MigrationRun:
    """One migration run across episodes: the cap, the run store and each namespace's state.

    Built from the run store on start, so a resumed run seeds its budget with everything
    already charged and starts the namespaces that left the source-identical state outside it.
    """

    run_id: str
    store: Any  # PaidAnswerStore
    budget: MigrationBudget
    settings_sha256: str
    embedding_model: str
    embedding_dimensions: int | None
    model_identities: frozenset[str] = frozenset()
    left: dict[str, str] = field(default_factory=dict)

    @classmethod
    def open(cls, run_id: str, store: Any, *, max_spend_usd: float, **identity: Any) -> MigrationRun:
        budget = MigrationBudget(cap_usd=float(max_spend_usd), spent_usd=store.spent_usd(run_id))
        return cls(run_id, store, budget, left=store.left_source_identical(run_id), **identity)

    def setup(self, namespace: str) -> MigrationSetup:
        run, store = self.run_id, self.store
        return MigrationSetup(
            budget=self.budget,
            settings_sha256=self.settings_sha256,
            embedding_model=self.embedding_model,
            embedding_dimensions=self.embedding_dimensions,
            model_identities=self.model_identities,
            source_identical=namespace not in self.left,
            on_leave=lambda reason: self._left(namespace, reason),
            paid_sink=lambda ns, q: store.sink(run, ns, q),
            paid_answers=lambda ns, q: store.answers(run, ns, q),
            spend_sink=lambda ns, q: store.spend_sink(run, ns, q),
        )

    def note(self, namespace: str, context: ReplayContext) -> None:
        """Journal a namespace leaving the source-identical state (first reason kept)."""
        if not context.source_identical:
            self._left(namespace, context.left_source_identical or "left")

    def _left(self, namespace: str, reason: str) -> None:
        if namespace not in self.left:
            self.left[namespace] = reason
            self.store.note_left_source_identical(self.run_id, namespace, reason)


def _migrated_outcome(ctx: ReplayContext) -> str:
    paid = ctx.paid_chat_calls + ctx.paid_embedding_texts + ctx.paid_served
    if paid == 0:
        return REUSED
    # Answers this run paid for (now or before a resume) are not served from the source.
    from_source = (
        sum(ctx.ordinals.values()) - ctx.paid_chat_calls - ctx.paid_served
        + len(ctx.served_vectors)
    )
    return PARTIAL if from_source > 0 else PAID


async def migrate_episode(
    source: SourceEpisode,
    *,
    worker: Any,
    target_graph: Any,
    source_sidecar: Path | str,
    run: MigrationRun,
    seed: Callable[[Any, SourceEpisode], None] = seed_target,
) -> ReplayResult:
    """Migrate one episode: run the current code with the source's answers, pay the rest."""
    from menhir.infrastructure.graphiti_replay_serving import ReplayBudgetExhausted

    try:
        prepared = prepare(source, source_sidecar, mode=MODE_MIGRATE, migration=run.setup(source.namespace))
    except ReplayBlocked as exc:
        outcome, reason = classify_blocked(str(exc))
        return ReplayResult(outcome, reason)
    ctx = prepared.context
    seed(target_graph, source)
    result: ReplayResult | None = None
    try:
        with bound_replay_context(ctx):
            await worker._process_pending_episode(source.queue_uuid)
    except ReplayDiverged as exc:
        await worker._release_replay_failure(source.queue_uuid, "replay_diverged")
        result = ReplayResult(DIFFERS, _diverged_reason(exc), ctx.misses)
    except ReplayBudgetExhausted as exc:
        await worker._release_replay_failure(source.queue_uuid, "migrate_spend_cap")
        result = ReplayResult(STOPPED, f"spend_cap: {exc}"[:120], ctx.misses)
    except ReplayMiss:
        await worker._release_replay_failure(source.queue_uuid, "replay_miss")
    run.note(source.namespace, ctx)
    if result is None:
        if ctx.diverged is not None:
            result = ReplayResult(DIFFERS, _diverged_reason(ctx.diverged), ctx.misses)
        elif ctx.misses:
            result = ReplayResult(MISS, (ctx.miss_reasons or ["miss"])[0][:120], ctx.misses)
        else:
            # READY first: a paid call that failed and was then retried successfully is not a stop.
            _out, state = _target_output_sha(target_graph, source.queue_uuid, source.twin_uuid)
            if state != "READY" and ctx.paid_failure is not None:
                result = ReplayResult(STOPPED, f"paid_call_failed: {ctx.paid_failure}"[:120])
            elif state != "READY":
                result = ReplayResult(STOPPED, f"not_ready: {state}")
            else:
                run.store.drop_episode(run.run_id, source.namespace, source.queue_uuid)
                result = ReplayResult(_migrated_outcome(ctx), ctx.left_source_identical)
    result.paid_usd = ctx.paid_usd
    result.source_identical = ctx.source_identical
    return result


def _undated(model: str) -> str:
    from menhir.infrastructure.model_prices import strip_snapshot_suffix

    return strip_snapshot_suffix(model)


def estimate_migration(
    sources: list[SourceEpisode],
    source_sidecar: Path | str,
    *,
    chat_models: Collection[str] = (),
    embedding_model: str | None = None,
    embedding_dimensions: int | None = None,
) -> dict[str, Any]:
    """Dry-run cost estimate from the snapshot's prompt fingerprints and recorded usage
    (``sources`` in publish order per namespace).

    ``direct_usd``: the attempts whose prompt sources changed (what a change re-pays at least).
    ``cascade_ceiling_usd``: per namespace, every attempt from the first changed one on, through
    the namespace's later episodes (a change can alter every later request). Attempts with no
    price or no recorded usage are counted in ``unpriced_attempts``.

    An attempt answered by a model outside ``chat_models`` (the models Graphiti's calls use; a
    dated snapshot suffix is ignored) counts as direct (``changed_models``). ``recorded_models``
    counts the models the provider answered with, so alias drift shows. A held vector of another embedding model refuses
    (``ReplayRefused``) when ``embedding_model`` is given. Settings and Graphiti logic changes
    are not seen here: they re-pay more than ``direct_usd``. Reuse is still decided per request
    at run time; these numbers only size the approval.
    """
    from menhir.infrastructure.graphiti_prompt_fingerprints import prompt_fingerprint
    from menhir.infrastructure.model_prices import UnknownModelPrice, chat_cost_usd

    direct = ceiling = 0.0
    changed_attempts = total_attempts = unpriced = unreadable = 0
    changed_prompts: set[str] = set()
    changed_models: set[str] = set()
    recorded_models: Counter[str] = Counter()
    wanted = {_undated(m) for m in chat_models if m}
    cascading: set[str] = set()
    for src in sources:
        sha = src.twin_row.get("ingest_graphiti_observation_sha256")
        got = (
            observation_store.read_readonly(src.namespace, src.twin_uuid, sha, db_path=source_sidecar)
            if sha else None
        )
        if got is None:
            unreadable += 1
            continue
        observation = GraphitiObservation.model_validate_json(got[0])
        if embedding_model is not None:
            try:
                refuse_embedding_change(observation, embedding_model, embedding_dimensions)
            except ReplayBlocked as blocked:
                raise ReplayRefused(str(blocked)) from blocked
        for attempt in observation.chat_attempts:
            total_attempts += 1
            response = attempt.response if isinstance(attempt.response, dict) else {}
            recorded = str(response.get("model") or "")
            recorded_models[recorded or "(none)"] += 1
            other_model = bool(wanted) and _undated(recorded) not in wanted
            if other_model:
                changed_models.add(recorded or "(none)")
            held = observation.prompt_fingerprints.get(attempt.prompt_name)
            changed = (
                other_model
                or not attempt.prompt_name
                or held != prompt_fingerprint(attempt.prompt_name)
            )
            try:
                priced = chat_cost_usd(str(response.get("model") or ""), response.get("usage"))
            except UnknownModelPrice:
                priced = None
            if priced is None:  # no price or no recorded usage
                unpriced += 1
            cost = priced or 0.0
            if changed:
                changed_attempts += 1
                direct += cost
                if not other_model:
                    changed_prompts.add(attempt.prompt_name or "(unnamed)")
                cascading.add(src.namespace)
            if src.namespace in cascading:
                ceiling += cost
    return {
        "attempts": total_attempts,
        "changed_attempts": changed_attempts,
        "changed_prompts": sorted(changed_prompts),
        "changed_models": sorted(changed_models),
        "recorded_models": dict(sorted(recorded_models.items())),
        "direct_usd": round(direct, 6),
        "cascade_ceiling_usd": round(ceiling, 6),
        "unpriced_attempts": unpriced,
        "unreadable_observations": unreadable,
    }
