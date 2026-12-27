"""Pure subject resolution for a mention-form structured candidate (spec ``spec-e3c2.md``).

A mention-form candidate names its subject by ``mention`` + ``kind`` (+ optional ``relation``).
After enrichment of the evidence episode, the entities that episode mentions are read
(``fetch_mention_candidates``) and this function picks the one entity that matches. Pure: no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from menhir.domain.entity_kinds import kind_for_labels

__all__ = ["MentionMatch", "match_mention_subject"]


@dataclass(frozen=True)
class MentionMatch:
    """The outcome: the matched uuid (only for ``matched``) and why."""

    uuid: str | None
    reason: Literal["matched", "none", "ambiguous"]


def _norm(value: object) -> str:
    """Casefold, strip and collapse internal whitespace."""
    return " ".join(str(value or "").casefold().split())


def _parse_surfaces(raw: object) -> list[dict[str, str]]:
    """Parse the MENTIONS ``surfaces`` JSON strings; unparsable or non-object entries are skipped."""
    parsed: list[dict[str, str]] = []
    for item in raw or []:
        if isinstance(item, Mapping):
            data: Any = item
        else:
            try:
                data = json.loads(item)
            except (TypeError, ValueError):
                continue
        if not isinstance(data, dict):
            continue
        parsed.append(
            {
                "k": str(data.get("k") or ""),
                "s": str(data.get("s") or ""),
                "r": str(data.get("r") or ""),
            }
        )
    return parsed


def _row_matches(
    row: Mapping[str, Any], *, mention: str, kind: str, relation: str | None
) -> bool:
    surfaces = _parse_surfaces(row.get("surfaces"))
    labels = [str(label) for label in (row.get("labels") or [])]
    entity_kind = _norm(row.get("entity_kind"))
    label_kind = kind_for_labels(labels) or ""
    surface_kinds = {_norm(s["k"]) for s in surfaces if s["k"]}
    wanted_kind = _norm(kind)

    kind_unknown = not entity_kind and not label_kind and not surface_kinds
    kind_ok = (
        kind_unknown
        or entity_kind == wanted_kind
        or label_kind == wanted_kind
        or wanted_kind in surface_kinds
    )
    if not kind_ok:
        return False

    wanted_name = _norm(mention)
    name_ok = _norm(row.get("name")) == wanted_name or any(
        _norm(s["s"]) == wanted_name for s in surfaces if s["s"]
    )
    if not name_ok and relation:
        name_ok = any(s["r"] == relation for s in surfaces)
    return name_ok


def match_mention_subject(
    rows: Iterable[Mapping[str, Any]],
    *,
    mention: str,
    kind: str,
    relation: str | None = None,
) -> MentionMatch:
    """Resolve the one entity ``rows`` holds for ``mention``/``kind``/``relation``.

    ``rows`` carry ``uuid, name, labels, entity_kind, surfaces``. Matching is unique by uuid:
    one -> ``matched``, none -> ``none``, more -> ``ambiguous``.
    """
    matched: list[str] = []
    for row in rows:
        uuid = str(row.get("uuid") or "")
        if not uuid or uuid in matched:
            continue
        if _row_matches(row, mention=mention, kind=kind, relation=relation):
            matched.append(uuid)
    if not matched:
        return MentionMatch(None, "none")
    if len(matched) > 1:
        return MentionMatch(None, "ambiguous")
    return MentionMatch(matched[0], "matched")
