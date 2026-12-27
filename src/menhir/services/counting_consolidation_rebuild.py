"""Subject rebuild helpers and flag-state sweep.

Part of menhir.services.counting_consolidation; re-exported by that facade.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from menhir.domain.count_match import COUNTED, status_of
from menhir.infrastructure.publish_fence import CopyFenced
from menhir.services.counting_consolidation_core import logger, CountingConsolidationGraph

if TYPE_CHECKING:
    from menhir.services.scalar_state_service import ScalarStateService

def _rebuild_incomplete(result: Any) -> bool:
    """True when a rebuild result explicitly reports an incomplete projection (a dict failing
    `_rebuild_succeeded`). Unlike `_rebuild_succeeded` (a missing dict counts as failed), a result
    that is not a dict is not treated as failed: result-less test sinks; the real service returns one."""
    from menhir.services.typed_scalar_persistence import _rebuild_succeeded

    return isinstance(result, dict) and not _rebuild_succeeded(result)


def _rebuild_subject(state_service: Any, subject: str, namespace: str, *, history: bool) -> Any:
    """Rebuild one subject's projections; history Views too when that lane is on, since they also
    list occurrences."""
    if history:
        return state_service.rebuild_scalar_projections(
            subject, namespace=namespace, history_enabled=True)
    return state_service.rebuild_scalar_state(subject, namespace=namespace)


def _overlaps(row: dict[str, Any], span: Any) -> bool:
    """A claim span (episode, start, end) overlaps a prior row on the same turn; a row with no
    stored span overlaps any claim on its turn."""
    episode, start, end = span
    if str(row.get("episode_uuid") or "") != str(episode or ""):
        return False
    r_start, r_end = row.get("span_start"), row.get("span_end")
    if r_start is None or r_end is None:
        return True
    return int(r_start) < int(end) and int(start) < int(r_end)


def reversion_carried(
    prior: list[dict[str, Any]], spans: dict[str, Any], stored: list[dict[str, Any]],
) -> list[str]:
    """Re-version rule B: the prior-version rows on a re-read page that stay current. A row is
    replaced when a bound current-version row stored on its turn (`stored`, read back from the
    graph) overlaps it, and dropped when every sample read its turn in full and none proposed
    anything overlapping it. Otherwise (a gate veto, a committed row that was not stored, or a
    sample that could not read the turn) it is carried with its old version stamp."""
    replacements = [(r.get("episode_uuid"), r.get("span_start"), r.get("span_end"))
                    for r in stored if r.get("span_start") is not None
                    and r.get("span_end") is not None]
    proposed = list(spans.get("proposed") or [])
    clean = {str(t) for t in spans.get("clean_turns") or []}
    carry: list[str] = []
    for row in prior:
        if any(_overlaps(row, s) for s in replacements):
            continue
        if str(row.get("episode_uuid") or "") in clean and not any(
                _overlaps(row, s) for s in proposed):
            continue
        carry.append(str(row.get("assertion_id") or ""))
    return [c for c in carry if c]


def _rebuild_subjects(
    state_service: Any, namespace: str, subjects: set[str], *, history: bool,
    failed: set[tuple[str, str]] | None = None,
) -> set[str]:
    """Rebuild each subject once; returns those whose rebuild completed. `failed` holds the
    (namespace, subject) pairs whose latest rebuild in this pass did not complete."""
    from menhir.services.typed_scalar_persistence import _rebuild_succeeded

    failed = set() if failed is None else failed
    done: set[str] = set()
    for s in sorted(set(subjects) - {""}):
        failed.add((namespace, s))
        try:
            if _rebuild_succeeded(_rebuild_subject(state_service, s, namespace, history=history)):
                failed.discard((namespace, s))
                done.add(s)
            else:
                logger.warning("counting: owed rebuild incomplete for %s in %s", s, namespace)
        except CopyFenced as exc:
            logger.info("counting: owed rebuild refused for %s in %s (%s); still owed",
                        s, namespace, exc.reason)
        except Exception:
            logger.exception("counting: owed rebuild failed for %s in %s", s, namespace)
    return done


def _rebuild_page(
    graph: Any, state_service: Any, namespace: str, retired_subjects: set[str],
    page_rows: list[dict[str, Any]], *, history: bool,
    failed: set[tuple[str, str]] | None = None,
) -> set[str]:
    """Rebuild every subject a page touched, once, then clear projection_pending on its new rows.
    A failed rebuild, raised or reported, stops no other subject or the page: new rows keep their
    marker for the repair pass, and a subject that only lost rows has no marker, so the caller must
    keep it owed. Returns the subjects rebuilt; `failed` is kept as in `_rebuild_subjects`."""
    from menhir.services.typed_scalar_persistence import _rebuild_succeeded

    failed = set() if failed is None else failed
    new_ids: dict[str, list[str]] = {}
    for r in page_rows:
        new_ids.setdefault(str(r.get("subject_uuid") or ""), []).append(str(r["assertion_id"]))
    rebuilt: set[str] = set()
    for subject in sorted((set(retired_subjects) | set(new_ids)) - {""}):
        failed.add((namespace, subject))
        try:
            result = _rebuild_subject(state_service, subject, namespace, history=history)
            if not _rebuild_succeeded(result):
                logger.warning("counting: page rebuild incomplete for %s in %s; "
                               "left for a later pass", subject, namespace)
                continue
            failed.discard((namespace, subject))
            rebuilt.add(subject)
            if new_ids.get(subject):
                graph.mark_projection_complete(new_ids[subject])
        except CopyFenced as exc:
            logger.info("counting: page rebuild refused for %s in %s (%s); left for a later pass",
                        subject, namespace, exc.reason)
        except Exception:
            logger.exception("counting: page rebuild failed for %s in %s; "
                             "left for a later pass", subject, namespace)
    return rebuilt


def _rebuild_owed_namespaces(
    graph: CountingConsolidationGraph, state_service: ScalarStateService, *, run_id: str, limit: int,
    lease_seconds: int, history: bool, failed: set[tuple[str, str]],
) -> None:
    """Retry the rebuilds owed on counting watermarks, whether or not the namespace has new turns.
    Its cursor may already be past the page that retired the rows, so nothing else would list it.
    Reads no page, decides nothing and makes no model call. An error stops only its namespace.
    Best effort: a pass that stops before this step does not retry. An erase resets the watermarks of
    the namespaces it touches but keeps their owed lists (`owed_counts_carry`); only erasing a whole
    namespace drops that namespace's own list. `failed` is kept as in `_rebuild_subjects`."""
    try:
        targets = graph.list_counting_owed_namespaces(limit=limit)
    except Exception:
        logger.exception("counting: owed-rebuild listing failed")
        return
    for namespace in targets:
        try:
            claim = graph.claim_counting_namespace(
                namespace, run_id=run_id, lease_seconds=lease_seconds,
                now=datetime.now(timezone.utc).isoformat())
            if claim is None:
                continue
            done: set[str] = set()
            try:
                done = _rebuild_subjects(state_service, namespace,
                                         set(claim.get("rebuild_subjects") or []), history=history,
                                         failed=failed)
            finally:
                graph.release_counting_claim(
                    namespace, run_id=run_id, incarnation=str(claim["incarnation"]),
                    **({"rebuilt_subjects": sorted(done)} if done else {}))
        except Exception:
            logger.exception("counting: owed rebuilds for %s failed", namespace)


def _rows_overlap(row: dict[str, Any], kept: dict[str, Any]) -> bool:
    """True when two counting rows on one turn overlap: a row with no stored span (either row)
    overlaps everything on its turn; otherwise by `_overlaps`."""
    if row.get("span_start") is None or row.get("span_end") is None:
        return True
    start, end = kept.get("span_start"), kept.get("span_end")
    if start is None or end is None:
        return True
    return _overlaps(row, (kept.get("episode_uuid"), start, end))


def _rival_groups(rows: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Split one subject's rows on one turn into groups joined by overlaps between different
    perceiver versions, keeping the given order inside each group."""
    groups: list[list[dict[str, Any]]] = []
    for row in rows:
        joined = [g for g in groups if any(
            _version(other) != _version(row) and _rows_overlap(row, other) for other in g)]
        groups = [g for g in groups if not any(g is j for j in joined)]
        groups.append([other for g in joined for other in g] + [row])
    position = {id(row): i for i, row in enumerate(rows)}
    return [sorted(g, key=lambda row: position[id(row)]) for g in groups]


def _version(row: dict[str, Any]) -> str:
    return str(row.get("perceiver_version") or "")


def _version_order(group: list[dict[str, Any]], *, match: bool) -> list[str]:
    """The versions of one group, best first: most rows that count or have no decision yet, then
    most rows that count, then the older reading (first in the given order). Undecided rows rank
    with counted ones because they still get their vote; ranking counted rows first would let one
    old sentence-wide row beat several new ones. With match off every live row counts."""
    def rank(version: str) -> tuple[int, int]:
        own = [row for row in group if _version(row) == version]
        counted = sum(1 for row in own if not match or status_of(row) == COUNTED)
        undecided = sum(1 for row in own if match and status_of(row) != COUNTED
                        and not str(row.get("count_status") or "").strip())
        return (-(counted + undecided), -counted)
    return sorted(dict.fromkeys(_version(row) for row in group), key=rank)


def _overlap_losers(
    rows: list[dict[str, Any]], *, match: bool,
) -> dict[str, list[tuple[str, str]]]:
    """Pick which live counting rows `rows` (older reading first) must be retired, as
    (loser_id, winner_id) pairs per namespace. Only rows of one subject on one turn compete, so a
    reading about someone else is never retired. In each group the versions are walked best first
    (`_version_order`); a row loses to the first kept row of another version that it overlaps,
    otherwise it is kept. A loser is never kept, so a winner is never also a loser."""
    turns: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("namespace") or ""), str(row.get("episode_uuid") or ""),
               str(row.get("subject_uuid") or ""))
        turns.setdefault(key, []).append(row)
    pairs: dict[str, list[tuple[str, str]]] = {}
    for (namespace, _episode, _subject), turn in turns.items():
        for group in _rival_groups(turn):
            order = _version_order(group, match=match)
            kept: list[dict[str, Any]] = []
            for row in sorted(group, key=lambda r: order.index(_version(r))):
                winner = next((other for other in kept if _version(other) != _version(row)
                               and _rows_overlap(row, other)), None)
                if winner is None:
                    kept.append(row)
                    continue
                pairs.setdefault(namespace, []).append(
                    (str(row.get("assertion_id") or ""), str(winner.get("assertion_id") or "")))
    return pairs


def _resolve_overlapping_versions(
    graph: CountingConsolidationGraph, state_service: ScalarStateService, *,
    namespaces: list[str] | None, run_id: str, limit: int, lease_seconds: int, history: bool,
    failed: set[tuple[str, str]], match: bool,
) -> None:
    """Retire the rows `_overlap_losers` drops (two perceiver versions left live over one turn) and
    rebuild the subjects they belonged to. Runs once per counting pass whether or not match is on,
    and for `namespaces=None` over every namespace, since a namespace with no new turns is never
    dirty. The first read only finds namespaces to claim. The rows are read and picked again under
    the claim, since another run can decide a row before it and the pick depends on decisions. An
    erase can still retire a row after that read: retire re-checks each pair and the claim, and a
    lost fence or any other error in one namespace stops only that namespace. Makes no model
    call; a failed rebuild stays owed on the watermark. `failed` is kept as in `_rebuild_subjects`."""
    try:
        rows = graph.overlapping_version_occurrences(namespaces)
    except Exception:
        logger.exception("counting: overlapping-version listing failed")
        return
    for namespace in sorted(_overlap_losers(rows, match=match))[:limit]:
        try:
            claim = graph.claim_counting_namespace(
                namespace, run_id=run_id, lease_seconds=lease_seconds,
                now=datetime.now(timezone.utc).isoformat())
            if claim is None:
                continue
            incarnation = str(claim["incarnation"])
            done: set[str] = set()
            try:
                pairs = _overlap_losers(
                    graph.overlapping_version_occurrences([namespace]), match=match).get(namespace)
                subjects = graph.retire_overlapping_version_occurrences(
                    namespace, pairs, run_id=run_id, incarnation=incarnation,
                    epoch=int(claim["epoch"])) if pairs else []
                done = _rebuild_subjects(
                    state_service, namespace,
                    set(subjects) | set(claim.get("rebuild_subjects") or []), history=history,
                    failed=failed)
            finally:
                graph.release_counting_claim(
                    namespace, run_id=run_id, incarnation=incarnation,
                    **({"rebuilt_subjects": sorted(done)} if done else {}))
        except Exception:
            logger.exception("counting: overlapping versions for %s failed", namespace)


def _sweep_subjects(
    graph_adapter: CountingConsolidationGraph,
    svc: object,
    namespace: str,
    *,
    history: bool,
    subject_limit: int,
    unrebuilt: set[tuple[str, str]],
    totals: dict[str, int],
) -> tuple[int, int]:
    """Rebuild every subject of one namespace, page by page; return (failed, refused)."""
    after = ""
    failed = refused = 0
    while True:
        subjects = graph_adapter.counting_sweep_subjects(
            namespace, limit=subject_limit, after=after)
        for subject in subjects:
            unrebuilt.add((namespace, subject))
            try:
                result = _rebuild_subject(svc, subject, namespace, history=history)
            except CopyFenced as exc:
                logger.info("counting: flag sweep rebuild refused for %s in %s (%s)",
                            subject, namespace, exc.reason)
                refused += 1
                continue
            except Exception:
                logger.exception("counting: flag sweep rebuild failed for %s in %s",
                                 subject, namespace)
                failed += 1
                continue
            if _rebuild_incomplete(result):
                failed += 1
            else:
                unrebuilt.discard((namespace, subject))
                totals["rebuilt"] += 1
        if len(subjects) < subject_limit:
            return failed, refused
        after = subjects[-1]


def sweep_counting_flag_state(
    graph_adapter: CountingConsolidationGraph,
    *,
    enabled: bool,
    namespaces: list[str] | None,
    scalar_history_enabled: bool,
    match: bool = False,
    limit: int = 50,
    subject_limit: int = 500,
    rebuilds_failed: set[tuple[str, str]] | None = None,
) -> dict[str, int]:
    """Rebuild Views for namespaces whose counting flag marker disagrees with the current flag
    or match fold mode. Subjects are paged (`subject_limit` per page) until exhausted; the marker
    is set only after every page rebuilt, so a crash leaves it for the next pass. Makes no LLM
    calls. With match off every graph call is exactly as before (the defaults mean match off).
    `rebuilds_failed` is kept as in `_rebuild_subjects`; a namespace that stopped before all its
    subjects were tried is one more entry, with an empty subject."""
    swept = 0
    totals = {"rebuilt": 0}
    failed = 0
    refused = 0
    unrebuilt = set() if rebuilds_failed is None else rebuilds_failed
    match = bool(match and enabled)
    match_kwargs: dict[str, Any] = {"match": True} if match else {}
    targets = graph_adapter.counting_flag_sweep_targets(
        enabled=enabled, namespaces=namespaces, limit=limit, **match_kwargs)
    for namespace in targets:
        unrebuilt.add((namespace, ""))
        try:
            svc = graph_adapter.scalar_state_service(
                scalar_history_enabled=scalar_history_enabled, counting_enabled=enabled,
                **({"count_match": True} if match else {}))
            ns_failed, ns_refused = _sweep_subjects(
                graph_adapter, svc, namespace, history=scalar_history_enabled,
                subject_limit=subject_limit, unrebuilt=unrebuilt, totals=totals)
            unrebuilt.discard((namespace, ""))
            if ns_failed:
                # A View built under the old flag may remain: leave the marker so the next pass retries.
                failed += 1
                logger.warning(
                    "counting: flag sweep for %s left unmarked; %d subject rebuild(s) incomplete",
                    namespace, ns_failed)
                continue
            if ns_refused:
                # Same reason: no marker, so the next pass sweeps this namespace again.
                refused += 1
                continue
            graph_adapter.mark_counting_flag_state(
                namespace, enabled=enabled, at=datetime.now(timezone.utc).isoformat(),
                **match_kwargs)
            swept += 1
        except Exception:
            failed += 1
            logger.exception("counting: flag sweep failed for %s", namespace)
    counts = {
        "counting_sweep_namespaces": swept,
        "counting_sweep_subjects_rebuilt": totals["rebuilt"],
        "counting_sweep_failed": failed,
    }
    if refused:  # namespaces left unmarked because an erase refused a rebuild
        counts["counting_sweep_refused"] = refused
    return counts
