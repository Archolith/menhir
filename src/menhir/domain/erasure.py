"""The marker written in place of content erased on request (CF-165).

Some content columns are declared NOT NULL -- ``merge_audit.snapshot_json`` is the one that
matters -- so an erasure cannot blank them by writing NULL. Writing an empty string instead
was the first approach and it is ambiguous in the worst way: the consumer parses it, fails,
and reports the record as MALFORMED. "Someone exercised their right to erasure" and "this row
is corrupt" then look identical, and only one of them is a bug worth chasing.

The marker is therefore valid JSON carrying no erased content, so a JSON consumer gets a
structured answer it can recognise rather than a parse error. The CF-165 plan requires exactly
this: an erasure-driven loss of recoverability "must be distinguishable from unexpected
corruption and from ordinary retention expiry".

Lives in the domain layer because both the infrastructure that writes it and the domain parser
that reads it need the same definition, and duplicating the key is how the two drift apart.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

#: Key identifying an erasure marker. Dunder-ish so it cannot collide with real payload fields.
ERASED_MARKER_KEY = "__erased__"

#: What a NOT NULL content column holds after erasure. Deliberately carries no subject, no
#: timestamp and no operation id: the marker replaces content, and must not reintroduce a
#: detail about who was erased.
ERASED_MARKER = json.dumps({ERASED_MARKER_KEY: True, "by": "CF-165"}, sort_keys=True)

#: The one gap that still leaves an erase finished (a memory erase cannot check the query log).
SAVED_QUERIES_UNCHECKED = "saved_queries_unchecked"


def is_erased_marker(value: Any) -> bool:
    """Whether ``value`` is content that was erased on request rather than lost or corrupt.

    Accepts the empty string too: rows redacted before the marker existed hold ``""``, and
    reporting those as corrupt would recreate the ambiguity this exists to remove.
    """
    if value is None:
        return False
    if isinstance(value, str):
        if value == "":
            return True
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return False
    else:
        parsed = value
    return isinstance(parsed, dict) and parsed.get(ERASED_MARKER_KEY) is True


def only_saved_queries_unchecked(outcome: Mapping[str, Any]) -> bool:
    """Whether ``outcome`` finished and the query log is its only unchecked gap.

    Such an erase cannot do better by repeating it: the log is keyed by namespace, which a
    single-memory erase never names.
    """
    return outcome.get("reason") == "erased_incomplete" and set(
        outcome.get("incomplete_reasons") or []
    ) == {SAVED_QUERIES_UNCHECKED}


#: Reasons whose ``op_id`` names the erase that BLOCKS this one, never this erase's own.
BLOCKING_ERASE_REASONS = frozenset(
    {"namespace_erase_unfinished", "other_erase_unfinished", "erase_in_progress", "erase_needs_operator"}
)


def own_erase_id(outcome: Mapping[str, Any]) -> str | None:
    """The op id of the erase ``outcome`` reports, or ``None`` when it has none of its own.

    An outcome that never started (an invalid or foreign target, a failed PREPARE, a dry run)
    carries no op id. A refusal naming an unfinished erase does carry one, but that id belongs to
    the erase blocking this one and must never be presented as this erase's id.
    """
    if outcome.get("reason") in BLOCKING_ERASE_REASONS:
        return None
    op_id = outcome.get("op_id")
    return op_id if isinstance(op_id, str) and op_id else None


__all__ = [
    "BLOCKING_ERASE_REASONS",
    "ERASED_MARKER",
    "ERASED_MARKER_KEY",
    "SAVED_QUERIES_UNCHECKED",
    "is_erased_marker",
    "only_saved_queries_unchecked",
    "own_erase_id",
]
