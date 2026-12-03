"""Normalizer for frozen View baselines (#727 A0).

`normalize(obj, ...)` turns a stored-View snapshot into a JSON-able structure that is stable across
runs:

* uuids (36-char hyphenated or 32-char hex) become `<uuid:N>`, numbered by first appearance in a
  deterministic traversal (dict keys sorted, list order kept). A caller-supplied `keep` set of
  uuid strings stays verbatim, so fixed corpus subject uuids keep `view_key` meaningful.
* values under wall-clock keys (`ts_keys`, e.g. `created_at`) become `<ts>`. Only keys listed there
  are touched; corpus datetimes (`valid_at`, `as_of`) are inputs and stay verbatim.
* values under `opaque_keys` (digests derived from random uuids, e.g. `history_signature`) become
  `<opaque>`; the content they summarize is frozen separately by the same golden.
* `scrub` is a list of (regex, replacement) applied to every string value before uuid numbering, for
  wall-clock text embedded in prose (e.g. "said 2026-12-03T01:49:26Z" in a context block).
* Decimal -> str, datetime -> isoformat, tuple/set -> list (sets sorted), bytes -> repr-free hex.
* floats are optionally rounded to `float_dp` places.
* Lists keep their order EXCEPT under keys named in `unordered`: those lists are sorted by their
  canonical JSON with uuids blanked, so the order cannot depend on a random uuid. Everything else is
  semantic order (fold output order, recall rank) and is never reordered.

The function is idempotent: placeholders do not match the uuid pattern and are not re-keyed.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|\b[0-9a-f]{32}\b"
)

TS_PLACEHOLDER = "<ts>"
OPAQUE_PLACEHOLDER = "<opaque>"


class _Numberer:
    def __init__(self, keep: frozenset[str]) -> None:
        self._keep = keep
        self._seen: dict[str, str] = {}

    def sub(self, text: str) -> str:
        def repl(m: re.Match[str]) -> str:
            raw = m.group(0)
            if raw in self._keep or raw.lower() in self._keep:
                return raw
            key = raw.lower()
            if key not in self._seen:
                self._seen[key] = f"<uuid:{len(self._seen) + 1}>"
            return self._seen[key]

        return _UUID_RE.sub(repl, text)


def _blank(obj: Any, keep: frozenset[str]) -> Any:
    """Copy of `obj` with every non-kept uuid blanked; used only to build stable sort keys."""
    if isinstance(obj, dict):
        return {k: _blank(v, keep) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_blank(v, keep) for v in obj]
    if isinstance(obj, str):
        return _UUID_RE.sub(lambda m: m.group(0) if m.group(0) in keep else "<uuid>", obj)
    return obj


def _jsonable(obj: Any, float_dp: int | None) -> Any:
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        return round(obj, float_dp) if float_dp is not None else obj
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return obj.hex()
    if isinstance(obj, dict):
        return {str(k): _jsonable(v, float_dp) for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        items = [_jsonable(v, float_dp) for v in obj]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, default=str))
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v, float_dp) for v in obj]
    if hasattr(obj, "isoformat"):  # neo4j temporal types
        return obj.isoformat()
    return str(obj)


def normalize(
    obj: Any,
    *,
    keep: Iterable[str] = (),
    ts_keys: Iterable[str] = (),
    unordered: Iterable[str] = (),
    opaque_keys: Iterable[str] = (),
    scrub: Iterable[tuple[str, str]] = (),
    float_dp: int | None = None,
) -> Any:
    keep_set = frozenset(k.lower() if isinstance(k, str) else k for k in keep) | frozenset(keep)
    ts = frozenset(ts_keys)
    unord = frozenset(unordered)
    opaque = frozenset(opaque_keys)
    scrubs = [(re.compile(pattern), repl) for pattern, repl in scrub]
    data = _jsonable(obj, float_dp)
    numberer = _Numberer(keep_set)

    def walk(node: Any, key: str | None) -> Any:
        if isinstance(node, dict):
            return {k: walk(node[k], k) for k in sorted(node)}
        if isinstance(node, list):
            items = list(node)
            if key in unord:
                items.sort(key=lambda v: json.dumps(_blank(v, keep_set), sort_keys=True))
            return [walk(v, key) for v in items]
        if key in ts and node not in (None, ""):
            return TS_PLACEHOLDER
        if key in opaque and node not in (None, ""):
            return OPAQUE_PLACEHOLDER
        if isinstance(node, str):
            for pattern, repl in scrubs:
                node = pattern.sub(repl, node)
            return numberer.sub(node)
        return node

    return walk(data, None)
