"""Prototype: classify whether a single user turn is sarcastic, and name the ironic claim.

Standalone (not wired into ingest). One LLM call per sample, k samples per turn, majority vote.
Evaluated on two labelled sets that the prompt never quotes:

    held-out  tests/fixtures/nonveridical/sarcasm_heldout.json (20 sarcastic, 20 sincere lookalikes)
    probe     tests/fixtures/nonveridical/extraction_probe_283.json (category 'sarcasm' = positive)

    python scripts/sarcasm_detector_proto.py --out DIR [--set heldout probe] [-k 3]

Writes DIR/<set>.jsonl (one row per turn with every sample) and prints precision/recall/F1 plus the
misclassified turns. Calls OpenAI with service_tier=flex.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SETS = {
    "heldout": ROOT / "tests/fixtures/nonveridical/sarcasm_heldout.json",
    "probe": ROOT / "tests/fixtures/nonveridical/extraction_probe_283.json",
}
MODEL = "gpt-6-luna"

SYSTEM = (
    "You decide whether a user's message is SARCASTIC or IRONIC: the speaker says something they do "
    "not mean, usually praise or a positive claim that the rest of the message (or the obvious "
    "situation) contradicts. Examples of sarcasm: 'Brilliant, the bus drove past me again.' "
    "'I'm a master chef, the smoke detector agrees.' 'Splendid weather for my picnic' said in a "
    "downpour. NOT sarcasm: sincere praise or enthusiasm; sincere self-criticism ('I'm hopeless at "
    "darts'); plain complaints that say what they mean ('the bus was late, I'm annoyed'); hyperbole "
    "that is still meant ('I could sleep for a week'); questions asking for help. "
    "Reply with JSON only: {\"sarcastic\": true|false, \"ironic_claim\": <the literal claim the "
    "speaker does not mean, as a short sentence about its subject, or null>}."
)


# ---------------------------------------------------------------- pure helpers (offline-tested)

def load_set(name: str, path: Path | None = None) -> list[dict[str, Any]]:
    """Rows of {id, turn, sarcastic}. The probe corpus is labelled by category."""
    data = json.loads((path or SETS[name]).read_text(encoding="utf-8"))["cases"]
    if name == "probe":
        return [{"id": c["id"], "turn": c["turn"], "sarcastic": c["category"] == "sarcasm"}
                for c in data]
    return [{"id": c["id"], "turn": c["turn"], "sarcastic": bool(c["sarcastic"])} for c in data]


def parse(text: str) -> dict[str, Any]:
    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").split("\n", 1)[-1]
    obj = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    if obj.get("sarcastic") is not True and obj.get("sarcastic") is not False:
        raise ValueError(f"no boolean 'sarcastic' in {text!r}")
    return {"sarcastic": obj["sarcastic"], "ironic_claim": obj.get("ironic_claim")}


def vote(samples: list[dict[str, Any]]) -> dict[str, Any]:
    yes = [s for s in samples if s["sarcastic"]]
    sarcastic = len(yes) * 2 > len(samples)
    claim = next((s["ironic_claim"] for s in yes if s.get("ironic_claim")), None) if sarcastic else None
    return {"sarcastic": sarcastic, "ironic_claim": claim,
            "agreement": max(len(yes), len(samples) - len(yes)) / len(samples)}


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    tp = sum(r["label"] and r["pred"] for r in rows)
    fp = sum(not r["label"] and r["pred"] for r in rows)
    fn = sum(r["label"] and not r["pred"] for r in rows)
    tn = sum(not r["label"] and not r["pred"] for r in rows)
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return {"n": len(rows), "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3)}


def spend_usd(rows: list[dict[str, Any]], in_per_m: float = 0.05, out_per_m: float = 0.25) -> float:
    """Flex gpt-6-luna list rates; reasoning tokens are billed inside completion_tokens."""
    usage = [s["usage"] for r in rows for s in r.get("samples", []) if s.get("usage")]
    return (sum(u["prompt_tokens"] for u in usage) * in_per_m
            + sum(u["completion_tokens"] for u in usage) * out_per_m) / 1e6


# ---------------------------------------------------------------- live

def classify(client, turn: str, k: int) -> list[dict[str, Any]]:
    out = []
    for _ in range(k):
        resp = client.chat.completions.create(
            model=MODEL, service_tier="flex",
            messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": turn}])
        sample = parse(resp.choices[0].message.content or "")
        sample.update(service_tier=getattr(resp, "service_tier", None),
                      usage=resp.usage.model_dump() if resp.usage else None)
        out.append(sample)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--set", nargs="*", default=["heldout", "probe"], choices=sorted(SETS))
    ap.add_argument("-k", type=int, default=3)
    ap.add_argument("--concurrency", type=int, default=8)
    args = ap.parse_args(argv)
    from openai import OpenAI

    client = OpenAI(timeout=900, max_retries=6)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name in args.set:
        cases = load_set(name)

        def one(case):
            samples = classify(client, case["turn"], args.k)
            return {**case, "label": case["sarcastic"], "pred": vote(samples)["sarcastic"],
                    **{k: v for k, v in vote(samples).items() if k != "sarcastic"},
                    "samples": samples}

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            rows = list(pool.map(one, cases))
        (out / f"{name}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        print(name, json.dumps(metrics(rows)), f"spend=${spend_usd(rows):.4f}")
        for r in rows:
            if r["label"] != r["pred"]:
                kind = "FN" if r["label"] else "FP"
                print(f"  {kind} {r['id']} ({r['agreement']:.2f}): {r['turn']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
