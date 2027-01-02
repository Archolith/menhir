"""Counting consolidation run orchestration.

Part of menhir.services.counting_consolidation; re-exported by that facade.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4
from menhir.domain.count_decide import (
    DECIDE_K, MAX_DECIDE_ATTEMPTS, REDECIDE_COOLDOWN_S, REDECIDE_LIMIT,
)
from menhir.domain.count_match import UNDECIDED_SWEEP_LIMIT
from menhir.domain.typed_assertion import COUNTING_OPERATIONS
from menhir.services.scalar_consolidation import CountingLlm
from menhir.services.counting_consolidation_core import (
    logger, COUNTING_CLAIM_ORDINAL, _CONTEXT_CLAIM_LIMIT, effective_counting_perceiver_version, counting_system_prompt, _new_fence_nonce, CountingConsolidationGraph, CountingConsolidationConfig,
)
from menhir.services.counting_consolidation_decide import _DecideContext, _decide_and_rebuild
from menhir.services.counting_consolidation_rebuild import (
    reversion_carried, _rebuild_subjects, _rebuild_page, _rebuild_owed_namespaces,
    _resolve_overlapping_versions,
)

def build_counting_context(
    episodes: list[Any], claims: list[dict[str, Any]],
    *, fenced: bool = False, nonce_fn: Callable[[], str] = _new_fence_nonce,
) -> str:
    """The "already captured" block for one page: the scalar claims stored for these turns, keyed by
    the episode number the model sees. Empty when there are none (the user message is then exactly
    the episode log, as for scalars). `fenced` (extraction v2) wraps the block between delimiter
    lines carrying a per-call random token that occurs in no turn text or captured line."""
    index_by_uuid = {str(getattr(e, "uuid", "")): i for i, e in enumerate(episodes)}
    lines: list[str] = []
    for claim in claims:
        idx = index_by_uuid.get(str(claim.get("episode_uuid") or ""))
        if idx is None:
            continue
        value = claim.get("value_json")
        try:
            value = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            pass
        lines.append(
            f"[{idx}] subject={claim.get('subject') or ''!s} "
            f"attribute={claim.get('attribute') or ''!s} "
            f"operation={claim.get('operation') or ''!s} value={value!s} "
            f"quote={json.dumps(str(claim.get('stated_span') or ''))}"
        )
    if not lines:
        return ""
    block = "ALREADY CAPTURED (do not count these; reuse these names):\n" + "\n".join(lines)
    if not fenced:
        return block
    haystack = "\n".join(
        [str(getattr(e, "content", "") or "") for e in episodes] + lines).lower()
    nonce = nonce_fn()
    while nonce.lower() in haystack or not nonce:
        nonce = nonce_fn()
    return f"<<<CAPTURED-{nonce}>>>\n{block}\n<<<END-CAPTURED-{nonce}>>>"


def run_counting_consolidation(
    graph_adapter: CountingConsolidationGraph,
    *,
    namespaces: list[str] | None,
    counting_llm: CountingLlm,
    build_episodes: Callable[[list[dict[str, Any]]], list[Any]],
    k: int,
    threshold: float,
    call_budget: int | None,
    embed: Callable[[str], list[float] | None] | None,
    config: CountingConsolidationConfig,
    rebuilds_failed: set[tuple[str, str]] | None = None,
) -> dict[str, object]:
    """Run the counting lane over turns the scalar lane has finished, sharing the run's budget.
    `rebuilds_failed` carries in the flag sweep's failures, which this lane may still rebuild."""

    from menhir.infrastructure.publish_fence import CopyFenced
    from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
    from menhir.infrastructure.typed_assertion_repository import ScalarStateActivationError
    from menhir.services.typed_scalar_perception import (
        ScalarStateNotActivatedError,
        TypedScalarPerceptionService,
    )

    start_calls = counting_llm.calls
    extract_v2 = bool(config.extract_v2)
    match = bool(config.match)
    perceiver_version = effective_counting_perceiver_version(
        config.perceiver_version, extract_v2, match)
    # Match-only keywords: with match off every graph call is exactly as before.
    match_kwargs: dict[str, Any] = {"match": True} if match else {}
    decided = {"counted": 0, "uncertain": 0}
    occurrences_stored = 0
    evidence_rows = 0
    advisory = 0
    gate_dropped = 0
    carried = 0
    processed = 0
    failed = 0
    busy = 0
    fenced = 0
    erase_refused = 0
    batches = 0
    #: (namespace, subject) whose latest rebuild in this pass did not complete.
    rebuilds_failed = set() if rebuilds_failed is None else rebuilds_failed
    targets: list[str] = []
    #: listed only because rows wait for a decision (no new turns).
    pending_only: set[str] = set()
    service = None

    try:
        state_service = graph_adapter.scalar_state_service(
            scalar_history_enabled=config.scalar_history_enabled,
            **({"count_match": True} if match else {}))
        # Router and shadow stay off: both are scalar-lane instruments with no occurrence support.
        service = TypedScalarPerceptionService(
            graph_adapter,
            state_service,
            perceiver_version=perceiver_version,
            embed=embed,
            embed_version=config.embed_version,
            scalar_history_enabled=config.scalar_history_enabled,
        )
        service.ensure_activated()
    except (ScalarStateActivationError, ScalarStateNotActivatedError) as exc:
        logger.warning("scalar-state activation refused; counting lane skipped this run: %s", exc)
        service = None

    if service is not None:
        run_id = uuid4().hex
        # Rows of two perceiver versions left live over one turn (a counting-version change): keep
        # one reading and rebuild its subject. Runs for an explicit namespace too, costs no model
        # call, and is fenced like the owed rebuilds below.
        _resolve_overlapping_versions(
            graph_adapter, state_service, namespaces=namespaces, run_id=run_id,
            limit=config.max_namespaces, lease_seconds=config.lease_seconds,
            history=config.scalar_history_enabled, failed=rebuilds_failed, match=config.match)
        # Listed here, after the scalar phase, so turns scalars finished this pass are counted now.
        if namespaces is not None:
            targets = list(dict.fromkeys(namespaces))
        else:
            # Before the budgeted loop: these cost no model calls, so a spent budget or a full
            # dirty list must not hold them back.
            _rebuild_owed_namespaces(
                graph_adapter, state_service, run_id=run_id, limit=config.max_namespaces,
                lease_seconds=config.lease_seconds, history=config.scalar_history_enabled,
                failed=rebuilds_failed)
            targets = graph_adapter.list_counting_dirty_namespaces(
                perceiver_version=perceiver_version,
                scalar_perceiver_version=config.scalar_perceiver_version,
                limit=config.max_namespaces,
            )
            if match and len(targets) < config.max_namespaces:
                # A namespace with no new turns is never dirty, so its undecided and re-decide
                # rows would wait for a new turn. List those too, after the dirty ones. Optional:
                # a failed listing must not stop the dirty namespaces.
                try:
                    pending = graph_adapter.pending_decision_namespaces(
                        perceiver_version=perceiver_version, max_attempts=MAX_DECIDE_ATTEMPTS,
                        limit=config.max_namespaces, cooldown_s=REDECIDE_COOLDOWN_S)
                except Exception:
                    logger.exception("counting: pending-decision listing failed; dirty only")
                    pending = []
                pending_only = set(pending) - set(targets)
                targets = list(dict.fromkeys(targets + pending))[:config.max_namespaces]
        for namespace in targets:
            if call_budget is not None and counting_llm.calls >= call_budget:
                break
            if (namespace in pending_only and call_budget is not None
                    and call_budget - counting_llm.calls < DECIDE_K):
                # Nothing to read, and too little budget for one decide: a claim would only embed.
                continue
            claim = graph_adapter.claim_counting_namespace(
                namespace, run_id=run_id, lease_seconds=config.lease_seconds,
                now=datetime.now(timezone.utc).isoformat())
            if claim is None:
                busy += 1
                continue
            incarnation = str(claim["incarnation"])
            epoch = int(claim["epoch"])
            namespace_advanced = False
            # Subjects whose rows a re-version retired, not yet rebuilt since: the watermark's list
            # (an earlier owner stopped first) plus this run's retires. Cleared on release once
            # rebuilt, so a crash or lost fence before a rebuild leaves them for the next owner.
            owed: set[str] = set(claim.get("rebuild_subjects") or [])
            retired_any: set[str] = set(owed)

            def _fence(ns: str = namespace, inc: str = incarnation, ep: int = epoch) -> None:
                # Renew-as-check: refuses unless this run still owns the same watermark.
                if not graph_adapter.renew_counting_claim(
                    ns, run_id=run_id, incarnation=inc, epoch=ep,
                    lease_seconds=config.lease_seconds,
                    now=datetime.now(timezone.utc).isoformat(),
                ):
                    raise CountingFenceLost(f"counting claim for {ns} was lost")

            decide_ctx = _DecideContext(
                graph=graph_adapter, state_service=state_service, namespace=namespace,
                perceiver_version=perceiver_version, run_id=run_id, incarnation=incarnation,
                epoch=epoch, fence=_fence, history=config.scalar_history_enabled, tally=decided,
                llm=counting_llm, call_budget=call_budget, embed=embed,
                embed_version=config.embed_version, rebuilds_failed=rebuilds_failed)
            try:
                # Create-only: a marker left at False by a failed re-enable sweep must stay so the
                # sweep retries; only a completed sweep flips it.
                graph_adapter.mark_counting_flag_state(
                    namespace, enabled=True, at=datetime.now(timezone.utc).isoformat(),
                    create_only=True, **match_kwargs)
                if owed:
                    # An earlier owner retired these subjects' rows and stopped before rebuilding.
                    owed -= _rebuild_subjects(state_service, namespace, owed,
                                              history=config.scalar_history_enabled,
                                              failed=rebuilds_failed)
                while True:
                    if call_budget is not None and counting_llm.calls >= call_budget:
                        break
                    # ADR 0028: read before the page. `gate.epoch` is the namespace's erasure
                    # epoch, not the claim's `epoch`. An open erase also skips the sweeps below.
                    gate = graph_adapter.read_gate_fence(namespace)
                    if gate.erasing_ops > 0:
                        raise CopyFenced("erasing_ops")
                    decide_ctx.read_epoch = gate.epoch
                    rows = graph_adapter.load_next_counting_batch(
                        namespace,
                        perceiver_version=perceiver_version,
                        scalar_perceiver_version=config.scalar_perceiver_version,
                        limit=config.batch_size,
                    )
                    if not rows:
                        break
                    evidence_rows += len(rows)
                    turn_ids = [str(row["uuid"]) for row in rows]
                    # Re-version: prior-version rows stay current until the new reading is stored.
                    # A new row on an old row's head is stored non-current (a rank-0 version cannot
                    # supersede in place); the retire after persist hands it the head (B).
                    prior = graph_adapter.prior_version_occurrences(
                        namespace, turn_ids, perceiver_version=perceiver_version)

                    # Fence check + fresh lease before the slow LLM step, then again before every
                    # occurrence write (write_guard) so a lease lost mid-LLM stores nothing.
                    _fence()
                    episodes = build_episodes(rows)
                    spans: dict[str, Any] = {}
                    page_rows: list[dict[str, Any]] = []
                    if episodes:
                        claims = graph_adapter.scalar_claims_for_turns(
                            namespace, [str(e.uuid) for e in episodes], limit=_CONTEXT_CLAIM_LIMIT)
                        reference_by_uuid = {
                            str(row["uuid"]): (str(row.get("valid_at") or "") or None)
                            for row in rows
                        }
                        # v2/match-only keywords: the v1 call stays exactly as before.
                        v2_kwargs = {"counting_v2": True} if extract_v2 else {}
                        if match:
                            v2_kwargs["counting_match"] = True
                        perception = service.perceive_and_persist(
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
                            system_prompt=counting_system_prompt(extract_v2, match),
                            allowed_operations=COUNTING_OPERATIONS,
                            claim_ordinal=COUNTING_CLAIM_ORDINAL,
                            context=build_counting_context(episodes, claims, fenced=extract_v2),
                            write_guard=_fence,
                            defer_rebuild=True,
                            **v2_kwargs,
                        )
                        occurrences_stored += int(perception.get("bound", 0))
                        advisory += int(perception.get("advisory", 0))
                        # Rows the k samples did not agree on; a re-version that loses rows shows here.
                        gate_dropped += max(0, int(perception.get("decisions", 0) or 0)
                                            - int(perception.get("committed", 0) or 0))
                        spans = dict(perception.get("spans") or {})
                        page_rows = [r for r in perception.get("results") or []
                                     if r.get("bound") and r.get("assertion_id")]
                    # B: keep a prior row the new samples proposed something over but nothing was
                    # stored for (a gate veto, a row not written, or a sample that could not read);
                    # retire the rest. "Stored" is read back, so it includes current-version rows a
                    # partial earlier run left on these turns. Before decide, so decide never
                    # relates a new row to a replaced same-turn row.
                    page_ids = [str(r["assertion_id"]) for r in page_rows]
                    stored = (graph_adapter.current_version_occurrence_spans(
                        namespace, turn_ids, perceiver_version=perceiver_version,
                        include_ids=page_ids) if prior else [])
                    carry = reversion_carried(prior, spans, stored)
                    carried += len(carry)
                    # One statement: retire, hand each head to its stored new row, and record the
                    # subjects owed a rebuild.
                    retired_subjects = set(graph_adapter.retire_prior_version_occurrences(
                        namespace, turn_ids, perceiver_version=perceiver_version,
                        run_id=run_id, incarnation=incarnation, epoch=epoch, keep_ids=carry,
                        **({"promote_ids": page_ids} if prior and page_ids else {})))
                    owed |= retired_subjects
                    retired_any |= retired_subjects
                    # One rebuild per subject, after retire, so no View counts old and new together.
                    owed -= _rebuild_page(graph_adapter, state_service, namespace,
                                          retired_subjects, page_rows,
                                          history=config.scalar_history_enabled,
                                          failed=rebuilds_failed)
                    if match and episodes:
                        # Rows were stored undecided (they fold as uncertain); decide them now.
                        # A crash before the decision leaves them undecided for the undecided
                        # sweep; a decision carries projection_pending until its rebuild is
                        # confirmed, so the cursor may move past a failed rebuild.
                        _decide_and_rebuild(
                            decide_ctx,
                            graph_adapter.count_occurrences_by_ids(
                                namespace, [str(r["assertion_id"]) for r in page_rows],
                                perceiver_version=perceiver_version))
                    batches += 1

                    # Same fail-closed cursor rule as the scalar runner: advance on the monotonic
                    # ingestion key only; a wholly timeless page leaves the namespace dirty.
                    advanceable = [row for row in rows if str(row.get("cursor_at") or "")]
                    if not advanceable:
                        logger.warning(
                            "counting: page for %s has no orderable timestamp; not advancing cursor",
                            namespace,
                        )
                        break
                    cursor = advanceable[-1]
                    graph_adapter.advance_counting_cursor(
                        namespace,
                        cursor_at=str(cursor["cursor_at"]),
                        cursor_uuid=str(cursor.get("uuid") or ""),
                        perceiver_version=perceiver_version,
                        at=datetime.now(timezone.utc).isoformat(),
                        run_id=run_id, incarnation=incarnation, epoch=epoch,
                    )
                    namespace_advanced = True
                    if not graph_adapter.renew_counting_claim(
                        namespace, run_id=run_id, incarnation=incarnation, epoch=epoch,
                        lease_seconds=config.lease_seconds,
                        now=datetime.now(timezone.utc).isoformat(),
                    ):
                        raise CountingFenceLost(
                            f"counting claim for {namespace} was lost before renewal")
                    if len(rows) < config.batch_size:
                        break
                if match:
                    # Undecided leftovers (a crash between persist and decide, or a binding repaired
                    # later) are decided here; until then they fold as uncertain, never counted.
                    decide_ctx.read_epoch_now()
                    _decide_and_rebuild(
                        decide_ctx,
                        graph_adapter.undecided_count_occurrences(
                            namespace, perceiver_version=perceiver_version,
                            limit=UNDECIDED_SWEEP_LIMIT))
                    # Re-decide (R3-2/R3-8/R3-16): uncertain rows and rows whose target died,
                    # oldest first, inside the shared budget, at most MAX_DECIDE_ATTEMPTS each.
                    decide_ctx.read_epoch_now()
                    _decide_and_rebuild(
                        decide_ctx,
                        graph_adapter.redecide_count_occurrences(
                            namespace, perceiver_version=perceiver_version,
                            max_attempts=MAX_DECIDE_ATTEMPTS, limit=REDECIDE_LIMIT,
                            exclude_run_id=run_id,
                            # Quiet namespace: no new input since the last decision, so wait out
                            # the cooldown instead of spending an attempt every tick.
                            **({"cooldown_s": REDECIDE_COOLDOWN_S}
                               if namespace in pending_only else {})),
                        redecide=True)
            except CountingFenceLost as exc:
                fenced += 1
                logger.warning("counting: namespace %s fenced; stopping it: %s", namespace, exc)
            except CopyFenced as exc:
                # The cursor stays behind the refused page; the next scheduler run retries it.
                erase_refused += 1
                logger.info("counting: namespace %s refused by an erase (%s); cursor left as last "
                            "advanced", namespace, exc.reason)
            except Exception:
                failed += 1
                logger.exception("counting: namespace %s failed; cursor left as last advanced",
                                 namespace)
            finally:
                done = sorted(retired_any - owed)
                try:
                    graph_adapter.release_counting_claim(
                        namespace, run_id=run_id, incarnation=incarnation,
                        **({"rebuilt_subjects": done} if done else {}))
                except Exception:
                    logger.exception("counting: releasing claim for %s failed", namespace)
            if namespace_advanced:
                processed += 1

    result: dict[str, object] = {
        "counting_namespaces_dirty": len(targets),
        "counting_namespaces_processed": processed,
        "counting_namespaces_failed": failed,
        "counting_namespaces_busy": busy,
        "counting_namespaces_fenced": fenced,
        "counting_namespaces_erase_refused": erase_refused,
        "counting_rebuilds_failed": len(rebuilds_failed),
        "counting_batches": batches,
        "counting_occurrences_stored": occurrences_stored,
        "counting_evidence_rows": evidence_rows,
        "counting_advisory": advisory,
        "counting_llm_calls": counting_llm.calls - start_calls,
        "counting_reversion_carried": carried,
    }
    if match:  # off: the result keys are exactly as before
        for key in ("counted", "uncertain", "repeat", "same_event", "swapped", "deferred"):
            result[f"counting_decided_{key}"] = decided.get(key, 0)
        result["counting_gate_dropped"] = gate_dropped
    return result
