"""Find which returned texts state a value that has changed since, and attach the later one (#1672).

A stored value and a text are linked through their source message, and one message says many things.
So the text itself has to state the old value, be about the same thing, and not be plainly about
someone else. When that is unclear the text stays unlabelled: that is a smaller fault than a wrong
label. Nothing here removes a memory, a fact or a message.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Protocol

from menhir.domain.query_privacy import query_ref, withheld_exc_info
from menhir.domain.recall import ScoredMemory, SourceMemory, TemporalFact
from menhir.domain.temporal import RecallTemporalContext, parse_iso8601
from menhir.domain.utils import EXCERPT_CHARS, excerpt
from menhir.domain.value_change import MAX_LABELLED_CHANGES, ValueChange
from menhir.infrastructure.view_models_scalar import _scalar_display
from menhir.services.recall_policies import replaced_fact_texts
from menhir.services.replaced_value_match import (
    forget_texts,
    states_changed_value,
    topic_stems,
    value_changed,
    word_stems,
)

__all__ = [
    "ChangeSources",
    "LabelledRecall",
    "attach_value_changes",
    "change_sources",
    "current_lines_first",
    "label_recall",
]

logger = logging.getLogger(__name__)

#: Added to the recall note when the lookup fails, so missing labels do not read as "nothing changed".
FAILED_NOTE = "Changed-value check failed; an older value may be shown without its later one."
_MAX_VALUE = 60
#: What a topic word shared with the question adds to a slot's similarity, which runs from 0.5
#: (unrelated) to about 0.9. The similarity is missing for a slot outside the nearest few.
_SHARED_WORD = 0.1
_UNIT_KINDS = frozenset({"count", "money", "measurement", "frequency"})
Slot = tuple[str, str, str, str, str]


def _collapse(text: object) -> str:
    return " ".join(str(text or "").split())


@dataclass(frozen=True)
class ChangeSources:
    """The ids behind the returned text, in the form ``GraphBackend.changed_values`` takes them."""

    episode_uuids: tuple[str, ...]
    memory_uuids: tuple[str, ...]
    assertion_ids: tuple[str, ...]

    def __bool__(self) -> bool:
        return bool(self.episode_uuids or self.memory_uuids or self.assertion_ids)


@dataclass(frozen=True)
class LabelledRecall:
    results: list[ScoredMemory]
    source_memories: tuple[SourceMemory, ...] | None


@dataclass
class _NodeFacts:
    """A memory's stored facts by text: the episodes that stated each, and which are replaced."""

    episodes: dict[str, set[str]] = field(default_factory=dict)
    replaced: set[str] = field(default_factory=set)


def _lines(content: str | None) -> list[str]:
    return [line for line in (content or "").splitlines() if line.strip()]


def _is_ordinary(memory: ScoredMemory) -> bool:
    return memory.view_kind is None and memory.memory_type not in ("EPISODIC_PENDING", "OBSERVATION")


def _facts_by_node(rows: Iterable[Mapping[str, Any]]) -> dict[str, _NodeFacts]:
    nodes: dict[str, _NodeFacts] = {}
    for row in rows:
        text = _collapse(row.get("fact"))
        if text:
            facts = nodes.setdefault(str(row.get("node_uuid") or ""), _NodeFacts())
            facts.episodes.setdefault(text, set()).update(str(e) for e in row.get("episodes") or () if e)
    return nodes


def change_sources(
    results: Sequence[ScoredMemory],
    source_memories: Sequence[SourceMemory] | None,
    fact_rows: Iterable[Mapping[str, Any]],
) -> ChangeSources:
    """What to look up for the text about to be returned, and no more.

    A line of a memory that is one of its stored facts comes from the episodes that stated the fact.
    Any other line can only be traced through the episodes that mention the memory.
    """
    nodes = _facts_by_node(fact_rows)
    episodes: dict[str, None] = {sm.uuid: None for sm in source_memories or ()}
    memories: list[str] = []
    assertions: list[str] = []
    for memory in results:
        if memory.memory_type == "OBSERVATION":
            assertions.append(memory.uuid)
        if not _is_ordinary(memory):
            continue
        known = nodes.get(memory.uuid, _NodeFacts()).episodes
        lines = [_collapse(line) for line in _lines(memory.content)]
        for text in [*lines, *(_collapse(f.fact) for f in memory.temporal_facts)]:
            episodes.update(dict.fromkeys(sorted(known.get(text, ()))))
        if any(not known.get(line) for line in lines or [""]):
            memories.append(memory.uuid)
    return ChangeSources(tuple(episodes), tuple(memories), tuple(assertions))


def _instant(raw: object) -> datetime | None:
    parsed = parse_iso8601(raw)
    return parsed.astimezone(UTC) if parsed is not None else None


def _changed(row: Mapping[str, Any]) -> bool:
    """Whether the slot's current value is a later and a different one."""
    old, new = _instant(row.get("stale_valid_at")), _instant(row.get("current_valid_at"))
    return (
        old is not None and new is not None and old < new
        and row.get("current_basis") != "counted"  # "at least 7 you mentioned" replaces nothing.
        and value_changed(row)
        and _shown(row, _old_display(row)) != _new_display(row)  # Long texts that differ past the cut.
    )


def _shown(row: Mapping[str, Any], display: str) -> str:
    kind, unit = str(row.get("value_kind") or ""), str(row.get("unit") or "")
    if kind == "boolean":
        display = {"true": "yes", "false": "no"}.get(display.lower(), display)
    elif kind in _UNIT_KINDS and unit:
        display = f"{display} {unit.replace('_', ' ')}"
    return excerpt(display, limit=_MAX_VALUE) or ""


def _old_display(row: Mapping[str, Any]) -> str:
    """The old value written the way the View writes the current one."""
    kind = str(row.get("value_kind") or "")
    return _scalar_display({
        "value": json.loads(str(row["stale_value"])), "value_kind": kind,
        "unit": "seconds" if kind == "duration" else row.get("unit"),
    })


def _new_display(row: Mapping[str, Any]) -> str:
    return _shown(row, str(row.get("current_display") or row["current_value"]))


def _name(row: Mapping[str, Any]) -> str:
    name = _collapse(str(row.get("attribute") or "").replace("_", " ")).removeprefix("is ")
    scope = _collapse(str(row.get("scope") or "").replace("_", " "))
    return excerpt(f"{name} ({scope})" if scope else name, limit=_MAX_VALUE) or ""


def _to_change(row: Mapping[str, Any]) -> ValueChange:
    old, new = _instant(row["stale_valid_at"]), _instant(row["current_valid_at"])
    assert old is not None and new is not None  # _changed checked both.
    stamp = "%Y-%m-%d"
    if old.date() == new.date():
        stamp += " %H:%M" if old.replace(second=0, microsecond=0) != new.replace(second=0, microsecond=0) else " %H:%M:%S"
    return ValueChange(
        subject=excerpt(row.get("subject_display"), limit=_MAX_VALUE) or "user", name=_name(row),
        old_value=_shown(row, _old_display(row)), old_date=old.strftime(stamp),
        new_value=_new_display(row), new_date=new.strftime(stamp),
    )


def _slot(row: Mapping[str, Any]) -> Slot:
    return (
        str(row.get("subject_uuid") or ""), str(row.get("attribute") or ""), str(row.get("scope") or ""),
        str(row.get("value_kind") or ""), str(row.get("unit") or ""),
    )


#: One change: the slot and the old value. The same value said twice is one change.
_Key = tuple[Slot, str]


class _Labeller:
    """Matches texts to changed values, then keeps the changes closest to the question."""

    def __init__(
        self, query: str, rows: Mapping[str, Sequence[Mapping[str, Any]]],
        slot_similarity: Mapping[Slot, float],
    ) -> None:
        self._rows = {uuid: [row for row in found if _changed(row)] for uuid, found in rows.items()}
        self._question = word_stems(query)
        self._similarity = slot_similarity
        self._seen: dict[_Key, Mapping[str, Any]] = {}
        self._kept: dict[_Key, ValueChange] = {}

    def match(
        self, text: str, item_uuids: Iterable[str], *, name: str | None = None, message: bool = False,
        stated: bool = False,
    ) -> set[_Key]:
        """The changes whose old value ``text`` states. ``message``: it is a whole source message;
        ``stated``: it is the user's own quote."""
        keys: set[_Key] = set()
        for uuid in item_uuids:
            for row in self._rows.get(uuid, ()):
                if stated or states_changed_value(text, row, memory_name=name, message=message):
                    key = (_slot(row), str(row.get("stale_value")))
                    # Said more than once: the last time is the one the current value follows.
                    seen = self._seen.get(key)
                    if seen is None or str(seen["stale_valid_at"]) < str(row["stale_valid_at"]):
                        self._seen[key] = row
                    keys.add(key)
        return keys

    def choose(self) -> None:
        """Keep the changes closest to the question. First seen, in the order of the results, breaks ties."""
        def distance(key: _Key) -> float:
            shared = len(self._question & topic_stems(self._seen[key]))
            return -(self._similarity.get(key[0], 0.0) + _SHARED_WORD * shared)

        for rank, key in enumerate(sorted(self._seen, key=distance)[:MAX_LABELLED_CHANGES], start=1):
            self._kept[key] = replace(_to_change(self._seen[key]), rank=rank)

    def labels(self, keys: Collection[_Key]) -> tuple[ValueChange, ...]:
        return tuple(sorted((self._kept[k] for k in keys if k in self._kept), key=lambda c: c.rank))


def current_lines_first(content: str | None, replaced: Collection[str]) -> str | None:
    """Move the lines whose text is in ``replaced`` behind the others. No line is dropped."""
    lines = (content or "").splitlines()
    moved = [line for line in lines if _collapse(line) in replaced]
    if not moved or len(moved) == len(lines):
        return content
    return "\n".join([line for line in lines if _collapse(line) not in replaced] + moved)


def _fact_order(fact: TemporalFact) -> int:
    return 2 if fact.temporal_role == "superseded_belief" else 1 if fact.later_value else 0


def attach_value_changes(
    query: str,
    results: Sequence[ScoredMemory],
    source_memories: tuple[SourceMemory, ...] | None,
    *,
    fact_rows: Iterable[Mapping[str, Any]],
    rows: Mapping[str, Sequence[Mapping[str, Any]]],
    slot_similarity: Mapping[Slot, float],
    replaced_facts: Mapping[str, Collection[str]],
) -> LabelledRecall:
    """Label the texts that state a changed value, and put a memory's current text first.

    ``rows`` come from ``GraphBackend.changed_values``. ``replaced_facts`` holds, per memory, the texts
    of the facts the graph itself has marked replaced; they cover changes the stored values missed.
    """
    nodes = _facts_by_node(fact_rows)
    labeller = _Labeller(query, rows, slot_similarity)
    line_keys: list[dict[str, set[_Key]]] = []
    for memory in results:
        keys: dict[str, set[_Key]] = {}
        if memory.memory_type == "OBSERVATION":
            text = memory.content or ""
            keys[_collapse(text)] = labeller.match(text, [memory.uuid], stated=True)
        elif _is_ordinary(memory):
            known = nodes.get(memory.uuid, _NodeFacts()).episodes
            texts = [_collapse(line) for line in _lines(memory.content)]
            texts += [_collapse(fact.fact) for fact in memory.temporal_facts]
            for text in dict.fromkeys(texts):
                keys[text] = labeller.match(text, known.get(text) or [memory.uuid], name=memory.name)
        line_keys.append(keys)
    source_keys = [labeller.match(sm.content, [sm.uuid], message=True) for sm in source_memories or ()]
    labeller.choose()

    labelled: list[ScoredMemory] = []
    for memory, keys in zip(results, line_keys, strict=True):
        known = nodes.get(memory.uuid, _NodeFacts()).episodes
        facts = []
        for fact in memory.temporal_facts:
            found = labeller.labels(keys.get(_collapse(fact.fact), ()))
            facts.append(replace(fact, later_value="; ".join(c.short_label for c in found)) if found else fact)
        # Only a line that is a stored fact stands on its own, so only those can move.
        behind = {text for text, found in keys.items() if text in known and labeller.labels(found)}
        content = current_lines_first(memory.content, behind) if _is_ordinary(memory) else memory.content
        # Without a label the old text is said only here, and callers cut a memory to its first characters.
        every = current_lines_first(memory.content, behind | set(replaced_facts.get(memory.uuid, ())))
        if _is_ordinary(memory) and len(_collapse(every)) <= EXCERPT_CHARS:
            content = every
        stated = [labeller.labels(keys.get(_collapse(line), ())) for line in _lines(content)]
        labelled.append(replace(
            memory,
            content=content,
            changed_values=tuple(
                replace(change, lines=tuple(i for i, found in enumerate(stated) if change in found))
                for change in (labeller.labels(set().union(*keys.values())) if keys else ())
            ),
            temporal_facts=tuple(sorted(facts, key=_fact_order)),
        ))
    sources = tuple(
        replace(sm, changed_values=labeller.labels(keys))
        for sm, keys in zip(source_memories or (), source_keys, strict=True)
    )
    return LabelledRecall(labelled, sources if source_memories is not None else None)


class ChangedValueReader(Protocol):
    def changed_values(
        self, *, namespace: str, episode_uuids: Collection[str], memory_uuids: Collection[str],
        assertion_ids: Collection[str],
    ) -> dict[str, list[dict[str, Any]]]: ...


async def label_recall(
    reader: ChangedValueReader | None,
    query: str,
    results: list[ScoredMemory],
    source_memories: tuple[SourceMemory, ...] | None,
    fact_rows: list[dict[str, Any]],
    *,
    namespace: str,
    temporal: RecallTemporalContext,
    slot_similarity: Mapping[Slot, float],
    phases: dict[str, int],
) -> tuple[list[ScoredMemory], tuple[SourceMemory, ...] | None, str | None]:
    """Label the text about to be returned. Gives back both sections and a note when the check failed.

    A failure returns the recall unlabelled. A question about a past date is left as it is: a later
    value is no part of its answer, and what is replaced now may be the answer. Without a ``reader`` the graph's own marks still order the text.
    """
    if temporal.cutoff is not None:
        return results, source_memories, None
    started = perf_counter()
    try:
        rows: Mapping[str, Sequence[Mapping[str, Any]]] = {}
        sources = change_sources(results, source_memories, fact_rows)
        if sources and reader is not None:
            rows = await asyncio.to_thread(
                reader.changed_values, namespace=namespace, episode_uuids=sources.episode_uuids,
                memory_uuids=sources.memory_uuids, assertion_ids=sources.assertion_ids,
            )
        # The text checks are CPU work; keep them off the event loop like the read.
        labelled = await asyncio.to_thread(
            attach_value_changes, query, results, source_memories, fact_rows=fact_rows, rows=rows,
            slot_similarity=slot_similarity, replaced_facts=replaced_fact_texts(fact_rows, temporal=temporal),
        )
        return labelled.results, labelled.source_memories, None
    except Exception as exc:
        logger.error(
            "Changed-value labelling failed query=%s; returning recall unlabelled: %s",
            query_ref(query), exc.__class__.__name__, exc_info=withheld_exc_info(exc),
        )
        return results, source_memories, FAILED_NOTE
    finally:
        forget_texts()
        phases["change_labels"] = int((perf_counter() - started) * 1000)
