"""Shared constants and helpers for the turn-evidence repository modules.

Part of menhir.infrastructure.turn_evidence_repository; re-exported by that facade.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any
from menhir.domain.namespace import (
    TURN_EVIDENCE_NULL_NAMESPACE_KEY, stamped_namespace, tenant_scope_cypher, tenant_scope_params, turn_evidence_cursor_keys,
)
from menhir.infrastructure.claim_reread_block import claim_reread_allowed_cypher

_TE_SILO = "CASE WHEN coalesce(t.namespace, '') IN ['', 'default'] THEN 'default' ELSE t.namespace END"


_TE_CURSOR_KEY = "coalesce(t.namespace, $null_key)"


_TE_IN_KEYS = tenant_scope_cypher("t")


def _silo_query(query: str) -> str:
    return (query.replace("__SILO__", _TE_SILO).replace("__CKEY__", _TE_CURSOR_KEY)
            .replace("__IN_KEYS__", _TE_IN_KEYS))


def _silo_params(namespace: str | None = None) -> dict[str, Any]:
    # Stamped first: tenant_scope_params(None) means "no filter", never "the default silo".
    return {"null_key": TURN_EVIDENCE_NULL_NAMESPACE_KEY,
            "keys": turn_evidence_cursor_keys(namespace),
            **tenant_scope_params(stamped_namespace(namespace))}


def advance_keys_cypher(carry: str = "") -> str:
    """SET clause moving watermark `w` to ($cursor_at, $cu) under $pv; `carry` keeps extra vars."""
    keep = f"{carry}, " if carry else ""
    return f"""
    WITH {keep}w, datetime($cursor_at) AS pos
    WITH {keep}w, pos, (w.cursor_at IS NULL OR w.perceiver_version IS NULL
                  OR w.perceiver_version <> $pv OR pos > w.cursor_at
                  OR (pos = w.cursor_at AND $cu > coalesce(w.cursor_uuid, ''))) AS forward
    SET w.cursor_at = CASE WHEN forward THEN pos ELSE w.cursor_at END,
        w.cursor_uuid = CASE WHEN forward THEN $cu ELSE w.cursor_uuid END,
        w.perceiver_version = $pv, w.last_run_at = datetime($at)
"""


SCALAR_EVALUATION_RECEIPT_VERSION = 1


def evaluation_receipt_cypher() -> str:
    """Appended after ``advance_keys_cypher``: stamp the page's fully read turns in the cursor
    statement, so both commit or neither does. The cursor may already sit past the page (a
    concurrent pass); the stamp still records an evaluation that happened.

    ``inputs_sha256`` digests the extraction settings beyond the perceiver version, so a
    settings-only change is visible to a reader."""
    return f"""
    WITH count(*) AS _advanced
    CALL () {{
        UNWIND $evaluated AS e
        MATCH (t:TurnEvidence {{turn_id: e.turn_id}})
        WHERE {_TE_IN_KEYS} AND t.recorded_at = datetime(e.recorded_at)
        SET t.scalar_evaluated_perceiver_version = $pv,
            t.scalar_evaluated_inputs_sha256 = e.inputs_sha256,
            t.scalar_evaluated_receipt_version = $evaluation_receipt_version,
            t.scalar_evaluated_at = datetime($at)
    }}
"""


def evaluation_receipt_params(
    namespace: str, evaluated: list[dict[str, str]]
) -> dict[str, Any]:
    return {
        "evaluated": evaluated,
        "evaluation_receipt_version": SCALAR_EVALUATION_RECEIPT_VERSION,
        **tenant_scope_params(stamped_namespace(namespace)),
    }


_SCALAR_GATE = """
    MATCH (s:ScalarConsolidationWatermark {group_id: ck})
    WHERE s.perceiver_version = $spv AND s.cursor_at IS NOT NULL
          AND (t.recorded_at < s.cursor_at
               OR (t.recorded_at = s.cursor_at AND t.turn_id <= s.cursor_uuid))
    WITH __CARRY__
"""


_DIRTY_TEMPLATE = """
    MATCH (t:TurnEvidence)
    WHERE t.role = 'user' AND t.declarant = 'user'
          AND t.text IS NOT NULL AND t.text <> ''
          AND coalesce(t.origin, '') <> 'candidate_approval'
          AND """ + claim_reread_allowed_cypher("t") + """
    WITH t, __SILO__ AS ns, __CKEY__ AS ck
    __GATE__
    OPTIONAL MATCH (w:__WM__ {group_id: ck})
    WITH ns, w, t.recorded_at AS ckey, t.turn_id AS tuuid
    WITH ns,
         max(CASE
             WHEN w IS NULL OR w.perceiver_version IS NULL
                  OR w.perceiver_version <> $pv OR w.cursor_at IS NULL
                  OR ckey > w.cursor_at
                  OR (ckey = w.cursor_at AND tuuid > w.cursor_uuid)
             THEN 1 ELSE 0 END) AS unprocessed
    WHERE unprocessed = 1
    RETURN ns AS namespace
    ORDER BY ns
    LIMIT $limit
"""


_BATCH_TEMPLATE = """
    MATCH (t:TurnEvidence)
    WHERE __IN_KEYS__
          AND t.role = 'user' AND t.declarant = 'user' AND t.text IS NOT NULL AND t.text <> ''
          AND coalesce(t.origin, '') <> 'candidate_approval'
          AND """ + claim_reread_allowed_cypher("t") + """
    WITH t, __CKEY__ AS ck
    __GATE__
    OPTIONAL MATCH (w:__WM__ {group_id: ck})
    WITH t, w, (w IS NULL OR w.perceiver_version IS NULL OR w.perceiver_version <> $pv) AS reset
    WITH t, t.recorded_at AS ckey,
         CASE WHEN reset THEN null ELSE w.cursor_at END AS cca,
         CASE WHEN reset THEN null ELSE w.cursor_uuid END AS cu
    WHERE cca IS NULL OR ckey > cca OR (ckey = cca AND t.turn_id > cu)
    RETURN t.turn_id AS uuid,
           toString(coalesce(t.occurred_at, t.recorded_at)) AS valid_at,
           toString(ckey) AS cursor_at,
           t.text AS content__EXTRA__
    ORDER BY ckey, t.turn_id
    LIMIT $limit
"""


def _cursor_dirty_query(watermark_label: str, *, scalar_gated: bool = False) -> str:
    gate = _SCALAR_GATE.replace("__CARRY__", "t, ns, ck") if scalar_gated else ""
    return _silo_query(_DIRTY_TEMPLATE.replace("__GATE__", gate)
                       .replace("__WM__", watermark_label))


def _cursor_batch_query(watermark_label: str, *, extra_return: str = "",
                        scalar_gated: bool = False) -> str:
    gate = _SCALAR_GATE.replace("__CARRY__", "t, ck") if scalar_gated else ""
    return _silo_query(_BATCH_TEMPLATE.replace("__GATE__", gate)
                       .replace("__WM__", watermark_label)
                       .replace("__EXTRA__", extra_return))


class CountingFenceLost(RuntimeError):
    """The run no longer owns the namespace's counting fence (wiped, reclaimed, or lease taken)."""


EVIDENCE_ROLES = ("user", "assistant", "tool", "agent")


def _normalize_occurred_at(value: str | None) -> str | None:
    """Validate an optional ISO-8601 source time and return a timezone-aware string."""
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"occurred_at must be ISO-8601, got {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def derive_turn_key(
    *, source_kind: str, session_id: str | None, text: str, cwd: str | None = None,
    prompt_id: str | None = None, namespace: str | None = None,
) -> str:
    """Deterministic idempotency key: the same turn hashes identically, so a double-fired hook merges
    onto one node instead of duplicating evidence.

    IDENTITY (G18): when the producer supplies a stable per-prompt id (`prompt_id` -- e.g. Claude Code's
    `prompt_id` UUID, which is UNIQUE per genuine turn yet STABLE across a double-fired retry of the same
    submission), the key is derived from IT. This is what lets two GENUINE repetitions of the same text
    ("I have 20 coins" said twice) stay DISTINCT evidence sources -- keying on the text alone collapses
    them into one, which breaks the per-observation / reinforcement model. When no `prompt_id` is
    available (older Claude Code < 2.1.196, or a producer that supplies none), the key falls back to the
    prompt TEXT (prior behavior), accepting that identical text collapses to a single source.

    The key is per-namespace because `turn_key` carries a GLOBAL uniqueness constraint, so two
    namespaces presenting the same turn must produce different keys or they collapse onto one node."""
    h = hashlib.sha256()
    identity = (prompt_id or "").strip() or (text or "")
    for part in (source_kind or "", session_id or "", cwd or "", identity, namespace or ""):
        h.update(part.encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


def _namespace_scoped_key(base_key: str, namespace: str | None) -> str:
    """Bind a caller-supplied `turn_key` to the caller's namespace.

    `turn_key` arrives from the request body, so an unscoped one lets a caller in one
    namespace address a node in another. Derived keys already fold the namespace in;
    this covers the supplied path with the same guarantee.
    """
    h = hashlib.sha256()
    h.update((namespace or "").encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update((base_key or "").encode("utf-8", "replace"))
    return h.hexdigest()


def derive_prompt_hash(text: str) -> str:
    """Deterministic content fingerprint of the prompt (sha256 of the raw text).

    Provenance only: identifies WHICH prompt was captured without storing extra copies of it, and is
    stable across clients/sessions (unlike ``turn_key``, which folds in source/session/cwd for
    idempotency). Computed server-side so every stored node carries it regardless of the client."""
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()
