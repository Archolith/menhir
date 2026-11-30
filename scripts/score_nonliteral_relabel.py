"""Exploratory: re-score sarcasm detectors against "should this be stored as a literal fact".

Target NL (non-literal: sarcasm, irony, mock praise, hyperbole, joke) comes from a relabel file for
the rows that were relabelled; every other row keeps its author label (sarcastic -> NL). Reviewer
flips (a JSON {"<n>": "NL"|"L"}) override the labeller. Detectors: the v1 extraction score, the
separate plausibility check, and their max. Rows, labels and tweet text stay outside the repo:
`--scratch` must hold `relabel/` (blind_rows.json, claude_labels.json, key_HIDDEN.json),
`nls/isarc1/extract-fix.jsonl` and `plaus/run1/cache/plausibility.json` from the two runs above.
The rows are iSarcasmEval tweets. Dataset credit and licenses: see the docstring of measure_extraction_nonliteral_score.py.

    uv run --no-project --with numpy python -I scripts/score_nonliteral_relabel.py \
        --scratch DIR [--flips FILE]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

import numpy as np

STRATUM_WEIGHT = {"agree_sarc": 1.0, "author_only": 1.0, "crowd_only": 1.0, "agree_sincere": 1036 / 236}


def threshold_at_flag_rate(scores, negatives, weights, rate):
    s, w = scores[negatives], weights[negatives]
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scratch", type=Path, required=True)
    ap.add_argument("--flips", type=Path)
    args = ap.parse_args(argv)
    d = args.scratch
    blind = json.loads((d / "relabel/blind_rows.json").read_text(encoding="utf-8"))
    labels = json.loads((d / "relabel/claude_labels.json").read_text(encoding="utf-8"))["labels"]
    key = json.loads((d / "relabel/key_HIDDEN.json").read_text(encoding="utf-8"))["rows"]
    flips = json.loads(args.flips.read_text(encoding="utf-8")) if args.flips else {}
    rows = [json.loads(x) for x in (d / "nls/isarc1/extract-fix.jsonl").read_text(encoding="utf-8").splitlines()]
    plaus = json.loads((d / "plaus/run1/cache/plausibility.json").read_text(encoding="utf-8"))

    relabel = {}
    for b in blind:
        lab = flips.get(str(b["n"]), labels[str(b["n"])][0])
        relabel[b["id"]] = {"nl": lab == "NL", "conf": labels[str(b["n"])][1],
                            "group": key[b["id"]]["group"], "flipped": str(b["n"]) in flips}

    # 1. how the decision-relevant groups move
    groups: dict[str, Counter] = {}
    for rl in relabel.values():
        groups.setdefault(rl["group"], Counter())["NL" if rl["nl"] else "L"] += 1
    print("relabelled rows by group:", {g: dict(c) for g, c in sorted(groups.items())})
    low = Counter((rl["group"], "NL" if rl["nl"] else "L") for rl in relabel.values() if rl["conf"] == "low")
    print("low-confidence labels:", dict(low), "| reviewer flips applied:", len(flips))

    # 2. detectors against the new target (relabel where present, author label elsewhere)
    y_author = np.array([bool(r["sarcastic"]) for r in rows])
    y_new = np.array([relabel[r["id"]]["nl"] if r["id"] in relabel else bool(r["sarcastic"]) for r in rows])
    w = np.array([STRATUM_WEIGHT[r["stratum"]] for r in rows])
    gate = np.array([r["score"] for r in rows])
    sep = np.array([1 - plaus[r["turn"]]["p_sincere"] for r in rows])
    detectors = {"extract_v1": gate, "plausibility": sep, "max(both)": np.maximum(gate, sep)}
    for target_name, y in (("author label", y_author), ("store-as-fact (relabel)", y_new)):
        print(f"== target: {target_name}  (weighted NL share {float((w * y).sum() / w.sum()):.3f})")
        for name, s in detectors.items():
            line = f"   {name:13s} auroc={weighted_auroc(y, s, w):.3f}"
            for rate in (0.029, 0.084):
                t = threshold_at_flag_rate(s, ~y_author, w, rate)  # thresholds fixed by the author-label run
                hit = s >= t
                prec = float((w * (hit & y)).sum() / (w * hit).sum())
                rec = float((w * (hit & y)).sum() / (w * y).sum())
                fl = float((w * (hit & ~y)).sum() / (w * ~y).sum())
                line += f" | @{rate}: precision={prec:.3f} recall={rec:.3f} literal-flag-rate={fl:.3f}"
            print(line)
    print("note: unlabelled rows keep author labels; the controls above estimate how often that is wrong.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
