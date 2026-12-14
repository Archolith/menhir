---
artifact_schema: 1
artifact_uuid: 592f642b-c71d-417d-84c8-5538208bdf0b
artifact_type: plan
artifact_status: PROPOSED
---

# Permanent section audits and defect correction in Menhir

Primary S5.2 · supporting S7.4, S4.3 · pilots S8.1, S1.3, S3.5 · 2026-12-11

## Why

An agent should be able to take “audit S1.3.5 for recovery” and find the code, the
questions to answer, the last evidence, and exactly what has changed since. A maintainer
should be able to ask which bugs recur after a file is split. The unit of review is a
responsibility that survives file moves.

At `e1c3cfea`, [work sections](../work-sections.md) defines eight sections and 27
subsections. A preliminary path expansion of its source anchors matched 258 of 638
Python files under `src/menhir` excluding package initializers. The anchors are examples.
The first inventory must count all 661 tracked Python files at that revision, including
23 initializers. Recalculate at the actual base. Neither count measures audit coverage.

## Scope and execution instructions for Luna (Max)

Start with **P0 and P1 only** for the first implementation PR. Subsequent PRs build on
accepted predecessors. If assigned one audit, jump to the review protocol after preflight.
If asked to continue, read the last handoff, verify the merged SHA and start the first
incomplete step. Treat proposed filenames, commands and IDs below as work to implement.

1. Read [the router](../README.md), [testing policy](../workflows/run_and_test.md),
   [artifact rules](../workflows/artifact_authoring.md), [maintenance](../maintenance.md)
   and the relevant subsection. Follow AGENTS.md, including project confirmation,
   structural queries, per-file blast radius and affected tests. Verify against Git when
   the index is stale. Read the matching usability guide before changing agent instructions.
2. Check `git rev-parse --show-toplevel`, `git status -sb`, `git worktree list`,
   `git remote -v` and `git rev-parse HEAD`. Fetch origin/main. Use a clean dedicated
   branch from current main or the explicitly assigned base. Record its full SHA.
   Do not switch, stash, rebase or edit another worker's tree.
3. In scope are offline repository tooling, versioned review evidence, issue conventions,
   CI validation, three pilot reviews and a staged rollout. Keep production code, model
   calls, graph writes, automated issue creation and source reorganizations out of tooling PRs.
   Fix verified defects separately. No new MCP tools, database, deployment or Atlas edits.
4. At each stop leave a handoff with phase, base and head, changed paths, commands and
   outcomes, CI status, outstanding risks, unresolved ownership, overlapping branch work
   and the next exact command. Use the PR description or the existing handoff workflow.
   Do not rewrite this plan on each run.

## Proposed design

Keep the existing S numbers and Atlas names. Add stable review units such as S1.3.5
under a subsection. One file has one accountable unit. Other units can watch the file
or name a symbol they consume. A file owner routes triage. It does not claim exclusive
responsibility for every behavior in a shared module.

Use Python 3.12 standard library, JSON data and Markdown instructions. JSON permits a
dependency-free CI job. Reject duplicate keys, unexpected fields and unknown schema
versions. Keep human guidance in [work sections](../work-sections.md), which owns the
parent IDs. Never maintain a second handwritten file list in that document.

| Proposed path | Responsibility |
|---|---|
| `.agent/audit/README.md` | How to pick a unit, review it, file findings and update ownership after a split |
| `.agent/audit/taxonomy.json` | A codes, reachability values and E paths with participating unit IDs |
| `.agent/audit/units/S1.3.5.json` | One current responsibility, owners, dependencies, tests and invariants |
| `.agent/audit/baseline.json` | Temporary sorted list of unassigned paths, each with a reason |
| `.agent/audit/history.json` | Retired unit IDs, last parent, reason and zero or more successor IDs |
| `.agent/audit/records/<review-uuid>.json` | Immutable facts from a review, including evidence fingerprints and findings |
| `.agent/reviews/` | Human review using the existing artifact workflow, linked by UUID across archive moves |
| `scripts/section_audit/` | Small modules for Git inventory, validation, scope, evidence, reporting and CLI |
| `tests/section_audit/` | Synthetic Git repositories, contract tests and current registry checks |

### Registry contract

Example target after the pilot is mapped. Resolve methods and supporting files on
the implementation branch. Never add a path from an unmerged branch just to satisfy a check.

```json
{
  "schema": 1,
  "id": "S1.3.5",
  "title": "Derived memory reconstruction",
  "responsibility": "Repair shared claims after a source is erased.",
  "risk": "high",
  "owns": ["src/menhir/services/derived_rederive.py"],
  "watches": ["src/menhir/services/erasure_coordinator.py"],
  "entry_points": ["src/menhir/services/derived_rederive.py"],
  "tests": ["tests/test_derived_rederive_unit.py"],
  "invariants": [
    {"id": "I1", "text": "Removed evidence cannot support reconstructed text."},
    {"id": "I2", "text": "A stale repair cannot overwrite a newer result."}
  ],
  "audits": ["A01", "A05", "A06", "A07", "A14"],
  "related": [],
  "exclusions": []
}
```

- Use exact, case-sensitive repository paths with forward slashes. No absolute paths,
  traversal, symlinks, broad globs or directory catchalls. Validate entry points as
  owned or watched paths with an optional `#Class.method` or `#function` suffix.
  Resolve static symbols by AST without importing Menhir. For dynamic dispatch name
  the registration file and explain the runtime check in the review.
- Require a valid parent, unique ID and filename match, nonempty ownership and invariants,
  risk in high/medium/low and resolvable tests. An empty test list requires a reason
  and an A11 gap. Each omitted audit gets a rationale in exclusions, e.g.
  `{"audit":"A04","reason":"Pure function with no shared state"}`. No silent N/A.
- Related units support navigation. Watch specific contract files for invalidation.
  Avoid making every S7 change invalidate every review. Use whole-file fingerprints in
  v1 even for symbol references. False staleness is safer than false currency.
- Aim for a single reviewable behavior, usually 5–15 files or 1,000–4,000 lines.
  These are sizing hints. Put oversized units on the report with a proposed cut.
  Avoid manufacturing extra units to meet a quota.

## Work breakdown and acceptance gates

### P0 · Survey the target before writing code

Read [the script inventory](../scripts-index.md), `scripts/quality_ratchet.py`,
`.forgejo/workflows/tests.yml`, `tests/test_forgejo_workflows.py`, and the
[previous dark-code review](../archive/reviews/menhir-frontier-dark-code-audit.md).
Look for a newer equivalent on main. Reuse its contracts if present.

Run `git ls-files -z -- src/menhir` and filter tracked regular Python files. Inventory
also reports package initializers, scripts, non-Python runtime resources, tests and
workflow files as separate counts. Only the source Python set gates ownership in v1.
Never report that as repository-wide coverage. Capture path counts, biggest modules,
unmatched section anchors and overlapping candidates. Check whether the active
godfile branch has landed. Record the precise SHA and the paths affected.

**Exit** — the PR description explains the denominator, exclusions, competing owners
and split status. No assignment can be inferred solely from a filename or an import.

### P1 · Build the smallest usable registry and inventory

1. Create `__init__.py`, `__main__.py`, `inventory.py` and `registry.py` in the
   proposed script package. Use `python -m scripts.section_audit` from repository root.
   Provide `inventory --format json`, `validate` and `scope S1.3.5`. Support a global
   `--ref <commit>` for pinned reads via Git tree and blob commands. Default local
   validation reads tracked working files and reports untracked source candidates
   separately. Stage new files explicitly before the final check. Do not execute imports.
2. Read subsection headings from work-sections.md. Fail on duplicate or unparseable
   IDs and test the expected parent set. Define taxonomy and history. Seed S1.3.5,
   S8.1.1 (verifier sync) and S3.5.1 (current scalar authority) after tracing each.
   Keep shared runtime and scheduler files as watches until ownership is established.
3. Every tracked source path must occur exactly once in owners or baseline. Seed the
   baseline once from the audited base inventory minus owned files. Require an explicit
   command to emit proposed changes to stdout. Never rewrite the baseline on validate.
4. Print sorted diagnostics with filename, ID, offending value and suggested action.
   Exit 0 for valid, 1 for contract violations and 2 for invalid command or unavailable
   Git evidence. JSON output must be deterministic across runs and platforms.
5. Add `test_inventory.py` and `test_registry.py`. Use temporary repositories to cover
   spaces, case mismatch, Windows separators, duplicate keys/owners, missing tests,
   invalid symbols, symlinks, parent drift, new and deleted files, staged renames,
   empty initializers, dirty files vs pinned reads and a stale baseline entry.

**Exit** — tests pass, all three scopes show callers to inspect, supporting tests and
invariants, and owned plus unassigned equals the pinned inventory with zero overlap.
Review the baseline diff manually. Update the scripts index and route from the agent
README. Stop here for the first PR. Do not enable a blocking workflow in P1.

### P2 · Record reviews and detect stale evidence

Add `evidence.py`, `report.py`, `test_evidence.py` and `test_report.py`. Implement
`snapshot S1.3.5 --audit A05 --format json`, `report --format markdown` and
`impact --base <sha> --head <sha>`. Print snapshots for human completion. A tool
must never certify a review simply because it discovered the files.

Each record carries schema, review UUID, reviewer, UTC date, repository, full reviewed
commit, unit or E path, one or more A codes, method version, prior review UUID if any,
scope and exclusion notes, and per-audit verdicts. Include evidence paths with Git blob
IDs, unit definition digest, relevant taxonomy digest, observed callers, configurations,
contracts checked, test commands and results, unknowns and findings. Keep narrative
and reproduction details in the linked review. Never store credentials, user data or
unscrubbed model output. Support historical records after paths disappear.

- Snapshot the clean reviewed commit before adding the review itself. Fingerprint owned,
  watched, test and extra evidence files, plus relevant definitions and method version.
  Use raw Git blob IDs and SHA-256 over canonical sorted JSON for definitions. Exclude
  generated reports, review files and changelogs to avoid self-invalidation.
- Derive coverage per unit **and audit type**. Never reviewed, partial, current, stale,
  unknown and justified N/A are distinct. A partial rerun cannot clear unrelated cells.
  Track confirmed unresolved findings independently, including on stale reviews.
  If two records compete, require an explicit superseding link. Never choose by clock.
- Recompute against the target tree. Changed dependency, test, method, ownership,
  missing file or moved symbol makes affected evidence stale. Missing historical
  proof, ambiguous lineage or shallow history yields unknown with a reason.
  An unrelated documentation edit must leave coverage unchanged.
- Impact compares both trees and the union of old and new ownership and watches.
  Include deleted paths, split destinations, added callers and changed registration
  points. Use the structure index for suggestions where available. Flag unclassified
  dynamic callers for inspection. Never claim complete reachability from imports alone.
- Print issues by unit and audit, last verified commit, reasons for staleness and
  unassigned counts. Generate on demand or as a CI artifact to avoid merge churn.
  Offline reports must label issue state as last observed. Append resolution evidence
  referencing the earlier finding ID rather than editing prior reviews.

**Exit** — a synthetic three-commit history proves a watched change invalidates only
the right cells, a pure rename is visible, and partial re-review leaves the rest stale.
Test archived review lookup by UUID, stale plus open, competing reviews, a missing
base, historical deletion, a new caller and byte-identical repeated report output.

### P3 · Run the pilots before expanding the map

Do these in order. Produce one review per pilot and separate fixes. Record methods
actually reached and evidence needed to resolve gaps. An unrun live test stays unrun.

| Unit and audits | Start here and follow callers | Required counterexample |
|---|---|---|
| S8.1.1 · A01, A09, A11 | Trace `verifier_sync_enabled` from settings through `core/runtime.py`, `services/maintenance_scheduler.py`, `scheduler_tasks.py` and `verifier_sync.py`. Start with `tests/test_verifier_sync.py`. | Check disabled, enabled with a backend and enabled without one. Establish whether scheduled results have a consumer. A disabled default alone cannot prove dead code. |
| S1.3.5 · A01, A05, A06, A07, A14 | Follow `erasure_coordinator.py`, `erasure_veto.py`, `derived_rederive.py` and actual backend reads. Start with `tests/test_derived_rederive_unit.py` and `tests/test_erasure_veto.py`. | Remove one of two sources, interrupt repair, simulate absent provider and race a newer write. Check hidden stale text, no unsupported claim and survival of independent evidence. Distinguish mocked behavior from backend verification. |
| S3.5.1 · A02, A03, A11, A14 | Trace `domain/scalar_view_authority.py` through `services/recall_pipeline.py`. Start with `tests/test_scalar_view_authority.py` and `tests/test_scalar_history_service.py`. | Compare current, historical, ambiguous and future-dated questions on the same evidence. Check stale suppression, conflicting anchors and wrong subject or namespace. |

**Exit** — every pilot yields at least one reproducible evidence chain from entry
point to observable effect, or a precise blocked verdict. Review whether the registry
let a fresh reviewer find the correct code. Adjust the method before scaling.

### P4 · Add Forgejo checks and triage conventions

Extend `.forgejo/workflows/tests.yml` and its contract tests. Run the offline
`validate` and `impact` commands against immutable event base/head SHAs. Confirm actual
Forgejo event payloads and checkout behavior before writing expressions. Fetch enough
history for a real comparison. Handle push, PR, schedule and initial commit separately.
Do not treat a synthetic merge commit as the reviewed head. No secrets or write tokens.
Use the existing CI environment and keep this independent of Neo4j and model providers.

1. Start reporting only. Exercise an unchanged tree, new unmapped file, removed file,
   valid split and deliberately bad mapping. Verify the report on a real PR.
2. After agreement on the pilot, gate malformed registries, duplicate owners, missing
   paths, invalid references and **new** unassigned files. Compare baseline path sets,
   not just sizes. An equal-count swap must fail. Missing comparison evidence blocks
   a gating run with recovery instructions. Stale reviews remain advisory.
3. For an existing unassigned path being split, assign the new files in the same PR
   once enforcement is active. If a refactor is already underway, land a mapping
   companion on its agreed integration branch before enabling the gate. Never make
   concurrent refactors depend on a future unmerged tool.
4. Agree labels with the maintainer before changing Forgejo. Use the subsection
   label (e.g. `section/S1.3`), audit label (e.g. `audit/recovery`) and one existing
   priority. Keep exact unit IDs and related units in the body. A Markdown template
   in the audit guide works before labels exist. No mass relabeling.

Decisions (2026-12-14, after step 1 ran on PR #1258): step 2 gating is enabled only
after P5 maps the existing files, with the step 1 cases (new unmapped file, removed
file, split, bad mapping) exercised on a real PR first; until then the job stays
report-only. Step 4: no labels; findings use the issue template in the audit guide.
Issues live on GitHub, not Forgejo.

**Exit** — a fixture demonstrates the gate rejects a new gap even if another gap closes.
Workflow tests cover shallow history and read-only execution. Confirm checks on the
reviewed SHA. Revert only the new enforcement step to advisory if it blocks valid PRs.

### P5 · Complete ownership and schedule subsequent audits

Map one subsection per bounded PR or group closely related small ones. Start with the
pilot parents, then high-risk boundaries, then remaining unassigned files. For each
path inspect public behavior, registration, callers, storage effects and direct tests.
Reduce the baseline by the exact assigned paths. Do not hide residue under S7 or S8.
Use these candidate cuts to start investigation. Existing parent definitions prevail.

Ownership decision order (amended 2026-12-14 after the P3 pilots; see the archolith
plan `menhir-section-map-revision-2026-12-14.md`):

1. A file goes to the unit whose responsibility its code implements, including
   backend modules: a `falkor_backend/` or `neo4j_backend/` module whose queries
   serve one responsibility is owned by that unit, and the other backend's
   counterpart is owned or watched by the same unit.
2. Only the storage seam (driver, schema, composition facades, dialect, factories,
   backend `__init__` facades) and modules that genuinely mix responsibilities go
   to S7.1; every consuming unit watches them. Splitting a mixed module is a
   separate refactor decision, never a P5 side effect.
3. Each mapping PR states, per backend module, its owner and which rule applied.
4. Every unit assigns or excludes (with a reason) the cross-cutting codes X01
   erasure fence, X02 namespace isolation and X03 effective time.
5. An MCP tool module is owned by the unit of the operation it exposes; S6.1 owns
   registration, profiles, contracts, resources and transports, and watches tool
   modules.
6. A parent's Scope text in work-sections.md prevails over rule 1; its Code anchors are starting points only and never assign ownership.

| Section | Candidate responsibilities under its existing subsections |
|---|---|
| S1 | 1.1 intake, document parsing, scrubbing, evidence capture · 1.2 admission, leases, extraction, identity · 1.3 decay, retention, erasure coordination, fencing, reconstruction, compensation |
| S2 | 2.1 perception, grounding · 2.2 assertions, folding, counting, rebuild, repair · 2.3 time anchoring, experience counters |
| S3 | 3.1 candidate sources and hydration · 3.2 scoring and reranking · 3.3 oracle execution and combination · 3.4 assertion checks · 3.5 authority, history, packing, timelines |
| S4 | 4.1 trust, promotion, provenance · 4.2 detection, review, resolution · 4.3 artifact identity, reconciliation, work tracking |
| S5 | 5.1 scanning, watching · 5.2 queries, impact, test selection · 5.3 anchors, freshness and drift |
| S6 | 6.1 runtime, MCP registration, REST routing · 6.2 identity, credentials, namespace isolation · 6.3 CLI, scheduler, recovery, operators |
| S7 | 7.1 backend selection, schema, vectors, parity · 7.2 model adapters, embedding, replay · 7.3 telemetry, configuration · 7.4 build, CI, release |
| S8 | 8.1 optional and unwired features · 8.2 research references · 8.3 retirement evidence. Record documentation-only areas explicitly without inventing source owners. |

**Exit** — zero unassigned in-scope files, every subsection accounted for, all E paths
mapped, and a generated queue ordered by open P1 impact, high-risk unknowns, changed
boundaries, then age. Show ownership and completed reviews separately. A later plan
can expand the denominator to scripts, frontends and deployment files.

## Coordinating with the godfile reduction branch

The branch `refactor/god-files` at `88900c10` is a worked example, never a required
base. Its `memory_queries.py` still composes and re-exports the repository. Query
implementations moved to topic modules including `memory_queries_rederive.py`.
The erasure registry and tests also changed. File existence cannot detect that move.

1. Compare the actual base and tip with `git diff --name-status -M -C <base>...<tip>`.
   Follow with `git diff --stat` and inspect definitions, re-exports, registrations
   and callers. Rename detection alone misses one-to-many splits.
2. Before merge, keep main's real paths. Record proposed destinations in the handoff.
   Continue unaffected work. Do not copy split files, edit the refactor branch or force
   a refactor to preserve old names for the audit tool.
3. After merge, refresh the implementation branch from main. Re-run inventory, compare
   old and new methods, assign each new module by responsibility and keep the facade
   owned for its composition contract. Watch both facade and concrete method owner
   where the review traverses both. Check the erasure registry and tombstone tests
   against the new owners. Remove obsolete paths from live definitions only.
4. A moved responsibility keeps its ID. A genuine unit split retires its old ID and
   lists all new IDs in history. Merges retain every predecessor. Reject cycles and ID
   reuse. Preserve historical records and issue IDs. Never inherit a passing verdict.
5. Test a synthetic facade that keeps the same public API while a method moves to
   a mixin. Assert both owners appear in impact, stale tests are reported and the old
   audit cannot go green until callers, registration and behavior are rechecked.
   If main advances during the audit, compare again immediately before publishing.

## Review protocol and defect correction

### What to ask

| Code | Evidence sought |
|---|---|
| A01 Reachability | Supported entry point, registration, configuration and observable consumer |
| A02 Correctness | Contract, normal case, boundary and counterexample |
| A03 Invariants | Forbidden state and the transition that should prevent it |
| A04 Concurrency | Competing operations, ordering, stale writes and idempotency |
| A05 Recovery | Interruption between durable steps, restart, retry and terminal state |
| A06 Integrity | Missing, duplicated, corrupted or misattributed records |
| A07 Privacy | Subject, namespace, erasure and disclosure boundaries |
| A08 Contracts | Adapter, backend and interface agreement on results and failures |
| A09 Wiring | Setting to constructed object to observable change |
| A10 Cost | Bounded work, repeated calls, latency, tokens or storage against a baseline |
| A11 Tests | A plausible defect the existing assertions would catch or miss |
| A12 Maintainability | Duplicated policy, unclear ownership or coupled changes with a concrete cost |
| A13 Documentation | Documented default or promise compared with current behavior |
| A14 Memory quality | Does the evidence support this subject, time, scope, value and confidence? |
| A15 Observability | Can an operator distinguish failure from legitimate absence without sensitive logs? |

For A01, classify each examined symbol or capability as LIVE, OPT_IN, CONDITIONAL,
SHADOW, TEST_ONLY, BENCH_ONLY, UNWIRED, INERT, SUPERSEDED, ORPHANED, RETIRED or UNKNOWN.
Document the distinction in the guide. UNWIRED requires evidence of intended integration.
INERT requires a reachable control without its promised effect. ORPHANED requires a
search of supported consumers including external public contracts. Check package exports,
dynamic imports, decorators, CLI entry points, router mounting, MCP registration,
scheduler jobs, settings, tests and benchmarks. A grep miss or stale index yields
UNKNOWN. Never delete a symbol based on this classification alone.

### End-to-end reviews

Register E paths incrementally as ordered unit IDs with a starting event, expected
outcome and failure injection. Until mapped, display them as pending. Keep a separate
coverage table. Independent unit passes cannot certify the whole path.

| ID | Trace | Challenge |
|---|---|---|
| E01 | Input → evidence → extraction → persistence | Duplicate delivery |
| E02 | Assertion → fold → recall | Out-of-order correction |
| E03 | Erasure → suppression → repair → recall | Interrupted purge with a surviving source |
| E04 | Identity → merge → unmerge → next merge attempt | Same pair proposed again |
| E05 | Setting → construction → execution | Toggle a documented option |
| E06 | MCP → authorization → namespace → storage → response | Same identifier in two silos |
| E07 | Worker → lease loss → retry → commit | Original worker finishes late |
| E08 | Source edit → index → impact → test selection | Deleted or renamed source |
| E09 | Backend selection → graph operation → observable result | Same failure on both supported engines |
| E10 | Contradiction → resolution → subsequent context | Reappearance of rejected evidence |

### One review assignment

1. Pin SHA, unit, A codes and optional E path. Generate scope. Inspect the last record,
   open defects, accepted exceptions and rejected findings. Recheck their assumptions.
2. Trace each invariant from input through decisions and durable effects to a consumer.
   Record `path#symbol`, branch conditions, observed vs expected behavior and tests.
   Follow a boundary far enough to establish its effect. Queue unrelated discoveries
   for their owner instead of silently expanding the assignment.
3. Reproduce with the smallest offline fixture. For a blocked live dependency record
   what evidence is missing. Classify each observation as confirmed, suspected,
   rejected with reason, intentional limitation or unresolved. A suspected issue is
   never a verified bug. Keep sensitive examples synthetic.
4. Deduplicate by violated invariant, responsible symbol and trigger, including retired
   IDs. For each confirmed defect prepare one issue with a stable finding ID
   `<review-uuid>/F01`, primary and related units, A codes, E path, reviewed SHA,
   trigger, observed and expected outcome, impact, evidence and one acceptance check.
   Use the [current priority rules](../README.md#issue-priority). File only when
   authorized. Otherwise retain the issue draft with the review.
5. For an assigned correction, recheck on current main, write a failing regression
   that fails for the right reason, make the minimum fix and rerun it with neighbors.
   For a pure documentation error use a direct contract check. Link issue, fix SHA,
   check result and revalidation evidence. A merged patch alone never closes a review.
6. Re-run impact and the affected audit at the merged SHA. Preserve still-open findings.
   Record the next review trigger and any test lanes skipped.

## Alternatives considered, risks and invariants

Directory-only ownership misses cross-cutting behavior. A graph-only registry depends
on index freshness and availability. A manual spreadsheet loses the connection to the
reviewed commit. Versioned data plus optional structural evidence keeps reviews usable
offline. The cost is maintaining exact paths, especially during splits. Start advisory
and measure stale reports before investing in narrower symbol fingerprints.

Never trade a real privacy or correctness check for a green dashboard. Audit records
are repository-specific. No code under review is imported to inspect it. No audit
changes memory, runtime defaults or production data. If a phase must be reversed,
revert its tooling or CI change independently and retain review history and IDs.

## Validation and docs to update

Once implemented, run from repository root using the project environment. Scope tests
to completed phases. Substitute actual changed paths for the lint example.

```text
python -m scripts.section_audit inventory --format json
python -m scripts.section_audit validate
python -m scripts.section_audit scope S1.3.5
python -m scripts.section_audit snapshot S1.3.5 --audit A05 --format json
python -m scripts.section_audit report --format markdown
python -m scripts.section_audit impact --base origin/main --head HEAD
python -m pytest -q tests/section_audit/
python -m pytest -q tests/test_forgejo_workflows.py
ruff check --select F811,F821,ASYNC scripts/section_audit/ tests/section_audit/
menhir artifacts validate . --repository menhir
git diff --check
```

Run workflow tests when changing CI. For each pilot select its named tests plus
caller-specific neighbors per the testing policy. No routine full local suite. Live
graph or model tests require explicit opt-in. Report failed, blocked and unrun commands
separately. Required CI on the exact SHA owns full verification. Do not promote a
build on the strength of a review report.

Update the agent router, work sections, scripts index, testing workflow, audit guide,
appropriate artifact indexes and changelog when their contracts change. Keep one
source for each rule. Close this plan through the artifact workflow only after P5
evidence is linked, or record remaining work and a deliberate lifecycle decision.
