"""Offline checks for the #739 non-literal experiment scripts: the AUROC helper and the Menhir
internals the extraction-score script loads at run time."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit

SCORING_SCRIPTS = ("proto_sarcasm_plausibility.py", "score_nonliteral_relabel.py")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), ROOT / "scripts" / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("script", SCORING_SCRIPTS)
def test_weighted_auroc_counts_ties_as_half(script: str) -> None:
    auroc = _load(script).weighted_auroc
    y, s = [1, 0, 1, 0], [0.9, 0.1, 0.5, 0.5]
    # Pairs: 0.9>0.1, 0.9>0.5, 0.5>0.1, 0.5=0.5 (half) -> 3.5 of 4.
    assert auroc(y, s, [1, 1, 1, 1]) == pytest.approx(0.875)
    # Weight 3 on the tied negative: (4 + 1 + 0.5 * 3) / (2 * 4).
    assert auroc(y, s, [1, 1, 1, 3]) == pytest.approx(0.8125)
    assert auroc([1, 0], [0.2, 0.8], [1, 1]) == pytest.approx(0.0)


@pytest.mark.parametrize("script", SCORING_SCRIPTS)
def test_weighted_auroc_needs_both_classes(script: str) -> None:
    with pytest.raises(ValueError):
        _load(script).weighted_auroc([1, 1], [0.1, 0.2], [1, 1])


def test_extraction_score_script_internals_still_exist() -> None:
    # measure_extraction_nonliteral_score.py imports these lazily, so a rename would only show up
    # when someone pays for a run.
    from menhir.infrastructure import graphiti_extraction_policy as pol
    from menhir.infrastructure import graphiti_extraction_policy_instructions
    from menhir.infrastructure.self_binding import SelfBindMode

    for name in ("_run_graphiti_combined_extraction", "begin_extraction_receipt", "clear_extraction_receipt"):
        assert callable(getattr(pol, name)), name
    assert SelfBindMode.ENFORCE
    script = _load("measure_extraction_nonliteral_score.py")
    # `--arm norule` strips this bullet; if the prompt no longer has it, the arm silently equals `fix`.
    import inspect

    assert script.SARCASM_RULE_HEAD in inspect.getsource(graphiti_extraction_policy_instructions)


def _shingles(text: str, n: int = 4) -> set[str]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def test_plausibility_prompt_quotes_neither_in_repo_set() -> None:
    prompt = _shingles(_load("proto_sarcasm_plausibility.py").SYSTEM)
    sets = _load("sarcasm_detector_proto.py")
    leaks = {(name, r["id"], s) for name in ("heldout", "probe") for r in sets.load_set(name)
             for s in _shingles(r["turn"]) if s in prompt}
    assert not leaks, sorted(leaks)
