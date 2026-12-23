"""StructuredCandidate - a candidate that carries a typed payload, not just free text.

An ordinary candidate is content plus provenance. A STRUCTURED candidate additionally names
who it is about (an existing ``entity_uuid`` or a ``mention`` + ``kind``) and carries typed
rows to write on approval, each grounded in a quote. This module only validates and renders the
payload; ``services/candidate_approval.py`` writes the rows when the candidate is approved.

Pure and deterministic: no I/O, no graph, no LLM. ``parse_structured_candidate`` validates a
JSON-shaped payload and returns a frozen dataclass; ``to_json`` renders the canonical JSON the
store persists, so the same payload always yields the same bytes regardless of key order.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from typing import Any

from menhir.domain.entity_kinds import KIND_LABELS
from menhir.domain.relation_said import parse_relation_said
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.domain.temporal import parse_iso8601
from menhir.domain.typed_assertion import (
    ASSERTION_OPERATIONS,
    VALUE_KINDS,
    validate_value,
)

#: Max lengths, mirrored from the review surface's storage discipline.
MAX_ENTITY_UUID_LEN = 64
MAX_MENTION_LEN = 120
MAX_ATTRIBUTE_LEN = 80
MAX_QUOTE_LEN = 1000
MIN_ROWS = 1
MAX_ROWS = 20

#: The operation a row defaults to: the scalar lane's stated absolute, the same default the
#: row-built ``TypedAssertion`` path uses (``typed_scalar_persistence._assertion_from_pending_row``
#: carries ``scope`` default ``""`` and an ``absolute`` operation for a plain stated value).
DEFAULT_OPERATION = "absolute"
DEFAULT_SCOPE = ""

#: The scalar value kinds a row may carry. A subset of VALUE_KINDS is possible later; for now a
#: structured row may name any typed-scalar kind.
_ROW_KEYS = frozenset(
    {"attribute", "value_kind", "unit", "operation", "scope", "value", "at", "quote"}
)
_SUBJECT_KEYS = frozenset({"entity_uuid", "mention", "kind", "relation"})
_TOP_KEYS = frozenset({"entity_uuid", "mention", "kind", "relation", "rows"})


def _require_non_blank(value: object, field: str, max_len: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-blank string")
    text = value.strip()
    if len(text) > max_len:
        raise ValueError(f"{field} must be at most {max_len} characters")
    return text

@dataclass(frozen=True)
class StructuredRow:
    """One typed row to write when the candidate is approved, grounded in ``quote``."""

    attribute: str
    value_kind: str
    unit: str
    operation: str
    scope: str
    value: Any
    at: str
    quote: str


@dataclass(frozen=True)
class StructuredCandidate:
    """A validated structured-candidate payload. See the module docstring."""

    entity_uuid: str | None
    mention: str | None
    kind: str | None
    relation: str | None
    rows: tuple[StructuredRow, ...]

    def to_json(self) -> str:
        """Canonical JSON of the payload: sorted keys, compact separators, non-ASCII preserved."""
        payload: dict[str, Any] = {}
        if self.entity_uuid is not None:
            payload["entity_uuid"] = self.entity_uuid
        if self.mention is not None:
            payload["mention"] = self.mention
            payload["kind"] = self.kind
            if self.relation is not None:
                payload["relation"] = self.relation
        payload["rows"] = [
            {
                "attribute": row.attribute,
                "value_kind": row.value_kind,
                "unit": row.unit,
                "operation": row.operation,
                "scope": row.scope,
                "value": row.value,
                "at": row.at,
                "quote": row.quote,
            }
            for row in self.rows
        ]
        return json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )


def _parse_subject(payload: Mapping[str, Any]) -> tuple[str | None, str | None, str | None, str | None]:
    """Validate the exactly-one-of subject block, returning (entity_uuid, mention, kind, relation)."""
    has_uuid = "entity_uuid" in payload and payload.get("entity_uuid") is not None
    has_mention = "mention" in payload and payload.get("mention") is not None
    if has_uuid and has_mention:
        raise ValueError("a structured candidate names a subject with entity_uuid OR mention, not both")
    if not has_uuid and not has_mention:
        raise ValueError("a structured candidate requires a subject: entity_uuid or mention")

    if has_uuid:
        if "kind" in payload or "relation" in payload:
            raise ValueError("kind/relation apply only to a mention subject, not entity_uuid")
        entity_uuid = _require_non_blank(payload["entity_uuid"], "entity_uuid", MAX_ENTITY_UUID_LEN)
        return entity_uuid, None, None, None

    if "kind" not in payload:
        raise ValueError("a mention subject requires a kind")
    raw_kind = payload["kind"]
    canonical = {label.lower(): label for label in KIND_LABELS}
    if not isinstance(raw_kind, str) or raw_kind.strip().lower() not in canonical:
        raise ValueError(f"kind must be one of {sorted(KIND_LABELS)}")
    kind = canonical[raw_kind.strip().lower()]
    mention = ensure_scrubbed(_require_non_blank(payload["mention"], "mention", MAX_MENTION_LEN))

    relation: str | None = None
    if "relation" in payload and payload.get("relation") is not None:
        raw_relation = payload["relation"]
        if not isinstance(raw_relation, str) or not raw_relation.strip():
            raise ValueError("relation must be a non-blank string")
        parsed = parse_relation_said("my " + raw_relation.strip())
        if parsed is None:
            raise ValueError(f"relation {raw_relation!r} is not a recognized relation")
        relation = parsed
    return None, mention, kind, relation


def _parse_row_value_kind(raw: Mapping[str, Any], index: int) -> str:
    """The row's ``value_kind``, which must be one of ``VALUE_KINDS``."""
    if "value_kind" not in raw:
        raise ValueError(f"rows[{index}] requires a value_kind")
    value_kind = raw["value_kind"]
    if not isinstance(value_kind, str) or value_kind.strip() not in VALUE_KINDS:
        raise ValueError(f"rows[{index}].value_kind must be one of {sorted(VALUE_KINDS)}")
    return value_kind.strip()


def _parse_row_operation(raw: Mapping[str, Any], index: int) -> str:
    """The row's ``operation``, defaulting to ``DEFAULT_OPERATION``."""
    operation = raw.get("operation", DEFAULT_OPERATION)
    if not isinstance(operation, str) or operation.strip() not in ASSERTION_OPERATIONS:
        raise ValueError(f"rows[{index}].operation must be one of {sorted(ASSERTION_OPERATIONS)}")
    return operation.strip()


def _parse_row_value(raw: Mapping[str, Any], index: int) -> object:
    """The row's ``value``, which must be a JSON scalar."""
    if "value" not in raw:
        raise ValueError(f"rows[{index}] requires a value")
    value = raw["value"]
    if isinstance(value, bool):
        _scalar_ok = True
    elif isinstance(value, (int, float, str)):
        _scalar_ok = True
    else:
        _scalar_ok = False
    if not _scalar_ok:
        raise ValueError(f"rows[{index}].value must be a JSON scalar (str, int, float or bool)")
    return value


def _parse_row_at(raw: Mapping[str, Any], index: int) -> str:
    """The row's ``at`` as a UTC ISO-8601 instant, or '' when absent.

    One spelling per instant: the graph write accepts fewer forms than the parser does.
    """
    at = raw.get("at", "")
    if at is None:
        at = ""
    if not isinstance(at, str):
        raise ValueError(f"rows[{index}].at must be an ISO-8601 date or datetime string")
    at = at.strip()
    if not at:
        return ""
    parsed = parse_iso8601(at)
    if parsed is None:
        raise ValueError(f"rows[{index}].at is not a valid ISO-8601 date or datetime")
    return parsed.astimezone(UTC).isoformat()


def _parse_row(raw: object, index: int) -> StructuredRow:
    """Validate one row dict; ``index`` is only for precise error messages."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"rows[{index}] must be an object")
    unknown = set(raw.keys()) - _ROW_KEYS
    if unknown:
        raise ValueError(f"rows[{index}] has unknown key(s): {sorted(unknown)}")

    if "attribute" not in raw:
        raise ValueError(f"rows[{index}] requires an attribute")
    attribute = _require_non_blank(raw["attribute"], f"rows[{index}].attribute", MAX_ATTRIBUTE_LEN)

    value_kind = _parse_row_value_kind(raw, index)

    unit = raw.get("unit", "")
    if unit is None:
        unit = ""
    if not isinstance(unit, str):
        raise ValueError(f"rows[{index}].unit must be a string")
    unit = unit.strip()

    operation = _parse_row_operation(raw, index)

    scope = raw.get("scope", DEFAULT_SCOPE)
    if scope is None:
        scope = ""
    if not isinstance(scope, str):
        raise ValueError(f"rows[{index}].scope must be a string")
    scope = scope.strip()

    value = _parse_row_value(raw, index)

    if "quote" not in raw:
        raise ValueError(f"rows[{index}] requires a quote")
    quote = ensure_scrubbed(_require_non_blank(raw["quote"], f"rows[{index}].quote", MAX_QUOTE_LEN))

    at = _parse_row_at(raw, index)

    # Kind-specific value validation, delta compatibility and vocabulary checks come from the SAME
    # validators TypedAssertion.__post_init__ uses, so the two paths cannot drift.
    validate_value(value_kind, operation, value)

    return StructuredRow(
        attribute=attribute,
        value_kind=value_kind,
        unit=unit,
        operation=operation,
        scope=scope,
        value=value,
        at=at,
        quote=quote,
    )


def _row_dedup_key(row: StructuredRow) -> tuple[str, str, str, str, str, str]:
    """The normalized identity of a row: same attribute/scope/value_kind/unit/operation/value."""
    from menhir.domain.typed_assertion import normalize_scalar

    return (
        row.attribute.strip().lower(),
        row.scope.strip().lower(),
        row.value_kind.strip().lower(),
        row.unit.strip().lower(),
        row.operation.strip().lower(),
        normalize_scalar(row.value),
    )


def parse_structured_candidate(payload: Mapping[str, Any]) -> StructuredCandidate:
    """Validate a structured-candidate payload, raising ``ValueError`` with a precise message.

    Unknown top-level keys are rejected, so a typo cannot silently drop a field. The result is a
    frozen ``StructuredCandidate`` whose ``to_json`` is the canonical bytes the store persists.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("structured payload must be an object")
    unknown = set(payload.keys()) - _TOP_KEYS
    if unknown:
        raise ValueError(f"structured payload has unknown key(s): {sorted(unknown)}")

    entity_uuid, mention, kind, relation = _parse_subject(payload)

    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise ValueError("rows must be a list")
    if not (MIN_ROWS <= len(raw_rows) <= MAX_ROWS):
        raise ValueError(f"rows must have between {MIN_ROWS} and {MAX_ROWS} entries")

    rows = tuple(_parse_row(raw, i) for i, raw in enumerate(raw_rows))

    seen: set[tuple[str, str, str, str, str, str]] = set()
    for row in rows:
        key = _row_dedup_key(row)
        if key in seen:
            raise ValueError(f"duplicate row for attribute {row.attribute!r} (same slot and value)")
        seen.add(key)

    return StructuredCandidate(
        entity_uuid=entity_uuid,
        mention=mention,
        kind=kind,
        relation=relation,
        rows=rows,
    )


def coerce_structured_candidate(
    value: object,
) -> StructuredCandidate | None:
    """Normalize a structured argument arriving at any layer to a ``StructuredCandidate``.

    Accepts None, an already-parsed ``StructuredCandidate``, a JSON object string, or a mapping
    (a client transports the payload as canonical JSON). Raises ``ValueError`` on anything else.
    """
    if value is None:
        return None
    if isinstance(value, StructuredCandidate):
        return value
    if isinstance(value, str):
        if not value.strip():
            return None
        return parse_structured_candidate(json.loads(value))
    if isinstance(value, Mapping):
        return parse_structured_candidate(value)
    raise ValueError("structured must be an object, a JSON object string or a StructuredCandidate")


__all__ = [
    "DEFAULT_OPERATION",
    "DEFAULT_SCOPE",
    "MAX_ENTITY_UUID_LEN",
    "MAX_MENTION_LEN",
    "MAX_ATTRIBUTE_LEN",
    "MAX_QUOTE_LEN",
    "MIN_ROWS",
    "MAX_ROWS",
    "StructuredCandidate",
    "StructuredRow",
    "coerce_structured_candidate",
    "parse_structured_candidate",
]
