"""Last-line credential scrub for recall output (#577).

Applied to the finished ``RecallResult`` so it holds for every return path and cannot be
switched off by a retrieval tuning flag. Defence in depth: it redacts what the detector
recognises, nothing more. Fails closed: if the scan itself raises, the text-bearing
sections are withheld rather than returned unchecked.
"""
from __future__ import annotations

import copy
import logging
from dataclasses import fields, is_dataclass, replace
from enum import Enum
from typing import TypeVar, cast

from menhir.domain.payload_scrub import WITHHELD_MESSAGE, PayloadScrubFailed
from menhir.domain.recall import RecallResult
from menhir.domain.secret_scrub import redact, resolve_policy

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

WITHHELD_NOTE = "Recall output withheld: the credential scan failed."


def _clean(text: str | None) -> str | None:
    if not text:
        return text
    return redact(text)[0]


def _scrub_dataclass(value: object) -> object:
    changed: dict[str, object] = {}
    for f in fields(value):  # type: ignore[arg-type]
        current = getattr(value, f.name)
        cleaned = _scrub_value(current)
        if cleaned is not current:
            changed[f.name] = cleaned
    if not changed:
        return value
    clone = copy.copy(value)
    for name, cleaned in changed.items():
        object.__setattr__(clone, name, cleaned)
    return clone


def _scrub_dict(value: dict[object, object]) -> object:
    items = [(_scrub_value(k), _scrub_value(v)) for k, v in value.items()]
    if all(nk is k and nv is v for (nk, nv), (k, v) in zip(items, value.items(), strict=True)):
        return value
    cleaned = dict(items)
    if len(cleaned) != len(items):
        raise ValueError("Redacted dictionary key collision")
    return cleaned


def _scrub_sequence(value: list[object] | tuple[object, ...] | set[object] | frozenset[object]) -> object:
    walked = [_scrub_value(v) for v in value]
    if all(a is b for a, b in zip(walked, value, strict=True)):
        return value
    if isinstance(value, tuple) and type(value) is not tuple:
        return type(value)(*walked)
    return type(value)(walked)


def _scrub_value(value: object) -> object:
    """Redact every string reachable from ``value``; unchanged branches keep their identity.

    Walks dataclasses field by field (so a field added later is covered without a list to
    maintain), dicts (keys too), lists, tuples and sets. Enums and non-text leaves pass through.
    """
    if isinstance(value, Enum):
        return value
    if isinstance(value, str):
        return _clean(value)
    if is_dataclass(value) and not isinstance(value, type):
        return _scrub_dataclass(value)
    if isinstance(value, dict):
        return _scrub_dict(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return _scrub_sequence(value)
    return value


def scrub_read_result(value: _T) -> _T:
    """Credential-scrub a recall-family read result (history, timeline); raise on scan failure.

    Fails closed by raising ``PayloadScrubFailed``: these surfaces already raise on error, so
    the caller converts it like any other failure and no unchecked text is returned.
    """
    if resolve_policy() == "off":
        return value
    try:
        return cast(_T, _scrub_value(value))
    except Exception as exc:  # noqa: BLE001 - withhold unchecked output
        logger.error("Credential scan failed (%s); withholding read result", type(exc).__name__)
        raise PayloadScrubFailed(WITHHELD_MESSAGE) from None


def scrub_recall_result(result: RecallResult) -> RecallResult:
    """Redact credentials in every text-bearing field of a recall result.

    Covers ranked results (including authority, review, stale-anchor and provenance fields),
    source memories, the authority layer, trace, note, query and search_error. If the scan
    itself fails, all of them are withheld.
    """
    try:
        if resolve_policy() == "off":
            return result
        return cast(RecallResult, _scrub_value(result))
    except Exception as exc:  # noqa: BLE001 - withhold unchecked output
        logger.error("Recall credential scan failed (%s); withholding text-bearing output", type(exc).__name__)
        note = WITHHELD_NOTE  # the existing note is unscanned text, so it is dropped too
        return replace(
            result, query="", results=[], source_memories=None, authority_layer=None,
            trace=None, search_error=None, warden_notice=None, query_hint=None, note=note,
        )
