# SpannerCG vs Menhir: prior-art and code graph comparison

**Date:** 2026-12-24
**Status:** External comparison note. Use for #1487, roadmap triage and benchmark planning.
**Compared project:** [`cloudspannerecosystem/spannercg`](https://github.com/cloudspannerecosystem/spannercg), and its upstream [`colbymchenry/codegraph`](https://github.com/colbymchenry/codegraph)
**Pinned version / state:** SpannerCG `74ada9f2` (2026-12-23, v0.1.19); CodeGraph `decc07ca` (2026-12-24, v1.6.7)
**License:** MIT, both. Cloud Spanner is a paid service and Spanner Omni has its own terms.
**Evidence tier:** `oss_primary_sources`
**Menhir baseline:** commit `9f482ba7`

**What was checked.** SpannerCG's code and docs were read at the pinned revision. CodeGraph was read
only for its version, licence and file list. Neither tool was run, so nothing here measures their
accuracy, speed or size. Menhir was measured on its own repository; the method and full tables are in
the [code graph accuracy record](../../../.agent/reference/menhir-code-graph-accuracy-record.md).
Vendor and third-party figures are labelled.

---

## 1. Executive Verdict

SpannerCG is Google's fork of CodeGraph. It adds a shared Spanner store and an overlay of
compiler-made links (SCIP) to CodeGraph's Tree-sitter indexer. It covers more languages, more kinds of
link and fresher code than Menhir, and one call returns source with its callers.

**Do not adopt either as Menhir's scanner now.** Measured on its own code, Menhir's Python links are
never wrong but miss about a third, and most of that gap closes with ordinary Python rules. A larger
fault is Menhir's own 2,000-file cap, which no outside scanner fixes. Section 6 ranks five
improvements.

## 2. Architecture Summary

- **Indexing.** Tree-sitter runs locally or in CI and makes every node. A resolver then links references
  by import, qualified name, receiver type and, last, by name.
- **SCIP overlay.** `--scip` takes an index from a compiler-based tool such as scip-python or scip-java.
  For each file it covers, SCIP links replace the resolver's. Other files keep the resolver's links
  (`src/extraction/scip-adapter.ts`).
- **Storage.** A team shares one Spanner instance, with one database per repository and a catalog. One
  machine can use Spanner Omni in Docker. The code also keeps a local SQLite index in `.spannercg/`,
  which the README does not document as a way to run it.
- **Agent surface.** One main MCP tool, `spannercg_explore`, returns line-numbered source, call paths and
  a short list of dependents. `spannercg_list_repos` is the only other default tool.

### Side by side

| | SpannerCG | Menhir |
|---|---|---|
| Languages | 34 listed; compiler links for 9 language groups | Python through `ast`; TypeScript, JavaScript, Kotlin, Java, Go, Rust, C and C++ through Tree-sitter |
| Links | 12 kinds, including extends, implements, instantiates, references and overrides | Contains, defines, imports, tests, exposes, depends on and calls, constructor calls included. No inheritance or type links |
| Unknown receiver | Falls back to a matching name and stores a confidence. The answer text does not show it | No link |
| Accuracy | Vendor: "compiler-verified" with SCIP. Third party: 59% of Django references resolved without SCIP, 97% with it | Measured on itself: 64.5% of links found, none wrong (now 97.9%) |
| Freshness | Local: file watcher, 0.3 to 2 seconds after a save. Shared: as of the last CI sync | Rescan every 30 minutes, or on demand |
| Scope limit | Census step, then exclude patterns | 2,000 files, tests dropped first (now 5,000 files, data first, and 20,000 symbols) |
| Answer size | `explore` stops at 13,000 to 24,000 characters by repository size | `blast_radius` had no limit: median 6,153, largest 54,658 on Menhir (now 20 transitive files and a count) |
| Local cost | Node 22.16 or later. Omni needs Docker and about 5 GB of free memory (third party) | Python, and Neo4j or FalkorDB |

## 3. Section-by-Section Comparison (`S1`–`S8`)

`[AHEAD]` means SpannerCG is ahead of Menhir.

| Section | Assessment |
|---|---|
| **S1. Ingest & Retain** | [N/A] Indexes code only. No conversation or episode intake. |
| **S2. Typed State & Consolidation** | [N/A] No evolving state. |
| **S3. Retrieve & Decide** | [BEHIND] Text search plus a random walk over the graph ranks code well, but there is no memory recall or refusal gate. |
| **S4. Govern, Curate & Track Work** | [N/A] No decisions, conflicts or work tracking. |
| **S5. Code Graph & Impact** | [AHEAD] More languages, link kinds and symbol detail, faster updates, bounded answers, and links across repositories. Menhir is ahead on refusing unindexed paths, never guessing a link, and tying memories and TODOs to the files a change reaches. |
| **S6. Interfaces, Auth & Operations** | [BEHIND] Local stdio MCP over Google Cloud IAM. A two-tool default surface is a real strength. Menhir has remote MCP with its own OAuth. |
| **S7. Platform, Storage & Release** | [PARITY] Both need a database service for supported use. SpannerCG ships Terraform and scales a shared index; Menhir runs without a cloud account. |
| **S8. Research & Eval Discipline** | [BEHIND] Google's figures come from internal tests with no published repositories, models or sample sizes. The repository holds a small search evaluation. |

## 4. Benchmarks Audited

- **Vendor claim, unverified.** Google's launch post says "up to 50% fewer tokens and up to 65% fewer
  tool calls", from internal A/B tests. It also says that savings vary by codebase, language and model.
- **Independent, SpannerCG v0.1.19.** Max Nardit ran 72 Claude Code sessions: six tasks, three
  repositories, six runs per arm. Tokens fell on one task (52%) and rose on five (3% to 268%). Cost fell
  on two and rose on four. All bug fixes passed in both arms. In the `--store-source` setup, five of six
  runs gave an answer from code that had since been edited, with no warning.
- **Independent, CodeGraph 0.9.7.** On the Hono repository, 40 runs: tool calls fell 55%, tokens 22.6%,
  cost rose 6.8%. The author calls the sample small.
- **Independent, CodeGraph version not stated.** On Apache Superset, 936 runs across four tools. Easy
  lookups tied on accuracy. On six hard impact questions, search scored 0.71 and CodeGraph 0.93 at under
  a tenth of the cost. The accuracy gap was not statistically significant. Built-in tools were off.
- **What this adds up to.** A graph helps when a question spans many files and text search is slow. It
  can cost more when search finds the code in a few calls. This matches the caution on `gitnexus` and
  `codebase-memory-mcp` in the [landscape matrix](landscape-matrix-2026-11.md).

## 5. Where SpannerCG Is Ahead vs. Behind

### Ahead of Menhir
- Constructor, inheritance, type and general reference links, and the end line of every symbol.
- Compiler-made links per file, with the resolver kept for files the index does not cover.
- A guard that refuses to replace a compiler-verified shared graph with a guessed one unless told to.
- Each SCIP document is hashed, so a new compiler index refreshes the graph when no source changed.
- Every answer has a size limit, and impact lists show four files and a count.
- Local updates within seconds of a save, with a warning on files changed since the last update.

### Behind Menhir
- It guesses. With one method of that name in the repository it links the call at 0.7 confidence, and a
  last step matches on lowercase name alone at 0.5. Its impact answers do not mark these links. It does
  label links it builds for callbacks and similar indirect calls.
- It tells agents not to check its results with grep, although its own limits section says links are best
  effort without SCIP.
- It gives a false all-clear on an unknown path. Its `affected` command prints "No test files affected"
  when the index has no such file. Menhir refuses to answer.
- It holds no memories, decisions or TODOs to show beside the impact.

## 6. What Menhir Should Borrow

Ranked. Evidence is Menhir's own repository at `9f482ba7`. Items 1 and 2 were built in the same change
as this comparison, and items 3 and 4 after it; the accuracy record has the figures before and after.

| # | Improvement | What it fixes | Evidence | Size |
|---|---|---|---|---|
| 1 | **Index every test.** Raise the file cap, rank data files below tests, and warn when a test list comes from a partial index. | `affected_tests` leaves out tests without saying so. | 1,193 of 1,527 test modules are dropped. The list is complete for 6 of 1,057 source files; 720 are short with no warning. | Small |
| 2 | **Limit the `blast_radius` list.** Show the first 20 transitive files and a count, as `affected_tests` does. | Answers too long to read. Item 1 makes them longer. | 225 of 1,057 answers pass 24,000 characters. With both changes the median falls from 6,153 to 3,336. | Small |
| 3 | **Follow the calls Menhir skips.** Constructors, re-exports, `module.function()`, base-class methods and typed receivers. | Callers missing from impact answers. | Found links rose from 64.5% to 97.9% in `src/`, and from 50.3% to 94.7% on code the rules were not written on. | Medium |
| 4 | **Say what was not resolved.** For a changed function, show how often its name is used where no call link says who by. | Silence that reads as "nothing calls this". | All 90 functions outside tests that pyright shows a call to and Menhir shows no caller for are now marked. | Medium |
| 5 | **Accept a SCIP index for other languages.** Optional, per file, with its hash and commit recorded. | Weak links outside Python. | None yet: Menhir's Tree-sitter languages have not been measured. | Large |

Notes on order:

- Item 2 should ship with item 1.
- Item 3 came with the call-link half of #908. Scans never removed stale call links, so more links would
  have meant more stale ones. It also settles #1353.
- For Python, SCIP would add little after item 3. scip-python is built on pyright, the reference used
  here, and the rules already reach 97.9% of what pyright finds in Menhir.
- Before item 5, #445 should measure a TypeScript and a Java or Go repository. A comment on #1487
  suggests a good test: two Rust feature builds at one commit, where the links must follow the index.

### Leave

- **Spanner as a store.** It adds a paid service or Docker and solves sharing, which Menhir's server
  already does.
- **Linking by name alone.** At Menhir's `obj.method()` calls, linking to the only symbol with that name
  would be right 1,185 times and wrong 2,623.
- **Storing source for answers.** It is what made the independent test return old code, and it widens
  what Menhir holds.
- **Telling agents not to verify.** Menhir's advice to check stale or partial results is safer.
- **A single explore tool, for now.** The token evidence is mixed, so test it with an agent A/B first.

### Adoption

| Option | View |
|---|---|
| Replace the scanner with SpannerCG | No. It is young, tied to Spanner and trails its upstream, and its local mode is not documented. |
| Replace the scanner with CodeGraph | Not now. It adds a Node runtime and a second index to keep in step, for a Python gap that Menhir can close itself. |
| Use CodeGraph for non-Python languages | Revisit after #445 measures them. Prefer it to SpannerCG, since that is where the parsers are developed. |
| Take ideas and tests from both | Yes. MIT allows it with the notices kept. The SCIP adapter's per-file rule is the best single design to copy. |

## 7. Novelty Claims Menhir Cannot Make

- Impact analysis over a shared, remote code graph through MCP. SpannerCG does this across repositories.
- Coverage-aware impact without a qualifier. Menhir does refuse paths it never indexed. But a partial
  index gave a short test list with no warning, so the claim holds only from improvement 1 on.

What stands is the combination: impact answers that carry the memories, decisions and TODOs tied to the
affected files, on a graph that does not guess.

## 8. Primary Sources

- https://github.com/cloudspannerecosystem/spannercg
- https://github.com/colbymchenry/codegraph
- https://github.com/scip-code/scip
- https://cloud.google.com/blog/products/databases/cut-ai-coding-agent-token-costs-with-code-graphs-on-spanner (2026-12-19)

Independent tests:

- https://max.nardit.com/articles/spannercg-code-graph-claude-code-token-test (2026-12-21)
- https://dev.to/harrisonsec/i-tested-codegraph-on-hono-the-tool-call-savings-reproduce-the-cost-savings-dont-389p
- https://dev.to/neko1313_4/how-much-does-context-cost-an-ai-coding-agent-grep-vs-graph-vs-lsp-measured-across-936-runs-33m8
