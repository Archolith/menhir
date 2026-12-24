"""Pure detector for contradictory relation evidence about one person.

Pure and deterministic: no LLM, no graph, no I/O. Each ``RoleEvidence`` is one statement that a
person holds a relation to the user (``family:brother``, ``partner:wife``, ``coworker``,
``manager_of``) together with the episodes that support it. Evidence with the same label is
merged first, then every pair of different labels is judged:

* two kin labels (``family:`` or ``partner:``) conflict unless the roles are compatible: they
  agree through :func:`menhir.domain.identity_match.roles_agree`, both are partner roles (a
  girlfriend may become a wife), or they differ only by a ``step`` prefix. A kin conflict is
  raised whether or not an episode is shared, except when both episode sets are identical and
  non-empty: one statement naming two roles cannot be separated by episode.
* a family label against a work label (``coworker``, ``manager_of``) conflicts only when both
  episode sets are non-empty and disjoint.
* everything else (friend, partner against work, coworker against manager_of) never conflicts.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from menhir.domain.identity_match import roles_agree

#: Label prefixes that name a kin relation.
_KIN_PREFIXES: tuple[str, ...] = ("family:", "partner:")

#: Labels that name a work relation.
_WORK_LABELS: frozenset[str] = frozenset({"coworker", "manager_of"})


@dataclass(frozen=True)
class RoleEvidence:
    """One statement that the person holds a relation to the user."""

    label: str
    episodes: tuple[str, ...]


@dataclass(frozen=True)
class RelationConflict:
    """Two labels that cannot both describe the same person, with the episodes behind them."""

    key: str
    left: RoleEvidence
    right: RoleEvidence
    shared_episodes: tuple[str, ...]


def find_relation_conflicts(evidence: Iterable[RoleEvidence]) -> tuple[RelationConflict, ...]:
    """Every conflicting pair of labels, sorted by key, each pair reported once."""
    merged = _merge(evidence)
    labels = sorted(merged)
    conflicts: list[RelationConflict] = []
    for index, left_label in enumerate(labels):
        for right_label in labels[index + 1:]:
            left = merged[left_label]
            right = merged[right_label]
            if not _conflicts(left, right):
                continue
            conflicts.append(
                RelationConflict(
                    key=f"{left_label}|{right_label}",
                    left=left,
                    right=right,
                    shared_episodes=tuple(sorted(set(left.episodes) & set(right.episodes))),
                )
            )
    return tuple(sorted(conflicts, key=lambda conflict: conflict.key))


def _merge(evidence: Iterable[RoleEvidence]) -> dict[str, RoleEvidence]:
    """Fold evidence with the same label into one entry (union of episodes, sorted)."""
    episodes: dict[str, set[str]] = {}
    for item in evidence:
        episodes.setdefault(item.label, set()).update(item.episodes)
    return {
        label: RoleEvidence(label=label, episodes=tuple(sorted(found)))
        for label, found in episodes.items()
    }


def _conflicts(left: RoleEvidence, right: RoleEvidence) -> bool:
    """True when the two merged labels cannot both describe the same person."""
    if _is_kin(left.label) and _is_kin(right.label):
        if _kin_compatible(left.label, right.label):
            return False
        # One statement naming two roles cannot be separated by episode.
        return not (left.episodes and left.episodes == right.episodes)
    if _is_family(left.label) and right.label in _WORK_LABELS:
        return _disjoint(left.episodes, right.episodes)
    if _is_family(right.label) and left.label in _WORK_LABELS:
        return _disjoint(left.episodes, right.episodes)
    return False


def _is_kin(label: str) -> bool:
    """True for a ``family:`` or ``partner:`` label."""
    return label.startswith(_KIN_PREFIXES)


def _is_family(label: str) -> bool:
    """True for a ``family:`` label."""
    return label.startswith("family:")


def _disjoint(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """True when both episode sets are non-empty and share no episode."""
    return bool(left) and bool(right) and not (set(left) & set(right))


def _kin_compatible(left_label: str, right_label: str) -> bool:
    """True when two kin labels may describe the same person."""
    if left_label.startswith("partner:") and right_label.startswith("partner:"):
        return True
    left_role = _role(left_label)
    right_role = _role(right_label)
    if roles_agree(left_role, right_role):
        return True
    return roles_agree(_strip_step(left_role), _strip_step(right_role))


def _role(label: str) -> str:
    """The role part of a label, spelled the way ``identity_match`` spells roles."""
    return label.split(":", 1)[1].replace("_", "-")


def _strip_step(role: str) -> str:
    """The role without a leading ``step`` prefix (``stepbrother`` -> ``brother``)."""
    if not role.startswith("step"):
        return role
    return role[len("step"):].lstrip("-") or role


__all__ = ["RelationConflict", "RoleEvidence", "find_relation_conflicts"]
