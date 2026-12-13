"""Counter, timeline, and admission-audit view kinds.

Part of menhir.infrastructure.view_models; re-exported by that facade.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4
from menhir.infrastructure.view_models_core import (
    _COUNT_TOKEN, _dumps_payload, ViewAudience, ViewKind, _fmt, _counter_summary, _counter_retrieval_text, _timeline_surface, _timeline_sig, _render_timeline,
)

class CounterKind(ViewKind):
    """kind='counter' (QuantState): a scalar (subject, counter) -> value, supersedable by value."""

    name = "counter"
    lww_register = True  # a current-total register: newer valid_at wins (fold-algebra Law 1)
    read_fields = ("n.uuid AS uuid, n.view_subject AS subject, n.qs_counter AS counter, "
                   "n.view_value AS value, toString(n.valid_at) AS valid_at")

    def audience(self, payload: dict[str, Any]) -> ViewAudience:
        return ViewAudience.RECALL

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return str(payload["counter"])

    def signature(self, payload: dict[str, Any]) -> str:
        return _fmt(float(payload["value"]))

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        counter = str(payload["counter"]); value = float(payload["value"])
        n_eps = len(payload.get("episode_uuids") or [])
        name = _counter_retrieval_text(subject, counter, value)
        return name, _counter_summary(subject, payload, n_eps)

    def summary_template(self, subject: str, payload: dict[str, Any]) -> str | None:
        return _counter_summary(subject, payload, _COUNT_TOKEN)

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        counter = str(payload["counter"]); value = float(payload["value"])
        return {
            "view_value": value,
            # back-compat mirror: pre-View readers/queries keyed on is_quantstate/qs_* keep working
            "is_quantstate": True, "qs_key": key, "qs_subject": subject.strip(),
            "qs_counter": counter.strip(), "qs_value": value, "qs_current": True,
        }

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"uuid": row.get("uuid"), "subject": row.get("subject"),
                "counter": row.get("counter"), "value": row.get("value"),
                "valid_at": row.get("valid_at")}


class TimelineKind(ViewKind):
    """kind='timeline': an ordered event list for a subject, supersedable by the set of events.
    Entries are normalized ONCE by the wrapper (`record_timeline`) before reaching these methods.
    The value is an ordered list of `{when, what, episode_uuid}` -- `key_discriminator` ==
    'timeline', ordered (when, what) signature, subject-only surface/render. (The predicate/domain
    event-lane mode was removed when the event-history lane was archived.)"""

    name = "timeline"
    read_fields = ("n.uuid AS uuid, n.view_subject AS subject, n.view_value AS count, "
                   "n.view_payload AS payload, toString(n.valid_at) AS valid_at")

    def subtype(self, payload: dict[str, Any]) -> str:
        return "legacy_timeline"

    def audience(self, payload: dict[str, Any]) -> ViewAudience:
        return ViewAudience.OPERATOR

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return "timeline"

    def signature(self, payload: dict[str, Any]) -> str:
        return _timeline_sig(payload["entries"])

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        entries = payload["entries"]
        return _timeline_surface(subject, entries), _render_timeline(subject, entries)

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        entries = payload["entries"]
        return {"view_value": float(len(entries)),
                "view_payload": _dumps_payload(entries)}

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        out = {"uuid": row.get("uuid"), "subject": row.get("subject"),
               "count": row.get("count"), "valid_at": row.get("valid_at")}
        out["entries"] = json.loads(row.get("payload") or "[]")
        return out

    def episode_uuids(self, payload: dict[str, Any]) -> list[str]:
        return [str(e["episode_uuid"]) for e in payload["entries"] if e.get("episode_uuid")]

    def valid_at(self, payload: dict[str, Any]) -> str | None:
        entries = payload["entries"]
        return entries[-1]["when"] if entries else None


class AdmissionAuditKind(ViewKind):
    """kind='admission_audit': a record of an admission verdict on a user-tier claim.
    Payload: {requested_source, effective_source, granted, turn_evidence_uuid, reason, verdict_id}.
    Every verdict creates a new row (#622): the signature is the per-verdict ``verdict_id``, so two
    identical denials are two records. A retry of one verdict reuses its id, so a retry after a
    write that did commit refreshes that row instead of duplicating it.
    """

    name = "admission_audit"
    lww_register = False  # Every audit entry is a separate event, not a value register.
    # The writer stores turn_evidence_uuid only while holding the turn's namespace fence and
    # seeing the turn live, so it serializes with that turn's erasure (#623).
    guards_turn_evidence_uuid = True
    read_fields = (
        "n.uuid AS uuid, n.view_subject AS subject, n.view_value AS granted, "
        "n.requested_source AS requested_source, n.effective_source AS effective_source, "
        "n.reason AS reason, n.turn_evidence_uuid AS turn_evidence_uuid, "
        "toString(n.valid_at) AS valid_at"
    )

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return "admission_audit"

    def signature(self, payload: dict[str, Any]) -> str:
        # One verdict, one signature. Not derived from turn_evidence_uuid, so view_sig never
        # carries a trace of a turn that is later erased.
        verdict_id = str(payload.get("verdict_id") or "").strip()
        return verdict_id or uuid4().hex

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        granted = bool(payload.get("granted", False))
        requested = str(payload.get("requested_source", ""))
        effective = str(payload.get("effective_source", ""))
        reason = str(payload.get("reason", ""))
        status = "granted" if granted else "denied"
        name = f"Admission {status}: {subject} claimed {requested}"
        summary = (
            f"Admission verdict for {subject}: requested {requested} tier, "
            f"effective {effective} ({status}). Reason: {reason}"
        )
        return name, summary

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "view_value": float(bool(payload.get("granted", False))),
            "requested_source": str(payload.get("requested_source", "")),
            "effective_source": str(payload.get("effective_source", "")),
            "reason": str(payload.get("reason", "")),
            "admission_verdict_id": str(payload.get("verdict_id") or "") or None,
            "turn_evidence_uuid": (
                str(payload["turn_evidence_uuid"]) if payload.get("turn_evidence_uuid") else None
            ),
        }

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "uuid": row.get("uuid"),
            "subject": row.get("subject"),
            "granted": bool(row.get("granted")),
            "requested_source": row.get("requested_source"),
            "effective_source": row.get("effective_source"),
            "reason": row.get("reason"),
            "turn_evidence_uuid": row.get("turn_evidence_uuid"),
            "valid_at": row.get("valid_at"),
        }
