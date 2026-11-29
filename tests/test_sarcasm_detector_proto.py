"""Offline checks for the sarcasm detector prototype: sets, parsing, voting, metrics, no leakage."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


def _mod():
    spec = importlib.util.spec_from_file_location(
        "sarcasm_proto", ROOT / "scripts/sarcasm_detector_proto.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _shingles(text: str, n: int = 4) -> set[str]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {" ".join(words[i:i + n]) for i in range(len(words) - n + 1)}


def test_sets_load_with_labels():
    m = _mod()
    held = m.load_set("heldout")
    assert len(held) == 40 and sum(r["sarcastic"] for r in held) == 20
    probe = m.load_set("probe")
    assert sum(r["sarcastic"] for r in probe) == 8 and len(probe) > 70


def test_prompt_quotes_neither_evaluation_set():
    m = _mod()
    prompt = _shingles(m.SYSTEM)
    leaks = {(name, r["id"], s) for name in ("heldout", "probe") for r in m.load_set(name)
             for s in _shingles(r["turn"]) if s in prompt}
    assert not leaks, sorted(leaks)


def test_heldout_does_not_reuse_probe_turns():
    m = _mod()
    probe = set().union(*(_shingles(r["turn"]) for r in m.load_set("probe")))
    overlap = {(r["id"], s) for r in m.load_set("heldout") for s in _shingles(r["turn"]) if s in probe}
    assert not overlap, sorted(overlap)


def test_parse_accepts_fenced_json_and_rejects_missing_flag():
    m = _mod()
    assert m.parse('```json\n{"sarcastic": true, "ironic_claim": "x"}\n```') == {
        "sarcastic": True, "ironic_claim": "x"}
    with pytest.raises(ValueError):
        m.parse('{"ironic_claim": null}')


def test_vote_and_metrics():
    m = _mod()
    v = m.vote([{"sarcastic": True, "ironic_claim": None}, {"sarcastic": True, "ironic_claim": "c"},
                {"sarcastic": False, "ironic_claim": None}])
    assert v == {"sarcastic": True, "ironic_claim": "c", "agreement": 2 / 3}
    rows = [{"label": True, "pred": True}, {"label": True, "pred": False},
            {"label": False, "pred": True}, {"label": False, "pred": False}]
    assert m.metrics(rows) == {"n": 4, "tp": 1, "fp": 1, "fn": 1, "tn": 1,
                               "precision": 0.5, "recall": 0.5, "f1": 0.5}
