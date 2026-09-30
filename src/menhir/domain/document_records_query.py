"""Pure frozen collection-scoped query input values.

:class:`RecordsQuery`, :class:`MoneyFilter` and :class:`ActorFilter` are pure
values describing which stored documentary claims a later query execution may
match inside one explicit named collection. This module does not execute
queries, touch storage, authenticate cursors or select payload schemas; it only
validates shapes and produces a bounded canonical encoding plus a SHA-256
digest that binds the namespace, collection, every filter field and the page
size while excluding the cursor.

Optional filter fields are ``None`` (unset) or a validated non-blank string
preserved verbatim; empty-versus-unset stays distinct for set-like tuples.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from menhir.domain.document_money import parse_money_amount, validate_currency_code
from menhir.domain.document_time_query import TimeFilter
from menhir.domain.namespace import namespace_group_id_error, normalize_namespace

__all__ = [
    "QUERY_SCHEMA_VERSION",
    "ActorFilter",
    "MoneyFilter",
    "RecordsQuery",
    "records_query_bytes",
    "records_query_digest",
]

QUERY_SCHEMA_VERSION = 1

_DEFAULT_PAGE_SIZE = 100
_MIN_PAGE_SIZE = 1
_MAX_PAGE_SIZE = 1000
_MAX_CURSOR_CHARS = 4096
_MAX_QUERY_BYTES = 65536

_INTERPRETATIONS: frozenset[str] = frozenset(
    {"source_statement", "inference", "allegation"}
)
_REVIEW_STATUSES: frozenset[str] = frozenset(
    {"unreviewed", "confirmed", "rejected", "corrected"}
)

# Strict ASCII numeric major.minor.patch: no leading zeros, no build suffix,
# no trailing newline or whitespace.
_SCHEMA_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def _require_str(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_nonblank(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text.strip():
        raise ValueError(f"{name} must be non-blank")
    return text


def _require_optional_nonblank(name: str, value: object) -> str | None:
    if value is None:
        return None
    return _require_nonblank(name, value)


def _require_tuple(name: str, value: object) -> tuple:
    if isinstance(value, list) or not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple, not a list or other sequence")
    return value


def _require_str_tuple(name: str, value: object) -> tuple[str, ...]:
    members = _require_tuple(name, value)
    seen: set[str] = set()
    checked: list[str] = []
    for index, member in enumerate(members):
        text = _require_nonblank(f"{name}[{index}]", member)
        if text in seen:
            raise ValueError(f"{name} contains duplicate entry {text!r}")
        seen.add(text)
        checked.append(text)
    return tuple(checked)


def _require_schema_versions(name: str, value: object) -> tuple[str, ...] | None:
    if value is None:
        return None
    members = _require_str_tuple(name, value)
    for index, member in enumerate(members):
        if _SCHEMA_VERSION.fullmatch(member) is None:
            raise ValueError(
                f"{name}[{index}] must be strict ASCII numeric major.minor.patch "
                "(no leading zeros, build suffix, whitespace or newline)"
            )
    return members


def _require_enum_tuple(name: str, value: object, allowed: frozenset[str]) -> tuple[str, ...] | None:
    if value is None:
        return None
    members = _require_str_tuple(name, value)
    for index, member in enumerate(members):
        if member not in allowed:
            raise ValueError(
                f"{name}[{index}] must be one of {sorted(allowed)}, got {member!r}"
            )
    return members


def _require_page_size(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool")
    if not _MIN_PAGE_SIZE <= value <= _MAX_PAGE_SIZE:
        raise ValueError(f"{name} must be between {_MIN_PAGE_SIZE} and {_MAX_PAGE_SIZE}")
    return value


def _require_cursor(name: str, value: object) -> str | None:
    text = _require_optional_nonblank(name, value)
    if text is not None and len(text) > _MAX_CURSOR_CHARS:
        raise ValueError(f"{name} must be at most {_MAX_CURSOR_CHARS} characters")
    if text is not None:
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("cursor must be valid UTF-8 text") from error
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_str(name, value)
    if not text or text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _canonical_bytes(payload: object) -> bytes:
    """Compact sorted UTF-8 JSON; unpaired surrogates fail as ValueError."""
    text = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError(f"query contains text that is not valid UTF-8: {error}") from error


@dataclass(frozen=True)
class MoneyFilter:
    """Optional money constraints; no payment inference, no fabricated MoneyValue.

    ``category`` and ``role`` are opaque vocabulary preserved verbatim;
    ``amount`` is the shared strict decimal string grammar with the original
    spelling preserved; ``currency`` is the shared syntactic three-uppercase-
    letter token with no ISO-4217 membership claim. An all-``None`` filter is
    valid and restricts nothing by itself.
    """

    category: str | None = None
    role: str | None = None
    amount: str | None = None
    currency: str | None = None

    def __post_init__(self) -> None:
        _require_optional_nonblank("category", self.category)
        _require_optional_nonblank("role", self.role)
        if self.amount is not None:
            parse_money_amount(_require_str("amount", self.amount))
        if self.currency is not None:
            validate_currency_code(_require_str("currency", self.currency))

    @property
    def amount_decimal(self) -> Decimal | None:
        """Exact numeric value of ``amount`` without scale normalization."""
        return None if self.amount is None else Decimal(self.amount)


@dataclass(frozen=True)
class ActorFilter:
    """Optional actor constraints; data only, no entity lookup or alias resolution."""

    name: str | None = None
    entity_id: str | None = None

    def __post_init__(self) -> None:
        _require_optional_nonblank("name", self.name)
        _require_optional_nonblank("entity_id", self.entity_id)


@dataclass(frozen=True)
class RecordsQuery:
    """A frozen collection-scoped query description; execution happens elsewhere.

    ``collection_id`` is required and opaque (no hex shape rule). Set-like
    tuple filters accept empty tuples as a distinct value from ``None`` and
    refuse duplicates. ``page_size`` defaults to 100 and accepts 1..1000.
    The cursor is optional opaque bounded text and is excluded from the
    canonical encoding and digest.
    """

    collection_id: str
    payload_kind: str | None = None
    payload_schema_versions: tuple[str, ...] | None = None
    money: MoneyFilter | None = None
    time: TimeFilter | None = None
    actor: ActorFilter | None = None
    interpretations: tuple[str, ...] | None = None
    source_classifications: tuple[str, ...] | None = None
    review_statuses: tuple[str, ...] | None = None
    page_size: int = _DEFAULT_PAGE_SIZE
    cursor: str | None = None

    def __post_init__(self) -> None:
        _require_nonblank("collection_id", self.collection_id)
        _require_optional_nonblank("payload_kind", self.payload_kind)
        _require_schema_versions("payload_schema_versions", self.payload_schema_versions)
        if self.money is not None and not isinstance(self.money, MoneyFilter):
            raise ValueError("money must be a MoneyFilter or None")
        if self.time is not None and not isinstance(self.time, TimeFilter):
            raise ValueError("time must be a TimeFilter or None")
        if self.actor is not None and not isinstance(self.actor, ActorFilter):
            raise ValueError("actor must be an ActorFilter or None")
        _require_enum_tuple("interpretations", self.interpretations, _INTERPRETATIONS)
        if self.source_classifications is not None:
            _require_str_tuple("source_classifications", self.source_classifications)
        _require_enum_tuple("review_statuses", self.review_statuses, _REVIEW_STATUSES)
        _require_page_size("page_size", self.page_size)
        _require_cursor("cursor", self.cursor)
        # Enforce the canonical size bound over the query node alone so an
        # oversized query refuses at construction, without any namespace or
        # schema callback and without host I/O.
        node_bytes = _canonical_bytes(_query_node(self))
        if len(node_bytes) > _MAX_QUERY_BYTES:
            raise ValueError(f"canonical query node exceeds {_MAX_QUERY_BYTES} bytes")


def _sorted_or_none(value: tuple[str, ...] | None) -> list[str] | None:
    # Set-like filter tuples are semantically unordered: encode sorted for a
    # stable digest; duplicates are already refused at construction.
    return None if value is None else sorted(value)


def _query_node(query: RecordsQuery) -> dict[str, object]:
    """All bound query fields except the cursor, in canonical-ready form."""
    money = query.money
    time_filter = query.time
    actor = query.actor
    return {
        "collection_id": query.collection_id,
        "payload_kind": query.payload_kind,
        "payload_schema_versions": _sorted_or_none(query.payload_schema_versions),
        "money": None if money is None else {
            "category": money.category,
            "role": money.role,
            "amount": money.amount,
            "currency": money.currency,
        },
        "time": None if time_filter is None else {
            "period": {
                "value": time_filter.period.value,
                "precision": time_filter.period.precision,
            },
            "period_end": {
                "value": time_filter.period_end.value,
                "precision": time_filter.period_end.precision,
            },
        },
        "actor": None if actor is None else {
            "name": actor.name,
            "entity_id": actor.entity_id,
        },
        "interpretations": _sorted_or_none(query.interpretations),
        "source_classifications": _sorted_or_none(query.source_classifications),
        "review_statuses": _sorted_or_none(query.review_statuses),
        "page_size": query.page_size,
    }


def records_query_bytes(query: RecordsQuery, *, namespace: str) -> bytes:
    """Canonical compact sorted UTF-8 encoding of the bound query.

    The root binds ``query_schema_version``, the explicitly checked namespace
    (no implicit default) and the query node without the cursor. The final
    encoded size is bounded; unpaired surrogates refuse as ValueError.
    """
    if not isinstance(query, RecordsQuery):
        raise ValueError("query must be a RecordsQuery")
    payload = {
        "query_schema_version": QUERY_SCHEMA_VERSION,
        "namespace": normalize_namespace(_require_namespace("namespace", namespace)),
        "query": _query_node(query),
    }
    encoded = _canonical_bytes(payload)
    if len(encoded) > _MAX_QUERY_BYTES:
        raise ValueError(f"canonical query encoding exceeds {_MAX_QUERY_BYTES} bytes")
    return encoded


def records_query_digest(query: RecordsQuery, *, namespace: str) -> str:
    """SHA-256 of :func:`records_query_bytes`; query identity, not authentication."""
    return hashlib.sha256(records_query_bytes(query, namespace=namespace)).hexdigest()
