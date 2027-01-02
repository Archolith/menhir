"""Count-match decide and rebuild core.

Part of menhir.services.counting_consolidation; re-exported by that facade.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable
from menhir.domain.count_decide import (
    COSINE_MIN, DECIDE_K, DECIDE_SYSTEM_PROMPT, apply_decide_rules, build_decide_prompt, key_text, parse_decide_response, vote,
)
from menhir.domain.count_match import (
    RELATED_PER_CANDIDATE, RELATED_POOL_LIMIT, related_sets, relation_needles, relation_tokens,
)
from menhir.infrastructure.publish_fence import CopyFenced, refuse_if_gate_moved
from menhir.infrastructure.send_guard import SendRefused, guarded_by
from menhir.services.counting_consolidation_core import logger
from menhir.services.counting_consolidation_rebuild import _rebuild_incomplete, _rebuild_subject

def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@dataclass
class _DecideContext:
    """What every decide step of one namespace shares."""

    graph: Any
    state_service: Any
    namespace: str
    perceiver_version: str
    run_id: str
    incarnation: str
    epoch: int
    fence: Callable[[], None]
    history: bool
    tally: dict[str, int]
    llm: Any
    call_budget: int | None
    embed: Callable[[str], list[float] | None] | None
    embed_version: str | None
    #: shared by the whole pass, see `_rebuild_subjects`.
    rebuilds_failed: set[tuple[str, str]] = field(default_factory=set)
    #: the namespace's erase epoch, read by `read_epoch_now` or the page before the rows.
    read_epoch: int = 0

    def read_epoch_now(self) -> None:
        """Read the erase epoch the next rows belong to; refuses while an erase is open."""
        gate = self.graph.read_gate_fence(self.namespace)
        refuse_if_gate_moved(gate, None)
        self.read_epoch = gate.epoch

    def before_send(self) -> None:
        """Before each model or embedding call: nothing was erased since the rows were read, and
        the claim is still ours. In this order: an erase also ends the claim."""
        refuse_if_gate_moved(self.graph.read_gate_fence(self.namespace), self.read_epoch)
        self.fence()


def _key_vectors(ctx: _DecideContext, rows: list[dict[str, Any]]) -> dict[str, list[float]]:
    """count_key_embedding per candidate ("object action item"); none without an embedder/version.
    A failed embed only drops the cosine signal for that row."""
    from menhir.infrastructure.turn_evidence_repository import CountingFenceLost

    if ctx.embed is None or not ctx.embed_version:
        return {}
    out: dict[str, list[float]] = {}
    for row in rows:
        text = key_text(row)
        if not text:
            continue
        ctx.before_send()
        try:
            with guarded_by(ctx.before_send, CopyFenced, CountingFenceLost):
                vec = ctx.embed(text)
        except (CopyFenced, CountingFenceLost, SendRefused):
            raise
        except Exception:
            logger.warning("counting: key embedding failed; relating by tokens only")
            vec = None
        if vec:
            out[str(row["assertion_id"])] = [float(x) for x in vec]
    return out


def _decide_and_rebuild(
    ctx: _DecideContext, rows: list[dict[str, Any]], *, redecide: bool = False,
) -> None:
    """Decide occurrences, record the decisions under the counting fence (re-checked in the write
    statement) and rebuild the affected subjects. Page and sweep rows that already carry a decision
    are skipped (a replay keeps its decision, R3-20); `redecide` rows are decided again.
    Candidates with related counts need the decide call; when the shared budget cannot cover it they
    are left as they are (undecided or uncertain, never counted) for a later pass."""
    from menhir.infrastructure.turn_evidence_repository import CountingFenceLost

    candidates = list(rows) if redecide else [r for r in rows if not str(r.get("count_status") or "")]
    if not candidates:
        return
    ns = ctx.namespace
    subjects = sorted({str(r.get("subject_uuid") or "") for r in candidates} - {""})
    probe_of: dict[str, str] = {}
    probes_by_key: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    for c in candidates:
        cid = str(c.get("assertion_id") or "")
        subject = str(c.get("subject_uuid") or "")
        needles = relation_needles(c)
        if not subject or not needles:
            continue
        kind = str(c.get("value_kind") or "").strip().lower()
        probe = probes_by_key.setdefault((subject, kind, needles), {
            "id": cid, "subject_uuid": subject, "value_kind": kind, "needles": list(needles)})
        probe_of[cid] = probe["id"]
    pool: list[dict[str, Any]] = []
    truncated_ids: set[str] = set()
    if probes_by_key:
        per_probe: dict[str, int] = {}
        for row in ctx.graph.related_counted_occurrences(
                ns, list(probes_by_key.values()), limit=RELATED_POOL_LIMIT):
            for pid in row.get("probe_ids") or ():
                per_probe[str(pid)] = per_probe.get(str(pid), 0) + 1
            pool.append({k: v for k, v in row.items() if k != "probe_ids"})
        truncated_ids = {cid for cid, pid in probe_of.items()
                         if per_probe.get(pid, 0) >= RELATED_POOL_LIMIT}
    vectors = _key_vectors(ctx, candidates)
    cosine: dict[tuple[str, str], float] = {}
    if vectors:
        by_id = {str(c["assertion_id"]): c for c in candidates}
        hits = ctx.graph.cosine_related_counted(
            ns, [{"id": cid, "subject_uuid": by_id[cid].get("subject_uuid"),
                  "value_kind": by_id[cid].get("value_kind"), "vector": vec}
                 for cid, vec in vectors.items()],
            embed_version=str(ctx.embed_version), min_cosine=COSINE_MIN,
            per_probe=RELATED_PER_CANDIDATE + 1)
        known = {str(r.get("assertion_id") or "") for r in pool}
        for hit in hits:
            hid = str(hit.get("assertion_id") or "")
            cosine[(str(hit.get("probe_id")), hid)] = float(hit.get("cosine") or 0.0)
            if hid not in known:
                known.add(hid)
                pool.append({k: v for k, v in hit.items() if k not in ("probe_id", "cosine")})
        ids = list(vectors)
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                cosine[(a, b)] = cosine[(b, a)] = _cosine(vectors[a], vectors[b])
    sets = related_sets(candidates, pool, truncated_ids=truncated_ids, cosine=cosine,
                        min_cosine=COSINE_MIN)
    need = [rs for rs in sets if rs.related and relation_tokens(rs.candidate)]
    voted: dict[str, tuple[str, str, str, str]] = {}
    decided = True
    if need:
        if ctx.call_budget is not None and ctx.llm.calls + DECIDE_K > ctx.call_budget:
            decided = False
        else:
            prompt = build_decide_prompt(need)
            samples = []
            for _ in range(DECIDE_K):
                ctx.before_send()
                with guarded_by(ctx.before_send, CopyFenced, CountingFenceLost):
                    samples.append(parse_decide_response(
                        ctx.llm(DECIDE_SYSTEM_PROMPT, prompt.user), prompt))
            voted = vote(samples, [str(rs.candidate["assertion_id"]) for rs in need], k=DECIDE_K)
    outcome = apply_decide_rules(sets, voted, decided=decided,
                                 current_version=ctx.perceiver_version)
    subject_of = {str(c["assertion_id"]): c.get("subject_uuid") for c in candidates}
    for d in outcome.decisions:
        d["key_embedding"] = vectors.get(d["assertion_id"])
        d["embed_version"] = ctx.embed_version
        d["redecide"] = redecide
        d["subject_uuid"] = subject_of.get(str(d["assertion_id"]))
    for s in outcome.swaps:
        s["subject_uuid"] = subject_of.get(str(s["candidate_id"]))
        s["key_embedding"] = vectors.get(s["candidate_id"])
        s["embed_version"] = ctx.embed_version
        s["redecide"] = redecide
    ctx.tally["deferred"] = ctx.tally.get("deferred", 0) + len(outcome.skipped)
    if not outcome.decisions and not outcome.swaps:
        return
    ctx.fence()
    written = ctx.graph.record_count_decisions(
        ns, outcome.decisions, perceiver_version=ctx.perceiver_version,
        run_id=ctx.run_id, incarnation=ctx.incarnation, epoch=ctx.epoch,
        **({"swaps": outcome.swaps} if outcome.swaps else {}))
    if not written.get("fence_ok"):
        raise CountingFenceLost(f"counting fence lost for {ns!r} while recording decisions")
    for d in outcome.decisions:
        ctx.tally[str(d["status"])] = ctx.tally.get(str(d["status"]), 0) + 1
    ctx.tally["swapped"] = ctx.tally.get("swapped", 0) + int(written.get("swapped") or 0)
    # record_count_decisions set projection_pending on every decided row in the decision statement.
    # Clear it per subject only after a confirmed rebuild; on a failure the flag stays and the
    # scalar repair pass rebuilds the subject (isolated per subject, so one failure stops no other).
    decided_ids = {str(d["assertion_id"]) for d in outcome.decisions} | {
        str(s["candidate_id"]) for s in outcome.swaps}
    by_subject: dict[str, list[str]] = {}
    for r in candidates:
        rid = str(r.get("assertion_id") or "")
        if rid in decided_ids:
            by_subject.setdefault(str(r.get("subject_uuid") or ""), []).append(rid)
    for subject in subjects:
        ctx.rebuilds_failed.add((ns, subject))
        try:
            if _rebuild_incomplete(
                    _rebuild_subject(ctx.state_service, subject, ns, history=ctx.history)):
                logger.warning("counting: rebuild after decisions incomplete for %s in %s; "
                               "projection_pending left for the repair pass", subject, ns)
                continue
            ctx.rebuilds_failed.discard((ns, subject))
            if by_subject.get(subject):
                ctx.graph.mark_projection_complete(by_subject[subject])
        except CopyFenced as exc:
            logger.info("counting: rebuild after decisions refused for %s in %s (%s); "
                        "projection_pending left for the repair pass", subject, ns, exc.reason)
        except Exception:
            logger.exception("counting: rebuild after decisions failed for %s in %s; "
                             "projection_pending left for the repair pass", subject, ns)
