"""Stale-lead check: a leading count must not outrank a newer count about the same thing.

A count View leads on a user foundation, but a later statement can land in another slot
("owned_bike_count" = 3 in Feb, "bike_purchase_count" in Oct) and never update it. The lead
would then tell the reader to prefer the stale value. A newer slot is related when its attribute
names every content noun of the lead's; the generic words below never relate slots on their own.
Known false positives on the o500 graphs: page / page_count, leadership_position_count /
women_leadership_position_count (different quantities of the same noun).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from menhir.domain.count_match import match_slot_row
from menhir.domain.scalar_view_freshness import effective_evidence_time

# Only counts: on shard 5 of the o500 run, every non-count match was a false positive
# (energy_level / cholesterol_level, gym_day / admin_day).
DEMOTABLE_VALUE_KINDS = frozenset({"count"})

_GENERIC = frozenset({
    "count", "total", "number", "num", "owned", "own", "owns", "current", "amount", "value",
    "the", "and", "for", "per", "with",
})
_SPLIT = re.compile(r"[^a-z0-9]+")


def attribute_nouns(attribute: str | None) -> frozenset[str]:
    """Content tokens of an attribute name: lowercased, crude singular, generic count words dropped."""
    out: set[str] = set()
    for token in _SPLIT.split((attribute or "").lower()):
        if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            token = token[:-1]
        # TV is a specific object noun; do not promote arbitrary two-letter tokens.
        if (len(token) >= 3 or token == "tv") and token not in _GENERIC:
            out.add(token)
    return frozenset(out)


def related_attributes(lead_attribute: str | None, other_attribute: str | None) -> bool:
    """True when a different attribute names every content noun of the lead's attribute
    (bike -> bike_purchase; not reading_goal -> reading_session)."""
    if not lead_attribute or not other_attribute:
        return False
    # Same slot spelled with different case/padding is the lead's own slot, never a newer rival.
    if lead_attribute.strip().lower() == other_attribute.strip().lower():
        return False
    lead = attribute_nouns(lead_attribute)
    return bool(lead) and lead <= attribute_nouns(other_attribute)


@dataclass(frozen=True)
class RelatedEvidencePage:
    """A bounded world-time read, reusable for every lead about these subjects."""

    entries: tuple[tuple[str, datetime], ...]
    # Full pages are possibly incomplete. The last effective stamp proves completeness
    # only for leads at least as recent as that stamp.
    truncated: bool
    last_stamp: datetime | None

    @classmethod
    def from_rows(
        cls, rows: list[dict[str, Any]], *, before: datetime, limit: int, value_kind: str,
    ) -> RelatedEvidencePage:
        entries: list[tuple[str, datetime]] = []
        for row in rows:
            stamp = effective_evidence_time(row.get("valid_at"), before)
            if stamp is not None:
                shaped = match_slot_row({**row, "value_kind": value_kind})
                attribute = shaped.get("attribute")
                if isinstance(attribute, str) and attribute.strip():
                    entries.append((attribute, stamp))
        last = effective_evidence_time(rows[-1].get("valid_at"), before) if rows else None
        return cls(tuple(entries), len(rows) >= limit, last)

    def newer_attributes(self, lead: str, *, after: datetime) -> list[str] | None:
        """Return related attributes, or None when unseen rows could affect the decision."""
        related = sorted({attribute for attribute, stamp in self.entries
                          if stamp > after and related_attributes(lead, attribute)})
        if not related and self.truncated and (self.last_stamp is None or self.last_stamp > after):
            return None
        return related
