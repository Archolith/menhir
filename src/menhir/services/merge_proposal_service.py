"""List and decide the identity proposals Menhir records for a merge PAIR.

Two independent writers record "these two people may be the same":

* a ``pending_actions`` row with ``action = merge_proposal`` (``node_uuid`` = the absorbed node,
  ``source_uuid`` = the survivor, ``context`` = ``{reason, trigger, similarity}``); and
* the ``p`` uuid on a live MENTIONS surface written at ingest (``entity_uuid`` mentioned by an
  episode, ``proposed_uuid`` the existing entity the mention may refer to).

This service is the read and decision surface over BOTH. ``list_merge_proposals`` groups the two
sources into one row per pair (listing each source once); ``decide_merge_proposal`` answers a
proposal by recording an operator decision through ``MergeCoordinator``.

Invariants this module enforces:

* I3 -- a pair with a direct ``keep_separate`` row, or already unmerged by the journal, is never
  listed nor merged.
* I5 -- no cross-namespace pair is ever listed or decided; a scoped caller cannot see, approve or
  decide a pair outside its silo.
* I6 -- the decision table holds ids only (the coordinator owns that store).
* I7 -- every list read is bounded, and listing mutates nothing.
* I8 -- nothing here changes default behaviour until a caller invokes it.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from menhir.domain.entity_profile import band_rank
from menhir.domain.merge_identity import pair_key
from menhir.domain.namespace import normalize_namespace
from menhir.domain.secret_scrub import redact
from menhir.services import auto_mutation_policy as amp
from menhir.services.entity_profile_service import read_entity_brief
from menhir.services.merge_coordinator import MergeCoordinator

logger = logging.getLogger(__name__)

PERSON_KIND = "person"

#: Fixed scan cap on the ``merge_proposal`` rows a single ``list_merge_proposals`` call returns.
#: The pending_actions table carries no namespace, so out-of-scope rows cannot be filtered in SQL
#: and must not starve in-scope rows: the read is bounded and reports ``truncated`` when the cap is
#: reached, so the caller never reads a truncated scan as an exact (or empty) answer.
SCAN_CAP = 500

#: Upper bound on the pair count a single list call will hydrate with profiles.
MAX_LIST_LIMIT = 25

#: How much of each side's short profile is returned.
PROFILE_NAMES = 3
PROFILE_RELATIONS = 3
PROFILE_SAMPLE_FACTS = 2

#: Batch size for the visibility / kind resolve of proposal entity uuids.
_RESOLVE_BATCH = 200


class ProposalGraphAdapter(Protocol):
    """The graph surface this service reads directly.

    The short profiles also use the entity-profile reads (see ``read_entity_brief``).
    """

    def fetch_identity_proposals(
        self, *, namespace: str | None, limit: int,
        entity_uuids: list[str] | None = None,
    ) -> dict[str, Any]: ...

    def fetch_entity_kinds(self, uuids: list[str], namespace: str) -> dict[str, str]: ...

    def fetch_node_namespaces(self, uuids: list[str]) -> dict[str, str]: ...


#: Pending rows a single ``list_merge_proposals`` call scans at most.
PAGE_SCAN_LIMIT = 5000


def _find_pair_proposal_exact(
    keep_uuid: str, merge_uuid: str, *, namespace: str | None, adapter: ProposalGraphAdapter
) -> dict[str, Any] | None:
    """The current proposal for this exact pair, from either source, or None (exact lookups only).

    ``pending_actions``: one exact ``(node_uuid, action, source_uuid)`` read per direction, so a
    proposal beyond any scan cap is still found. MENTIONS: the ``p`` read restricted to the two
    uuids via ``entity_uuids``, so an unrelated backlog of newest edges cannot hide it. The pending
    read is the primary signal; a pending read failure propagates (a read error must not look like
    no proposal).
    """
    from menhir.infrastructure.pending_actions import PendingActionStore

    store = PendingActionStore()
    for node_uuid, source_uuid in ((keep_uuid, merge_uuid), (merge_uuid, keep_uuid)):
        rows = store.fetch_pair_actions(node_uuid, amp.MERGE_PROPOSAL, source_uuid)
        if rows:
            return {
                "source": "pending_action",
                "pair_key": pair_key(keep_uuid, merge_uuid),
                "similarity": _context_similarity(rows[0].get("context")),
            }
    key = pair_key(keep_uuid, merge_uuid)
    mentions = adapter.fetch_identity_proposals(
        namespace=namespace, limit=SCAN_CAP, entity_uuids=[keep_uuid, merge_uuid]
    )
    for row in mentions.get("proposals") or []:
        survivor, absorbed = _mention_pair_direction(row)
        if pair_key(survivor, absorbed) == key:
            return {"source": "identity_match", "pair_key": key, "similarity": None}
    return None


def _pending_merge_proposals(
    scan_cap: int, *, adapter: ProposalGraphAdapter, namespace: str | None
) -> tuple[list[dict[str, Any]], bool]:
    """Visible ``merge_proposal`` pending rows for the caller, paged past non-person backlog.

    The queue mixes kinds and never empties for a non-person entity, so reading only the oldest
    ``scan_cap`` rows could hide every person proposal forever. This pages ``PAGE_SCAN_LIMIT`` rows
    at a time in the stable ``(created_at, node_uuid)`` order, filtering each page for visibility,
    silo and decisions (I5), until ``scan_cap`` candidates are found or ``PAGE_SCAN_LIMIT`` rows
    have been scanned. ``truncated`` is True when either cap stopped the scan, since rows may remain
    beyond it; the caller then reports no exact total. A read failure propagates (it must not look like "nothing to review").
    """
    from menhir.infrastructure.pending_actions import PendingActionStore

    store = PendingActionStore()
    candidates: list[dict[str, Any]] = []
    scanned = 0
    cursor: tuple[str, str] | None = None
    while True:
        remaining = PAGE_SCAN_LIMIT - scanned
        if remaining <= 0:
            return candidates, True
        page = store.fetch_pending_page(
            amp.MERGE_PROPOSAL, after=cursor, limit=min(SCAN_CAP, remaining)
        )
        if not page:
            return candidates, False
        scanned += len(page)
        candidates.extend(_visible_pending_pairs(adapter, page, namespace=namespace))
        if len(candidates) >= scan_cap:
            return candidates[:scan_cap], True
        cursor = (str(page[-1].get("created_at") or ""), str(page[-1].get("node_uuid") or ""))
        if scanned >= PAGE_SCAN_LIMIT:
            return candidates, True


def _visible_pending_pairs(
    adapter: ProposalGraphAdapter, rows: Sequence[dict[str, Any]], *, namespace: str | None
) -> list[dict[str, Any]]:
    """The page's well-formed rows whose two entities are visible ``person`` entities in one silo.

    A resolve failure propagates: the caller must not read a failed visibility read as "no rows".
    """
    pairs = _immediate_pairs(rows)
    uuids = [uuid for survivor, absorbed, _context in pairs for uuid in (survivor, absorbed)]
    visible = _resolve_visible_persons(adapter, uuids, namespace=namespace)
    namespaces = _normalized_namespaces(adapter, [u for u in uuids if u in visible])
    out: list[dict[str, Any]] = []
    for survivor, absorbed, context in pairs:
        if survivor not in visible or absorbed not in visible:
            continue
        left = namespaces.get(survivor)
        right = namespaces.get(absorbed)
        if left is None or right is None or left != right:
            continue
        out.append({"node_uuid": absorbed, "source_uuid": survivor, "context": context})
    return out


def _immediate_pairs(rows: Sequence[dict[str, Any]]) -> list[tuple[str, str, Any]]:
    """``(survivor, absorbed, context)`` from pending rows whose ``source_uuid`` is present."""
    pairs: list[tuple[str, str, Any]] = []
    for row in rows:
        absorbed = str(row.get("node_uuid") or "")
        survivor = str(row.get("source_uuid") or "")
        if absorbed and survivor and absorbed != survivor:
            pairs.append((survivor, absorbed, row.get("context")))
    return pairs


def _context_similarity(context: object) -> float | None:
    """The finite ``similarity`` number in a pending row's JSON context, else None."""
    if not isinstance(context, str):
        return None
    try:
        parsed = json.loads(context)
    except ValueError:
        return None
    value = parsed.get("similarity") if isinstance(parsed, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _chunks(values: Sequence[str], size: int) -> list[list[str]]:
    return [list(values[i : i + size]) for i in range(0, len(values), size)]


def _resolve_visible_persons(
    adapter: ProposalGraphAdapter, uuids: Iterable[str], *, namespace: str | None
) -> set[str]:
    """The subset of ``uuids`` that are visible ``person`` entities in the caller's silo (batched).

    One ``fetch_entity_kinds`` read per batch: the op already applies the entity-visibility
    predicate and silo scope, so a non-``person`` or unserved row is simply absent (I5).
    """
    wanted = list(dict.fromkeys(str(u) for u in uuids if u))
    visible: set[str] = set()
    for batch in _chunks(wanted, _RESOLVE_BATCH):
        kinds = adapter.fetch_entity_kinds(batch, namespace=namespace)
        for uuid, kind in (kinds or {}).items():
            if str(kind) == PERSON_KIND:
                visible.add(str(uuid))
    return visible


def _normalized_namespaces(
    adapter: ProposalGraphAdapter, uuids: Iterable[str]
) -> dict[str, str]:
    """Normalised namespace of each entity, keyed by uuid (batched)."""
    wanted = list(dict.fromkeys(str(u) for u in uuids if u))
    namespaces: dict[str, str] = {}
    for batch in _chunks(wanted, _RESOLVE_BATCH):
        rows = adapter.fetch_node_namespaces(batch)
        for uuid, ns in (rows or {}).items():
            namespaces[str(uuid)] = normalize_namespace(ns)
    return namespaces


def _mention_pair_direction(row: dict[str, Any]) -> tuple[str, str]:
    """``(survivor, absorbed)`` for a MENTIONS proposal: the proposed (older) entity survives."""
    proposed = str(row.get("proposed_uuid") or "")
    entity = str(row.get("entity_uuid") or "")
    return proposed, entity


def _ensure_group(
    grouped: dict[str, dict[str, Any]], survivor: str, absorbed: str
) -> dict[str, Any] | None:
    """The grouped entry for this pair, created on first sight; None for a malformed pair."""
    if not survivor or not absorbed or survivor == absorbed:
        return None
    key = pair_key(survivor, absorbed)
    entry = grouped.get(key)
    if entry is None:
        entry = {
            "pair_key": key,
            "survivor_uuid": survivor,
            "absorbed_uuid": absorbed,
            "sources": set(),
            "similarity": None,
            "band": None,
            "reasons": set(),
            "namespace": None,
            "name": None,
        }
        grouped[key] = entry
    return entry


def _group_proposals(
    pending_rows: Sequence[dict[str, Any]], mention_rows: Sequence[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """One grouped entry per pair, listing each source that proposed it once.

    ``similarity`` is the highest one recorded by a pending row; ``band`` is the strongest identity
    band and ``reasons`` every reason code recorded on the pair's MENTIONS surfaces.
    """
    grouped: dict[str, dict[str, Any]] = {}

    for survivor, absorbed, context in _immediate_pairs(pending_rows):
        entry = _ensure_group(grouped, survivor, absorbed)
        if entry is not None:
            entry["sources"].add("pending_action")
            similarity = _context_similarity(context)
            if similarity is not None:
                entry["similarity"] = max(similarity, entry["similarity"] or similarity)

    for row in mention_rows:
        survivor, absorbed = _mention_pair_direction(row)
        entry = _ensure_group(grouped, survivor, absorbed)
        if entry is not None:
            entry["sources"].add("identity_match")
            if band_rank(row.get("b")) > band_rank(entry["band"]):
                entry["band"] = row["b"]
            entry["reasons"].update(r for r in row.get("c") or () if isinstance(r, str))
            if entry["namespace"] is None:
                entry["namespace"] = row.get("namespace")
                entry["name"] = row.get("name")

    return grouped


def _visible_candidates(
    adapter: ProposalGraphAdapter,
    grouped: dict[str, dict[str, Any]],
    *,
    namespace: str | None,
) -> list[dict[str, Any]]:
    """I5: keep only pairs whose two entities are visible ``person`` entities in one silo.

    Resolves every side in batches, then compares normalised namespaces for the unscoped caller.
    """
    all_uuids = [
        uuid
        for entry in grouped.values()
        for uuid in (entry["survivor_uuid"], entry["absorbed_uuid"])
    ]
    visible_persons = _resolve_visible_persons(adapter, all_uuids, namespace=namespace)
    namespaces = _normalized_namespaces(adapter, [u for u in all_uuids if u in visible_persons])

    candidates: list[dict[str, Any]] = []
    for entry in grouped.values():
        survivor, absorbed = entry["survivor_uuid"], entry["absorbed_uuid"]
        if survivor not in visible_persons or absorbed not in visible_persons:
            continue
        left = namespaces.get(survivor)
        right = namespaces.get(absorbed)
        if left is None or right is None or left != right:
            continue
        entry["namespace"] = left
        candidates.append(entry)
    return candidates


def list_merge_proposals(
    adapter: ProposalGraphAdapter, *, namespace: str | None, limit: int
) -> dict[str, Any]:
    """List identity proposals from both sources, one row per pair (I7, read-only).

    Combines ``pending_actions`` ``merge_proposal`` rows with the ``p`` proposals on live MENTIONS
    surfaces, grouped by :func:`menhir.domain.merge_identity.pair_key`. Direction: a pending row's
    own ``survivor``/``absorbed``; otherwise the proposed (older) entity survives. Drops a pair with
    a direct ``keep_separate`` row (I3) or one already unmerged by the journal (I3), and keeps only
    pairs whose two entities are visible ``person`` entities in one silo and in scope (I5).

    Returns ``{"proposals": [...], "truncated": bool, "sampled": bool, "total": int | None}``.
    ``truncated`` is True when a pending scan cap was reached; ``sampled`` is True when the
    MENTIONS edge cap was hit. ``total`` is an exact count ONLY when neither cap was hit, otherwise
    ``None`` -- a truncated or sampled scan never reports an exact total.

    At most ``min(limit, MAX_LIST_LIMIT)`` pairs are returned, each with a short profile of both
    sides.
    """
    cap = max(1, min(int(limit), MAX_LIST_LIMIT))

    pending_rows, pending_truncated = _pending_merge_proposals(
        SCAN_CAP, adapter=adapter, namespace=namespace
    )
    # The MENTIONS read is bounded by the pending scan cap so one call can never expand unbounded.
    mentions_read = adapter.fetch_identity_proposals(namespace=namespace, limit=SCAN_CAP)
    mention_rows = list(mentions_read.get("proposals") or [])
    mentions_sampled = bool(mentions_read.get("sampled"))

    grouped = _group_proposals(pending_rows, mention_rows)
    candidates = _visible_candidates(adapter, grouped, namespace=namespace)
    # I3: drop pairs an operator kept separate, and pairs the journal proves were unmerged.
    candidates = _drop_decided(adapter, candidates)

    candidates.sort(key=lambda e: e["pair_key"])
    window = candidates[:cap]
    for entry in window:
        entry["profile"] = _pair_profiles(adapter, entry)

    total = None if (pending_truncated or mentions_sampled) else len(candidates)
    return {
        "proposals": [_serialize(entry) for entry in window],
        "truncated": pending_truncated,
        "sampled": mentions_sampled,
        "total": total,
    }


def _drop_decided(
    adapter: ProposalGraphAdapter, candidates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop candidates with a direct ``keep_separate`` row or a journal-proven unmerge (I3).

    A store or journal read failure propagates: a failed read must not be reported as "no decisions".
    """
    if not candidates:
        return []
    keys = [entry["pair_key"] for entry in candidates]

    from menhir.infrastructure.merge_pair_decisions import MergePairDecisionStore

    kept = {
        str(row["pair_key"])
        for row in MergePairDecisionStore().kept_separate_pairs(keys)
    }

    from menhir.infrastructure.graph_operations import GraphOperationsJournal

    unmerged: set[str] = set()
    journal = GraphOperationsJournal()
    for entry in candidates:
        if journal.pair_unmerge_op_ids(entry["pair_key"]):
            unmerged.add(entry["pair_key"])

    return [
        entry for entry in candidates
        if entry["pair_key"] not in kept and entry["pair_key"] not in unmerged
    ]


def _pair_profiles(
    adapter: ProposalGraphAdapter, entry: dict[str, Any]
) -> dict[str, Any]:
    """A short profile of each side of a pair; one failing side becomes ``None`` for that side.

    Read in the pair's own silo, which is known even when the caller is unscoped.
    """
    namespace = entry["namespace"]
    return {
        "survivor": _short_profile(adapter, entry["survivor_uuid"], namespace=namespace),
        "absorbed": _short_profile(adapter, entry["absorbed_uuid"], namespace=namespace),
    }


def _short_profile(
    adapter: ProposalGraphAdapter, uuid: str, *, namespace: str
) -> dict[str, Any] | None:
    """Names, relations, first/last seen and sample facts for one entity.

    Any read failure yields ``None`` for this side only, so a single missing profile never fails
    the whole list. Nothing here is stored and no model is used.
    """
    try:
        return read_entity_brief(
            adapter, uuid=uuid, namespace=namespace, max_names=PROFILE_NAMES,
            max_relations=PROFILE_RELATIONS, max_facts=PROFILE_SAMPLE_FACTS,
        )
    except Exception:
        logger.warning("merge proposals: profile read failed for one side", exc_info=True)
        return None


def _serialize(entry: dict[str, Any]) -> dict[str, Any]:
    """A JSON-safe row: sets become sorted lists, profiles (already scrubbed) pass through."""
    name = entry["name"]
    return {
        "pair_key": entry["pair_key"],
        "survivor_uuid": entry["survivor_uuid"],
        "absorbed_uuid": entry["absorbed_uuid"],
        "sources": sorted(entry["sources"]),
        "similarity": entry["similarity"],
        "band": entry["band"],
        "reasons": sorted(entry["reasons"]),
        "namespace": entry["namespace"],
        "name": None if name is None else redact(str(name))[0],
        "profile": entry.get("profile"),
    }


# ---------------------------------------------------------------------------- decide

APPROVE = "approve"
KEEP_SEPARATE = "keep_separate"
CLEAR = "clear"
_DECISIONS = (APPROVE, KEEP_SEPARATE, CLEAR)


def decide_merge_proposal(
    adapter: ProposalGraphAdapter,
    coordinator: MergeCoordinator,
    *,
    keep_uuid: str,
    merge_uuid: str,
    decision: str,
    namespace: str | None,
) -> dict[str, Any]:
    """Answer a proposal for the pair ``(keep_uuid, merge_uuid)`` (I5, I6).

    ``keep_uuid`` is the survivor the caller wants kept; ``merge_uuid`` the node absorbed. Both
    entities must be visible ``person`` entities in one silo and in scope; otherwise the call is
    refused with ``reason = "not_found"``.

    ``decision`` is one of ``approve`` / ``keep_separate`` / ``clear``:

    * ``approve`` also requires a proposal for this pair to exist right now -- this tool answers
      proposals, it is not a general merge command. Refused with ``reason = "no_proposal"`` when
      none is currently listed. On success delegates to
      ``coordinator.approve_merge``, passing the similarity the proposal recorded, if any.
    * ``keep_separate`` delegates to ``coordinator.keep_separate``; any in-flight or already-merged
      op id it reports is passed through.
    * ``clear`` removes the direct pair decision. It works even when one entity has since gone,
      respecting the caller's silo using whichever entity is still visible; with neither visible it
      is refused as ``not_found``.

    The returned status dict is ``{"status": "merged"|"kept_separate"|"cleared"|"refused", ...}``,
    with diagnostics limited to uuids and codes.
    """
    if decision not in _DECISIONS:
        return _refused("invalid_decision", keep_uuid=keep_uuid, merge_uuid=merge_uuid,
                        detail={"decision": str(decision)})
    if not keep_uuid or not merge_uuid or keep_uuid == merge_uuid:
        return _refused("not_found", keep_uuid=keep_uuid, merge_uuid=merge_uuid)

    visible = _resolve_visible_persons(adapter, [keep_uuid, merge_uuid], namespace=namespace)
    both_visible = _pair_in_one_silo(adapter, keep_uuid, merge_uuid, visible)

    if decision == CLEAR:
        return _clear_decision(
            coordinator, keep_uuid, merge_uuid, visible=visible, both_visible=both_visible
        )

    if not both_visible:
        return _refused("not_found", keep_uuid=keep_uuid, merge_uuid=merge_uuid)

    if decision == KEEP_SEPARATE:
        return _keep_separate_decision(coordinator, keep_uuid, merge_uuid)

    # approve: a proposal for THIS pair must currently exist.
    proposal = _find_pair_proposal(adapter, keep_uuid, merge_uuid, namespace=namespace)
    if proposal is None:
        return _refused("no_proposal", keep_uuid=keep_uuid, merge_uuid=merge_uuid)

    result = coordinator.approve_merge(
        survivor_uuid=keep_uuid, absorbed_uuid=merge_uuid, similarity=proposal["similarity"]
    )
    if result.get("merged"):
        return {
            "status": "merged",
            "op_id": str(result.get("op_id") or ""),
            "pair_key": pair_key(keep_uuid, merge_uuid),
        }
    return _refused(
        str(result.get("reason") or "refused"),
        keep_uuid=keep_uuid,
        merge_uuid=merge_uuid,
        detail={"op_id": str(result.get("op_id"))} if result.get("op_id") else None,
    )


def _pair_in_one_silo(
    adapter: ProposalGraphAdapter, keep_uuid: str, merge_uuid: str, visible: set[str]
) -> bool:
    """I5: both entities visible ``person`` entities and in one normalised namespace."""
    if keep_uuid not in visible or merge_uuid not in visible:
        return False
    namespaces = _normalized_namespaces(adapter, [keep_uuid, merge_uuid])
    left = namespaces.get(keep_uuid)
    return left is not None and left == namespaces.get(merge_uuid)


def _clear_decision(
    coordinator: MergeCoordinator,
    keep_uuid: str,
    merge_uuid: str,
    *,
    visible: set[str],
    both_visible: bool,
) -> dict[str, Any]:
    """``clear``: works with one entity gone, but never for a pair the caller cannot see at all."""
    if not both_visible and not (keep_uuid in visible or merge_uuid in visible):
        return _refused("not_found", keep_uuid=keep_uuid, merge_uuid=merge_uuid)
    removed = coordinator.clear_decision(keep_uuid, merge_uuid)
    return {
        "status": "cleared",
        "pair_key": pair_key(keep_uuid, merge_uuid),
        "removed": bool(removed),
    }


def _keep_separate_decision(
    coordinator: MergeCoordinator, keep_uuid: str, merge_uuid: str
) -> dict[str, Any]:
    """``keep_separate``: pass through any in-flight or already-merged op id the coordinator reports."""
    result = coordinator.keep_separate(keep_uuid, merge_uuid)
    status: dict[str, Any] = {
        "status": "kept_separate",
        "pair_key": pair_key(keep_uuid, merge_uuid),
    }
    if result.get("in_flight_op_id"):
        status["in_flight_op_id"] = str(result["in_flight_op_id"])
    if result.get("already_merged_op_id"):
        status["already_merged_op_id"] = str(result["already_merged_op_id"])
    return status


def _find_pair_proposal(
    adapter: ProposalGraphAdapter, keep_uuid: str, merge_uuid: str, *, namespace: str | None
) -> dict[str, Any] | None:
    """The current proposal for this exact pair, from either source, or None.

    Uses exact lookups only (an ``(node_uuid, action, source_uuid)`` read per direction, and the
    ``p`` read restricted to the two uuids), so neither an unrelated pending backlog nor a newest-
    edge window can hide this pair's own proposal.
    """
    return _find_pair_proposal_exact(
        keep_uuid, merge_uuid, namespace=namespace, adapter=adapter
    )


def _refused(
    reason: str, *, keep_uuid: str, merge_uuid: str, detail: dict[str, Any] | None = None
) -> dict[str, Any]:
    """A refusal status dict. Diagnostics are limited to uuids and codes."""
    status: dict[str, Any] = {
        "status": "refused",
        "reason": reason,
        "keep_uuid": str(keep_uuid),
        "merge_uuid": str(merge_uuid),
    }
    if detail:
        status["diagnostics"] = detail
    return status


__all__ = [
    "APPROVE",
    "CLEAR",
    "KEEP_SEPARATE",
    "MAX_LIST_LIMIT",
    "PAGE_SCAN_LIMIT",
    "PERSON_KIND",
    "SCAN_CAP",
    "decide_merge_proposal",
    "list_merge_proposals",
]
