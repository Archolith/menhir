"""Strict pure version-1 JSON codec for advisory :class:`SourceClaim` candidates.

This module converts :class:`SourceClaim` values to canonical UTF-8 JSON bytes
and back. It is candidate serialization only: it never performs evidence
admission, never constructs a :class:`VerifiedSourceClaim`, never selects a
payload schema callback, never grants authority and never performs I/O.
``authority`` and ``grant_id`` are preserved verbatim as untrusted candidate
labels.

Canonical encoding is UTF-8 with ``sort_keys=True``, compact separators,
``ensure_ascii=False`` and ``allow_nan=False``. No Unicode, time or decimal
normalization is applied. Confidence is encoded only as ``null`` or the exact
``str()`` spelling of its finite :class:`~decimal.Decimal` (trailing zeros and
signed zero preserved). The payload mapping reuses
:func:`canonical_payload_bytes` / :func:`payload_from_bytes` semantics and
keeps their independent 1 MiB / depth-32 budgets. The whole envelope is
bounded at 2 MiB and a container depth of 64 (root at depth 0).

Refusal contract (``ValueError`` unless noted): non-bytes input
(``TypeError``), invalid UTF-8, non-finite JSON numbers anywhere (including
``1e400``), duplicate JSON keys at any level, unknown schema versions,
missing/extra keys at every fixed shape (including nullable fields, whose
keys are still required), wrong scalar/array types (no string/numeric/null
coercion; bools refused for integer fields), confidence that is neither
``null`` nor an exact ``Decimal`` string spelling, and oversized or over-deep
input. Malformed reconstruction failures (``TypeError``/``KeyError``/
``OverflowError``) are re-raised as ``ValueError``.
"""

from __future__ import annotations

import json
import math
import re
from decimal import Decimal, DecimalException
from typing import Any, Callable, Mapping

from menhir.domain.document_claim import (
    ActorMention,
    ConfirmPayload,
    CorrectionPayload,
    EntityLink,
    LinkPayload,
    RejectPayload,
    ReviewEntry,
    ReviewState,
    SourceClaim,
    UnlinkPayload,
)
from menhir.domain.document_citation import DocumentCitation
from menhir.domain.document_payload import (
    canonical_payload_bytes,
    payload_from_bytes,
)
from menhir.domain.document_representation import SourceLocator
from menhir.domain.document_time import IntervalEndpoint, TimeValue

__all__ = [
    "CLAIM_SCHEMA_VERSION",
    "MAX_CLAIM_DEPTH",
    "MAX_CLAIM_SERIALIZED_BYTES",
    "source_claim_bytes",
    "source_claim_from_bytes",
    "review_entry_bytes",
    "review_entry_from_bytes",
]

#: The only accepted envelope schema version.
CLAIM_SCHEMA_VERSION = 1

#: Maximum size in bytes of the raw input and of the canonical encoding.
MAX_CLAIM_SERIALIZED_BYTES = 2 * 1024 * 1024

#: Maximum container depth of the whole envelope (root counted as depth 0).
MAX_CLAIM_DEPTH = 64

_ROOT_KEYS = frozenset(
    {
        "claim_schema_version",
        "claim_id",
        "namespace",
        "source_id",
        "spans",
        "interpretation",
        "source_classification",
        "payload_kind",
        "payload_schema_version",
        "payload",
        "time",
        "actors",
        "premise_claim_ids",
        "confidence",
        "authority",
        "grant_id",
        "review",
        "revision",
        "superseded_by",
    }
)

_CITATION_KEYS = frozenset(
    {
        "span_id",
        "representation_id",
        "unit_id",
        "locator",
        "char_start",
        "char_end",
        "quote",
    }
)

_LOCATOR_KEYS = frozenset({"kind", "coordinates"})

_TIME_KEYS = frozenset(
    {
        "kind",
        "day",
        "instant",
        "month",
        "year",
        "interval_start",
        "interval_end",
        "basis",
        "reported_label",
    }
)

_ENDPOINT_KEYS = frozenset({"value", "precision"})

_ACTOR_KEYS = frozenset({"mention_id", "name", "role", "entity_link"})

_ENTITY_LINK_KEYS = frozenset({"entity_id", "decision_id", "status"})

_REVIEW_KEYS = frozenset({"status", "history"})

_REVIEW_ENTRY_KEYS = frozenset(
    {
        "review_id",
        "reviewer",
        "at",
        "decision",
        "decision_payload",
        "evidence",
        "reason",
        "prior_revision",
        "resulting_revision",
    }
)

_CORRECTION_PAYLOAD_KEYS = frozenset(
    {
        "payload_schema_version",
        "payload",
        "time",
        "correction_of_review_id",
        "span_ids",
        "actors",
    }
)

_EMPTY_KEYS: frozenset[str] = frozenset()

_DECISION_PAYLOAD_FIELDS: dict[type, tuple[str, ...]] = {
    ConfirmPayload: (),
    RejectPayload: (),
    LinkPayload: ("mention_id", "target_entity_id"),
    UnlinkPayload: ("link_decision_id",),
    CorrectionPayload: (
        "payload_schema_version",
        "payload",
        "time",
        "correction_of_review_id",
        "span_ids",
        "actors",
    ),
}

_DECISIONS: frozenset[str] = frozenset(
    {"confirm", "reject", "link", "unlink", "correct"}
)

_DECIMAL_PATTERN = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?$"
)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"claim literal {name!r} is not valid (NaN/infinity refused)")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"claim contains duplicate key {key!r}")
        result[key] = value
    return result


def _check_depth_and_finiteness(node: Any, depth: int) -> None:
    if isinstance(node, (dict, list)) and depth > MAX_CLAIM_DEPTH:
        raise ValueError(
            f"claim nesting depth exceeds MAX_CLAIM_DEPTH ({MAX_CLAIM_DEPTH})"
        )
    if isinstance(node, bool) or node is None or isinstance(node, (str, int)):
        return
    if isinstance(node, float):
        if not math.isfinite(node):
            raise ValueError("claim contains a non-finite JSON number")
        return
    if isinstance(node, dict):
        for value in node.values():
            _check_depth_and_finiteness(value, depth + 1)
        return
    if isinstance(node, list):
        for value in node:
            _check_depth_and_finiteness(value, depth + 1)
        return
    raise ValueError(f"claim contains a non-JSON value of type {type(node).__name__!r}")


def _construct(name: str, factory: Callable[[], Any]) -> Any:
    try:
        return factory()
    except (TypeError, KeyError, OverflowError, ValueError) as error:
        raise ValueError(f"{name} could not be reconstructed: {error}") from error


def _require_object(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    return value


def _require_exact_keys(
    obj: Mapping[str, Any], expected: frozenset[str], name: str
) -> None:
    present = frozenset(obj)
    if present != expected:
        missing = sorted(expected - present)
        extra = sorted(present - expected)
        raise ValueError(
            f"{name} keys must be exactly {sorted(expected)}; "
            f"missing {missing}, unexpected {extra}"
        )


def _require_string(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _require_optional_string(value: Any, name: str) -> str | None:
    if value is None:
        return None
    return _require_string(value, name)


def _require_integer(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool or other type")
    return value


def _require_optional_integer(value: Any, name: str) -> int | None:
    if value is None:
        return None
    return _require_integer(value, name)


def _require_string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a JSON array of strings")
    return [_require_string(item, f"{name}[{index}]") for index, item in enumerate(value)]


# --- encoding ---------------------------------------------------------------


def _locator_node(locator: SourceLocator) -> dict[str, Any]:
    return {
        "kind": locator.kind,
        "coordinates": [[key, value] for key, value in locator.coordinates],
    }


def _endpoint_node(endpoint: IntervalEndpoint | None) -> dict[str, Any] | None:
    if endpoint is None:
        return None
    return {"value": endpoint.value, "precision": endpoint.precision}


def _time_node(value: TimeValue) -> dict[str, Any]:
    return {
        "kind": value.kind,
        "day": value.day,
        "instant": value.instant,
        "month": value.month,
        "year": value.year,
        "interval_start": _endpoint_node(value.interval_start),
        "interval_end": _endpoint_node(value.interval_end),
        "basis": value.basis,
        "reported_label": value.reported_label,
    }


def _entity_link_node(link: EntityLink | None) -> dict[str, Any] | None:
    if link is None:
        return None
    return {
        "entity_id": link.entity_id,
        "decision_id": link.decision_id,
        "status": link.status,
    }


def _actor_node(actor: ActorMention) -> dict[str, Any]:
    return {
        "mention_id": actor.mention_id,
        "name": actor.name,
        "role": actor.role,
        "entity_link": _entity_link_node(actor.entity_link),
    }


def _confidence_node(confidence: Any) -> str | None:
    if confidence is None:
        return None
    return str(confidence)


def _payload_node(payload: Mapping[str, Any]) -> Any:
    return json.loads(canonical_payload_bytes(payload))


def _decision_payload_node(payload: Any) -> dict[str, Any]:
    fields = _DECISION_PAYLOAD_FIELDS.get(type(payload))
    if fields is None:
        raise ValueError(
            f"unsupported decision payload type {type(payload).__name__!r}"
        )
    node: dict[str, Any] = {}
    for field_name in fields:
        value = getattr(payload, field_name)
        if field_name == "payload":
            node[field_name] = _payload_node(value)
        elif field_name == "time":
            node[field_name] = _time_node(value) if value is not None else None
        elif field_name == "actors":
            node[field_name] = (
                [_actor_node(actor) for actor in value] if value is not None else None
            )
        elif field_name == "span_ids":
            node[field_name] = list(value) if value is not None else None
        else:
            node[field_name] = value
    return node


def _review_entry_node(entry: ReviewEntry) -> dict[str, Any]:
    return {
        "review_id": entry.review_id,
        "reviewer": entry.reviewer,
        "at": entry.at,
        "decision": entry.decision,
        "decision_payload": _decision_payload_node(entry.decision_payload),
        "evidence": list(entry.evidence),
        "reason": entry.reason,
        "prior_revision": entry.prior_revision,
        "resulting_revision": entry.resulting_revision,
    }


def _review_node(review: ReviewState) -> dict[str, Any]:
    return {
        "status": review.status,
        "history": [_review_entry_node(entry) for entry in review.history],
    }


def _citation_node(citation: DocumentCitation) -> dict[str, Any]:
    return {
        "span_id": citation.span_id,
        "representation_id": citation.representation_id,
        "unit_id": citation.unit_id,
        "locator": _locator_node(citation.locator),
        "char_start": citation.char_start,
        "char_end": citation.char_end,
        "quote": citation.quote,
    }


def _claim_node(claim: SourceClaim) -> dict[str, Any]:
    return {
        "claim_schema_version": CLAIM_SCHEMA_VERSION,
        "claim_id": claim.claim_id,
        "namespace": claim.namespace,
        "source_id": claim.source_id,
        "spans": [_citation_node(span) for span in claim.spans],
        "interpretation": claim.interpretation,
        "source_classification": claim.source_classification,
        "payload_kind": claim.payload_kind,
        "payload_schema_version": claim.payload_schema_version,
        "payload": _payload_node(claim.payload),
        "time": _time_node(claim.time),
        "actors": [_actor_node(actor) for actor in claim.actors],
        "premise_claim_ids": list(claim.premise_claim_ids),
        "confidence": _confidence_node(claim.confidence),
        "authority": claim.authority,
        "grant_id": claim.grant_id,
        "review": _review_node(claim.review),
        "revision": claim.revision,
        "superseded_by": claim.superseded_by,
    }


def source_claim_bytes(claim: SourceClaim) -> bytes:
    """Encode one candidate claim to canonical compact UTF-8 JSON bytes.

    Raises ``TypeError`` for anything other than a :class:`SourceClaim` and
    ``ValueError`` when the envelope is not canonically encodable or exceeds
    :data:`MAX_CLAIM_SERIALIZED_BYTES` / :data:`MAX_CLAIM_DEPTH`.
    """
    if not isinstance(claim, SourceClaim):
        raise TypeError("source_claim_bytes requires a SourceClaim")
    return _canonical_document_bytes(_claim_node(claim))


def _canonical_document_bytes(node: Any) -> bytes:
    _check_depth_and_finiteness(node, 0)
    try:
        encoded = json.dumps(
            node,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError(f"claim is not canonically encodable: {error}") from error
    if len(encoded) > MAX_CLAIM_SERIALIZED_BYTES:
        raise ValueError(
            "canonical claim exceeds MAX_CLAIM_SERIALIZED_BYTES "
            f"({MAX_CLAIM_SERIALIZED_BYTES})"
        )
    return encoded


# --- decoding ---------------------------------------------------------------


def _decode_locator(value: Any, name: str) -> SourceLocator:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _LOCATOR_KEYS, name)
    kind = _require_string(obj["kind"], f"{name}.kind")
    coordinates = obj["coordinates"]
    if not isinstance(coordinates, list):
        raise ValueError(f"{name}.coordinates must be a JSON array of pairs")
    pairs: list[tuple[str, Any]] = []
    for index, pair in enumerate(coordinates):
        pair_name = f"{name}.coordinates[{index}]"
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"{pair_name} must be a 2-item array")
        key = _require_string(pair[0], f"{pair_name} key")
        coordinate = pair[1]
        if isinstance(coordinate, bool) or not isinstance(coordinate, (str, int)):
            raise ValueError(f"{pair_name} value must be a string or int")
        pairs.append((key, coordinate))
    return _construct(
        f"{name} (SourceLocator)",
        lambda: SourceLocator(kind=kind, coordinates=tuple(pairs)),
    )


def _decode_endpoint(value: Any, name: str) -> IntervalEndpoint | None:
    if value is None:
        return None
    obj = _require_object(value, name)
    _require_exact_keys(obj, _ENDPOINT_KEYS, name)
    endpoint_value = _require_string(obj["value"], f"{name}.value")
    precision = _require_string(obj["precision"], f"{name}.precision")
    return _construct(
        f"{name} (IntervalEndpoint)",
        lambda: IntervalEndpoint(value=endpoint_value, precision=precision),
    )


def _decode_time(value: Any, name: str) -> TimeValue:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _TIME_KEYS, name)
    kind = _require_string(obj["kind"], f"{name}.kind")
    day = _require_optional_string(obj["day"], f"{name}.day")
    instant = _require_optional_string(obj["instant"], f"{name}.instant")
    month = _require_optional_string(obj["month"], f"{name}.month")
    year = _require_optional_integer(obj["year"], f"{name}.year")
    interval_start = _decode_endpoint(obj["interval_start"], f"{name}.interval_start")
    interval_end = _decode_endpoint(obj["interval_end"], f"{name}.interval_end")
    basis = _require_string(obj["basis"], f"{name}.basis")
    reported_label = _require_optional_string(
        obj["reported_label"], f"{name}.reported_label"
    )
    return _construct(
        f"{name} (TimeValue)",
        lambda: TimeValue(
            kind=kind,
            day=day,
            instant=instant,
            month=month,
            year=year,
            interval_start=interval_start,
            interval_end=interval_end,
            basis=basis,
            reported_label=reported_label,
        ),
    )


def _decode_entity_link(value: Any, name: str) -> EntityLink | None:
    if value is None:
        return None
    obj = _require_object(value, name)
    _require_exact_keys(obj, _ENTITY_LINK_KEYS, name)
    entity_id = _require_string(obj["entity_id"], f"{name}.entity_id")
    decision_id = _require_string(obj["decision_id"], f"{name}.decision_id")
    status = _require_string(obj["status"], f"{name}.status")
    return _construct(
        f"{name} (EntityLink)",
        lambda: EntityLink(entity_id=entity_id, decision_id=decision_id, status=status),
    )


def _decode_actor(value: Any, name: str) -> ActorMention:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _ACTOR_KEYS, name)
    mention_id = _require_string(obj["mention_id"], f"{name}.mention_id")
    actor_name = _require_string(obj["name"], f"{name}.name")
    role = _require_optional_string(obj["role"], f"{name}.role")
    entity_link = _decode_entity_link(obj["entity_link"], f"{name}.entity_link")
    return _construct(
        f"{name} (ActorMention)",
        lambda: ActorMention(
            mention_id=mention_id, name=actor_name, role=role, entity_link=entity_link
        ),
    )


def _decode_confidence(value: Any, name: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be null or a string spelling of a Decimal")
    if not _DECIMAL_PATTERN.fullmatch(value):
        raise ValueError(
            f"{name} must be a strict ASCII decimal as str(Decimal) emits it"
        )
    try:
        parsed = Decimal(value)
    except DecimalException as error:
        raise ValueError(f"{name} is not a valid Decimal spelling: {error}") from error
    if not parsed.is_finite() or str(parsed) != value:
        raise ValueError(f"{name} must be spelled exactly as str(Decimal) emits it")
    return parsed


def _decode_payload(value: Any, name: str) -> Mapping[str, Any]:
    obj = _require_object(value, name)
    try:
        canonical = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} is not canonically encodable: {error}") from error
    try:
        return payload_from_bytes(canonical)
    except TypeError as error:
        raise ValueError(f"{name} could not be reconstructed: {error}") from error


def _decode_decision_payload(
    decision: str, value: Any, name: str
) -> ConfirmPayload | RejectPayload | LinkPayload | UnlinkPayload | CorrectionPayload:
    if decision == "confirm":
        _require_exact_keys(_require_object(value, name), _EMPTY_KEYS, name)
        return ConfirmPayload()
    if decision == "reject":
        _require_exact_keys(_require_object(value, name), _EMPTY_KEYS, name)
        return RejectPayload()
    if decision == "link":
        obj = _require_object(value, name)
        _require_exact_keys(obj, {"mention_id", "target_entity_id"}, name)
        mention_id = _require_string(obj["mention_id"], f"{name}.mention_id")
        target = _require_string(obj["target_entity_id"], f"{name}.target_entity_id")
        return _construct(
            f"{name} (LinkPayload)",
            lambda: LinkPayload(mention_id=mention_id, target_entity_id=target),
        )
    if decision == "unlink":
        obj = _require_object(value, name)
        _require_exact_keys(obj, {"link_decision_id"}, name)
        link_decision_id = _require_string(
            obj["link_decision_id"], f"{name}.link_decision_id"
        )
        return _construct(
            f"{name} (UnlinkPayload)",
            lambda: UnlinkPayload(link_decision_id=link_decision_id),
        )
    if decision == "correct":
        obj = _require_object(value, name)
        _require_exact_keys(obj, _CORRECTION_PAYLOAD_KEYS, name)
        payload_schema_version = _require_string(
            obj["payload_schema_version"], f"{name}.payload_schema_version"
        )
        payload = _decode_payload(obj["payload"], f"{name}.payload")
        time = (
            None
            if obj["time"] is None
            else _decode_time(obj["time"], f"{name}.time")
        )
        correction_of_review_id = _require_optional_string(
            obj["correction_of_review_id"], f"{name}.correction_of_review_id"
        )
        span_ids = (
            None
            if obj["span_ids"] is None
            else tuple(_require_string_list(obj["span_ids"], f"{name}.span_ids"))
        )
        raw_actors = obj["actors"]
        if raw_actors is None:
            actors = None
        elif not isinstance(raw_actors, list):
            raise ValueError(f"{name}.actors must be a JSON array when present")
        else:
            actors = tuple(
                _decode_actor(item, f"{name}.actors[{index}]")
                for index, item in enumerate(raw_actors)
            )
        return _construct(
            f"{name} (CorrectionPayload)",
            lambda: CorrectionPayload(
                payload_schema_version=payload_schema_version,
                payload=payload,
                time=time,
                correction_of_review_id=correction_of_review_id,
                span_ids=span_ids,
                actors=actors,
            ),
        )
    raise ValueError(
        f"{name} has unknown decision {decision!r}; expected one of "
        f"{sorted(_DECISIONS)}"
    )


def _decode_review_entry(value: Any, name: str) -> ReviewEntry:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _REVIEW_ENTRY_KEYS, name)
    review_id = _require_string(obj["review_id"], f"{name}.review_id")
    reviewer = _require_string(obj["reviewer"], f"{name}.reviewer")
    at = _require_string(obj["at"], f"{name}.at")
    decision = _require_string(obj["decision"], f"{name}.decision")
    if decision not in _DECISIONS:
        raise ValueError(
            f"{name}.decision must be one of {sorted(_DECISIONS)}, got {decision!r}"
        )
    decision_payload = _decode_decision_payload(
        decision, obj["decision_payload"], f"{name}.decision_payload"
    )
    evidence = tuple(_require_string_list(obj["evidence"], f"{name}.evidence"))
    reason = _require_string(obj["reason"], f"{name}.reason")
    prior_revision = _require_integer(obj["prior_revision"], f"{name}.prior_revision")
    resulting_revision = _require_integer(
        obj["resulting_revision"], f"{name}.resulting_revision"
    )
    return _construct(
        f"{name} (ReviewEntry)",
        lambda: ReviewEntry(
            review_id=review_id,
            reviewer=reviewer,
            at=at,
            decision=decision,
            decision_payload=decision_payload,
            evidence=evidence,
            reason=reason,
            prior_revision=prior_revision,
            resulting_revision=resulting_revision,
        ),
    )


def _decode_review(value: Any, name: str) -> ReviewState:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _REVIEW_KEYS, name)
    status = _require_string(obj["status"], f"{name}.status")
    history = obj["history"]
    if not isinstance(history, list):
        raise ValueError(f"{name}.history must be a JSON array")
    entries = tuple(
        _decode_review_entry(item, f"{name}.history[{index}]")
        for index, item in enumerate(history)
    )
    return _construct(
        f"{name} (ReviewState)",
        lambda: ReviewState(status=status, history=entries),
    )


def _decode_citation(value: Any, name: str) -> DocumentCitation:
    obj = _require_object(value, name)
    _require_exact_keys(obj, _CITATION_KEYS, name)
    span_id = _require_string(obj["span_id"], f"{name}.span_id")
    representation_id = _require_string(
        obj["representation_id"], f"{name}.representation_id"
    )
    unit_id = _require_string(obj["unit_id"], f"{name}.unit_id")
    locator = _decode_locator(obj["locator"], f"{name}.locator")
    char_start = _require_integer(obj["char_start"], f"{name}.char_start")
    char_end = _require_integer(obj["char_end"], f"{name}.char_end")
    quote = _require_string(obj["quote"], f"{name}.quote")
    return _construct(
        f"{name} (DocumentCitation)",
        lambda: DocumentCitation(
            span_id=span_id,
            representation_id=representation_id,
            unit_id=unit_id,
            locator=locator,
            char_start=char_start,
            char_end=char_end,
            quote=quote,
        ),
    )


def _decode_claim(value: Any) -> SourceClaim:
    obj = _require_object(value, "claim document")
    _require_exact_keys(obj, _ROOT_KEYS, "claim document")
    version = obj["claim_schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError("claim_schema_version must be an int, not a bool")
    if version != CLAIM_SCHEMA_VERSION:
        raise ValueError(
            f"unsupported claim_schema_version {version!r}; expected "
            f"{CLAIM_SCHEMA_VERSION}"
        )
    claim_id = _require_string(obj["claim_id"], "claim_id")
    namespace = _require_string(obj["namespace"], "namespace")
    source_id = _require_string(obj["source_id"], "source_id")
    spans = obj["spans"]
    if not isinstance(spans, list):
        raise ValueError("spans must be a JSON array")
    decoded_spans = tuple(
        _decode_citation(item, f"spans[{index}]") for index, item in enumerate(spans)
    )
    interpretation = _require_string(obj["interpretation"], "interpretation")
    source_classification = _require_string(
        obj["source_classification"], "source_classification"
    )
    payload_kind = _require_string(obj["payload_kind"], "payload_kind")
    payload_schema_version = _require_string(
        obj["payload_schema_version"], "payload_schema_version"
    )
    payload = _decode_payload(obj["payload"], "payload")
    time = _decode_time(obj["time"], "time")
    actors = obj["actors"]
    if not isinstance(actors, list):
        raise ValueError("actors must be a JSON array")
    decoded_actors = tuple(
        _decode_actor(item, f"actors[{index}]") for index, item in enumerate(actors)
    )
    premise_claim_ids = tuple(
        _require_string_list(obj["premise_claim_ids"], "premise_claim_ids")
    )
    confidence = _decode_confidence(obj["confidence"], "confidence")
    authority = _require_string(obj["authority"], "authority")
    grant_id = _require_optional_string(obj["grant_id"], "grant_id")
    review = _decode_review(obj["review"], "review")
    revision = _require_integer(obj["revision"], "revision")
    superseded_by = _require_optional_string(obj["superseded_by"], "superseded_by")
    return _construct(
        "claim document (SourceClaim)",
        lambda: SourceClaim(
            claim_id=claim_id,
            namespace=namespace,
            source_id=source_id,
            spans=decoded_spans,
            interpretation=interpretation,
            source_classification=source_classification,
            payload_kind=payload_kind,
            payload_schema_version=payload_schema_version,
            payload=payload,
            time=time,
            actors=decoded_actors,
            premise_claim_ids=premise_claim_ids,
            confidence=confidence,
            authority=authority,
            grant_id=grant_id,
            review=review,
            revision=revision,
            superseded_by=superseded_by,
        ),
    )


def source_claim_from_bytes(data: bytes | bytearray) -> SourceClaim:
    """Decode canonical JSON bytes back into one candidate :class:`SourceClaim`.

    Accepts only ``bytes`` or ``bytearray`` (``TypeError`` otherwise), bounds
    the raw input at :data:`MAX_CLAIM_SERIALIZED_BYTES`, and refuses invalid
    UTF-8, duplicate keys, non-finite numbers, unknown versions, wrong shapes
    or types, and nesting beyond :data:`MAX_CLAIM_DEPTH` with ``ValueError``.
    The result is a candidate claim only, never a
    :class:`~menhir.domain.document_claim.VerifiedSourceClaim`.
    """
    claim = _decode_claim(_document_from_bytes(data))
    source_claim_bytes(claim)  # Recheck canonical size and all Unicode strings.
    return claim


def _document_from_bytes(data: bytes | bytearray) -> Any:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("source_claim_from_bytes requires bytes or bytearray")
    if len(data) > MAX_CLAIM_SERIALIZED_BYTES:
        raise ValueError(
            "claim bytes exceed MAX_CLAIM_SERIALIZED_BYTES "
            f"({MAX_CLAIM_SERIALIZED_BYTES})"
        )
    raw = bytes(data)
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError(f"claim bytes are not valid UTF-8: {error}") from error
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (ValueError, RecursionError) as error:
        raise ValueError(f"claim bytes are not valid canonical JSON: {error}") from error
    _check_depth_and_finiteness(parsed, 0)
    return parsed


def review_entry_bytes(entry: ReviewEntry) -> bytes:
    """Encode one untrusted candidate receipt using the shared bounded claim codec."""
    if not isinstance(entry, ReviewEntry):
        raise TypeError("review_entry_bytes requires a ReviewEntry")
    return _canonical_document_bytes({
        "review_entry_schema_version": 1,
        "entry": _review_entry_node(entry),
    })


def review_entry_from_bytes(data: bytes | bytearray) -> ReviewEntry:
    """Decode a candidate receipt, never authenticate its reviewer or issue a decision."""
    obj = _require_object(_document_from_bytes(data), "review entry document")
    _require_exact_keys(obj, frozenset({"review_entry_schema_version", "entry"}), "review entry document")
    version = _require_integer(obj["review_entry_schema_version"], "review_entry_schema_version")
    if version != 1:
        raise ValueError("unsupported review_entry_schema_version")
    entry = _decode_review_entry(obj["entry"], "entry")
    review_entry_bytes(entry)  # Check canonical growth and all Unicode strings.
    return entry
