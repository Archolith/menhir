# Release evidence for the promoted defaults

What was run before the 0.3.0 release, on which commit, with what result, and what was
not run. It covers the defaults decided in [#168](https://github.com/Archolith/menhir/issues/168); the
decisions themselves are in the [activation ledger](../.agent/default-off-features.md).

**This evidence is from 2026-10-31 and 2026-11-01.** Several features that are on today came later and
were not part of it; see [Not run](#not-run).

Terms used below: a **strict** end-to-end run refuses to start from a checkout with uncommitted changes. A
**deterministic provider** is a scripted stand-in for the chat and embedding models. The **retrieval gate**
checks that recall ranks the evidence messages better than plain vector search, without asking a model to
answer. **E2E-6**, **E2E-19** and **E2E-20** are
numbered tests under `tests/e2e/`. **`ship`** is the benchmark profile that uses the shipped defaults.

## Commits

| Name | Commit | What it is |
|---|---|---|
| Release candidate | `44933985f9a35ff51f29819e170a98cf5826017e` | The frozen commit the release was judged on |
| Benchmark build | `dcf17cb28b34d97fae0244c6973f51ab00bae6d2` | The commit the benchmark graph was built with |
| Full-campaign commit | `76f096f9e0d071ecd8999905333ede022ff6f109` | The commit the full strict end-to-end campaign ran on |
| v0.3.0 | `7bfff24ce3e725e4b8e686f9aeaad429c66c2d32` | The tag. Nothing under `src/` differs from the release candidate |

## What ran

| Check | Commit | Result | Command or run | Record |
|---|---|---|---|---|
| CI | `44933985` | pass | [run 41236491350](https://github.com/Archolith/menhir/actions/runs/41236491350) | same |
| CI | `76f096f9` | pass | [run 41212532539](https://github.com/Archolith/menhir/actions/runs/41212532539) | same |
| CI | `dcf17cb2` | **fail**: 2 guard tests, fixed by `44933985` | [run 41216684621](https://github.com/Archolith/menhir/actions/runs/41216684621) | same |
| Strict end-to-end campaign, all tests | `76f096f9` | 35 pass, 1 pending (E2E-6, release container) | the documented command, `MENHIR_E2E=1 MENHIR_E2E_STRICT=1 pytest tests/e2e -v` ([E2E guide](../tests/e2e/README.md)) | [#168](https://github.com/Archolith/menhir/issues/168#issuecomment-6553437132) |
| Strict E2E-19 and E2E-20 | `44933985` | pass (13 of 13 and 4 of 4 criteria) | `MENHIR_E2E_STRICT=1` (the tests also need `MENHIR_E2E=1`), those two tests, clean worktree, deterministic provider | [#168](https://github.com/Archolith/menhir/issues/168#issuecomment-6553437132) |
| Strict E2E-6, release container | `44933985` | pass (2 of 2 criteria) | image from [run 41330536687](https://github.com/Archolith/menhir/actions/runs/41330536687), not published | [#123](https://github.com/Archolith/menhir/issues/123#issuecomment-6561277872) |
| Retrieval gate on the 500-question LongMemEval Oracle corpus | `44933985` | pass | `archolith-bench` at `f6be257` | [#123](https://github.com/Archolith/menhir/issues/123#issuecomment-6560634422) |
| Answer quality on the same corpus | graph built with `dcf17cb2` | recorded, no pass mark | `archolith-bench` at `2c93a23`, profile `ship`, `gpt-6-luna` and `text-embedding-3-small`; graph built 2026-10-31 15:50 to 2026-11-01 02:46 UTC | [#168](https://github.com/Archolith/menhir/issues/168#issuecomment-6553355852) |

Two of these rest on an owner decision rather than on a run of the exact commit:

- The full campaign on `76f096f9` was
  [accepted for the release candidate](https://github.com/Archolith/menhir/issues/123#issuecomment-6561223846),
  with E2E-6 run separately.
- The benchmark graph built with `dcf17cb2` was [accepted for the release candidate](https://github.com/Archolith/menhir/issues/168#issuecomment-6553355852).
  The two commits differ only in which thread looks up network addresses.

The build had one accepted failed item (question `2318644b`), and a resume reran 2 of the 500 namespaces.
No score is quoted here: the linked records do not give the exact scoring command, and the
[publication rule](evaluation.md#publication-rule) requires it.

## Artifacts

| Artifact | SHA-256 |
|---|---|
| `archolith_menhir-0.2.3-py3-none-any.whl` built from `44933985` | `9d6f5afdaaa78e0e4d70e89e3093e3c75501e9bf27ab7fcaf37cd83043428362` |
| Wheel built from `76f096f9` | `1e423587dfa0609c97b3828f49ac4fea35c87c93966a93a871639f517a5ced80` |
| `uv.lock` at `44933985` | `213cdb307559eb6c92e3d6606b94cb627a587b9ec4d87f988ca6013857093f74` |
| Release container image id (E2E-6) | `a8f1cc28f186a2395cdc300b231ad984be158ed666e3b740d1a24c0cbe97635f` |
| Release container identity file | `33dea7500972379b229fdb8af8f46c708e523c56cb3d15c97e469eae5126a6e2` |
| 0.3.1 wheel, as published | `328a6e6148964b609082afdfeb914b23a87af1a7a3dfce6aa4bf2394ba2a3b95` |
| 0.3.1 source archive, as published | `6820815a75c692c4026b88013344948903c971748ba3555c7bb1a358cc41122a` |

The run manifests, including the per-question benchmark results, are kept by the maintainer and are not
published. The candidate's wheel and `uv.lock` hashes are in [the frozen candidate record](https://github.com/Archolith/menhir/issues/123#issuecomment-6561119319).
The hashes and results above are copied from comments on #123 and #168, so outside readers can check
the CI runs and commits but cannot recompute the benchmark from this repository.

## Not run

- **The full strict campaign on `44933985`.** Only E2E-6, E2E-19 and E2E-20 ran on that commit.
- **The 500-question release benchmark after 0.3.0.** The results above describe 0.3.0. 0.3.1 changed scalar
  source checks and was [released without a new run](https://github.com/Archolith/menhir/issues/123#issuecomment-6567189385).
  Later, narrower runs are in [benchmark reports](benchmarks/README.md).
- **This campaign with today's defaults.** Reranking and approximate values (November 2026), change labels
  and the background structure fill (December 2026) were switched on later. The reranker also took over the
  final order (2026-11-25), and hiding memories whose value was replaced was turned off (2026-12-24). The
  [ledger](../.agent/default-off-features.md#activated-moved-on-default-on) says what was measured for each
  feature switched on, and where nothing was.
- **A comparison of each scalar and counting setting on its own**
  ([#334](https://github.com/Archolith/menhir/issues/334)).
- **Old-versus-current ordering and answer quality for Oracle ranking and the intent lens**
  ([#345](https://github.com/Archolith/menhir/issues/345)).
- **The value of each default by itself** ([#1137](https://github.com/Archolith/menhir/issues/1137)).
- **The full LongMemEval-S protocol.** Only a 30-question pilot ran; see [evaluation](evaluation.md).

Every release since then needs a complete green run of the `tests.yml` workflow on the exact tagged commit.
That is not the end-to-end campaign above. See
[cutting a release](runbooks/release.md).
