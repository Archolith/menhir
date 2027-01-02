"""Typed-scalar backfill and repair runner for personal-memory consolidation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:
    from menhir.infrastructure.publish_fence import GateFence

logger = logging.getLogger(__name__)

_warned_no_scalar_evidence = False


def _warn_once_if_no_scalar_evidence(graph_adapter: Any) -> None:
    """One warning per process when the scalar lane runs but the graph holds no user :TurnEvidence
    at all (issue #95: the Episodic `user:`-prefix fallback is gone, so nothing would ever be
    discovered). Never raises."""
    global _warned_no_scalar_evidence
    if _warned_no_scalar_evidence:
        return
    try:
        if not graph_adapter.evidence_exists():
            _warned_no_scalar_evidence = True
            logger.warning(
                "typed-scalar consolidation found no role='user' TurnEvidence in the graph; "
                "it will discover no work until evidence is recorded via "
                "add_memory(user_statement=...) or a TurnEvidence producer hook"
            )
    except Exception:  # noqa: BLE001 - visibility must never fail target selection
        logger.exception("typed-scalar evidence visibility check failed (non-fatal)")


class CountingLlm(Protocol):
    """Callable LLM seam whose invocation count is shared across consolidation phases."""

    calls: int

    def __call__(self, system: str, user: str) -> str: ...


class ScalarConsolidationGraph(Protocol):
    """Graph capabilities used directly by scalar consolidation."""

    def list_scalar_dirty_namespaces(
        self,
        *,
        perceiver_version: str,
        limit: int,
    ) -> list[str]: ...

    def scalar_state_service(self, *, scalar_history_enabled: bool | None = None) -> Any: ...

    def read_gate_fence(self, namespace: str) -> GateFence: ...

    def load_next_scalar_batch(
        self,
        namespace: str,
        *,
        perceiver_version: str,
        limit: int,
    ) -> list[dict[str, Any]]: ...

    def advance_scalar_cursor(
        self,
        namespace: str,
        *,
        cursor_at: str,
        cursor_uuid: str,
        perceiver_version: str,
        at: str,
        evaluated: list[dict[str, str]] | None = None,
    ) -> None: ...

    def retire_counters_superseded_by_scalar(self, *, namespace: str) -> int: ...

    def evidence_exists(self) -> bool: ...

    # #170 D1 prior-version retirement (reversion_repository).
    def scalar_prior_version_rows(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[dict[str, Any]]: ...

    def scalar_current_version_spans(
        self, namespace: str, turn_ids: list[str], *, perceiver_version: str,
        include_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]: ...

    def scalar_owed_subjects(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
    ) -> list[str]: ...

    def retire_scalar_prior_version(
        self, namespace: str, turn_ids: list[str], *, perceiver_rank: int,
        perceiver_version: str, keep_ids: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def mark_projection_complete(self, assertion_ids: list[str]) -> int: ...


@dataclass(frozen=True)
class ScalarConsolidationConfig:
    """Scalar-only settings passed through the scheduler facade."""

    perceiver_version: str = "v1"
    batch_size: int = 500
    repair_limit: int = 200
    lineage_limit: int = 5000
    embed_version: str | None = None
    # Drop the free-text attribute name from the k-sample vote and reconcile it modally afterwards.
    # ON by default (lenient-agreement defaults, 2026-09, matching MemorySettings);
    # RECALL-affecting when on (more claims clear the gate), not behaviour-neutral.
    reconcile_attribute: bool = True
    # Same defect relocated into the other two identity fields, plus first-person canonicalization.
    # Scope/subject ON by default (matching MemorySettings); canonical_self stays OFF.
    reconcile_scope: bool = True
    reconcile_subject: bool = True
    canonical_self: bool = False
    # When True, scalar_history Views are built alongside scalar_state at ingest and repair time.
    scalar_history_enabled: bool = False
    # #519: relabel a hedged single number as `approximate` instead of dropping it (default off).
    approximate_enabled: bool = False
    # ADR 0011: stamp fully read turns in the cursor-advance statement (default off).
    evaluation_receipts_enabled: bool = False


async def select_scalar_targets(
    graph_adapter: ScalarConsolidationGraph,
    *,
    namespaces: list[str] | None,
    perceiver_version: str,
    max_namespaces: int,
) -> list[str]:
    """Snapshot scalar-dirty namespaces before the blocking consolidation worker starts."""

    await asyncio.to_thread(_warn_once_if_no_scalar_evidence, graph_adapter)
    if namespaces is not None:
        return list(namespaces)
    return await asyncio.to_thread(
        graph_adapter.list_scalar_dirty_namespaces,
        perceiver_version=perceiver_version,
        limit=max_namespaces,
    )


def run_scalar_consolidation(
    graph_adapter: ScalarConsolidationGraph,
    *,
    scalar_targets: list[str],
    namespaces: list[str] | None,
    counting_llm: CountingLlm,
    build_episodes: Callable[[list[dict[str, Any]]], list[Any]],
    k: int,
    threshold: float,
    call_budget: int | None,
    embed: Callable[[str], list[float] | None] | None,
    config: ScalarConsolidationConfig,
) -> dict[str, object]:
    """Run the typed-scalar backfill and repair phases with the shared LLM budget."""

    from menhir.domain.typed_assertion import perceiver_rank
    from menhir.infrastructure.publish_fence import CopyFenced
    from menhir.infrastructure.typed_assertion_repository import ScalarStateActivationError
    from menhir.services.typed_scalar_perception import (
        ScalarStateNotActivatedError,
        TypedScalarPerceptionService,
    )

    scalar_states_written = 0  # bound assertions (the key predates the stage split)
    scalar_advisory = 0
    # Stage counts (#170 item 4): rows read, gate decisions, committed, persisted, binding
    # mismatches, Views rebuilt. Bound is scalar_states_written.
    scalar_evidence_rows = 0
    scalar_decisions = 0
    scalar_committed = 0
    scalar_persisted = 0
    scalar_mismatched = 0
    scalar_views_rebuilt = 0
    scalar_processed = 0
    scalar_counters_retired = 0
    scalar_batches = 0
    # #170 D1: prior-version readings kept (rule B) and retired after a re-read.
    scalar_carried = 0
    scalar_retired = 0
    # 0 = no retirement: a non-SemVer version, or a graph without the retire queries (test fakes;
    # MemoryGraphAdapter always has them, pinned by test_prior_version_retire).
    rank = (perceiver_rank(config.perceiver_version)
            if callable(getattr(graph_adapter, "retire_scalar_prior_version", None)) else 0)
    scalar_service = None
    scalar_state_service = None
    scalar_namespaces_failed = 0
    scalar_namespaces_erase_refused = 0
    #: (namespace, subject) whose latest page or pending-repair rebuild did not complete. The
    #: deletion, merge and orphan repairs below report their own counts.
    rebuilds_failed: set[tuple[str, str]] = set()
    inputs_sha256 = evaluation_inputs_sha256(config, k=k, threshold=threshold)

    try:
        scalar_state_service = graph_adapter.scalar_state_service(
            scalar_history_enabled=config.scalar_history_enabled)
        scalar_service = TypedScalarPerceptionService(
            graph_adapter,
            scalar_state_service,
            perceiver_version=config.perceiver_version,
            embed=embed,
            embed_version=config.embed_version,
            scalar_history_enabled=config.scalar_history_enabled,
        )
        scalar_service.ensure_activated()
    except (ScalarStateActivationError, ScalarStateNotActivatedError) as exc:
        logger.warning(
            "scalar-state activation refused; typed-scalar shadow path disabled "
            "(namespaces stay scalar-dirty for retry): %s",
            exc,
        )
        scalar_service = None
        scalar_state_service = None
        scalar_namespaces_failed = len(scalar_targets)

    if scalar_service is not None:
        for namespace in scalar_targets:
            if call_budget is not None and counting_llm.calls >= call_budget:
                break
            namespace_touched = False
            erase_refused: str | None = None
            # Truncation-safe pagination advances only through processed episodes. The shared
            # invocation counter keeps counter + scalar work under one scheduler-run budget.
            while True:
                if call_budget is not None and counting_llm.calls >= call_budget:
                    break
                # ADR 0028: the epoch is read before the page, so an erase that starts after this
                # line refuses every assertion perceived from these rows.
                gate = graph_adapter.read_gate_fence(namespace)
                if gate.erasing_ops > 0:
                    erase_refused = "erasing_ops"
                    break
                rows = graph_adapter.load_next_scalar_batch(
                    namespace,
                    perceiver_version=config.perceiver_version,
                    limit=config.batch_size,
                )
                if not rows:
                    break
                scalar_evidence_rows += len(rows)
                episodes = build_episodes(rows)
                perceived = {
                    str(getattr(e, "uuid", "") or ""): str(getattr(e, "content", "") or "")
                    for e in episodes
                }
                reversion_owed: set[str] = set()
                clean_turns: set[str] = set()
                if episodes:
                    reference_by_uuid = {
                        str(row["uuid"]): (str(row.get("valid_at") or "") or None)
                        for row in rows
                    }
                    turn_ids = [str(getattr(e, "uuid", "") or "") for e in episodes]
                    # #170 D1, before persist: the older readings a re-read may replace, and the
                    # subjects an earlier retire at this version left unrebuilt (a crash).
                    prior = (graph_adapter.scalar_prior_version_rows(
                        namespace, turn_ids, perceiver_rank=rank) if rank > 0 else [])
                    owed = (set(graph_adapter.scalar_owed_subjects(
                        namespace, turn_ids, perceiver_rank=rank)) if rank > 0 else set())
                    try:
                        perception = scalar_service.perceive_and_persist(
                            episodes,
                            counting_llm,
                            read_epoch=gate.epoch,
                            k=k,
                            threshold=threshold,
                            namespace=namespace,
                            episode_reference_time=reference_by_uuid.get,
                            reconcile_attribute=config.reconcile_attribute,
                            reconcile_scope=config.reconcile_scope,
                            reconcile_subject=config.reconcile_subject,
                            canonical_self=config.canonical_self,
                            approximate=config.approximate_enabled,
                            # Rebuild once after the retire, so no View holds old and new together.
                            **({"defer_rebuild": True} if prior else {}),
                            **({"report_clean_turns": True}
                               if config.evaluation_receipts_enabled else {}),
                        )
                    except CopyFenced as exc:
                        erase_refused = exc.reason
                        break
                    clean_turns = set(perception.get("clean_turns") or ())
                    scalar_states_written += int(perception.get("bound", 0))
                    scalar_advisory += int(perception.get("advisory", 0))
                    scalar_decisions += int(perception.get("decisions", 0) or 0)
                    scalar_committed += int(perception.get("committed", 0) or 0)
                    scalar_persisted += int(perception.get("persisted", 0) or 0)
                    scalar_mismatched += int(perception.get("mismatched", 0) or 0)
                    scalar_views_rebuilt += int(perception.get("rebuilt", 0) or 0)
                    _note_rebuilds(rebuilds_failed, perception.get("results"), namespace)
                    if rank > 0:
                        reversion = _retire_prior_scalar_version(
                            graph_adapter, scalar_state_service, namespace, turn_ids,
                            rank=rank, config=config, prior=prior, owed=owed,
                            perception=perception if prior else None,
                            failed=rebuilds_failed)
                        scalar_carried += reversion["carried"]
                        scalar_retired += reversion["retired"]
                        scalar_views_rebuilt += reversion["rebuilt"]
                        reversion_owed = reversion["owed"]
                scalar_batches += 1
                namespace_touched = True
                if reversion_owed:
                    # A retired reading's View did not rebuild. Keep the page unread, so the next
                    # run rebuilds it (scalar_owed_subjects) before the cursor passes these turns.
                    logger.warning(
                        "scalar re-version: %d subject(s) in %s did not rebuild after retire; "
                        "not advancing cursor", len(reversion_owed), namespace)
                    break

                # Cursor position is ingestion order (`cursor_at`), never semantic world time.
                # Fail closed on a wholly timeless page so the namespace stays dirty for repair.
                advanceable = [row for row in rows if str(row.get("cursor_at") or "")]
                if not advanceable:
                    logger.warning(
                        "scalar backfill: page for %s has no orderable timestamp; not "
                        "advancing cursor",
                        namespace,
                    )
                    break
                cursor = advanceable[-1]
                # Only turns every sample read in full: a truncated pass is a lost sample, not
                # evidence that the turn has no output. The perceived text must also hold the
                # whole turn, because the episode builder may cut long turns.
                read_whole = {
                    str(row.get("uuid") or "")
                    for row in rows
                    if str(row.get("uuid") or "") in clean_turns
                    and _perceived_whole_turn(row, perceived)
                }
                # A turn the builder dropped as an exact duplicate (same text, same time) was
                # read through the copy it kept. Short turns it skipped stay unreceipted.
                read_keys = {
                    _turn_key(row) for row in rows if str(row.get("uuid") or "") in read_whole
                }
                evaluated = [
                    {
                        "turn_id": str(row["uuid"]),
                        "recorded_at": str(row["cursor_at"]),
                        "inputs_sha256": inputs_sha256,
                    }
                    for row in advanceable
                    if str(row.get("uuid") or "") in read_whole
                    or (
                        str(row.get("uuid") or "") not in perceived
                        and _turn_key(row) in read_keys
                    )
                ]
                graph_adapter.advance_scalar_cursor(
                    namespace,
                    cursor_at=str(cursor["cursor_at"]),
                    cursor_uuid=str(cursor.get("uuid") or ""),
                    perceiver_version=config.perceiver_version,
                    at=datetime.now(timezone.utc).isoformat(),
                    **({"evaluated": evaluated} if evaluated else {}),
                )
                if len(rows) < config.batch_size:
                    break

            if erase_refused is not None:
                # The cursor stays behind the refused page, so a later run reads it again. No
                # prior-version retire, receipt or counter retirement happens for this namespace.
                scalar_namespaces_erase_refused += 1
                logger.info("scalar: namespace %s refused by an erase (%s); cursor left as last "
                            "advanced", namespace, erase_refused)
                if namespace_touched:
                    scalar_processed += 1
                continue

            # Typed scalar follows the counter pass, so duplicate counter Views are retired only
            # after the authoritative scalar surface exists. Reconciliation stays non-fatal.
            try:
                scalar_counters_retired += int(
                    graph_adapter.retire_counters_superseded_by_scalar(namespace=namespace)
                )
            except Exception:  # noqa: BLE001 - reconciliation must not fail consolidation
                logger.exception(
                    "counter/scalar reconciliation failed for %s (non-fatal)",
                    namespace,
                )
            if namespace_touched:
                scalar_processed += 1

        # Pending-binding repair is one fair, globally bounded query. Explicit namespaces form a
        # deduplicated allowlist; no override keeps the global fair queue.
        allow_list = list(dict.fromkeys(namespaces)) if namespaces is not None else None
        allow_set = set(allow_list) if allow_list is not None else None
        binding_repair = scalar_service.repair_pending_bindings(
            namespaces=allow_list,
            limit=config.repair_limit,
        )
        scalar_repaired = int(binding_repair.get("repaired", 0))
        scalar_repair_pending = int(binding_repair.get("still_pending", 0))
        # The repair may have just rebuilt a subject that failed on its page.
        _note_rebuilds(rebuilds_failed, binding_repair.get("results"))

        # Finish durable deletion receipts only after an as-of-now rebuild/retirement succeeds.
        projection_repair = scalar_state_service.activate_due_assertions(
            namespaces=allow_list,
            limit=config.repair_limit,
            as_of=datetime.now(timezone.utc),
        )
        scalar_due_claimed = int(projection_repair.get("claimed", 0))
        scalar_delete_repaired = len(projection_repair.get("repaired", []))
        scalar_delete_repair_failed = len(projection_repair.get("failed", []))
        # Rows the erase fence refused; they stay pending.
        scalar_repair_refused = (int(binding_repair.get("refused", 0))
                                 + len(projection_repair.get("refused", [])))

        scalar_recon_repaired = 0
        scalar_orphans_repaired = 0
        scalar_orphans_unresolved = 0
        try:
            from menhir.infrastructure.graph_operations import GraphOperationsJournal

            journal = GraphOperationsJournal()
            lineage = journal.list_committed_merges(page_size=config.lineage_limit)
            unmerges = journal.list_committed_unmerges(page_size=config.lineage_limit)
            splits = journal.list_committed_splits(page_size=config.lineage_limit)
            split_undos = journal.list_committed_split_undos(page_size=config.lineage_limit)
            journal_ok = True
        except Exception:  # noqa: BLE001 - journal failure must not fail the scheduler job
            logger.exception(
                "scalar repair: could not read lineage from the journal; skipping "
                "reconciliation + orphan passes this run"
            )
            journal_ok = False

        if journal_ok:
            reconciliation = scalar_state_service.repair_incomplete_reconciliations(
                committed_merges=lineage,
                committed_unmerges=unmerges,
                committed_splits=splits,
                committed_split_undos=split_undos,
                allowed_namespaces=allow_set,
            )
            scalar_recon_repaired = int(reconciliation.get("repaired", 0))
            orphan_repair = scalar_state_service.repair_orphaned_assertions(
                committed_merges=lineage,
                allowed_namespaces=allow_set,
                limit=config.repair_limit,
            )
            scalar_orphans_repaired = len(orphan_repair.get("repaired", []))
            scalar_orphans_unresolved = len(orphan_repair.get("unresolved", []))
    else:
        scalar_repaired = 0
        scalar_repair_pending = 0
        scalar_recon_repaired = 0
        scalar_orphans_repaired = 0
        scalar_orphans_unresolved = 0
        scalar_delete_repaired = 0
        scalar_delete_repair_failed = 0
        scalar_due_claimed = 0
        scalar_repair_refused = 0

    return {
        # Key only when there were any, like the other optional keys.
        **({"scalar_repair_refused": scalar_repair_refused} if scalar_repair_refused else {}),
        "scalar_namespaces_dirty": len(scalar_targets),
        "scalar_namespaces_processed": scalar_processed,
        "scalar_namespaces_failed": scalar_namespaces_failed,
        "scalar_namespaces_erase_refused": scalar_namespaces_erase_refused,
        "scalar_rebuilds_failed": len(rebuilds_failed),
        "scalar_batches": scalar_batches,
        "scalar_states_written": scalar_states_written,
        "scalar_advisory": scalar_advisory,
        "scalar_evidence_rows": scalar_evidence_rows,
        "scalar_decisions": scalar_decisions,
        "scalar_assertions_committed": scalar_committed,
        "scalar_assertions_persisted": scalar_persisted,
        "scalar_binding_mismatched": scalar_mismatched,
        "scalar_views_rebuilt": scalar_views_rebuilt,
        "scalar_counters_retired": scalar_counters_retired,
        "scalar_prior_version_carried": scalar_carried,
        "scalar_prior_version_retired": scalar_retired,
        "scalar_repaired": scalar_repaired,
        "scalar_repair_pending": scalar_repair_pending,
        "scalar_delete_repaired": scalar_delete_repaired,
        "scalar_delete_repair_failed": scalar_delete_repair_failed,
        "scalar_due_claimed": scalar_due_claimed,
        "scalar_recon_repaired": scalar_recon_repaired,
        "scalar_orphans_repaired": scalar_orphans_repaired,
        "scalar_orphans_unresolved": scalar_orphans_unresolved,
    }


def _note_rebuilds(
    failed: set[tuple[str, str]], results: list[dict[str, Any]] | None, namespace: str = "",
) -> None:
    """Update `failed` from result entries that attempted a rebuild; the latest attempt decides.
    A deferred rebuild is no attempt: the retire step that runs it reports the outcome. Logs an
    incomplete rebuild; one that raised (None) was logged where it was caught."""
    from menhir.services.typed_scalar_persistence import _rebuild_succeeded

    for entry in results or []:
        if "rebuild" not in entry or (entry["rebuild"] or {}).get("deferred"):
            continue
        key = (str(entry.get("namespace") or namespace), str(entry.get("subject_uuid") or ""))
        if _rebuild_succeeded(entry["rebuild"]):
            failed.discard(key)
        else:
            failed.add(key)
            if entry["rebuild"] is not None:
                logger.warning("scalar: rebuild incomplete for %s in %s; "
                               "left for a later pass", key[1], key[0])


def _turn_key(row: dict[str, Any]) -> tuple[str, str]:
    return str(row.get("content") or "").strip(), str(row.get("valid_at") or "")


def evaluation_inputs_sha256(config: ScalarConsolidationConfig, *, k: int, threshold: float) -> str:
    """Digest of the settings, beyond the perceiver version, that change what extraction reads."""
    settings = {
        "perceiver_version": config.perceiver_version,
        "k": k,
        "threshold": threshold,
        "approximate": config.approximate_enabled,
        "reconcile_attribute": config.reconcile_attribute,
        "reconcile_scope": config.reconcile_scope,
        "reconcile_subject": config.reconcile_subject,
        "canonical_self": config.canonical_self,
        "embed_version": config.embed_version,
    }
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _perceived_whole_turn(row: dict[str, Any], perceived: dict[str, str]) -> bool:
    """True when the text perceived for this turn contains all of it, not a cut prefix."""
    body = str(row.get("content") or "").strip()
    text = perceived.get(str(row.get("uuid") or ""))
    return bool(body) and text is not None and text.endswith(body)


def _retire_prior_scalar_version(
    graph_adapter: ScalarConsolidationGraph,
    state_service: Any,
    namespace: str,
    turn_ids: list[str],
    *,
    rank: int,
    config: ScalarConsolidationConfig,
    prior: list[dict[str, Any]],
    owed: set[str],
    perception: dict[str, Any] | None,
    failed: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """#170 D1, counting's rule B for the scalar lane, after a page is stored at this version.

    Keeps a prior reading the new samples proposed something over but nothing was stored for (a
    gate veto, or a sample that could not read the turn); retires the rest, and every lower-rank
    reading written on these turns since `prior` was read. Then rebuilds each touched subject once.
    `perception` is the deferred persist result (None when nothing was deferred). Returns
    {carried, retired, rebuilt, owed}; `owed` is the retired subjects whose rebuild failed.
    `failed` also holds the subjects with new rows only, which do not hold the cursor."""
    from menhir.services.counting_consolidation import _rebuild_page, reversion_carried

    page_rows: list[dict[str, Any]] = []
    spans: dict[str, Any] = {}
    if perception is not None:
        spans = dict(perception.get("spans") or {})
        page_rows = [r for r in perception.get("results") or []
                     if r.get("bound") and r.get("assertion_id")]
    carry: list[str] = []
    if prior:
        stored = graph_adapter.scalar_current_version_spans(
            namespace, turn_ids, perceiver_version=config.perceiver_version,
            include_ids=[str(r["assertion_id"]) for r in page_rows])
        carry = reversion_carried(prior, spans, stored)
    # Also raises the turns' read marker, so a slower older-version writer cannot make a reading
    # current here afterwards (_RECORD_CYPHER).
    retired = graph_adapter.retire_scalar_prior_version(
        namespace, turn_ids, perceiver_rank=rank, perceiver_version=config.perceiver_version,
        keep_ids=carry)
    due = set(retired.get("subjects") or []) | set(owed)
    rebuilt = _rebuild_page(graph_adapter, state_service, namespace, due, page_rows,
                            history=config.scalar_history_enabled, failed=failed)
    return {"carried": len(carry), "retired": int(retired.get("retired") or 0),
            "rebuilt": len(rebuilt), "owed": due - rebuilt - {""}}


__all__ = [
    "CountingLlm",
    "ScalarConsolidationConfig",
    "ScalarConsolidationGraph",
    "run_scalar_consolidation",
    "select_scalar_targets",
]
