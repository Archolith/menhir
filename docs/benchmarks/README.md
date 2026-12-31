# Menhir Benchmark Results

Recorded benchmark reports with exact `menhir` and `archolith-bench` commit provenance. See [`../evaluation.md`](../evaluation.md) for Menhir's evaluation and publication rules.

## Recorded Runs

| Date | Report | Suite / Corpus | `menhir` Commit | `archolith-bench` Commit | Status | Headline Result |
|---|---|---|---|---|---|---|
| 2026-12-29 | [GLN proof refresh and open issues](2026-12-29-gln-proof-refresh.md) | GLN direct local proof dependencies | `0646f3b4` | Local harness | Single cross-revision projection | 2,915,317 links matched after restart, including 9,153 shared statement flags |
| 2026-11-27 | [`2026-11-27-engineering-evidence-s4-s5-sprint.md`](2026-11-27-engineering-evidence-s4-s5-sprint.md) | `S4 + S5` Engineering Evidence Graph (5-pillar zero-LLM + live 5-session sprints on `simonw/llm @ 764dc386` and `huggingface/smolagents @ 227ef5e4`) | `331f11b8` (`MENHIR_LOOPBACK_PROFILE=lean`) | `8a5402a` (`llm`) / `0a9b532` (`smolagents`) | 2-repo pilot (`n=1` each) + Deterministic CI | Deterministic: `1.0000` vs `0.2233` (`+0.7767`). `simonw/llm`: `+21.7 pp` acc, `-59.4%` tok, `-39.7%` turns. `smolagents`: `+13.5 pp` acc (`0.8878` rescored / `0.8386` raw vs `0.7526`), `-17.3%` turns, `-27.6%` tools, `-80%` redundant reads |
| 2026-11-27 | [Prior-Art Addendum (`landscape-matrix-2026-11.md#7`)](../research/prior-art/landscape-matrix-2026-11.md) & [Tracker `#469`](https://github.com/Archolith/menhir/issues/469#issuecomment-7219756798) | 30-item stratified `LongMemEval-S` pilot (`1,497` sessions, `15,018` turns) | `d89a0d48` (base) / `48a6f551` (`#1057` / [PR `#1061`](https://github.com/Archolith/menhir/pull/1061)) | `f4b8ac2` | Preserved pilot baseline (ADR 0011) | `24/30` (`80.0%`) base (parity with `o500` Oracle across `22.5×` haystack); `26/30` (`86.7%`) across `3/3` runs with `#1057` (`0` regressions) |
| 2026-11-01 | [Release evidence](../release-evidence.md) and [Tracker `#123`](https://github.com/Archolith/menhir/issues/123) (Gate E) | 500-item official `LongMemEval` Oracle | `44933985` (graph built with `dcf17cb2`) | `2c93a23` (build, scoring) / `f6be257` (retrieval gate) | Release gate (`v0.3.0`) | Pass on the retrieval gate; no score quoted here, see release evidence |
