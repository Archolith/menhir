"""Context builder — packs recall results into a token-budget-limited string."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any

from menhir.domain.assertion_operations import is_counting_occurrence, is_value_claim
from menhir.domain.context_packing import CONTEXT_DEFAULT_TOKENS
from menhir.domain.recall import (
    QueryPreset,
    RecallResult,
    ScalarAuthorityContributor,
    ScalarAuthorityVerdict,
    ScoredMemory,
    SourceMemory,
    TemporalFact,
    WardenExecutionStatus,
)
from menhir.domain.profile_line import render_profile_line
from menhir.domain.recall_provenance import provenance_label
from menhir.domain.recall_visibility import memory_lifecycle_note
from menhir.domain.value_change import MAX_LABELLED_CHANGES, ValueChange

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from menhir.domain.retrieval_tuning import RetrievalTuningConfig
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
    from menhir.services.recall_service import RecallService


#: Opening of every stale-anchor advisory line. The hook trims packed context between entries and
#: keys on this prefix to keep an advisory attached to the memory it qualifies.
STALE_ADVISORY_PREFIX = "  ⚠️ Stale file anchor:"
#: Separates entries in packed context; the hook cuts only at this boundary.
ENTRY_SEPARATOR = "\n\n"
#: Opening of the warning appended to a memory that needs review.
REVIEW_REQUIRED_PREFIX = "Review required:"
_BLANK_LINES = re.compile(r"\n(?:[ \t]*\n)+")

# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

try:
    import tiktoken

    _tiktoken_enc = tiktoken.get_encoding("cl100k_base")
    _tiktoken_available = True
except (ImportError, OSError):
    _tiktoken_enc = None
    _tiktoken_available = False

_DENSE_SYMBOLS = re.compile(r"[{}\[\]()<>:;=`]")
_STRUCTURAL_DENSITY_THRESHOLD = 0.15


def estimate_tokens(text: str) -> tuple[int, str]:
    """Return (token_count, mode) where mode is 'tokenizer' or 'heuristic'."""
    if _tiktoken_available and _tiktoken_enc is not None:
        # Memory text may contain "<|endoftext|>" and the like; encode() raises on them by default.
        return len(_tiktoken_enc.encode(text, disallowed_special=())), "tokenizer"
    return math.ceil(len(text) / 3), "heuristic"


# Cached at import time — tiktoken availability is process-wide constant.
_, _ESTIMATION_MODE = estimate_tokens("probe")


def _is_structurally_dense(text: str) -> bool:
    """True when symbol density exceeds the structural threshold."""
    if not text:
        return False
    symbol_count = len(_DENSE_SYMBOLS.findall(text))
    return symbol_count / len(text) > _STRUCTURAL_DENSITY_THRESHOLD


# ---------------------------------------------------------------------------
# Redundancy filter
# ---------------------------------------------------------------------------

# A mark that belongs to a number stays: "1.5" is not "15", "-5" is not "5", "5%" is not "5".
_PUNCTUATION_RE = re.compile(
    r"(?!(?<!\w)[-+$\u20ac\u00a3]{1,2}\d|(?<=\d)%)(?:(?<!\d)[^\w\s]|[^\w\s](?!\d))")
_FILLER_WORDS = frozenset({"a", "an", "the", "that", "also"})
_NEGATIONS = frozenset({
    "no", "not", "never", "none", "without", "cannot", "cant", "wont", "dont", "doesnt", "didnt",
    "isnt", "arent", "wasnt", "werent", "hasnt", "havent", "shouldnt", "mustnt",
})
# Only endings with one possible singular: "caches" loses its "s", not its "es".
_PLURALS = (
    (re.compile(r"^([a-z]+[b-df-hj-np-tv-z])ies$"), r"\1y"),
    (re.compile(r"^([a-z]+(?:x|sh|ss|tch|nch))es$"), r"\1"),
    (re.compile(r"^([a-z]{2,}[a-rt-z])s$"), r"\1"),
)
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace."""
    text = text.lower()
    text = _PUNCTUATION_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _singular(word: str) -> str:
    for pattern, singular in _PLURALS:
        if pattern.match(word):
            return pattern.sub(singular, word)
    return word


def _compared_words(memory: ScoredMemory) -> list[tuple[str, str]]:
    """Each word that carries meaning, as (form to compare, form as written)."""
    # The first word is capitalised whether or not it is a name. "host" and "hosts" are the
    # same word here; a capitalised name keeps its ending.
    words = [
        word if index else word.lower()
        for index, word in enumerate(_PUNCTUATION_RE.sub("", memory.content or memory.name).split())]
    return [(_singular(word).lower(), word) for word in words if word.lower() not in _FILLER_WORDS]


def _states_different_value(a: list[tuple[str, str]], b: list[tuple[str, str]]) -> bool:
    """True when two similar texts differ by more than wording (#1905).

    Words replaced or moved ("Tuesday" for "Thursday") count, and so does a number, negation or
    capitalised name that only one text has. Other words only one text has are extra detail.
    """
    shared = {key for key, _ in a} & {key for key, _ in b}
    only_a, only_b = ([word for key, word in side if key not in shared] for side in (a, b))
    if only_a and only_b:
        return True
    if any(
        word[0].isupper() or word.lower() in _NEGATIONS or any(char.isdigit() for char in word)
        for word in only_a + only_b
    ):
        return True
    # The same words in another order can swap two values: "from Austin to Denver".
    return [key for key, _ in a if key in shared] != [key for key, _ in b if key in shared]


def _dedup_annotations(memory: ScoredMemory) -> tuple[object, ...]:
    """Only combine rows when doing so cannot discard a visible qualification."""
    return (
        memory.preference_scope, memory.view_kind, memory.status, memory.artifact_status, memory.superseded_by,
        memory.is_superseded_view, memory.is_scalar_authority, memory.warden_label,
        memory.stale_anchor_info, memory.needs_review, memory.review_reason,
        # Only the said-by label is rendered; first-seen times and turn IDs differ per copy.
        memory.verifier_evidence, provenance_label(memory.provenance),
        # A label must not split two copies that combine without it; `_with_labels_of` keeps it.
        frozenset(replace(fact, later_value=None) for fact in memory.temporal_facts),
        memory.breakdown.conflict_bonus == 1.0,
    )


def _with_labels_of(kept: ScoredMemory, dropped: ScoredMemory) -> ScoredMemory:
    """The copy that stays, with the change labels of the other when it has none of its own."""
    if kept.changed_values or not dropped.changed_values:
        return kept
    lines, others = (
        sum(bool(line.strip()) for line in (memory.content or "").splitlines()) for memory in (kept, dropped))
    return replace(
        # The copies differ in a word or a line, so when the lines do not match up the end takes the mark.
        kept, changed_values=dropped.changed_values if lines == others else tuple(
            replace(change, lines=change.lines and (max(lines - 1, 0),)) for change in dropped.changed_values),
        temporal_facts=dropped.temporal_facts)


def _deduplicate(memories: list[ScoredMemory]) -> list[ScoredMemory]:
    """Remove near-duplicates with equal annotations and values, keeping the highest scorer."""
    # Track by row rather than UUID: repeated UUIDs can carry different evidence.
    unique: list[tuple[ScoredMemory, set[str], tuple[object, ...]]] = []
    exact: dict[str, list[int]] = {}
    for memory in memories:
        normalized = _normalize(memory.content or memory.name)
        annotations = _dedup_annotations(memory)
        entry = (memory, set(normalized.split()), annotations)
        if not normalized:
            unique.append(entry)
            continue
        slots = exact.setdefault(normalized, [])
        for position in slots:
            winner, _, previous = unique[position]
            if annotations == previous:
                better, other = (memory, winner) if memory.final_score > winner.final_score else (winner, memory)
                unique[position] = (_with_labels_of(better, other), unique[position][1], annotations)
                break
        else:
            slots.append(len(unique))
            unique.append(entry)

    kept: list[tuple[ScoredMemory, set[str], tuple[object, ...]]] = []
    kept_values: list[list[tuple[str, str]]] = []  # parallel to `kept`
    for entry in unique:
        memory, words, annotations = entry
        values = _compared_words(memory)
        for position, (winner, prior_words, prior_annotations) in enumerate(kept):
            if (
                words and annotations == prior_annotations and _jaccard(words, prior_words) > 0.8
                and not _states_different_value(values, kept_values[position])
            ):
                better, other, its_words = (
                    (memory, winner, words) if memory.final_score > winner.final_score
                    else (winner, memory, prior_words))
                kept[position] = (_with_labels_of(better, other), its_words, annotations)
                if better is memory:
                    kept_values[position] = values
                break
        else:
            kept.append(entry)
            kept_values.append(values)
    return [entry[0] for entry in kept]

@dataclass(frozen=True)
class _LabelView:
    """How much of the change labels to print when room is short (#1672)."""

    changes: int = MAX_LABELLED_CHANGES
    #: Whether a fact that the memory's text already states, with its change labelled, also gets a line.
    labelled_facts: bool = True

    def _shown(self, changes: Sequence[ValueChange]) -> list[ValueChange]:
        return [change for change in changes if change.rank <= self.changes]

    def ranks(self, changes: Sequence[ValueChange]) -> set[int]:
        return {change.rank for change in self._shown(changes)}

    def label(self, changes: Sequence[ValueChange], spelled: Collection[int]) -> str:
        """In full, the changes that no entry has given yet; ``spelled`` holds the ranks of the others."""
        new = [change.label for change in self._shown(changes) if change.rank not in spelled]
        return f" [{'; '.join(new)}]" if new else ""

    def marks(self, changes: Sequence[ValueChange], spelled: Collection[int], line: int | None = None) -> str:
        """After a text that repeats a change: only the later value."""
        here = [change for change in changes if line is None or line in change.lines]
        return "".join(
            f" [{change.mark(named=len(here) > 1)}]" for change in self._shown(here) if change.rank in spelled)

    def belief(self, fact: TemporalFact, memory: ScoredMemory) -> str | None:
        """What came after a fact that the graph still holds, because it never linked the two."""
        if not fact.later_value:
            return None
        shown = {change.short_label: change for change in self._shown(memory.changed_values)}
        if fact.later_value in shown:
            # A longer sentence says more than the value: "negotiated a contract with Acme" did not turn into Globex.
            return shown[fact.later_value].mark(named=len(fact.fact.split()) > _SHORT_FACT_WORDS)
        return "; ".join(said for said in fact.later_value.split("; ") if said in shown) or None


    def covers(self, fact: TemporalFact, memory: ScoredMemory) -> bool:
        """Whether the memory says all of ``fact`` without its line: the same text, and what came later."""
        if not fact.later_value:
            return False
        shown = {change.short_label for change in self._shown(memory.changed_values)}
        return set(fact.later_value.split("; ")) <= shown and " ".join(fact.fact.split()) in {
            " ".join(line.split()) for line in (memory.content or "").splitlines()}


def _source_time_lines(memory: ScoredMemory, view: _LabelView = _LabelView()) -> list[str]:
    """Render source/world time without guessing from Menhir's belief-time clock."""
    facts = memory.temporal_facts
    if not view.labelled_facts:
        # One line stays, so a memory never claims that its source time is unknown.
        facts = tuple(fact for fact in facts if not view.covers(fact, memory)) or facts[:1]
    if not facts:
        return ["  Source time: unknown."]

    lines = ["  Source-time evidence:"]
    for temporal_fact in facts:
        valid_at = temporal_fact.valid_at
        invalid_at = temporal_fact.invalid_at
        if valid_at and invalid_at:
            happened = f"{valid_at} through {invalid_at}"
        elif valid_at:
            happened = valid_at
        else:
            happened = "unknown"
        fact = temporal_fact.fact or "(supporting fact text unavailable)"
        belief_role = temporal_fact.temporal_role.replace("_", " ")
        if temporal_fact.temporal_role == "ended":
            belief_role = f"current belief, ended {invalid_at}"
        if belief_role == "current belief":
            belief_role = view.belief(temporal_fact, memory) or belief_role
        said = f" | said {temporal_fact.said_at}" if temporal_fact.said_at else ""
        lines.append(f"  - {happened}{said} | {fact} | belief: {belief_role}")
    return lines


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


def _occurrence_contributor_line(contributor: ScalarAuthorityContributor) -> str:
    """Occurrence line: the event date when grounded, else only when it was mentioned (never 'valid')."""
    line = f"  - {contributor.relation}: {contributor.stated_span}"
    if contributor.source_sentence:
        line += f' -- "{contributor.source_sentence}"'
    mentioned = (contributor.mentioned_at or "")[:10] or "unknown"
    if contributor.event_at:
        return f"{line} (event {contributor.event_at[:10]}; mentioned {mentioned})"
    return f"{line} (mentioned {mentioned})"


def _fmt_count(n: Any) -> str:
    """Format a count as an int when integral, otherwise as-is."""
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def _count_match_lines(verdict: ScalarAuthorityVerdict) -> list[str]:
    """Unit 4R match audit lines (per-action sums, item names) for a lower-bound counted View.

    Malformed JSON or wrong types skip the corresponding line silently."""
    lines: list[str] = []
    try:
        actions = json.loads(verdict.count_actions) if verdict.count_actions else None
    except (TypeError, ValueError):
        actions = None
    if isinstance(actions, dict) and actions:
        lines.append("  - per action: " + ", ".join(f"{k} {_fmt_count(n)}" for k, n in actions.items()))
    try:
        items = json.loads(verdict.count_items) if verdict.count_items else None
    except (TypeError, ValueError):
        items = None
    if isinstance(items, list) and items:
        lines.append("  - items: " + ", ".join(str(x) for x in items))
    return lines


@dataclass(frozen=True)
class ContextResult:
    query: str
    context: str
    token_estimate: int
    estimation_mode: str
    memory_count: int
    memory_ids: list[str]
    truncated: bool
    preset: str
    warden_status: WardenExecutionStatus | None = None
    warden_notice: str | None = None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


#: Up to this many words, a fact that states a value says little else.
_SHORT_FACT_WORDS = 6

SOURCE_MEMORY_HEADER = "Source memories (raw episodes, oldest first):"


def _preference_label(memory: ScoredMemory | SourceMemory) -> str:
    scope = memory.preference_scope
    if not scope:
        return ""
    status = "applies here" if scope.get("applies_here") else "context only"
    target = scope.get("situation") or ", ".join(scope.get("projects") or ())
    detail = f" ({target})" if target else ""
    return f" [preference: {scope['applies_to']}{detail}, {status}]"


def _source_lines(sources: Sequence[SourceMemory], view: _LabelView, spelled: Collection[int]) -> list[str]:
    lines, spelled = [], set(spelled)
    for sm in sources:
        tag = " [retired]" if sm.retired else ""
        said = view.label(sm.changed_values, spelled) + view.marks(sm.changed_values, spelled)
        lines.append(_one_block(f"  - {sm.reference_time or 'unknown time'}{tag}{_preference_label(sm)} | {sm.content}{said}"))
        spelled |= view.ranks(sm.changed_values)
    return lines


def _pack_source_memories(
    sources: Sequence[SourceMemory],
    remaining_tokens: int,
    tokens_for: Callable[[str], int],
    view: _LabelView = _LabelView(),
    spelled: Collection[int] = (),
) -> tuple[str | None, int, list[int]]:
    """Admit source memories one at a time, best rank first, within ``remaining_tokens``.

    Returns ``(block, tokens, admitted)``: the rendered section (``None`` when nothing fits), its
    token count, and the positions of the sources in it. Admission order is ``rank`` (1 = best),
    falling back to cosine for entries without one (older payloads); a source that does not
    fit is skipped and smaller lower-ranked ones still get their turn, as ranked items do.
    Admitted sources are displayed oldest first, like the recall section itself. Each trial
    block is measured whole, so the header and separators always fall inside the budget.
    """
    order = sorted(
        range(len(sources)),
        key=lambda i: (
            sources[i].rank if sources[i].rank is not None else math.inf,
            -sources[i].cosine,
        ),
    )
    admitted: list[int] = []
    block: str | None = None
    tokens = 0
    for i in order:
        trial = sorted((*admitted, i))
        candidate = "\n".join(
            [SOURCE_MEMORY_HEADER, *_source_lines([sources[j] for j in trial], view, spelled)]
        )
        candidate_tokens = tokens_for(candidate)
        if candidate_tokens > remaining_tokens:
            continue
        admitted = trial
        block, tokens = candidate, candidate_tokens
    return block, tokens, admitted


def _one_block(text: str) -> str:
    """Only the packer may create entry separators used by the hook."""
    return _BLANK_LINES.sub("\n", text.replace("\r\n", "\n").replace("\r", "\n")).strip("\n")


@dataclass
class _ContextBudget:
    limit: int
    mode: str
    lines: list[str] = field(default_factory=list)
    todo_section: str = ""
    reserved: int = 0
    used: int = 0
    truncated: bool = False

    def text(self, *extra: str) -> str:
        blocks = [*self.lines, *extra]
        if self.todo_section:
            blocks.append(self.todo_section)
        return ENTRY_SEPARATOR.join(blocks)

    def cost(self, block: str) -> int:
        # Charge the separator conservatively; retain the per-block dense-text
        # safety margin for heuristic mode.
        with_separator = block + ENTRY_SEPARATOR
        tokens = estimate_tokens(with_separator)[0]
        if self.mode == "heuristic" and _is_structurally_dense(with_separator):
            tokens = math.ceil(tokens * 1.3)
        return tokens

    def _fits(self, cost: int, rendered: str) -> bool:
        return cost <= self.limit and estimate_tokens(rendered)[0] <= self.limit

    def offer(self, *blocks: str) -> bool:
        cost = sum(self.cost(block) for block in blocks)
        if self._fits(self.reserved + self.used + cost, self.text(*blocks)):
            self.lines.extend(blocks)
            self.used += cost
            return True
        self.truncated = True
        return False

    def source_cost(self, block: str) -> int:
        remaining = self.limit - self.reserved - self.used
        cost = self.cost(block)
        if cost <= remaining and estimate_tokens(self.text(block))[0] > self.limit:
            return remaining + 1
        return cost

    def reserve_todos(self, candidates: Sequence[str]) -> None:
        lines: list[str] = []
        for candidate in candidates:
            block = "\n".join(("**Related open TODOs:**", *lines, candidate))
            cost = self.cost(block)
            if self._fits(cost, block):
                self.todo_section = block
                self.reserved = cost
                lines.append(candidate)
            else:
                self.truncated = True


def _render_todo(todo: dict[str, Any]) -> str:
    tag = (todo.get("priority") or "normal").upper()
    ref = f" {todo['code_ref']} -" if todo.get("code_ref") else " -"
    snippet = todo.get("content") or ""
    if len(snippet) > 80:
        snippet = snippet[:80] + "..."
    return _one_block(f"- [{tag}]{ref} {snippet}")


def _empty_context_message(result: RecallResult, *, truncated: bool) -> str:
    if result.search_error:
        return "Memory: search unavailable; this is not a confirmed zero-match result."
    if truncated and (result.results or result.authority_layer or result.source_memories):
        return "Memory: no entries fit the context budget."
    return "Memory: nothing relevant found for this query."


def _name_markers(mem: ScoredMemory) -> list[str]:
    """What the entry says about the memory in brackets, right after its name."""
    # Build verdict markers: append inline after name when features that produce
    # them are active. Markers only activate when their gates are on (warden_label
    # needs enable_warden_gate; is_superseded_view needs include_superseded).
    markers = []
    lifecycle_note = memory_lifecycle_note(
        status=mem.status, artifact_status=mem.artifact_status, superseded_by=mem.superseded_by,
    )
    if lifecycle_note:
        markers.append(lifecycle_note)
    if mem.is_scalar_authority:
        markers.append("current authority")
    if mem.is_superseded_view:
        markers.append("superseded view")
    if mem.warden_label is not None:
        label = mem.warden_label.value
        markers.append("future at the requested cutoff, not current" if label == "future"
                       else f"flagged: {label}")
    if mem.breakdown.conflict_bonus == 1.0:
        markers.append("unresolved conflict")
    provenance_marker = provenance_label(mem.provenance)
    if provenance_marker:
        markers.append(provenance_marker)
    return markers


def _stale_advisory(mem: ScoredMemory) -> str | None:
    stale_info = mem.stale_anchor_info
    if stale_info is None or not stale_info.get("stale_anchor"):
        return None
    stale_path = stale_info.get("path") or "unknown"
    verification = stale_info.get("stale_verification")
    if verification and isinstance(verification, dict):
        v_outcome = str(verification.get("outcome") or "")
        if v_outcome == "still_valid":
            advisory_line = (
                f"{STALE_ADVISORY_PREFIX} {stale_path} changed after "
                f"this memory, but it was later verified against the "
                f"current file. Use with normal caution."
            )
        elif v_outcome == "outdated":
            advisory_line = (
                f"{STALE_ADVISORY_PREFIX} {stale_path} — this memory "
                f"was verified against the current file and appears "
                f"outdated. Do not rely on it. Update or supersede it."
            )
        else:
            advisory_line = (
                f"{STALE_ADVISORY_PREFIX} {stale_path} changed after "
                f"this memory was anchored. Before relying, inspect "
                f"the current file. If outdated, update or supersede it."
            )
    else:
        advisory_line = (
            f"{STALE_ADVISORY_PREFIX} {stale_path} changed after this "
            f"memory was anchored. Before relying on this memory, inspect "
            f"the current file. If outdated, update or supersede it."
        )
    return _one_block(advisory_line)


def _memory_blocks(
    idx: int, mem: ScoredMemory, *, include_scores: bool, view: _LabelView, spelled: Collection[int],
) -> tuple[str, ...]:
    """One ranked memory as the blocks that must be packed together: its entry, and any stale advisory."""
    # A blank line separates entries in the packed context; the hook trims there, so a
    # memory's own blank lines are collapsed or a cut could drop its advisory (#873).
    name = _BLANK_LINES.sub("\n", mem.name or "")
    content = _BLANK_LINES.sub("\n", mem.content or "")
    if view.ranks(mem.changed_values):
        content = "\n".join(
            line + view.marks(mem.changed_values, spelled, i)
            for i, line in enumerate(line for line in content.splitlines() if line.strip()))

    markers = _name_markers(mem)
    if markers:
        name_with_markers = f"{name} ({', '.join(markers)})"
    else:
        name_with_markers = name
    # Before the text, where the older value is read first.
    name_with_markers += _preference_label(mem)
    name_with_markers += view.label(mem.changed_values, spelled)

    if include_scores:
        line = f"[Memory {idx}] (score: {mem.final_score:.2f}) {name_with_markers}: {content}"
    else:
        line = f"[Memory {idx}] {name_with_markers}: {content}"
    line = "\n".join((line, *_source_time_lines(mem, view)))
    if mem.needs_review:
        # Pack the warning atomically with its memory under the token budget.
        line += (
            f"\n  {REVIEW_REQUIRED_PREFIX} " + (mem.review_reason or "source state changed")
            + ". Verify the source before asserting this memory as current truth."
        )

    if mem.verifier_evidence:
        line += "\n" + "\n".join(e.context_line() for e in mem.verifier_evidence)
    # Collapse blank lines across the whole entry (temporal facts, review reason and
    # verifier evidence included), so the hook's cut at blank lines cannot split it.
    line = _one_block(line)

    # Never include a stale memory without its advisory: the two are packed together.
    advisory = _stale_advisory(mem)
    return (line, advisory) if advisory else (line,)


def _pack_profiles(recall_result: RecallResult, budget: _ContextBudget) -> set[tuple[str, str]]:
    """Entity profiles are supplementary: they come after the memories, the source block, the hint and
    the memory/search note, and use only leftover budget, so a profile can never displace source text.
    A profile that does not fit changes nothing else -- not the packed lines, not the `truncated` flag --
    and the next profile is still tried."""
    shown: set[tuple[str, str]] = set()
    for profile in recall_result.entity_profiles or ():
        was_truncated = budget.truncated
        if budget.offer(_one_block(render_profile_line(profile))):
            shown.add(("profile", str(profile.get("uuid"))))
        else:
            budget.truncated = was_truncated
    return shown


def _pack_sources(
    recall_result: RecallResult, budget: _ContextBudget, view: _LabelView, spelled: Collection[int],
) -> set[tuple[str, str]]:
    """Source-memory lane (additive): the session's most similar raw episode memories (up to the limit)
    with their own time, packed AFTER the ranked list so it supplements rather than displaces relevance
    order. Sources are admitted one at a time by rank within what is left of the budget (P7), not
    all-or-nothing. A per-request knob-off (or lane failure) adds no lines and preserves the context
    byte-for-byte."""
    sources = recall_result.source_memories
    if not sources:
        return set()
    block, _, admitted = _pack_source_memories(
        sources, budget.limit - budget.used - budget.reserved, budget.source_cost, view, spelled)
    packed = block is not None and budget.offer(block)
    if len(admitted) < len(sources):
        budget.truncated = True
    return {("source", str(i)) for i in admitted} if packed else set()


def _pack_entries(
    recall_result: RecallResult,
    memories: Sequence[ScoredMemory],
    budget: _ContextBudget,
    *,
    include_scores: bool,
    hint_line: str | None,
    hint_admitted: bool,
    hint_only: bool,
    view: _LabelView,
) -> tuple[list[str], frozenset[tuple[str, str]]]:
    """Fill ``budget`` with the memories, sources, note and profiles; say which of them got in."""
    memory_ids: list[str] = []
    shown: set[tuple[str, str]] = set()
    spelled: set[int] = set()  # Ranks of the changes that an entry already gave in full.

    # Relevance-ranked list first — recall order is the load-bearing signal (an A/B
    # showed a Timeline-first brief buries the answer, which is usually the top-relevance,
    # often-undated memory). Identical to the off path.
    for idx, mem in enumerate(memories, start=1):
        if budget.offer(*_memory_blocks(idx, mem, include_scores=include_scores, view=view, spelled=spelled)):
            memory_ids.append(mem.uuid)
            spelled |= view.ranks(mem.changed_values)
            shown.add(("memory", str(idx)))

    shown |= _pack_sources(recall_result, budget, view, spelled)

    # When a hint is the only primary block, place it after the abstention.
    if hint_admitted and hint_only and len(budget.lines) == 1:
        budget.lines.clear()
        budget.used = 0
    if not budget.lines:
        budget.offer(_empty_context_message(recall_result, truncated=budget.truncated))
        if recall_result.note:
            budget.offer(_one_block(f"Memory note: {recall_result.note}"))
        if hint_line is not None and hint_admitted:
            budget.offer(hint_line)
    else:
        note = recall_result.note
        if not note and recall_result.search_error:
            note = "Memory search was unavailable; these results may be incomplete."
        if note and budget.offer(_one_block(f"Memory note: {note}")):
            shown.add(("note", ""))

    if memory_ids:
        shown |= _pack_profiles(recall_result, budget)
    return memory_ids, frozenset(shown)


def _pack_with_labels(
    recall_result: RecallResult, memories: Sequence[ScoredMemory], budget: _ContextBudget,
    *, include_scores: bool, hint_line: str | None, hint_admitted: bool, hint_only: bool,
) -> tuple[_ContextBudget, list[str]]:
    """Pack with the change labels, unless they would cost an entry that fits without them (#1672).

    With room for everything there is one pass. Otherwise the fact lines that a label already covers go
    first, then the labels furthest from the question. No label pushes out a memory, a source or a note,
    and a fact that only the graph marked replaced keeps its line, because nothing else says so.
    """
    def attempt(view: _LabelView) -> tuple[_ContextBudget, list[str], frozenset[tuple[str, str]]]:
        trial = replace(budget, lines=list(budget.lines))
        ids, shown = _pack_entries(
            recall_result, memories, trial, view=view, include_scores=include_scores,
            hint_line=hint_line, hint_admitted=hint_admitted, hint_only=hint_only,
        )
        return trial, ids, shown

    full = attempt(_LabelView())
    profiles = sum(kind == "profile" for kind, _ in full[2])  # A profile left out does not count as a cut.
    labelled = (*memories, *(recall_result.source_memories or ()))
    most = max((change.rank for item in labelled for change in item.changed_values), default=0)
    if not most or not full[0].truncated and profiles == len(recall_result.entity_profiles or ()):
        return full[0], full[1]
    plain = attempt(_LabelView(changes=0))
    for changes in range(most, -1, -1):
        for labelled_facts in (True, False):
            packed, memory_ids, shown = attempt(_LabelView(changes, labelled_facts))
            if shown >= plain[2]:
                return packed, memory_ids
    return plain[0], plain[1]


@dataclass
class ContextBuilderService:
    recall_service: RecallService
    graph_adapter: MemoryGraphAdapter | None = None
    # Frontier: per-call size of the additive source-memory section inside build_context's
    # recall. None = no explicit per-call limit; retrieval tuning controls section enablement.
    # Bootstrap supplies the configured limit when the deployment enables the section.
    source_memory_limit: int | None = None
    # Use the same configured admission/ranking profile as ordinary backend recall.
    retrieval_tuning: RetrievalTuningConfig | None = None

    async def build_context(
        self,
        query: str,
        *,
        max_tokens: int = CONTEXT_DEFAULT_TOKENS,
        preset: QueryPreset = QueryPreset.KNOWLEDGE,
        session_id: str | None = None,
        include_scores: bool = False,
        include_warden_status: bool = False,
        namespace: str | None = None,
        exclude_todo_uuids: Collection[str] = (),
        update_access: bool = True,
    ) -> ContextResult:
        """Recall memories and pack them into a token-budget-limited string.

        ``exclude_todo_uuids`` names TODOs the caller already shows (the hook lists open TODOs
        itself), so "Related open TODOs" does not repeat them.
        """

        # Rich context always keeps historical source-time evidence. This does not add
        # invalidated candidates; it only prevents a recalled older fact from losing the
        # happened-at stamp needed to compare it with a later fact.
        recall_kwargs: dict[str, Any] = {}
        if not update_access:
            recall_kwargs["update_access"] = False
        if include_warden_status:
            recall_kwargs["include_warden_status"] = True
        if self.retrieval_tuning is not None:
            recall_kwargs["tuning"] = self.retrieval_tuning
        if self.source_memory_limit is not None:
            recall_kwargs["source_memory_limit"] = self.source_memory_limit
        recall_result: RecallResult = await self.recall_service.recall(
            # build_context is an ordinary agent recall surface.  Fresh tracked writes
            # initially produce SESSION-scoped nodes, so excluding that scope makes a
            # write visible to recall_memories but immediately disappear from context.
            query, preset=preset, namespace=namespace, include_session=True,
            session_id=session_id,
            include_invalidated=True,
            **recall_kwargs,
        )
        memories = list(recall_result.results)

        # Redundancy filter
        memories = _deduplicate(memories)

        # Reserve the bounded TODO block without changing which rows the adapter selects.
        mode = _ESTIMATION_MODE
        budget = _ContextBudget(
            max_tokens if mode == "tokenizer" else math.floor(max_tokens * 0.5), mode
        )
        if self.graph_adapter is not None and query.strip():
            try:
                lookup = (
                    self.graph_adapter.list_todos_matching_query if namespace is None
                    else self.graph_adapter.list_scoped_context_todos
                )
                todos = await asyncio.to_thread(
                    lookup,
                    query,
                    limit=3 + len(exclude_todo_uuids),
                    namespace=namespace,
                )
                eligible = [t for t in todos if t.get("uuid") not in exclude_todo_uuids][:3]
                budget.reserve_todos([_render_todo(t) for t in eligible])
            except Exception:
                logger.warning(
                    "build_context: TODO search failed; continuing without TODOs",
                    exc_info=True,
                )

        # Never emit the ranked lane without its notice when one is required.
        if recall_result.warden_notice and not budget.offer(
            _one_block("Memory checks: " + recall_result.warden_notice)
        ):
            memories = []
        if include_warden_status and recall_result.warden_status is not None:
            diagnostic = "Warden status: " + json.dumps(asdict(recall_result.warden_status), separators=(",", ":"))
            budget.offer(diagnostic)

        # Phase 4c/7.J: authority is a distinct verdict layer, packed BEFORE ranked memories. The
        # bounded contributors carry relation labels + user wording so the consuming LLM can narrate
        # the transition without re-adjudicating which value is current. Disabled/no-verdict path
        # adds no lines and preserves the historical context byte-for-byte.
        for verdict in recall_result.authority_layer or ():
            if verdict.value is None:
                shown_value: Any = "unknown"
            elif verdict.lower_bound:
                shown_value = f"at least {verdict.value} you mentioned"
                _uncertain = verdict.count_uncertain
                if (
                    isinstance(_uncertain, (int, float))
                    and not isinstance(_uncertain, bool)
                    and _uncertain > 0
                ):
                    shown_value = (
                        f"at least {verdict.value} you mentioned, plus "
                        f"{_fmt_count(_uncertain)} more that may be repeats"
                    )
            else:
                shown_value = verdict.value
            scope_text = (verdict.scope or "").strip()
            unit_text = (verdict.unit or "").strip()
            meta_parts = [verdict.kind]
            if unit_text:
                meta_parts.append(f"unit {unit_text}")
            if scope_text:
                meta_parts.append(f"scope {scope_text}")
            if verdict.valid_at:
                meta_parts.append(f"valid {verdict.valid_at}")
            meta = ", ".join(meta_parts)
            if verdict.kind == "history":
                _history_n = (
                    verdict.contributors_total if (verdict.contributors_total or 0) > 0
                    else len(verdict.contributors)
                )
                heading = (
                    f"[Scalar authority: {verdict.status.upper()}] {verdict.attribute} "
                    f"history, {_history_n} entries ({meta})"
                )
            else:
                heading = (
                    f"[Scalar authority: {verdict.status.upper()}] {verdict.attribute} = "
                    f"{shown_value} ({meta})"
                )
            authority_lines = [heading]
            if verdict.lower_bound:
                authority_lines.extend(_count_match_lines(verdict))
            for contributor in verdict.contributors:
                if is_counting_occurrence(contributor.operation):
                    authority_lines.append(_occurrence_contributor_line(contributor))
                    continue
                if not is_value_claim(contributor.operation):
                    continue  # an operation the table does not know is not rendered as evidence
                authority_lines.append(
                    f"  - {contributor.relation}: {contributor.stated_span} "
                    f"(valid {contributor.valid_at or 'unknown'})"
                )
            for approx in verdict.newer_approximate:
                authority_lines.append(
                    f'  newer, approximate: about {approx.value} ("{approx.quote}", '
                    f"{approx.valid_at or 'unknown'})"
                )
            if (
                verdict.contributors_truncated
                and not verdict.contributors
                and (verdict.contributors_total or 0) > 0
                and verdict.view_uuid
            ):
                authority_lines.append(
                    f"  - built from {verdict.contributors_total} items; "
                    f"if available, drill down: get_scalar_view_items(view_uuid={verdict.view_uuid})"
                )
            elif verdict.contributors_truncated and verdict.kind in {"as_of", "expired"}:
                total = verdict.contributors_total
                authority_lines.append(
                    "  - provenance truncated: "
                    + ("verified total unavailable" if total is None else f"{total} verified total")
                )
            elif verdict.contributors_truncated:
                authority_lines.append(
                    f"  - provenance truncated: {verdict.contributors_total} total; "
                    f"continue at offset {verdict.next_offset} for View {verdict.view_uuid or 'synthetic'}"
                )
            if not budget.offer(_one_block("\n".join(authority_lines))):
                break

        # Preserve the replay-tested hint ordering while budgeting its separator.
        hint_line = _one_block(f"Query note: {recall_result.query_hint}") if recall_result.query_hint else None
        hint_only = not budget.lines
        hint_admitted = bool(hint_line and budget.offer(hint_line))

        budget, memory_ids = _pack_with_labels(
            recall_result, memories, budget, include_scores=include_scores,
            hint_line=hint_line, hint_admitted=hint_admitted, hint_only=hint_only,
        )

        context = budget.text()
        return ContextResult(
            query=query,
            context=context,
            token_estimate=estimate_tokens(context)[0],
            estimation_mode=mode,
            memory_count=len(memory_ids),
            memory_ids=memory_ids,
            truncated=budget.truncated,
            preset=preset.value,
            warden_status=recall_result.warden_status if include_warden_status else None,
            warden_notice=recall_result.warden_notice,
        )
