"""Compact memory/scored-item and flagged-pin formatting.

Part of menhir.mcp.formatters; re-exported by that facade.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any
from menhir.domain.bootstrap_scope import WORKSPACE_BOOTSTRAP_PREFIX
from menhir.domain.models import ProcessingState
from menhir.domain.recall_provenance import provenance_label
from menhir.domain.recall_visibility import memory_lifecycle_note
from menhir.domain.utils import excerpt
from menhir.domain.value_change import ValueChange, as_value_change
from menhir.domain.verbatim_skip_status import VERBATIM_SKIPPED_SUBSTAGE, overlay_effective_status
from menhir.services.stale_labeling import (
    STALE_ACTION, STALE_ACTION_OUTDATED, STALE_ADVISORY, STALE_ADVISORY_OUTDATED, STALE_ADVISORY_STILL_VALID,
)
from menhir.mcp.formatters_core import logger, _parse_graph_datetime

async def _project_skipped_memory_rows(
    backend: Any, rows: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Make a memory row's processing status the one ``effective_processing_row`` reports.

    Memory rows (``MEMORY_RETURN_FIELDS``) carry the client's own READY, which for a
    verbatim-skipped episode means "never extract this row", not "extracted". Only such rows
    are looked up again, by the uuid the caller's scoped read already returned.
    """
    out: list[dict[str, object]] = []
    for row in rows:
        if (
            row.get("uuid")
            and row.get("processing_state") == ProcessingState.READY
            and row.get("processing_substage") == VERBATIM_SKIPPED_SUBSTAGE
        ):
            row = overlay_effective_status(
                row, await backend.fetch_episode_processing(str(row["uuid"]))
            )
        out.append(row)
    return out


def _stale_reason_for_row(row: dict[str, object], *, now_utc: datetime) -> str | None:
    state = str(row.get("processing_state") or "")
    if state != ProcessingState.ENRICHING:
        return None

    lease_expires = _parse_graph_datetime(row.get("processing_lease_expires_at"))
    owner = row.get("processing_owner")
    if lease_expires is None:
        return "missing_lease"
    if lease_expires < now_utc:
        return "lease_expired"
    if owner is None:
        return "missing_owner"
    return None


def _compact_json(payload: dict[str, object]) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=True, default=str)


def _memory_lifecycle_fields(row: object) -> dict[str, object]:
    """Preserve existing state fields and annotate history on every serialized read."""
    fields = {key: _tf(row, key) for key in ("status", "artifact_status", "superseded_by")}
    note = memory_lifecycle_note(**fields)
    result = {key: value for key, value in fields.items() if value is not None}
    if note:
        result["lifecycle_note"] = note
    return result


def _compact_memory_item(row: dict[str, object], *, tag: str) -> dict[str, object]:
    item = {
        **_memory_lifecycle_fields(row),
        "uuid": row.get("uuid"),
        "name": row.get("name") or row.get("uuid") or "(unnamed)",
        "scope": row.get("scope") or "UNKNOWN",
        "type": row.get("type") or "UNKNOWN",
        "tag": tag,
        "summary": excerpt(row.get("summary") or row.get("content")),
    }
    if row.get("preference_scope"):
        item["preference_scope"] = row["preference_scope"]
    if row.get("similarity") is not None:
        item["similarity"] = row.get("similarity")
    item.update(changed_value_labels(row.get("changed_values")))
    if provenance_label(row.get("provenance")) is not None:  # non-user items only
        item["provenance"] = row.get("provenance")
    # Stale-anchor advisory: pass through when the recall service labeled this item.
    stale_info = row.get("stale_anchor_info")
    if stale_info is not None:
        item["stale_anchor"] = stale_info.get("stale_anchor", False)
        if stale_info.get("stale_anchor"):
            item["stale_reason"] = stale_info.get("stale_reason")
            item["dirty_at"] = stale_info.get("dirty_at")
            item["anchored_at"] = stale_info.get("anchored_at")
            item["path"] = stale_info.get("path")
            action, advisory = _resolve_stale_advisory(stale_info)
            item["stale_action"] = action
            item["stale_advisory"] = advisory
            verification = stale_info.get("stale_verification")
            if verification:
                item["stale_verification"] = verification
    return item


_FLAGGED_PIN_TEXT_LIMIT = 1_000


def _flagged_pin_item(row: dict[str, object]) -> dict[str, object]:
    """Keep the original pin wording within a bounded startup payload."""
    item = _compact_memory_item(row, tag="flagged")
    text = row.get("content")
    if not isinstance(text, str) or not text.strip():
        text = row.get("summary")
    if isinstance(text, str) and text.strip():
        clipped = len(text) > _FLAGGED_PIN_TEXT_LIMIT
        item["summary"] = f"{text[:_FLAGGED_PIN_TEXT_LIMIT - 1]}…" if clipped else text
        if clipped:
            item["summary_truncated"] = True
    # `scope`/`type` describe the node's lifecycle (usually SESSION/EPISODIC for a pin);
    # these say which startup scope pinned it and how it ranks there.
    item["pin_scope"] = row.get("bootstrap_scope")
    item["pin_priority"] = int(row.get("pin_priority") or 0)
    return item


async def _workspace_pin_fields(
    backend: Any,
    selection: str,
    *,
    workspace: str | None,
    namespace: str | None,
) -> dict[str, object]:
    """Report a workspace's own pin count, so a mistyped key is not silently general-only."""
    if not selection.startswith(WORKSPACE_BOOTSTRAP_PREFIX):
        return {}
    try:
        counts = await backend.fetch_flagged_pin_counts(
            workspace=workspace, namespace=namespace
        )
        count: int | None = int(dict(counts).get(selection, 0))
    except Exception:
        # Advisory only: the pins and receipt above are already complete. An older server
        # lacks this operation; that is "unknown", never "zero".
        logger.warning("could not count workspace pins for %s", selection, exc_info=True)
        count = None
    fields: dict[str, object] = {"workspace_pin_count": count}
    if count == 0:
        fields["workspace_notice"] = (
            f"No pins are scoped to {selection}; only general pins were returned. "
            "Check the workspace key."
        )
    elif count is None:
        fields["workspace_notice"] = (
            f"Could not count pins scoped to {selection}; the returned pins are unaffected."
        )
    return fields


def _flagged_pin_counts(version: str, selection: str, returned_count: int) -> dict[str, object]:
    """Reuse the scoped count in the receipt fingerprint without another graph read."""
    # A workspace key itself can contain colons.
    version_fields = version.rsplit(":", 2)
    total = None
    if len(version_fields) == 3 and version_fields[0] == selection:
        count = version_fields[1]
        if count.isdecimal():
            total = int(count)
    if total is not None and total < returned_count:
        # The set can change between fetching the rows and computing the receipt.
        total = None
    return {
        "flagged_count": returned_count,
        "flagged_total": total,
        "truncated": total > returned_count if total is not None else None,
    }


def _bd(breakdown: object | None, key: str) -> float:
    """Extract a breakdown value that may be a dict (from JSON round-trip) or a dataclass."""
    if breakdown is None:
        return 0.0
    if isinstance(breakdown, dict):
        return float(breakdown.get(key, 0.0) or 0.0)
    return float(getattr(breakdown, key, 0.0) or 0.0)


def _tf(fact: object, key: str) -> object:
    """Extract a temporal-fact value that may be a dict (post-asdict JSON round-trip) or a dataclass.

    The MCP recall path serializes RecallResult via asdict() before this formatter
    runs, so each temporal fact arrives as a plain dict; direct paths may pass the
    TemporalFact dataclass. Mirror _bd and tolerate both.
    """
    if isinstance(fact, dict):
        return fact.get(key)
    return getattr(fact, key, None)


def _resolve_stale_advisory(stale_info: dict[str, object]) -> tuple[str, str]:
    """Return (action, advisory) for a stale item, adjusted by verification outcome."""
    action: str = STALE_ACTION
    advisory: str = STALE_ADVISORY
    verification = stale_info.get("stale_verification")
    if verification and isinstance(verification, dict):
        outcome = str(verification.get("outcome") or "")
        if outcome == "still_valid":
            advisory = STALE_ADVISORY_STILL_VALID
        elif outcome == "outdated":
            action = STALE_ACTION_OUTDATED
            advisory = STALE_ADVISORY_OUTDATED
    return action, advisory


def changed_value_labels(
    changes: Iterable[ValueChange | Mapping[str, object]] | None, spelled: set[str] | None = None,
) -> dict[str, list[str]]:
    """``{"changed_values": [...]}`` as short sentences, or nothing when no stated value changed.

    ``spelled`` collects the changes one response has given in full; a repeat names only the later value.
    """
    spelled = set() if spelled is None else spelled
    labels = []
    for change in map(as_value_change, changes or ()):
        labels.append(change.short_label if change.label in spelled else change.label)
        spelled.add(change.label)
    return {"changed_values": labels} if labels else {}


def _brief_replaced_fact(tf: object) -> dict[str, object]:
    """A replaced fact nobody asked for: what it says, on which days it held, and that it was replaced."""
    return {"fact": _tf(tf, "fact"), "temporal_role": _tf(tf, "temporal_role"),
            **{key: str(_tf(tf, key))[:10] for key in ("valid_at", "invalid_at") if _tf(tf, key)}}


def _with_corroborated(tf: object, fact: dict[str, object]) -> dict[str, object]:
    if _tf(tf, "corroborated"):
        fact["corroborated"] = True
    return fact


def _compact_scored_item(
    scored: object, compact: bool = False, *, spelled: set[str] | None = None,
) -> dict[str, object]:
    breakdown = getattr(scored, "breakdown", None)
    sim_raw = _bd(breakdown, "semantic_similarity")
    relevance = "high" if sim_raw >= 0.7 else "medium" if sim_raw >= 0.4 else "low"
    item: dict[str, object] = {
        **_memory_lifecycle_fields(scored),
        "uuid": getattr(scored, "uuid", None),
        "name": getattr(scored, "name", None),
        **changed_value_labels(getattr(scored, "changed_values", None), spelled),
        "scope": getattr(scored, "scope", None),
        "score": round(float(getattr(scored, "final_score", 0.0) or 0.0), 3),
        "relevance": relevance,
        "summary": excerpt(getattr(scored, "summary", None) or getattr(scored, "content", None)),
        "retrieval_score": round(
            float(getattr(scored, "retrieval_score", sim_raw) or 0.0), 6
        ),
        "retrieval_score_kind": getattr(
            getattr(scored, "retrieval_score_kind", "graphiti_rrf"),
            "value",
            getattr(scored, "retrieval_score_kind", "graphiti_rrf"),
        ),
        "relevance_basis": "rank_score_threshold_not_similarity",
    }
    if preference := getattr(scored, "preference_scope", None):
        item["preference_scope"] = preference
    # Frontier warden gate: a FLAG label (historical/conflict/uncertain) is decision-relevant,
    # so it is kept even in compact mode. Absent on the old path (None) -> omitted.
    warden_label = getattr(scored, "warden_label", None)
    if warden_label:
        item["warden_label"] = warden_label
        # Every label that applies; a row without the array has just its single label.
        labels = getattr(scored, "warden_labels", None) or (warden_label,)
        item["warden_labels"] = [str(getattr(label, "value", label)) for label in labels]
    if getattr(scored, "needs_review", False):
        item["needs_review"] = True
        item["review_reason"] = getattr(scored, "review_reason", None)
        item["review_flagged_at"] = getattr(scored, "review_flagged_at", None)
        item["review_advisory"] = "Verify the source before asserting this memory as current truth."
    evidence = getattr(scored, "verifier_evidence", ())
    if evidence:
        item["verifier_evidence"] = [asdict(e) if is_dataclass(e) else dict(e) for e in evidence]
    # Phase 4a.4/4c: the deterministically-injected current scalar_state View is the authoritative
    # CURRENT value for a surfaced slot. Marked so the consumer leads with it (the other observations
    # are its history/provenance). Decision-relevant -> kept even in compact mode.
    if getattr(scored, "is_scalar_authority", False):
        item["is_scalar_authority"] = True
    # Two-tier self: which self tier this entity is (only with MENHIR_INFERRED_SELF_MODE on).
    self_tier = getattr(scored, "self_tier", None)
    if self_tier:
        item["self_tier"] = self_tier
    # Hook Center stale-anchor metadata: present only when the recall service
    # performed stale labeling (stale_anchor_info is a dict). Always includes
    # "stale_anchor": true|false. Additional fields for stale items:
    # stale_reason, dirty_at, anchored_at, path.
    stale_info = getattr(scored, "stale_anchor_info", None)
    if stale_info is not None:
        item["stale_anchor"] = stale_info.get("stale_anchor", False)
        if stale_info.get("stale_anchor"):
            item["stale_reason"] = stale_info.get("stale_reason")
            item["dirty_at"] = stale_info.get("dirty_at")
            item["anchored_at"] = stale_info.get("anchored_at")
            item["path"] = stale_info.get("path")
            action, advisory = _resolve_stale_advisory(stale_info)
            item["stale_action"] = action
            item["stale_advisory"] = advisory
            verification = stale_info.get("stale_verification")
            if verification:
                item["stale_verification"] = verification
    # Source/world time changes answer selection, so it is decision-relevant and survives compact
    # mode. Belief-time fields stay explicit and never stand in for an absent valid_at.
    temporal_facts_raw = [
        tf for tf in getattr(scored, "temporal_facts", None) or ()
        if not (_tf(tf, "unrequested") and _tf(tf, "later_value"))  # changed_values says it already.
    ]
    if temporal_facts_raw:
        item["temporal_facts"] = [
            _brief_replaced_fact(tf) if _tf(tf, "unrequested") else
            _with_corroborated(tf, _with_event_time({
                "fact": _tf(tf, "fact"),
                "valid_at": _tf(tf, "valid_at"),
                "invalid_at": _tf(tf, "invalid_at"),
                "created_at": _tf(tf, "created_at"),
                "expired_at": _tf(tf, "expired_at"),
                "is_current_belief": _tf(tf, "is_current_belief"),
                "temporal_role": _tf(tf, "temporal_role"),
                # Rung 1C: render happened-time (world) vs learned-time (belief) legibly.
                "when": _format_when(tf),
            }, tf))
            for tf in temporal_facts_raw
        ]
    # Who recorded it: emitted only for non-user items, so user-stated output is unchanged.
    provenance = getattr(scored, "provenance", None)
    if provenance_label(provenance) is not None:
        item["provenance"] = provenance
    if compact:
        # Drop explainability/diagnostic fields the LLM does not act on. The
        # decision-relevant fields (score, scope, relevance) are retained.
        return item
    item["type"] = getattr(scored, "memory_type", None)
    item["breakdown"] = {
        "sim": round(sim_raw, 3),
        "adj": round(_bd(breakdown, "adjacency_bonus"), 3),
        "rec": round(_bd(breakdown, "recency_bonus"), 3),
        "prom": round(_bd(breakdown, "prominence_bonus"), 3),
    }
    return item


def _with_event_time(item: dict, tf: object) -> dict:
    """Adds ``said_at`` and ``later_value`` only when set, else unchanged."""
    for key in ("said_at", "later_value"):
        value = _tf(tf, key)
        if value:
            item[key] = value
    return item


def _format_when(tf: object) -> str:
    """Rung 1C: a compact happened-vs-learned phrase for one temporal fact.

    happened = world time (valid_at..invalid_at); learned = belief time
    (created_at, and expired_at when superseded). Keeps the LLM from conflating
    'when it was true' with 'when we found out'.
    """
    valid_at = _tf(tf, "valid_at")
    invalid_at = _tf(tf, "invalid_at")
    created_at = _tf(tf, "created_at")
    expired_at = _tf(tf, "expired_at")

    if invalid_at:
        happened = f"happened {valid_at or '?'} until {invalid_at}"
    elif valid_at:
        happened = f"happened from {valid_at}"
    else:
        happened = "happened (time unstated)"

    if expired_at:
        # Still current, or not started yet: the replacement is known but starts later.
        ahead = _tf(tf, "temporal_role") in ("current_belief", "future")
        ended = "replacement learned" if ahead else "superseded"
        learned = f"learned {created_at or '?'}, {ended} {expired_at}"
    elif created_at:
        learned = f"learned {created_at}"
    else:
        learned = "learned (time unstated)"

    return f"{happened}; {learned}"
