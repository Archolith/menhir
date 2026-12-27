"""Durable final result of an EXPLICIT_ERASURE, stored with its commit (Unit 1).

The stored value holds fixed result and reason codes, a boolean and the committing claim token
only: never a memory uuid, namespace, name or exception text (P4). A stored result is trusted
only when the row is COMMITTED by the same claim that wrote it (P1); anything else reads None.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from menhir.domain.erasure import SAVED_QUERIES_UNCHECKED
from menhir.infrastructure.graph_operations_graph_step import GRAPH_STEP_REASONS

#: Bases a stored result may carry. ``erased_incomplete`` is derived on read from non-empty codes.
ERASURE_RESULT_BASES = frozenset(
    {
        "erased",
        "graph_already_absent",
        "nothing_to_erase",
        "completed_on_retry",
    }
)

ERASED_INCOMPLETE = "erased_incomplete"
#: Reported in place of a base that is not in :data:`ERASURE_RESULT_BASES`.
UNKNOWN_BASE_FALLBACK = "completed_on_retry"
UNRECOGNIZED_REASON = "unrecognized_reason"

#: Every reason code a stored erasure result may carry (closed set, P4).
ERASURE_RESULT_REASONS = frozenset(
    {
        *GRAPH_STEP_REASONS,
        SAVED_QUERIES_UNCHECKED,
        "unaddressable_content",
        "unaddressable_census_failed",
        "wal_checkpoint_incomplete",
        "observation_drop_failed",
        "bounds_incomplete",
        "fence_release_failed",
        "late_twin_erase_failed",
        "foreign_target",
        UNRECOGNIZED_REASON,
    }
)

_RESULT_KEYS = frozenset({"v", "base", "codes", "resumed", "token"})
_REREAD_KEY = "reread_blocked_sources"


@dataclass(frozen=True)
class ErasureResult:
    """The final result of one erase, in fixed codes only."""

    base: str
    codes: tuple[str, ...] = ()
    resumed: bool = False
    reread_blocked_sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class StoredErasureResult:
    """A decoded stored result together with the claim token that wrote it."""

    result: ErasureResult
    token: str


def _iter_codes(codes: object) -> Iterable[object]:
    if isinstance(codes, str):
        return (codes,)
    try:
        return iter(codes)
    except TypeError:
        return (UNRECOGNIZED_REASON,)


def _encoded_codes(codes: object) -> set[str]:
    out: set[str] = set()
    for code in _iter_codes(codes):
        if isinstance(code, str) and code in ERASURE_RESULT_REASONS:
            out.add(code)
        else:
            out.add(UNRECOGNIZED_REASON)
    return out


def _encoded_sources(sources: object) -> list[str]:
    if not isinstance(sources, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    for item in sources:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def encode_erasure_result(result: ErasureResult, token: str) -> str:
    """Canonical JSON for the column. Unknown values become fixed fallbacks (P3)."""
    try:
        base = result.base if isinstance(result.base, str) else ""
        codes = _encoded_codes(result.codes)
        resumed = result.resumed if isinstance(result.resumed, bool) else False
        sources = _encoded_sources(result.reread_blocked_sources)
    except Exception:
        base = ""
        codes = {UNRECOGNIZED_REASON}
        resumed = False
        sources = []
    if base not in ERASURE_RESULT_BASES:
        base = UNKNOWN_BASE_FALLBACK
        codes.add(UNRECOGNIZED_REASON)
    payload: dict[str, object] = {
        "v": 1,
        "base": base,
        "codes": sorted(codes),
        "resumed": resumed,
        "token": token if isinstance(token, str) else "",
    }
    if sources:
        payload[_REREAD_KEY] = sources
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _decoded_json(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, str):
        return None
    try:
        obj = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    keys = set(obj)
    if keys != _RESULT_KEYS and keys != _RESULT_KEYS | {_REREAD_KEY}:
        return None
    return obj


def _decoded_version(obj: Mapping[str, object]) -> bool:
    version = obj.get("v")
    return isinstance(version, int) and not isinstance(version, bool) and version == 1


def _decoded_base(obj: Mapping[str, object]) -> str | None:
    base = obj.get("base")
    return base if isinstance(base, str) and base in ERASURE_RESULT_BASES else None


def _decoded_codes(obj: Mapping[str, object]) -> tuple[str, ...] | None:
    raw_codes = obj.get("codes")
    if not isinstance(raw_codes, list):
        return None
    codes: set[str] = set()
    for code in raw_codes:
        if not isinstance(code, str) or code not in ERASURE_RESULT_REASONS:
            return None
        codes.add(code)
    return tuple(sorted(codes))


def _decoded_token(obj: Mapping[str, object]) -> str | None:
    token = obj.get("token")
    return token if isinstance(token, str) and token else None


def _decoded_sources(obj: Mapping[str, object]) -> tuple[str, ...] | None:
    if _REREAD_KEY not in obj:
        return ()
    raw = obj.get(_REREAD_KEY)
    if not isinstance(raw, list):
        return None
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            return None
        if item not in out:
            out.append(item)
    return tuple(out)


def decode_stored_erasure_result(raw: object) -> StoredErasureResult | None:
    """Total decoder: any damaged, unknown or wrongly typed stored value reads as None."""
    obj = _decoded_json(raw)
    if obj is None or not _decoded_version(obj):
        return None
    base = _decoded_base(obj)
    codes = _decoded_codes(obj)
    resumed = obj.get("resumed")
    token = _decoded_token(obj)
    sources = _decoded_sources(obj)
    if (
        base is None
        or codes is None
        or not isinstance(resumed, bool)
        or token is None
        or sources is None
    ):
        return None
    return StoredErasureResult(
        ErasureResult(
            base=base, codes=codes, resumed=resumed, reread_blocked_sources=sources
        ),
        token,
    )


def decode_erasure_result(raw: object) -> ErasureResult | None:
    """Decode a stored result's fixed fields, or None when it is damaged or unknown."""
    stored = decode_stored_erasure_result(raw)
    return None if stored is None else stored.result


def _mapping_row(row: object) -> Mapping[str, object] | None:
    if isinstance(row, Mapping):
        return row
    keys = getattr(row, "keys", None)
    if not callable(keys):
        return None
    try:
        return {key: row[key] for key in keys()}
    except (KeyError, IndexError, TypeError):
        return None


def read_erasure_result(row: Mapping[str, object]) -> dict[str, object] | None:
    """The trusted result of a COMMITTED EXPLICIT_ERASURE row, else None (P1)."""
    values = _mapping_row(row)
    if values is None:
        return None
    if values.get("operation_kind") != "EXPLICIT_ERASURE":
        return None
    if values.get("state") != "COMMITTED":
        return None
    resolved = values.get("resolved_by_token")
    if not isinstance(resolved, str) or not resolved:
        return None
    stored = decode_stored_erasure_result(values.get("erasure_result"))
    if stored is None or stored.token != resolved:
        return None
    result = stored.result
    payload: dict[str, object] = {
        "reason": ERASED_INCOMPLETE if result.codes else result.base,
        "incomplete_reasons": list(result.codes),
        "resumed": result.resumed,
    }
    if result.reread_blocked_sources:
        payload[_REREAD_KEY] = list(result.reread_blocked_sources)
    return payload
