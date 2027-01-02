"""Report-only retire category judge: nominate, gather evidence, judge, report (retire plan, step 3).

Safety property: this module writes NOTHING to Neo4j and nothing to pending_actions. Every query
here is a read, none goes through recall (so `last_accessed` is never touched), and the only
outputs are the returned report dict and the usual LLM usage telemetry. Nomination applies the
same guards `retire_memory` refuses on, so a nominated memory is one `retire_memory` would accept.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from typing import Any

from menhir.domain.namespace import normalize_namespace
from menhir.domain.retire_judge import (
    JUDGE_SYSTEM_PROMPT,
    MUST_NOT_KEEP,
    Verdict,
    build_judge_prompt,
    parse_judge_response,
    vote,
)
from menhir.domain.secret_scrub import detect_secrets
from menhir.domain.self_identity import inferred_self_uuid_for_namespace, self_uuid_for_namespace
from menhir.domain.temporal import parse_iso8601
from menhir.infrastructure.graph_backend import GraphBackend, build_graph_backend
from menhir.infrastructure.observability import last_provider_quota_exhaustion
from menhir.infrastructure.send_guard import (
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.services.replaced_value_match import is_current_value, mark_replaced_value_rows

logger = logging.getLogger(__name__)

Execute = Callable[..., list[dict[str, Any]]]
Chat = Callable[[str, str], str]

#: guarded memories read per nomination run, least recently used first.
SCAN_CAP = 5000
EPISODE_CLIP = 500
MAX_EPISODES = 5
MAX_FACTS = 5
PREVIEW_CHARS = 160
_PROVENANCE_CHUNK = 200
_TEXT_FIELDS = ("content", "summary", "name")
WITHHELD = "[withheld: holds a credential]"


def _withhold(text: str) -> str:
    """The text, or WITHHELD when it holds any recognised credential.

    Whole-text withholding, not partial redaction: a detector hit can cover only part of the
    secret (a classic GitHub token reports just its prefix), so replacing the hit can leak the rest.
    """
    return WITHHELD if text and detect_secrets(text) else text


class _ExecuteAdapter:
    """Gives a bare `execute(query, params)` the `.execute(query, params=...)` shape the
    repositories expect."""

    def __init__(self, execute: Execute) -> None:
        self._execute = execute

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict[str, Any]]:
        return self._execute(query, params or {})


def _memory_type(row: dict[str, Any]) -> str:
    if row.get("type"):
        return str(row["type"])
    labels = [label for label in (row.get("labels") or []) if label not in ("Entity", "Episodic")]
    return str(labels[0]) if labels else ("Episodic" if "Episodic" in (row.get("labels") or []) else "Entity")


def _text(row: dict[str, Any]) -> str:
    for name in _TEXT_FIELDS:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _was_replaced(row: dict[str, Any]) -> bool:
    """Whether the current value is a later and a different one, which the lookup does not promise."""
    old_at, new_at = parse_iso8601(row["stale_valid_at"]), parse_iso8601(row["current_valid_at"])
    return (old_at is not None and new_at is not None and old_at < new_at
            and not is_current_value(row["stale_value"], row["current_value"]))


def _memory_text(row: dict[str, Any]) -> str:
    """All a memory says. The name can say who it is about, and the summary more than the content.

    Longest first: a yes/no value is read from the words before the topic's first mention, and a field
    that is only the topic ("vegetarian") must not come before the one that says "not" or "was".
    """
    fields = dict.fromkeys(str(row[key]) for key in ("content", "summary", "name") if row.get(key))
    return "\n".join(sorted(fields, key=len, reverse=True))


def _replaced_value_rows(backend: GraphBackend, namespace: str, texts: dict[str, str]) -> list[dict[str, Any]]:
    """The provenance rows whose memory says nothing but a value that has since been replaced.

    A row only shows that the memory and the old value share a source, and one message can mention
    many things. This only nominates: "user won 3 trophies" stays true when the count is 5, and the
    judge, who reads the memory, tells that apart.
    Every message mentions the user, so the node that stands for them is left out.
    """
    own = {self_uuid_for_namespace(namespace), inferred_self_uuid_for_namespace(namespace)}
    texts = {uuid: text for uuid, text in texts.items() if uuid not in own}
    rows = backend.suppressible_provenance(namespace=namespace, candidate_uuids=list(texts))
    return [
        row for row in mark_replaced_value_rows(rows, texts)
        if row["is_replaced_value_memory"] and _was_replaced(row)
    ]


def nominate(
    graph: GraphBackend | Execute, namespace: str | None, *, idle_days: int = 90, max_edge_count: int = 3,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Candidates with at least one signal, most signals first then least recently used.

    One namespace-scoped read for the guarded universe (idle and target_date_passed are computed
    in it); scalar_replaced, stale_anchor and secret_hit are then attached to the rows it returned.
    """
    ns = normalize_namespace(namespace)
    if isinstance(graph, GraphBackend):
        backend = graph
    else:
        bound_repo = getattr(graph, "__self__", None)
        backend = build_graph_backend(bound_repo if callable(getattr(bound_repo, "execute", None)) else _ExecuteAdapter(graph))
    rows = backend.nominate_retire_candidates(
        namespace=ns,
        idle_days=idle_days,
        max_edge_count=max_edge_count,
        scan_cap=SCAN_CAP,
    )
    candidates: dict[str, dict[str, Any]] = {}
    texts: dict[str, str] = {}
    order: list[str] = []
    seen_pairs: set[str] = set()
    for row in rows:
        uuid = str(row["uuid"])
        pair = {str(u) for u in (row.get("pair_uuids") or [uuid])}
        if pair & seen_pairs:
            continue  # the other half of an episode pair already stands for this memory
        seen_pairs |= pair
        is_entity = "Entity" in (row.get("labels") or [])
        signals: list[str] = []
        if row.get("idle"):
            signals.append("idle")
        if row.get("target_date_passed"):
            signals.append("target_date_passed")
        secret_kinds: set[str] = set()
        for name in _TEXT_FIELDS:
            value = row.get(name)
            if isinstance(value, str) and value:
                secret_kinds.update(hit.kind for hit in detect_secrets(value))
        if secret_kinds:
            signals.append("secret_hit")
        candidates[uuid] = {
            "uuid": uuid,
            "label": "Entity" if is_entity else "Episodic",
            "memory_type": _memory_type(row),
            "created_at": row.get("created_at"),
            "content": _text(row),
            "signals": signals,
            "secret_kinds": sorted(secret_kinds),
            "scalar": None,
            "anchor": None,
        }
        texts[uuid] = _memory_text(row)
        order.append(uuid)

    entity_uuids = [u for u in order if candidates[u]["label"] == "Entity"]
    for i in range(0, len(entity_uuids), _PROVENANCE_CHUNK):
        chunk = entity_uuids[i:i + _PROVENANCE_CHUNK]
        for prov in _replaced_value_rows(backend, ns, {u: texts[u] for u in chunk}):
            cand = candidates.get(str(prov.get("candidate_uuid")))
            if cand is None or cand["scalar"] is not None:
                continue
            # The judge must see the words that got it listed.
            cand.update(scalar=prov, content=texts[cand["uuid"]])
            cand["signals"].append("scalar_replaced")
    for i in range(0, len(order), _PROVENANCE_CHUNK):
        # Restricted to the candidates: a namespace-wide read is a top-N window by dirty_at.
        chunk = order[i:i + _PROVENANCE_CHUNK]
        for stale in backend.stale_anchored_memories(namespace=ns, limit=1000, memory_uuids=chunk):
            cand = candidates.get(str(stale.get("memory_uuid")))
            if cand is None or cand["anchor"] is not None:
                continue
            cand["anchor"] = stale
            cand["signals"].append("stale_anchor")

    position = {u: i for i, u in enumerate(order)}
    nominated = [candidates[u] for u in order if candidates[u]["signals"]]
    nominated.sort(key=lambda c: (-len(c["signals"]), position[c["uuid"]]))
    return nominated[: max(0, int(limit))]


def _clip(text: object, limit: int = EPISODE_CLIP) -> str:
    return str(text or "")[:limit]


def gather_evidence(
    candidates: list[dict[str, Any]], queries: Any, namespace: str | None = None,
) -> None:
    """Fill each LLM-bound candidate's `evidence` with handle items (E1..En) and `refs`.

    `queries` is a MemoryQueryRepository (fetch_node_receipts, fetch_temporal_facts); both are
    plain reads. Secret-hit candidates are skipped: they are never sent to a model.
    """
    for cand in candidates:
        cand["evidence"] = []
        cand["refs"] = {}
        if "secret_hit" in cand["signals"]:
            continue

        def add(label: str, text: str, ref: str, cand: dict[str, Any] = cand) -> None:
            handle = f"E{len(cand['evidence']) + 1}"
            cand["evidence"].append({"handle": handle, "label": label, "text": text})
            cand["refs"][handle] = ref

        scalar = cand.get("scalar")
        if scalar:
            said = _clip(_withhold(str(scalar.get("stale_span") or scalar.get("stale_value"))))
            # A duration's display already carries its unit (27:30).
            unit = "" if scalar.get("value_kind") == "duration" else scalar.get("unit") or ""
            add(
                "replacing_value",
                f"Later value for {scalar.get('attribute')}: {scalar.get('current_display')} {unit} "
                f"(valid {scalar.get('current_valid_at')}). This memory's source said: "
                f"{said} (valid {scalar.get('stale_valid_at')}).",
                f"scalar:{scalar.get('subject_uuid')}/{scalar.get('attribute')}",
            )
        anchor = cand.get("anchor")
        if anchor:
            add(
                "anchor",
                f"Anchored file {anchor.get('path')} changed ({anchor.get('operation') or 'unknown'}) "
                f"at {anchor.get('dirty_at')}, after the memory was anchored at "
                f"{anchor.get('anchored_at')}.",
                f"anchor:{anchor.get('project') or ''}:{anchor.get('path')}",
            )
        if cand["label"] != "Entity":
            continue
        receipts = queries.fetch_node_receipts(cand["uuid"], namespace=namespace) or {}
        for ep in list(receipts.get("episodes") or [])[:MAX_EPISODES]:
            add("source_episode", _clip(_withhold(str(ep.get("content") or ""))), str(ep.get("uuid") or ""))
        facts = queries.fetch_temporal_facts([cand["uuid"]], namespace=namespace) or []
        for fact in facts[:MAX_FACTS]:
            add(
                "temporal_fact",
                f"{_clip(_withhold(str(fact.get('fact') or '')))} (valid_at={fact.get('valid_at')}, "
                f"invalid_at={fact.get('invalid_at')}, expired_at={fact.get('expired_at')})",
                f"fact:{cand['uuid']}",
            )


def _verdict_keep(reason: str) -> Verdict:
    return Verdict(category="keep", reason=reason)


def _quota_exhausted() -> bool:
    quota = last_provider_quota_exhaustion()
    return quota is not None and quota.kind == "chat"


def _still_readable(uuid: str, readable: Callable[[list[str]], set[str]] | None) -> bool:
    return readable is None or uuid in readable([uuid])


def _take_samples(
    uuid: str, prompt: str, valid: set[str], chat: Chat, *, k: int,
    readable: Callable[[list[str]], set[str]] | None,
) -> tuple[list[dict[str, Any] | None], int, str]:
    """(samples, calls made, why it stopped early or "") for one memory's ``k`` judge calls."""
    guard = (
        ids_readable_guard(lambda ids, *, since: readable(ids), [uuid], since=None)
        if readable is not None
        else None
    )
    samples: list[dict[str, Any] | None] = []
    for made in range(k):
        if not _still_readable(uuid, readable):
            return samples, made, "erase_in_progress"
        try:
            with bind_send_guard(guard):
                raw = chat(JUDGE_SYSTEM_PROMPT, prompt)
            samples.append(parse_judge_response(raw, valid))
        except SendRefused:
            return samples, made, "erase_in_progress"
        except Exception as exc:
            logger.warning("retire judge call failed: %s", type(exc).__name__)
            samples.append(None)
            if _quota_exhausted():
                return samples, made + 1, "provider_quota_exhausted"
    return samples, k, ""


def judge(
    candidates: list[dict[str, Any]], chat: Chat | None, *, k: int = 3, call_budget: int = 30,
    readable: Callable[[list[str]], set[str]] | None = None,
) -> dict[str, Any]:
    """Judge each candidate; returns {"verdicts": {uuid: Verdict}, "llm_calls", "stop_reason"}.

    A memory is judged only when all k calls fit the budget (never a partial k). A call that
    raises is an abstaining sample; if the provider then reports chat quota exhaustion the run
    stops and the rest are left `keep`. `readable` returns the ids no erase has covered since
    nomination; any other candidate is left `keep` and its text is not sent.
    """
    verdicts: dict[str, Verdict] = {}
    calls_used = 0
    stop_reason = ""
    for cand in candidates:
        uuid = cand["uuid"]
        if "secret_hit" in cand["signals"]:
            kinds = ",".join(cand.get("secret_kinds") or [])
            verdicts[uuid] = Verdict(category=MUST_NOT_KEEP, reason=f"secret_hit:{kinds}")
            continue
        if stop_reason:
            verdicts[uuid] = _verdict_keep("not_judged")
            continue
        if chat is None:
            verdicts[uuid] = _verdict_keep("no_llm")
            continue
        over_budget = calls_used + k > call_budget
        if over_budget or not _still_readable(uuid, readable):
            verdicts[uuid] = _verdict_keep("budget" if over_budget else "erase_in_progress")
            continue
        redacted = {
            **cand,
            "content": _withhold(cand["content"]),
            "evidence": [{**ev, "text": _withhold(ev["text"])} for ev in cand.get("evidence", [])],
        }
        prompt = build_judge_prompt(redacted)
        valid = {ev["handle"] for ev in cand.get("evidence", [])}
        samples, made, stopped = _take_samples(uuid, prompt, valid, chat, k=k, readable=readable)
        calls_used += made
        if stopped:
            verdicts[uuid] = _verdict_keep(stopped)
            stop_reason = "" if stopped == "erase_in_progress" else stopped
            continue
        verdicts[uuid] = vote(samples, k=k, memory_type=cand["memory_type"])
    return {"verdicts": verdicts, "llm_calls": calls_used, "stop_reason": stop_reason}


def build_report(
    namespace: str | None, candidates: list[dict[str, Any]], judged: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The JSON-safe report. Never carries a secret value: previews and reasons holding one are withheld."""
    ns = normalize_namespace(namespace)
    verdicts: dict[str, Verdict] = (judged or {}).get("verdicts", {})
    items: list[dict[str, Any]] = []
    totals: Counter[str] = Counter()
    for cand in candidates:
        verdict = verdicts.get(cand["uuid"])
        refs = cand.get("refs", {})
        item: dict[str, Any] = {
            "uuid": cand["uuid"],
            "type": cand["memory_type"],
            "created_at": cand.get("created_at"),
            "signals": list(cand["signals"]),
            "preview": _withhold(cand["content"])[:PREVIEW_CHARS],
        }
        if verdict is not None:
            item.update({
                "verdict": verdict.category,
                "vote": verdict.vote,
                "evidence": {h: refs.get(h, "") for h in verdict.evidence},
                "kind": verdict.kind,
                "reason": _withhold(verdict.reason),
            })
            if verdict.veto_reason:
                item["veto_reason"] = verdict.veto_reason
            totals[verdict.category] += 1
        items.append(item)
    return {
        "namespace": ns,
        "items": items,
        "totals": dict(sorted(totals.items())),
        "llm_calls": int((judged or {}).get("llm_calls", 0)),
        "stop_reason": str((judged or {}).get("stop_reason", "")),
    }
