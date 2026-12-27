"""Lost subject inventory: when an erasure's recorded subjects are missing a part.

An erasure's durable subjects are what every replay and every operator check works from. A row
whose subjects were never recorded, or whose inventory lost a kind, must not be finished as done
with nothing deleted. This module owns the one rule for which subjects a row has, and which of
them an operator's supplied name would restore from the row's own target column.

The stored request is never consulted to pick what is restored, even when it is readable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from menhir.infrastructure.erasure_subjects import INVENTORY_RESTORED
from menhir.infrastructure.graph_operations_model import encodes_utf8
from menhir.infrastructure.graph_operations_namespace_block import NAMESPACE_KEY_PREFIX
from menhir.services.erasure_request import EraseName

#: Fixed observed_error when a row has no erasable subject ever recorded.
MISSING_SUBJECTS_ERROR = "subject inventory is missing"

#: Subject types that are not something an erase can work from: the born-purged GRAPH_MEMBER,
#: INVENTORY_RESTORED and HELD_ENTITY markers, plus DEPARTED_UUID. A departed node left the graph
#: before the namespace erase: it is history found along the way, not the erase's target, so it
#: cannot say what an erase was for.
_NON_ERASABLE = frozenset({"GRAPH_MEMBER", INVENTORY_RESTORED, "DEPARTED_UUID", "HELD_ENTITY"})

_MEMORY = "memory"
_NAMESPACE = "namespace"


def is_erasable(subject: Mapping[str, Any]) -> bool:
    """True for a recorded subject an erase can work from (purged or not)."""
    return subject.get("subject_type") not in _NON_ERASABLE


def erasable_subjects(subjects: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The recorded subjects an erase can work from, purged or not."""
    return [subject for subject in subjects if is_erasable(subject)]


def has_inventory_restored_marker(subjects: Iterable[Mapping[str, Any]]) -> bool:
    """True when any recorded row is the INVENTORY_RESTORED marker."""
    return any(subject.get("subject_type") == INVENTORY_RESTORED for subject in subjects)


def subject_values(subjects: Iterable[Mapping[str, Any]], subject_type: str) -> set[str]:
    """The values of one subject type in ``subjects``."""
    return {
        str(subject.get("subject_value"))
        for subject in subjects
        if subject.get("subject_type") == subject_type
    }


def _usable(value: object) -> bool:
    """A stored column value a subject can record verbatim: non-blank, untrimmed, UTF-8."""
    return isinstance(value, str) and bool(value) and value == value.strip() and encodes_utf8(value)


def _is_namespace_row(row: Mapping[str, Any]) -> bool:
    target = row.get("target_key")
    return isinstance(target, str) and target.startswith(NAMESPACE_KEY_PREFIX)


def _namespace_group(row: Mapping[str, Any]) -> object:
    """The group encoded in ``row["target_key"]`` (unstripped, as stored)."""
    target = row.get("target_key")
    return target[len(NAMESPACE_KEY_PREFIX):] if isinstance(target, str) else None


def restorable_subject(
    row: Mapping[str, Any], recorded: Iterable[Mapping[str, Any]]
) -> tuple[str, str] | None:
    """The ``(subject_type, subject_value)`` the row's own column would restore, or None.

    A memory row (not a namespace row, no NAMESPACE subject) restores its ``target_uuid`` only
    when no erasable subject was ever recorded. A namespace row restores the group in its
    ``target_key`` whenever it has no NAMESPACE subject, whatever else it has.
    """
    subjects = list(recorded)
    has_namespace = any(s.get("subject_type") == "NAMESPACE" for s in subjects)
    if _is_namespace_row(row):
        if has_namespace:
            return None
        group = _namespace_group(row)
        return ("NAMESPACE", group) if _usable(group) else None
    if has_namespace or any(is_erasable(s) for s in subjects):
        return None
    target = row.get("target_uuid")
    return ("NODE_UUID", target) if _usable(target) else None


def missing_name_kind(
    row: Mapping[str, Any], recorded: Iterable[Mapping[str, Any]]
) -> str | None:
    """``"memory"`` or ``"namespace"`` when the row's missing inventory is restorable by name."""
    pair = restorable_subject(row, recorded)
    if pair is None:
        return None
    return _NAMESPACE if pair[0] == "NAMESPACE" else _MEMORY


def _name_matches_pair(pair: tuple[str, str], named: EraseName | None) -> bool:
    if named is None:
        return False
    if pair[0] == "NODE_UUID":
        return named.memory == pair[1] and named.namespace is None
    return named.namespace == pair[1] and named.memory is None


def restored_write(
    row: Mapping[str, Any],
    recorded: Iterable[Mapping[str, Any]],
    named: EraseName | None,
) -> list[tuple[str, str]] | None:
    """The subject rows a matching name restores, marker included, or None.

    Returned as ``(subject_type, subject_value)`` pairs for one atomic ``record_subjects`` call.
    """
    pair = restorable_subject(row, recorded)
    if pair is None or not _name_matches_pair(pair, named):
        return None
    kind = _NAMESPACE if pair[0] == "NAMESPACE" else _MEMORY
    return [pair, (INVENTORY_RESTORED, kind)]


def effective_subjects(
    row: Mapping[str, Any],
    recorded: Iterable[Mapping[str, Any]],
    named: EraseName | None,
) -> list[Mapping[str, Any]]:
    """``recorded`` plus what a matching ``named`` would restore, as subject rows.

    The single rule every safety check and name check uses, so a namespace row whose NAMESPACE
    subject is missing is still treated as a namespace erase when the operator names its group.
    """
    subjects = list(recorded)
    restore = restored_write(row, subjects, named)
    if restore is None:
        return subjects
    return subjects + [
        {"subject_type": subject_type, "subject_value": subject_value}
        for subject_type, subject_value in restore
    ]
