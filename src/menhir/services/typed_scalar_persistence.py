"""Typed-scalar assertion persistence and pending-binding repair."""

from __future__ import annotations

import logging
from typing import Any, Callable

from menhir.domain.assertion_operations import is_counting_occurrence
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure import consolidation_audit as _audit
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.infrastructure.send_guard import SendRefused
from menhir.infrastructure.turn_evidence_repository import CountingFenceLost
from menhir.services.typed_scalar_rules import (
    PERCEPTION_EVIDENCE_TIER,
    LookupNamespaceEntities,
    LookupRelationEntities,
    ResolveSelfSubject,
    TypedScalarDecision,
    _ADVISORY_UUID_PREFIX,
    _VOTE_ABSENT,
    _VOTE_CONFLICTED,
    _assertion_from_proposal,
    _resolve_subject,
    _resolve_valid_time,
    _utc_now_iso,
    advisory_subject_uuid,
    classify_absolute_semantics,
    counting_subject_echoes_object,
)
from menhir.services.counting_consolidation import COUNTING_CLAIM_ORDINAL

logger = logging.getLogger(__name__)


def _counting_self_echo(
    *, operation: Any, claim_ordinal: Any, subject_text: str, count_object: Any, count_item: Any,
    count_family: Any, attribute: Any,
) -> bool:
    """True for a counting-lane occurrence row whose subject only restates the counted thing.
    Scalar rows (any other ordinal) are never affected."""
    if not is_counting_occurrence(str(operation or "").strip().lower()):
        return False
    try:
        if int(claim_ordinal) != COUNTING_CLAIM_ORDINAL:
            return False
    except (TypeError, ValueError):
        return False
    return counting_subject_echoes_object(
        subject_text, count_object=str(count_object or ""), count_item=str(count_item or ""),
        count_family=str(count_family or ""), attribute=str(attribute or ""))


def _rebuild_succeeded(result: Any) -> bool:
    """Treat only an explicit incomplete projection as unsafe to clear its durable marker."""
    if not isinstance(result, dict) or result.get("complete") is False:
        return False
    history = result.get("history")
    if history is None:
        return True
    if not isinstance(history, dict):
        return False
    if history.get("complete") is not None:
        return bool(history.get("complete"))
    return not bool(history.get("error"))


def _rebuild_unless_refused(
    rebuild: "Callable[[str], dict[str, Any]]", subject_uuid: str, source_key: str,
    namespace: str | None,
) -> tuple[dict[str, object] | None, bool]:
    """(rebuild result, False), or (None, True) when the erase fence refused the rebuild."""
    try:
        return rebuild(subject_uuid), False
    except CopyFenced as exc:
        logger.info(
            "typed-scalar rebuild refused (%s) on source_key=%s namespace=%s; "
            "projection stays pending", exc.reason, source_key, namespace)
        return None, True


def _observation_embedding(
    embed: "Callable[[str], list[float] | None] | None", embed_version: str | None,
    stated_span: str | None,
) -> list[float] | None:
    """Embedding of the stated span, or None without an embedder or on a provider error.

    ``embed`` may refuse to send the span (an erase, a lost claim); that reaches the caller."""
    if embed is None or not embed_version or not stated_span:
        return None
    try:
        return embed(stated_span)
    except (CopyFenced, CountingFenceLost, SendRefused):
        raise
    except Exception:
        logger.warning("write-time observation embed failed; leaving for backfill", exc_info=True)
        return None


def _vote_summary(distribution: dict[str, int] | None) -> tuple[list[int], int, int]:
    """(vote counts descending, absent votes, conflicted votes) from a gate distribution.

    Only the interpretation-vote counts are returned, largest first; the absent and conflicted
    sentinels are reduced to plain totals, so no interpretation label (which carries the memory's
    value and text) ever reaches the audit details.
    """
    counts: list[int] = []
    absent = conflicted = 0
    for label, count in (distribution or {}).items():
        if label == _VOTE_ABSENT:
            absent += int(count)
        elif label == _VOTE_CONFLICTED:
            conflicted += int(count)
        else:
            counts.append(int(count))
    return sorted(counts, reverse=True), absent, conflicted


def bind_and_persist_typed_scalars(
    decisions: list[TypedScalarDecision], *,
    linked_entities_for_episode: Callable[[str], list[dict[str, Any]]],
    record_assertion: Callable[[TypedAssertion], dict[str, Any]],
    rebuild_scalar_state: Callable[[str], dict[str, Any]],
    episode_reference_time: Callable[[str], str | None] | None = None,
    namespace: str | None = None,
    perceiver_version: str = "v1",
    now: Callable[[], str] | None = None,
    mark_projection_complete: Callable[[list[str]], Any] | None = None,
    resolve_self_subject: ResolveSelfSubject | None = None,
    lookup_namespace_entities: LookupNamespaceEntities | None = None,
    lookup_relation_entities: LookupRelationEntities | None = None,
    embed: "Callable[[str], list[float] | None] | None" = None,
    embed_version: str | None = None,
) -> dict[str, Any]:
    """Bind committed decisions to resolved entities, persist them as durable `:TypedAssertion`s, and
    rebuild the affected ScalarStateViews. Deterministic given the injected seams (so it is fully
    offline-testable). Never records for an abstained decision; never rebuilds a `binding_pending`
    advisory (which has no UUID-keyed View). Re-running over the same episode is a no-op at the store
    (same `assertion_key`) and at the fold (idempotent rebuild). Returns
    {persisted, bound, advisory, mismatched, rebuilt, refused, results}. `refused` counts decisions
    the write admission dropped because their source is marked erased (ADR 0028), and rebuilds the
    erase fence refused (the claim stays written, its projection marker kept); any other
    ``CopyFenced`` from the write propagates. A `mismatched` decision is one whose
    source claim is already durably bound to a DIFFERENT entity (C.4.4): the store refuses to re-bind
    or add a second owner, and we do NOT rebuild a View for the presented entity — it is surfaced for
    observability (the merge path, not perception, owns rebinding).

    `lookup_namespace_entities` is the OPTIONAL same-namespace repository fallback (see
    `_resolve_subject`): it is consulted only after exact local episode matching fails, and only when a
    nonblank `namespace` is present. Absent/None keeps binding strictly local — byte-compatible with
    callers that predate the seam.

    `lookup_relation_entities` is the OPTIONAL relation-said fallback (see `_resolve_subject`), run
    LAST and only when the local pass was ABSENT and the namespace pass neither matched UNIQUE nor
    abstained AMBIGUOUS/INVALID. It binds a subject that parses as a relation said ("my brother") to
    the one entity an episode in the namespace called by that relation. Absent/None disables it."""
    learned_at = (now or _utc_now_iso)()
    results: list[dict[str, Any]] = []
    bound = advisory = mismatched = rebuilt = refused = 0
    for d in decisions:
        # AUDITABILITY: a vetoed claim is the single most common outcome in this pipeline and,
        # until this emit existed, the only one that left no trace -- the `perceive` event below
        # fires only AFTER record_assertion, so it explains claims that already WON. Everything
        # needed is already computed on the decision; nothing here re-derives anything.
        #
        # `vote_counts` is the load-bearing field: it says HOW FAR the k samples agreed, which is
        # otherwise recoverable only by re-running extraction. The distribution's keys are
        # separator-joined interpretation labels plus control-prefixed sentinels, and a label
        # carries the memory's value and text -- so only the counts are logged (descending), and
        # the absent / conflicted sentinels become plain totals, never labels.
        vote_counts, absent_votes, conflicted_votes = _vote_summary(d.distribution)
        _audit.audit(
            "gate", d.veto or ("commit" if d.committed else "vetoed"),
            namespace=namespace,
            details={
                "source_key": d.source_key,
                "agreement": d.agreement,
                "k": d.k,
                "vote_counts": vote_counts,
                "absent_votes": absent_votes,
                "conflicted_votes": conflicted_votes,
                # a committed decision with no proposal is a defect, not an abstention; flag it
                # rather than silently filing it as a veto.
                "no_proposal": bool(d.committed and d.proposal is None),
            },
        )
        if not d.committed or d.proposal is None:
            continue
        p = d.proposal
        ref = episode_reference_time(p.episode_uuid) if episode_reference_time else None
        valid_at, time_basis = _resolve_valid_time(p.when, ref, learned_at)

        entities = linked_entities_for_episode(p.episode_uuid) or []
        subject_uuid, subject_display = _resolve_subject(
            p.subject_text, entities, namespace, resolve_self_subject,
            lookup_namespace_entities=lookup_namespace_entities,
            lookup_relation_entities=lookup_relation_entities,
            self_echo=_counting_self_echo(
                operation=p.operation, claim_ordinal=p.claim_ordinal, subject_text=p.subject_text,
                count_object=p.count_object, count_item=p.count_item, count_family="",
                attribute=p.attribute))
        is_bound = subject_uuid is not None
        if not is_bound:
            subject_uuid = advisory_subject_uuid(d.source_key)
            subject_display = p.subject_text

        # 4a.1 write-time observation embedding: cosine surface from the user's own words (stated_span),
        # so a new observation is searchable immediately without waiting for the backfill. Only when an
        # embedder AND its version are supplied; embed returns None on provider error (-> no embedding,
        # backfill fills later) so it can never drop the assertion write.
        name_embedding = _observation_embedding(embed, embed_version, p.stated_span)
        assertion = _assertion_from_proposal(
            p, subject_uuid=subject_uuid, subject_display=subject_display or p.subject_text,
            valid_at=valid_at, learned_at=learned_at, time_basis=time_basis,
            name_embedding=name_embedding,
            embed_version=(embed_version if name_embedding is not None else None),
            # Authority is FORCED to the perception tier here — never trust `d.evidence_tier`. This is
            # the probabilistic extraction path; a directly-constructed decision requesting "user" or
            # "manual" must not be able to grant itself authority the fold would then honor. Higher
            # tiers come only from other write paths, never from perception.
            evidence_tier=PERCEPTION_EVIDENCE_TIER, namespace=namespace,
            perceiver_version=perceiver_version)
        try:
            rec = record_assertion(assertion)
        except CopyFenced as exc:
            # A marked source stays marked, so only this reading is dropped. Every other reason can
            # clear: it propagates, and the caller keeps the page unread.
            if exc.reason != "source_marked":
                raise
            refused += 1
            logger.info("typed-scalar write refused (%s) on source_key=%s", exc.reason, d.source_key)
            continue
        binding_pending = bool(rec.get("binding_pending"))
        binding_mismatch = bool(rec.get("binding_mismatch"))

        _audit.audit(
            "perceive",
            "mismatch" if binding_mismatch else "pending" if binding_pending
            else "bound" if is_bound else "advisory",
            namespace=namespace, subject_uuid=subject_uuid, episode_uuid=getattr(p, "episode_uuid", None),
            details={
                "source_key": d.source_key,
                "value_kind": getattr(assertion, "value_kind", None),
                "operation": getattr(assertion, "operation", None),
                "time_basis": time_basis,
                "assertion_id": rec.get("assertion_id"),
            },
        )

        entry = {
            "source_key": d.source_key, "subject_uuid": subject_uuid,
            "bound": is_bound and not binding_pending and not binding_mismatch,
            "binding_pending": binding_pending, "binding_mismatch": binding_mismatch,
            "assertion_id": rec.get("assertion_id"),
        }
        # An already-bound-to-a-different-entity mismatch (C.4.4): the store kept the existing owner and
        # refused a second binding, so this write bound nothing here — do NOT rebuild for the presented
        # subject. Surfaced for observability; rebinding is the merge path's job, never perception's.
        if binding_mismatch:
            mismatched += 1
            logger.warning(
                "typed-scalar binding mismatch on source_key=%s: claim already bound to a different "
                "entity than %s; not rebinding", d.source_key, subject_uuid)
        # Only a truly bound, non-pending, non-mismatch assertion may materialize a View. An
        # intended-bound row the store still flagged binding_pending (its Episodic/Entity node was
        # absent at write time) is NOT materialized here and is left for the repair pass.
        elif is_bound and not binding_pending:
            bound += 1
            entry["rebuild"], was_refused = _rebuild_unless_refused(
                rebuild_scalar_state, subject_uuid, d.source_key, namespace)
            refused += was_refused
            if _rebuild_succeeded(entry["rebuild"]):
                # Clear the projection marker the record set on this newly-bound row, but ONLY
                # after every enabled projection completes.  An incomplete history redraw stays
                # selectable by the C.4.4 repair pass.
                if mark_projection_complete is not None and rec.get("assertion_id"):
                    mark_projection_complete([str(rec["assertion_id"])])
                rebuilt += 1
            else:
                entry["projection_incomplete"] = True
        else:
            advisory += 1
        results.append(entry)

    return {
        "persisted": len(results), "bound": bound, "advisory": advisory,
        "mismatched": mismatched, "rebuilt": rebuilt, "refused": refused, "results": results,
    }


# ------------------------------------------------- (4) explicit pending-binding repair pass (C.4.4)
#
# A committed claim that could not be UNIQUELY bound at perception time is persisted as an advisory
# (`binding_pending=true`, `unbound:<source_key>` sentinel subject, NO View). Merge repair does not
# touch these — `orphaned_subject_uuids` deliberately EXCLUDES binding_pending — so nothing resolves
# them unless the same episode is re-perceived by chance. This pass makes it explicit: for each
# current advisory, re-resolve its raw subject against the episode's CURRENT linked entities (which
# may have been created/merged since the advisory was written) and, on a UNIQUE match, re-record it
# with the resolved subject. assertion_key omits subject_uuid, so the re-record lands on the SAME node
# via the C.4.3 pending->bound adoption (adopts subject onto assertion + head, clears binding_pending);
# then the View is rebuilt. Zero/multiple/still-unbindable -> left advisory for a later pass.


def _assertion_from_pending_row(row: dict[str, Any], *, subject_uuid: str, subject_display: str,
                                ) -> TypedAssertion:
    """Reconstruct the durable `TypedAssertion` from a stored advisory row + a resolved subject. The
    interpretation-bearing fields (attribute/scope/value_kind/unit/operation/value) and the span/
    ordinal are carried through UNCHANGED so the rebuilt assertion_key is identical to the advisory's
    (a same-node adoption, never a fork). Evidence tier is FORCED to the perception tier — repair is
    still the probabilistic path and must not grant authority. valid_at/learned_at/time_basis are
    preserved (ON MATCH does not rewrite them) so world-time semantics are unchanged."""
    return TypedAssertion(
        subject_uuid=subject_uuid, subject_display=subject_display,
        attribute=str(row["attribute"]), scope=str(row.get("scope") or ""),
        value_kind=str(row["value_kind"]), unit=str(row.get("unit") or ""),
        operation=str(row["operation"]), value=row.get("value"),
        stated_span=str(row["stated_span"]), episode_uuid=str(row["episode_uuid"]),
        valid_at=str(row["valid_at"]), learned_at=str(row["learned_at"]),
        span_start=int(row.get("span_start", -1)), span_end=int(row.get("span_end", -1)),
        claim_ordinal=int(row.get("claim_ordinal", 0)),
        time_basis=str(row.get("time_basis") or "explicit"),
        evidence_tier=PERCEPTION_EVIDENCE_TIER,
        perceiver_version=str(row.get("perceiver_version") or "v1"),
        namespace=row.get("namespace"),
        importance=str(row.get("importance") or ""),
        count_object=str(row.get("count_object") or ""),
        count_item=str(row.get("count_item") or ""),
        count_action=str(row.get("count_action") or ""),
        # re-derive deterministically from the stored span (same result as the original write); the
        # monotone write never downgrades a correction already persisted on the node.
        absolute_semantics=classify_absolute_semantics(
            str(row["stated_span"]), str(row["operation"])),
    )


def repair_pending_bindings(
    pending_rows: list[dict[str, Any]], *,
    linked_entities_for_episode: Callable[[str], list[dict[str, Any]]],
    record_assertion: Callable[[TypedAssertion], dict[str, Any]],
    rebuild_scalar_state: Callable[[str, str | None], dict[str, Any]],
    mark_attempted: Callable[[list[str]], Any] | None = None,
    mark_projection_complete: Callable[[list[str]], Any] | None = None,
    allowed_namespaces: set[str] | None = None,
    resolve_self_subject: ResolveSelfSubject | None = None,
    lookup_namespace_entities: LookupNamespaceEntities | None = None,
    lookup_relation_entities: LookupRelationEntities | None = None,
) -> dict[str, Any]:
    """Repair current rows that need binding/projection work, then rebuild + mark projection complete.
    Deterministic given the injected seams (fully offline-testable). Two categories per row:

      * ADVISORY (`binding_pending`): re-resolve `subject_display` against the episode's CURRENT linked
        entities. UNIQUE match -> re-record with the resolved subject (adoption lands it on the same
        node + head, clears binding_pending, sets projection_pending). Zero/multiple/blank -> left
        advisory (still_pending); store still pending (episode/entity absent) -> still_pending;
        mismatch (bound elsewhere meanwhile) -> surfaced, left to the owner.
      * PROJECTION-ONLY (`projection_pending`, already bound): a prior bind's rebuild did not complete
        (crash) -> just rebuild for the stored `subject_uuid`.

    CRASH RECOVERY: the View rebuild is followed by `mark_projection_complete` for that row ONLY on
    success, so a crash/exception between the binding write and the rebuild leaves the row selectable
    (projection_pending stays set) on the next run. NAMESPACE FIDELITY: the View is rebuilt in the
    ROW's own durable namespace (never a fixed outer default), and an `allowed_namespaces` allowlist is
    enforced fail-closed (a row outside it is skipped, not misfiled). PER-ROW ISOLATION: a row-level
    exception is caught and counted (`errored`) so one bad row cannot abort the batch or block the
    fairness stamp. EVERY scanned assertion_id is passed to `mark_attempted` regardless of outcome, so
    a bounded scan is eventually complete. `lookup_namespace_entities` is the OPTIONAL same-namespace
    repository fallback (see `_resolve_subject`): consulted only after exact local episode matching
    fails and only when the ROW's own namespace is nonblank. `lookup_relation_entities` is the
    OPTIONAL relation-said fallback, run LAST under the same ordering rules. Returns
    {scanned, repaired, still_pending, mismatched, errored, rebuilt, refused, results}; `refused`
    counts rows whose record was refused by the erase check (CopyFenced)."""
    results: list[dict[str, Any]] = []
    scanned_ids: list[str] = []
    repaired = still_pending = mismatched = errored = rebuilt = refused = 0
    for row in pending_rows:
        aid = str(row.get("assertion_id") or "")
        if aid:
            scanned_ids.append(aid)
        row_ns = row.get("namespace")
        rebuilding = ""
        # fail-closed targeting: never repair/rebuild a row outside an explicit allowlist.
        if allowed_namespaces is not None and row_ns not in allowed_namespaces:
            results.append({"source_key": row.get("source_key"), "repaired": False,
                            "reason": "namespace not allowed"})
            continue
        try:
            is_advisory = bool(row.get("binding_pending"))
            if is_advisory:
                subject_text = str(row.get("subject_display") or "")
                entities = linked_entities_for_episode(str(row.get("episode_uuid") or "")) or []
                subject_uuid, subject_display = _resolve_subject(
                    subject_text, entities, row_ns, resolve_self_subject,
                    lookup_namespace_entities=lookup_namespace_entities,
                    lookup_relation_entities=lookup_relation_entities,
                    self_echo=_counting_self_echo(
                        operation=row.get("operation"), claim_ordinal=row.get("claim_ordinal"),
                        subject_text=subject_text, count_object=row.get("count_object"),
                        count_item=row.get("count_item"), count_family=row.get("count_family"),
                        attribute=row.get("attribute")))
                if subject_uuid is None:
                    still_pending += 1
                    results.append({"source_key": row.get("source_key"), "repaired": False,
                                    "reason": "not uniquely bindable"})
                    continue
                assertion = _assertion_from_pending_row(
                    row, subject_uuid=subject_uuid, subject_display=subject_display or subject_text)
                rec = record_assertion(assertion)
                if rec.get("binding_mismatch"):
                    mismatched += 1
                    results.append({"source_key": row.get("source_key"), "repaired": False,
                                    "subject_uuid": subject_uuid, "reason": "binding_mismatch"})
                    logger.warning(
                        "pending-binding repair: source_key=%s now bound to a different entity than "
                        "%s; leaving to owner", row.get("source_key"), subject_uuid)
                    continue
                if rec.get("binding_pending"):
                    still_pending += 1
                    results.append({"source_key": row.get("source_key"), "repaired": False,
                                    "subject_uuid": subject_uuid, "reason": "still binding_pending"})
                    continue
            else:
                # projection-only: already bound; rebuild its View for the stored real subject.
                subject_uuid = str(row.get("subject_uuid") or "")
                if not subject_uuid or subject_uuid.startswith(_ADVISORY_UUID_PREFIX):
                    still_pending += 1
                    results.append({"source_key": row.get("source_key"), "repaired": False,
                                    "reason": "projection row without a real subject"})
                    continue

            # rebuild in the ROW's namespace, then clear the projection marker ONLY on success.
            _audit.audit(
                "bind_repair", "adopted" if is_advisory else "projection",
                namespace=row_ns, subject_uuid=subject_uuid,
                episode_uuid=str(row.get("episode_uuid") or "") or None,
                details={"source_key": row.get("source_key"), "assertion_id": aid},
            )
            rebuilding = subject_uuid
            rebuild = rebuild_scalar_state(subject_uuid, row_ns)
            rebuilding = ""
            if not _rebuild_succeeded(rebuild):
                errored += 1
                results.append({"source_key": row.get("source_key"), "repaired": False,
                                "subject_uuid": subject_uuid, "namespace": row_ns,
                                "reason": "projection incomplete; pending marker preserved",
                                "rebuild": rebuild})
                continue
            if mark_projection_complete is not None and aid:
                mark_projection_complete([aid])
            repaired += 1
            rebuilt += 1
            results.append({"source_key": row.get("source_key"), "repaired": True,
                            "subject_uuid": subject_uuid, "namespace": row_ns, "rebuild": rebuild})
        except CopyFenced as exc:
            # ADR 0028: an erase refused either the record (nothing written) or only the rebuild
            # (the binding is written). No completion mark, so the pending marker keeps the row
            # selectable for a later pass.
            refused += 1
            entry = {"source_key": row.get("source_key"), "repaired": False,
                     "reason": f"refused: {exc.reason}"}
            if rebuilding:  # a refused rebuild is still owed, like one that raised
                entry.update(subject_uuid=rebuilding, namespace=row_ns, rebuild=None)
            results.append(entry)
            logger.info("pending-binding repair refused (%s) on source_key=%s",
                        exc.reason, row.get("source_key"))
        except Exception:  # noqa: BLE001 - one bad row must not abort the batch or block fairness
            errored += 1
            if rebuilding:
                results.append({"source_key": row.get("source_key"), "repaired": False,
                                "subject_uuid": rebuilding, "namespace": row_ns,
                                "reason": "rebuild raised", "rebuild": None})
            logger.exception(
                "pending-binding repair errored on source_key=%s; leaving for retry",
                row.get("source_key"))

    # advance the fairness frontier for EVERY row we looked at (bound+rebuilt rows leave the set via
    # cleared markers; the stamp matters for the ones that stayed pending/mismatched/errored).
    if mark_attempted is not None and scanned_ids:
        mark_attempted(scanned_ids)

    return {
        "scanned": len(pending_rows), "repaired": repaired, "still_pending": still_pending,
        "mismatched": mismatched, "errored": errored, "rebuilt": rebuilt, "refused": refused,
        "results": results,
    }
