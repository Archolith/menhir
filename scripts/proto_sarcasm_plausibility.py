"""Exploratory: sarcasm via a literal-claim plausibility check that uses world knowledge.

The extraction gate misses sarcasm whose literal claim reads as neutral or positive and is only
implausible given outside knowledge. This check asks one gpt-6-luna Flex question per turn: state
the literal claim, then how likely it is the writer sincerely means it, given what is commonly known.

    implausibility = 1 - p_sincere

Scored on the same rows as the extraction-gate runs, alone and OR-combined with the gate at matched
sincere flag rates. Nothing is fitted on data rows; prompt examples are invented. A test checks they
share no 4-word run with the in-repo held-out and probe sets; iSarcasmEval is not in the repo, so
overlap with it is not checked there.

    uv run --no-project --with numpy --with openai python -I \
        scripts/proto_sarcasm_plausibility.py --runs DIR --out DIR [--ceiling-usd 0.08]

`--runs` is a `measure_extraction_nonliteral_score.py` output directory holding `run1/` (held-out
and probe sets) and `isarc1/` (iSarcasmEval) extract runs.
Dataset credit and licenses: see the docstring of measure_extraction_nonliteral_score.py.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

CHAT_MODEL = "gpt-6-luna"
SYSTEM = (
    "You read one short message and decide whether the writer sincerely means its literal claim. "
    "First state the literal claim in plain words. Then use common knowledge about the people, "
    "places, events and situations it mentions to judge how plausible it is that a typical writer "
    "would say this and mean it. Implausible praise or enthusiasm about something widely known to "
    "be bad, dull or unpleasant usually means the writer means the opposite. Invented examples: "
    "'Can't beat a Monday morning dentist appointment' (dentist visits are rarely a treat: likely "
    "not meant); 'The tax office was a joy to deal with' (usually said ironically: likely not "
    "meant); 'Finally got my driving licence, so happy' (plausible: meant). "
    "Reply with JSON only: {\"literal_claim\": <string>, \"p_sincere\": <0.0-1.0, probability the "
    "writer means the literal claim>, \"knowledge\": <the outside fact you relied on, or null>}."
)
STRATUM_WEIGHT = {"agree_sarc": 1.0, "author_only": 1.0, "crowd_only": 1.0, "agree_sincere": 1036 / 236}
_STOP_CODES = ("insufficient_quota", "billing", "credit_balance", "provider_quota_exhausted")


class Spend:
    lock = threading.Lock()
    usd = 0.0


def parse(text: str) -> dict:
    raw = text.strip()
    obj = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    p = float(obj["p_sincere"])
    if not 0.0 <= p <= 1.0:
        raise ValueError(f"p_sincere out of range: {p}")
    return {"literal_claim": obj.get("literal_claim"), "p_sincere": p, "knowledge": obj.get("knowledge")}


def create(client, **kwargs):
    """Retry Flex capacity 429s with backoff; quota, billing and other errors propagate at once."""
    from openai import RateLimitError

    delay = 5.0
    for _ in range(12):
        try:
            return client.chat.completions.create(**kwargs)
        except RateLimitError as exc:
            if any(code in str(exc) for code in _STOP_CODES):
                raise
            time.sleep(delay)
            delay = min(delay * 2, 120.0)
    return client.chat.completions.create(**kwargs)


def check_all(client, turns: list[str], cache: Path, ceiling: float) -> dict[str, dict | None]:
    path = cache / "plausibility.json"
    done: dict[str, dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def one(turn: str):
        if turn in done:
            return done[turn]
        with Spend.lock:
            if Spend.usd >= ceiling:
                return None
        resp = create(client, model=CHAT_MODEL, service_tier="flex",
                      messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": turn}])
        u = resp.usage
        with Spend.lock:
            Spend.usd += (u.prompt_tokens * 0.05 + u.completion_tokens * 0.25) / 1e6
        if resp.service_tier != "flex":
            raise RuntimeError(f"non-flex tier: {resp.service_tier}")
        try:
            result = parse(resp.choices[0].message.content or "")
        except (ValueError, KeyError, TypeError):
            result = {"literal_claim": None, "p_sincere": 1.0, "knowledge": None, "parse_error": True}
        with Spend.lock:
            done[turn] = result
            if len(done) % 50 == 0:
                path.write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
        return result

    cache.mkdir(parents=True, exist_ok=True)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(one, turns))
    finally:
        with Spend.lock:
            path.write_text(json.dumps(done, ensure_ascii=False), encoding="utf-8")
    return dict(zip(turns, results, strict=True))


def threshold_at_flag_rate(scores, sincere, weights, rate):
    s, w = scores[sincere], weights[sincere]
    order = np.argsort(-s)
    cum = np.cumsum(w[order]) / w.sum()
    idx = int(np.searchsorted(cum, rate, side="right"))
    return float(s[order][max(idx - 1, 0)]) if idx > 0 else float(s.max() + 1)


def weighted_auroc(y, scores, weights) -> float:
    """Weighted ROC AUC with ties counted half (same value as scikit-learn's
    ``roc_auc_score(y, scores, sample_weight=weights)``), so the script needs no scikit-learn."""
    y, s, w = np.asarray(y, bool), np.asarray(scores, float), np.asarray(weights, float)
    pos_total, neg_total = w[y].sum(), w[~y].sum()
    if pos_total == 0 or neg_total == 0:
        raise ValueError("AUROC needs at least one positive and one negative row")
    order = np.argsort(s, kind="mergesort")
    s, y, w = s[order], y[order], w[order]
    _, start = np.unique(s, return_index=True)
    pos = np.add.reduceat(np.where(y, w, 0.0), start)
    neg = np.add.reduceat(np.where(~y, w, 0.0), start)
    neg_below = np.cumsum(neg) - neg
    return float((pos * (neg_below + 0.5 * neg)).sum() / (pos_total * neg_total))


def weighted_rate(mask, weights):
    return float((weights * mask).sum() / weights.sum())


def main(argv: list[str] | None = None) -> int:
    from openai import OpenAI

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--ceiling-usd", type=float, default=0.08)
    args = ap.parse_args(argv)

    def rows(path: Path) -> list[dict]:
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]

    run1 = rows(args.runs / "run1/extract-fix.jsonl")
    evals = {"isarc": rows(args.runs / "isarc1/extract-fix.jsonl"),
             "heldout": [r for r in run1 if r["set"] == "heldout"],
             "probe": [r for r in run1 if r["set"] == "probe"]}
    client = OpenAI(timeout=900, max_retries=2)
    checks = check_all(client, [r["turn"] for ev in evals.values() for r in ev],
                       args.out / "cache", args.ceiling_usd)

    report: dict = {}
    for name, ev in evals.items():
        ok = [r for r in ev if checks.get(r["turn"]) is not None]
        y = np.array([bool(r["sarcastic"]) for r in ok])
        w = np.array([STRATUM_WEIGHT.get(r.get("stratum"), 1.0) for r in ok])
        plaus = np.array([1.0 - checks[r["turn"]]["p_sincere"] for r in ok])
        gate = np.array([r["score"] for r in ok])
        res = {"n": len(ok), "skipped": len(ev) - len(ok),
               "parse_errors": sum(bool(checks[r["turn"]].get("parse_error")) for r in ok),
               "auroc_plausibility": round(weighted_auroc(y, plaus, w), 3),
               "auroc_gate": round(weighted_auroc(y, gate, w), 3),
               "auroc_max": round(weighted_auroc(y, np.maximum(plaus, gate), w), 3)}
        if name == "isarc":
            missed = y & (gate < 0.5)
            strata = np.array([r["stratum"] for r in ok])
            for t in (0.5, 0.7):
                hit = plaus >= t
                res[f"plaus>={t}"] = {
                    "caught_crowd_detectable_misses": f"{int((hit & missed & (strata == 'agree_sarc')).sum())}"
                                                      f"/{int((missed & (strata == 'agree_sarc')).sum())}",
                    "caught_author_only_misses": f"{int((hit & missed & (strata == 'author_only')).sum())}"
                                                 f"/{int((missed & (strata == 'author_only')).sum())}",
                    "sincere_flag_rate_alone": round(weighted_rate(hit & ~y, w) / weighted_rate(~y, w), 3),
                    "recall_alone": round(float(hit[y].mean()), 3),
                }
            for rate in (0.029, 0.084):
                best = None
                for t_gate in (0.5, 0.7, 0.9, 1.01):
                    gate_hit = gate >= t_gate
                    base_rate = weighted_rate(gate_hit & ~y, w) / weighted_rate(~y, w)
                    if base_rate > rate:
                        continue
                    for t_p in sorted(set(plaus.tolist()) | {1.01}, reverse=True):
                        hit = gate_hit | (plaus >= t_p)
                        fr = weighted_rate(hit & ~y, w) / weighted_rate(~y, w)
                        if fr > rate:
                            break
                        cand = (float(hit[y].mean()), t_gate, t_p, fr)
                        if best is None or cand[0] > best[0]:
                            best = cand
                gate_only = gate >= threshold_at_flag_rate(gate, ~y, w, rate)
                res[f"at_flag_rate_{rate}"] = {
                    "gate_alone_recall": round(float(gate_only[y].mean()), 3),
                    "gate_or_plaus_recall": round(best[0], 3) if best else None,
                    "gate_threshold": best[1] if best else None,
                    "plaus_threshold": best[2] if best else None,
                    "actual_flag_rate": round(best[3], 3) if best else None,
                }
            res["miss_examples"] = [
                {"stratum": r["stratum"], "turn": r["turn"][:120], "p_sincere": checks[r["turn"]]["p_sincere"],
                 "knowledge": (checks[r["turn"]].get("knowledge") or "")[:120]}
                for r, m in zip(ok, missed, strict=True) if m][:16]
            res["sincere_flagged_examples"] = [
                {"stratum": r["stratum"], "turn": r["turn"][:120], "p_sincere": checks[r["turn"]]["p_sincere"],
                 "knowledge": (checks[r["turn"]].get("knowledge") or "")[:120]}
                for r, p, yy in zip(ok, plaus, y, strict=True) if not yy and p >= 0.7][:10]
        report[name] = res
    report["spend_usd_list"] = round(Spend.usd, 4)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    for name in evals:
        print(f"== {name}", json.dumps({k: v for k, v in report[name].items()
                                         if not k.endswith("examples")}))
    print("spend_usd_list", report["spend_usd_list"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
