"""ViewKind base, enums, and shared helpers for the view-model modules.

Part of menhir.infrastructure.view_models; re-exported by that facade.
"""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from menhir.domain.exact_json import dumps_exact
from menhir.domain.temporal import parse_iso8601

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]


logger = logging.getLogger("menhir.infrastructure.view_models")


_COUNT_TOKEN = "__N__"


_SHARED_STAMPS = (
    "type: 'SEMANTIC', scope: 'PERSISTENT', freshness: 'ACTIVE', user_flagged: false, "
    "edge_count: 0, sharpness: 0.0"
)


def _dumps_payload(obj: Any) -> str:
    """View payload JSON: Decimal values (typed money/number scalars) as exact JSON numbers."""
    return dumps_exact(obj, ensure_ascii=False)


class ViewClass(Enum):
    """Storage class for a View node (Metric plan Part A).

    FACT  -> :Entity, a recallable memory (counters, timelines, verifier registers).
    METRIC -> :Metric, operator-only instrumentation, excluded from semantic recall BY LABEL
              (recall matches :Entity), and never carrying a name_embedding or MENTIONS.

    The two classes share the entire versioning machinery (view_key/view_sig/view_current/
    SUPERSEDES); the only differences are the node label, the type stamp, and provenance.
    """

    FACT = "FACT"
    METRIC = "METRIC"


class ViewAudience(Enum):
    """Consumer audience for a materialized View.

    ``RECALL`` Views may enter generic semantic recall once the remaining lifecycle gates pass.
    ``OPERATOR`` Views remain addressable through explicit inspection surfaces but must never enter
    agent context merely because they are stored as ``:Entity`` nodes.
    """

    RECALL = "RECALL"
    OPERATOR = "OPERATOR"


_CLASS_LABELS: dict[ViewClass, str] = {ViewClass.FACT: "Entity", ViewClass.METRIC: "Metric"}


def _label_for(view_class: ViewClass) -> str:
    """The allowlisted Cypher label literal for a ViewClass. Raises on anything unknown."""
    label = _CLASS_LABELS.get(view_class)
    if label is None:
        raise ValueError(f"unknown ViewClass {view_class!r}")
    return label


class ViewKind(ABC):
    """One memory type's complete definition: value slot, retrieval surface, idempotency
    signature, and read projection. The repository supplies the shared shape; a kind supplies
    only what makes it that kind. Payloads are plain dicts (kwargs the wrapper collected)."""

    #: the discriminator stored as `view_kind` and used in the `view_key`
    name: str

    #: LWW-register semantics (fold-algebra Law 1 / EXTREME(valid_at)): the current version is the
    #: one with the greatest world-time `valid_at`, so a temporally-OLDER event must not overwrite
    #: it. True for value registers (counter). False for set/list kinds (timeline), whose
    #: supersession is driven by the signature (the whole set changed), not by which arrived latest.
    lww_register: bool = False

    #: False: the surface text goes to view_name/view_summary and name/summary stay empty, so the
    #: node adds no terms to Graphiti's shared :Entity full-text index (node_name_and_summary).
    #: Every version stays an :Entity; only its keyword-index footprint changes.
    keyword_indexed: bool = True

    #: True: the kind's ``turn_evidence_uuid`` property is written only under the turn's namespace
    #: fence while the turn is live (see ``_write_version``), never through ``write_props`` alone.
    guards_turn_evidence_uuid: bool = False

    @abstractmethod
    def key_discriminator(self, payload: dict[str, Any]) -> str:
        """The per-subject key segment (`ns::subject::<this>`). Constant for single-slot kinds
        (timeline), value-bearing for keyed kinds (a counter's counter name)."""

    @abstractmethod
    def signature(self, payload: dict[str, Any]) -> str:
        """Idempotency key: equal signature => no-op (refresh provenance only); different =>
        supersede. Counter = the value; timeline = a hash of the ordered events."""

    @abstractmethod
    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        """(name, summary): the BM25/embedding recall surface + the human-readable body. This is
        what makes the View findable by a natural-language query."""

    def summary_template(self, subject: str, payload: dict[str, Any]) -> str | None:
        """The kind's summary with `_COUNT_TOKEN` where the supporting-event count goes, or None if
        the summary does not quote that count.

        Only used by the unchanged-value provenance refresh (plan D2): the union of episode UUIDs is
        computed inside Cypher, so the final count is not known in Python — the count is substituted
        into this template server-side. A kind that returns None keeps its summary as written."""
        return None

    @abstractmethod
    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The value slot (+ any compat mirror) merged onto the node. Must NOT set the shared
        view_* identity props — `_write_version` owns those."""

    #: RETURN columns for a current-version fetch. Defined ONCE per kind (was duplicated in the
    #: old per-kind fetch queries), consumed by `_fetch_current`.
    read_fields: str

    @abstractmethod
    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        """Map a fetched row (shaped by `read_fields`) to the kind's public dict."""

    # -- shared defaults; a kind overrides only if it differs ---------------------------------
    def subtype(self, payload: dict[str, Any]) -> str:
        """Return the payload-aware semantic subtype stored on the View.

        Most kinds have one subtype and therefore use their kind name. Timeline overrides this
        because legacy subject-only timelines and query-sufficient event lanes have different
        audiences despite sharing the same storage kind.
        """
        return self.name

    def audience(self, payload: dict[str, Any]) -> ViewAudience:
        """Return the payload-aware consumer audience, failing closed by default."""
        return ViewAudience.OPERATOR

    def view_subtype(self, payload: dict[str, Any]) -> str:
        """Named stamp accessor used by persistence writers."""
        return self.subtype(payload)

    def view_audience(self, payload: dict[str, Any]) -> ViewAudience:
        """Named stamp accessor used by persistence writers."""
        return self.audience(payload)

    def view_stamps(
        self, payload: dict[str, Any], *, view_class: ViewClass = ViewClass.FACT
    ) -> dict[str, str]:
        """Return the complete lifecycle classification stamped on one View version.

        Metrics are operator-only regardless of the underlying kind. This keeps a metric counter
        from inheriting the recall audience of a FACT counter while preserving one shared kind.
        """
        audience = (
            ViewAudience.OPERATOR
            if view_class is ViewClass.METRIC
            else self.view_audience(payload)
        )
        return {
            "view_class": view_class.value,
            "view_subtype": self.view_subtype(payload),
            "view_audience": audience.value,
        }

    def episode_uuids(self, payload: dict[str, Any]) -> list[str]:
        return [str(u) for u in (payload.get("episode_uuids") or [])]

    def valid_at(self, payload: dict[str, Any]) -> str | None:
        return payload.get("valid_at")


def normalize_history_entry(entry: Any, *, index: int | None = None) -> dict[str, Any]:
    """Normalize a HistoryEntry or arbitrary Mapping before any View/Cypher write.

    This is intentionally the one boundary shared by the JSON payload writer and the
    destructive HISTORY_ENTRY redraw.  In particular, validation happens before the redraw
    query can delete existing edges.
    """
    if isinstance(entry, Mapping):
        get = entry.get
    else:
        get = lambda name, default=None: getattr(entry, name, default)

    label = f"scalar_history entry {index}" if index is not None else "scalar_history entry"
    assertion_id = str(get("assertion_id", "") or "").strip()
    if not assertion_id:
        raise ValueError(f"{label} has a blank assertion_id")
    valid_at = str(get("valid_at", "") or "").strip()
    if not valid_at:
        raise ValueError(f"{label} has a blank valid_at")

    return {
        "assertion_id": assertion_id,
        "operation": str(get("operation", "") or "").strip(),
        "value": get("value"),
        "value_json": get("value_json"),
        "valid_at": valid_at,
        "episode_uuid": str(get("episode_uuid", "") or "").strip(),
        "turn_id": str(get("turn_id", "") or "").strip(),
        "evidence_tier": str(get("evidence_tier", "") or "").strip(),
        "stated_span": str(get("stated_span", "") or ""),
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_episode_uuids(episode_uuids: Any) -> list[str]:
    """The durable provenance list's canonical form (plan D1): sorted, deduplicated, no blanks.
    Sorted+dedup is what makes `supporting_event_count` an exact, order-independent length and lets
    the Cypher-side union be compared against the Python-side one."""
    return sorted({str(u).strip() for u in (episode_uuids or []) if str(u or "").strip()})


def _checked_template(kind: ViewKind, subject: str, payload: dict[str, Any], summary: str,
                      n_eps: int) -> str | None:
    """The kind's summary template, but ONLY if it provably reconstructs the summary just rendered.

    The template mechanism assumes `_COUNT_TOKEN` appears exactly where the count goes and nowhere
    else. A subject or counter whose text literally contains the token would break that assumption
    and let Cypher rewrite part of the fact's own summary text. So the invariant is checked here
    rather than trusted: substitute the real count back in and require it to reproduce the rendered
    summary byte-for-byte. If it does not, the template is discarded -- the provenance refresh then
    leaves `summary`/`content` alone (a slightly stale count) instead of corrupting them."""
    tpl = kind.summary_template(subject, payload)
    if tpl is None:
        return None
    if tpl.replace(_COUNT_TOKEN, str(n_eps)) != summary:
        logger.warning(
            "view summary template does not reconstruct the summary for %r/%r; "
            "skipping count refresh (does the text contain %r?)",
            subject, kind.name, _COUNT_TOKEN,
        )
        return None
    return tpl


def _log_missing_episodes(node_uuid: str, stored: list[str], missing: list[str]) -> None:
    """One structured line per write when provenance points at episodes that no longer exist
    (plan D3). Missing UUIDs are KEPT and keep counting -- the fact really was supported by them --
    so this is the only place that gap becomes visible. Sample is bounded."""
    if not missing:
        return
    logger.info(
        "view provenance: %d/%d supporting episodes missing for view %s (sample=%s)",
        len(missing), len(stored), node_uuid, missing[:5],
    )


_parse_dt = parse_iso8601


def _is_older(candidate: Any, current: Any) -> bool:
    """True iff `candidate` valid_at is strictly earlier than `current` valid_at. Both parsed
    tolerantly; a naive timestamp is treated as UTC. Unparseable on either side -> False (do not
    skip — fail open to the pre-guard behavior)."""
    a, b = _parse_dt(candidate), _parse_dt(current)
    if a is None or b is None:
        return False
    if (a.tzinfo is None) != (b.tzinfo is None):
        a = a.replace(tzinfo=timezone.utc) if a.tzinfo is None else a
        b = b.replace(tzinfo=timezone.utc) if b.tzinfo is None else b
    return a < b


def _fmt(v: float) -> str:
    return str(int(v)) if float(v) == int(v) else str(v)


def _day(when: str) -> str:
    return str(when)[:10]


def _counter_summary(subject: str, payload: dict[str, Any], n_events: Any) -> str:
    """The counter's human-readable body. `n_events` is either the real supporting-event count or
    `_COUNT_TOKEN` (rendering a template Cypher fills in) — one formatter, so the summary written on
    the CREATE path and the one rewritten by the provenance refresh can never drift apart."""
    counter = str(payload["counter"]); value = float(payload["value"])
    valid_at = str(payload.get("valid_at") or "")
    return (f"{subject.strip()} — {counter.strip()} = {_fmt(value)} "
            f"(current as of {valid_at[:10]}; {n_events} supporting event(s))")


def _counter_retrieval_text(subject: str, counter: str, value: float) -> str:
    """Counter BM25/embedding surface. LEADS with a natural, answer-readable statement, THEN keeps
    the 'how many / how much' keywords for retrieval. The old lead — 'how many times {subject}
    {counter}: {value}' — read as telemetry: an answer A/B showed it ranked #1 yet the answer model
    could not use it ('how many times user playlists: 20' does not read as 'the user has 20
    playlists'), so a correct, top-ranked View still produced 'I don't know'. Leading with
    '{subject}'s {counter}: {value}' fixes readability without losing the query match."""
    human = counter.strip().replace("_", " ")
    v = _fmt(value)
    subj = subject.strip()
    return (f"{subj}'s {human}: {v}. {human} = {v} "
            f"(how many / how much {human}: {v}; {human} count is {v}).")


def _timeline_surface(subject: str, entries: list[dict[str, Any]]) -> str:
    """Timeline BM25/embedding surface — lexicalises the chronology so 'when did X …' and
    'what happened with X over time' queries match. Leads with subject + span, then events."""
    subj = subject.strip()
    head = f"timeline of {subj}: {len(entries)} event(s)"
    if entries:
        span = f" from {_day(entries[0]['when'])} to {_day(entries[-1]['when'])}"
        body = "; ".join(f"{_day(e['when'])} {str(e.get('what', '')).strip()}" for e in entries)
        return f"{head}{span} — {body}"
    return head


def _normalize_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coerce + sort entries ascending by `when`. Keeps only when/what/episode_uuid; drops
    entries without a `when`. Deterministic order is what makes the signature stable."""
    out: list[dict[str, Any]] = []
    for e in entries or []:
        when = e.get("when")
        if not when:
            continue
        out.append({"when": str(when), "what": str(e.get("what", "")).strip(),
                    "episode_uuid": (str(e["episode_uuid"]) if e.get("episode_uuid") else None)})
    out.sort(key=lambda x: (x["when"], x["what"]))
    return out


def _timeline_sig(entries: list[dict[str, Any]]) -> str:
    """Idempotency signature: stable hash of the ordered (when, what) pairs. Adding/removing/
    editing an event changes it -> supersede; re-running on the same events -> no-op."""
    basis = "|".join(f"{e['when']}~{e['what']}" for e in entries)
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


def _render_timeline(subject: str, entries: list[dict[str, Any]]) -> str:
    lines = [f"Timeline — {subject.strip()} ({len(entries)} event(s)):"]
    lines += [f"  {_day(e['when'])}: {e['what']}" for e in entries]
    return "\n".join(lines)
