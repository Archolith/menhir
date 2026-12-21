"""Pure renderer: one compact entity profile -> one human-readable line.

Takes an already-scrubbed ``compact_payload`` dict (see
:mod:`menhir.domain.compact_profile`) and returns a single-line summary a
consuming LLM can narrate from. Pure and offline: no IO, no graph, reads only
the mapping it is handed.

Relation wording (deterministic, placeholder-safe). The profiled entity is
``<name>``; the other side is ``<other>`` -- ``other_name``, or ``you`` when
``to_self`` is set:

* ``kind`` ``"other"`` (label ``other:<VERB>``) -> the ``other:`` prefix is
  dropped, ``_`` becomes a space and the result is lowercased to ``<verb>``;
  ``holder_is_self_entity`` True -> ``<verb> <other>`` (e.g. ``works on Acme``),
  False -> ``<other> <verb> <name>`` (e.g. ``you gave as gift Sam``). A label
  that is empty once the prefix is dropped renders nothing.
* ``holder_is_self_entity`` True: a family label -> ``family:<role> of <other>``
  (e.g. ``family:brother of you``, ``family:father of Lily``); any other label
  -> ``<label> <other>`` (e.g. ``works_at Acme``, ``manager_of you``).
* ``holder_is_self_entity`` False: a family label -> ``<name>'s <role>:
  <other>`` (e.g. ``Lily's father: Sam``, ``Sam's father: you``); any other
  label -> ``<other> <label> <name>`` (e.g. ``Sam manager_of Lily``, ``you
  manager_of Sam``).

Change-kind wording: a value change is rendered ``(changed, was <previous>)``
or ``(corrected, was <previous>)`` only for the kinds that are *proven*: in
:mod:`menhir.domain.scalar_changes` those are ``"changed"`` and
``"corrected"``. Every other kind -- ``"ended"``, ``"disputed"``, or an
unknown/absent one -- is unproven and rendered with the neutral ``(no longer
current, was <previous>)``. The ``, was <previous>`` part is omitted when the
state carries no ``previous_value``.

All free text is already scrubbed upstream; whitespace is collapsed to single
spaces so the line is always one line.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: The proven change kinds, worded as a change (see module docstring).
PROVEN_CHANGE_KINDS: frozenset[str] = frozenset({"changed", "corrected"})

#: Up to this many ``also "<name>"`` aliases are shown.
MAX_ALSO_NAMES = 3

_WHITESPACE = re.compile(r"\s+")
_FAMILY_PREFIX = "family:"
_OTHER_KIND = "other"
_OTHER_PREFIX = "other:"


def _squash(value: object) -> str:
    """Collapse all whitespace (including newlines) to single spaces, then strip."""
    return _WHITESPACE.sub(" ", "" if value is None else str(value)).strip()


def _role_of(label: str) -> str:
    """The bare role word of a ``family:<role>`` label, else the label itself."""
    if label.startswith(_FAMILY_PREFIX):
        return label[len(_FAMILY_PREFIX):]
    return label


def _verb_of(label: str) -> str:
    """The bare verb of an ``other:<VERB>`` label: prefix dropped, ``_`` -> space, lowercased."""
    if label.startswith(_OTHER_PREFIX):
        label = label[len(_OTHER_PREFIX):]
    return label.replace("_", " ").lower()


def _render_relation(relation: Mapping[str, Any], name: str) -> str | None:
    """One relation clause, or ``None`` when it carries no usable label."""
    label = _squash(relation.get("label"))
    if not label:
        return None
    other = _squash(relation.get("other_name")) or "someone"
    if relation.get("to_self"):
        other = "you"
    if relation.get("kind") == _OTHER_KIND:
        verb = _verb_of(label)
        if not verb:
            return None
        if relation.get("holder_is_self_entity"):
            return f"{verb} {other}"
        return f"{other} {verb} {name}"
    family = label.startswith(_FAMILY_PREFIX)
    if relation.get("holder_is_self_entity"):
        if family:
            return f"{label} of {other}"
        return f"{label} {other}"
    if family:
        return f"{name}'s {_role_of(label)}: {other}"
    return f"{other} {label} {name}"


def _render_state(state: Mapping[str, Any]) -> str:
    """One ``attribute = value`` clause, with a change note only when a kind is present."""
    attribute = _squash(state.get("attribute"))
    value = _squash(state.get("value"))
    clause = f"{attribute} = {value}"
    kind = state.get("change_kind")
    if kind is None:
        return clause
    previous = state.get("previous_value")
    was = f", was {_squash(previous)}" if previous not in (None, "") else ""
    word = str(kind) if str(kind) in PROVEN_CHANGE_KINDS else "no longer current"
    return f"{clause} ({word}{was})"



def _render_fact(fact: Mapping[str, Any]) -> str | None:
    """One fact clause, noting what it replaced when the fact carries that text."""
    text = _squash(fact.get("text"))
    if not text:
        return None
    replaced = fact.get("replaced_text")
    if replaced not in (None, ""):
        return f"{text} (was {_squash(replaced)})"
    return text


def _name_part(profile: Mapping[str, Any]) -> str:
    """``Name (kind; also "x", "y")`` with kind omitted when absent."""
    name = _squash(profile.get("name")) or "unknown"
    inner: list[str] = []
    kind = _squash(profile.get("kind"))
    if kind:
        inner.append(kind)
    also = [
        _squash(alias)
        for alias in (profile.get("names") or ())
        if _squash(alias)
    ][:MAX_ALSO_NAMES]
    if also:
        inner.append("also " + ", ".join(f'"{alias}"' for alias in also))
    if not inner:
        return name
    return f"{name} ({'; '.join(inner)})"


def render_profile_line(profile: Mapping[str, Any]) -> str:
    """Render one compact profile mapping as a single ``[Profile] ...`` line.

    Deterministic and pure. Clause order is relations, then state, then facts;
    the ``[disputed]`` and ``[incomplete]`` markers are appended last when their
    flags are set. Empty input renders a minimal ``[Profile] unknown`` line.
    """
    name = _squash(profile.get("name")) or "unknown"
    clauses: list[str] = []
    for relation in profile.get("relations") or ():
        rendered = _render_relation(relation, name)
        if rendered:
            clauses.append(rendered)
    for state in profile.get("state") or ():
        clauses.append(_render_state(state))
    for fact in profile.get("facts") or ():
        rendered = _render_fact(fact)
        if rendered:
            clauses.append(rendered)

    line = f"[Profile] {_name_part(profile)}"
    if clauses:
        line += ": " + "; ".join(clauses)
    if profile.get("disputed"):
        line += " [disputed]"
    if profile.get("state_incomplete"):
        line += " [incomplete]"
    return _WHITESPACE.sub(" ", line).strip()


__all__ = [
    "MAX_ALSO_NAMES",
    "PROVEN_CHANGE_KINDS",
    "render_profile_line",
]
