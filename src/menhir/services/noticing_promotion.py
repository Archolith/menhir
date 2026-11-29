"""P2 deterministic notice-to-memory promotion and back-to-normal dated facts.

Promotes only high-signal notices into Menhir's normal ingest path using
deterministic templates (no LLM prose generation), ``store_only=True`` by
default, and ``idempotency_key="notice:<notice_id>"`` with a two-step
``PROMOTING -> PROMOTED`` state transition so crashes and retries never
duplicate episodes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any

from menhir.domain.noticing import ensure_utc

#: Default namespace for deployment-wide notices (owner decision 2026-11-22 #6).
DEPLOYMENT_EXPERIENCE_NAMESPACE = "agent-experience"

#: Primary notice kinds eligible for direct promotion.
PROMOTABLE_KINDS: frozenset[str] = frozenset(
    {"novel", "shift_up", "shift_down", "rate_up", "stopped", "repeat"}
)

#: Follow-up kinds promoted only when their parent alarm was already promoted.
FOLLOWUP_KINDS: frozenset[str] = frozenset({"cleared", "adapted"})


def _source_from_subject(subject: str) -> str:
    prefix = subject.split("/", 1)[0]
    mapping = {
        "llm": "llm",
        "ingest": "failures",
        "revision": "revisions",
        "tool": "mcp",
        "ci": "ci",
        "test": "tests",
    }
    return mapping.get(prefix, prefix)


def _format_kv(data: dict[str, Any]) -> str:
    return ", ".join(f"{k}={data[k]}" for k in sorted(data))


def render_notice_memory_text(notice_row: dict[str, Any]) -> str:
    """Render a deterministic, self-contained memory fact for a promoted notice."""
    notice_id = str(notice_row["notice_id"])
    kind = str(notice_row["kind"])
    subject = str(notice_row["subject"])
    signal = str(notice_row["signal"])
    detector = str(notice_row["detector"])
    onset_at = str(notice_row["onset_at"])
    noticed_at = str(notice_row["noticed_at"])
    after_event = notice_row.get("after_event")

    observed = (
        json.loads(notice_row["observed_json"])
        if isinstance(notice_row.get("observed_json"), str)
        else dict(notice_row.get("observed") or {})
    )
    expected = (
        json.loads(notice_row["expected_json"])
        if isinstance(notice_row.get("expected_json"), str)
        else dict(notice_row.get("expected") or {})
    )
    evidence = (
        json.loads(notice_row["evidence_json"])
        if isinstance(notice_row.get("evidence_json"), str)
        else list(notice_row.get("evidence") or [])
    )

    obs_str = _format_kv(observed)
    exp_str = _format_kv(expected)
    tables = sorted({str(ref[0]) for ref in evidence if len(ref) >= 1})
    ev_summary = f"{', '.join(tables)} ({len(evidence)} rows)" if evidence else "none"

    if kind == "cleared":
        return (
            f"On {noticed_at}, {subject} {signal} ({detector}) returned to normal "
            f"(alarm onset {onset_at}): observed {obs_str} vs expected {exp_str}. "
            f"Evidence: {ev_summary}. [notice_id={notice_id}]"
        )
    if kind == "adapted":
        return (
            f"On {noticed_at}, {subject} {signal} ({detector}) adapted to a new normal "
            f"(shifted since {onset_at}): observed {obs_str}, prior expected {exp_str}. "
            f"Evidence: {ev_summary}. [notice_id={notice_id}]"
        )

    parts = [
        (
            f"On {onset_at}, noticing ({detector}/{kind}) observed {subject} {signal}: "
            f"{obs_str} vs expected {exp_str}."
        )
    ]
    if after_event:
        parts.append(f"Occurred after {after_event}.")
    parts.append(f"Evidence: {ev_summary}. [notice_id={notice_id}]")
    return " ".join(parts)


def resolve_promotion_namespace(
    notice_row: dict[str, Any],
    *,
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
) -> str:
    """Determine the target memory namespace without ever crossing tenant boundaries.

    - A real row namespace (anything other than ``_deployment``) stays in that namespace.
    - ``_deployment`` notices go to ``agent-experience`` unless every evidence row resolves
      to the exact same single namespace via ``episode_namespace_lookup``.
    """
    ns = str(notice_row.get("namespace") or "_deployment").strip()
    if ns and ns != "_deployment":
        return ns

    if episode_namespace_lookup is not None:
        evidence = (
            json.loads(notice_row["evidence_json"])
            if isinstance(notice_row.get("evidence_json"), str)
            else list(notice_row.get("evidence") or [])
        )
        if evidence:
            resolved: set[str] = set()
            all_resolved = True
            for ref in evidence:
                if len(ref) < 2:
                    all_resolved = False
                    break
                found = episode_namespace_lookup(str(ref[0]), str(ref[1]))
                if not found:
                    all_resolved = False
                    break
                resolved.add(found)
            if all_resolved and len(resolved) == 1:
                return next(iter(resolved))

    return DEPLOYMENT_EXPERIENCE_NAMESPACE


def _has_promoted_parent_alarm(conn: sqlite3.Connection, notice_row: dict[str, Any]) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM noticing_notices
        WHERE namespace = ? AND subject = ? AND signal = ? AND detector = ?
          AND onset_at = ? AND state = 'PROMOTED' AND kind NOT IN ('cleared', 'adapted')
        LIMIT 1
        """,
        (
            notice_row["namespace"],
            notice_row["subject"],
            notice_row["signal"],
            notice_row["detector"],
            notice_row["onset_at"],
        ),
    ).fetchone()
    return row is not None


def promote_open_notices(
    conn: sqlite3.Connection,
    *,
    ingest_fn: Callable[..., dict[str, Any] | str],
    allowed_sources: Iterable[str] | None = None,
    allowed_detectors: Iterable[str] | None = None,
    episode_namespace_lookup: Callable[[str, str], str | None] | None = None,
    store_only: bool = True,
    now: datetime | None = None,
) -> dict[str, int]:
    """Promote eligible ``OPEN`` / ``PROMOTING`` notices into Menhir memories.

    ``ingest_fn`` is called with keyword arguments:
    ``text``, ``namespace``, ``occurred_at``, ``role="system"``,
    ``store_only=store_only``, ``idempotency_key=f"notice:{notice_id}"``.
    It should return either an episode UUID string or a dict containing
    ``"episode_uuid"`` (or ``"uuid"``).
    """
    src_allow = set(allowed_sources) if allowed_sources is not None else None
    det_allow = set(allowed_detectors) if allowed_detectors is not None else None
    ref_now = ensure_utc(now) if now is not None else datetime.now(UTC)

    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT * FROM noticing_notices
        WHERE state IN ('OPEN', 'PROMOTING')
        ORDER BY noticed_at ASC, notice_id ASC
        """
    ).fetchall()

    promoted = 0
    skipped = 0
    for row in rows:
        item = dict(row)
        notice_id = str(item["notice_id"])
        kind = str(item["kind"])
        detector = str(item["detector"])
        source = _source_from_subject(str(item["subject"]))

        if src_allow is not None and source not in src_allow:
            conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
            conn.commit()
            skipped += 1
            continue
        if det_allow is not None and detector not in det_allow:
            conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
            conn.commit()
            skipped += 1
            continue

        if kind in FOLLOWUP_KINDS:
            if not _has_promoted_parent_alarm(conn, item):
                conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
                conn.commit()
                skipped += 1
                continue
        elif kind not in PROMOTABLE_KINDS:
            conn.execute("UPDATE noticing_notices SET state = 'SKIPPED' WHERE notice_id = ?", (notice_id,))
            conn.commit()
            skipped += 1
            continue

        # Two-step crash-safe promotion: mark PROMOTING before invoking ingest.
        conn.execute("UPDATE noticing_notices SET state = 'PROMOTING' WHERE notice_id = ?", (notice_id,))
        conn.commit()

        target_ns = resolve_promotion_namespace(item, episode_namespace_lookup=episode_namespace_lookup)
        text = render_notice_memory_text(item)
        result = ingest_fn(
            text=text,
            namespace=target_ns,
            occurred_at=str(item["onset_at"]),
            role="system",
            store_only=store_only,
            idempotency_key=f"notice:{notice_id}",
        )
        if isinstance(result, dict):
            ep_uuid = str(result.get("episode_uuid") or result.get("uuid") or "")
        else:
            ep_uuid = str(result or "")

        conn.execute(
            """
            UPDATE noticing_notices
            SET state = 'PROMOTED', promoted_episode_uuid = ?, promoted_at = ?
            WHERE notice_id = ?
            """,
            (ep_uuid or None, ref_now.isoformat(), notice_id),
        )
        conn.commit()
        promoted += 1

    return {"promoted": promoted, "skipped": skipped}
