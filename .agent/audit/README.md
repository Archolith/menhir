# Menhir Audit Kit

Reusable audit prompts, the mechanical probe they all run, and the module
partition they address. Everything here is read-only tooling: audits never
modify source.

## Contents

| File | What it is |
|---|---|
| [BLOCKERS.md](BLOCKERS.md) | Open section audit checks and the evidence needed to clear each one. |
| `PROBE.md` | Location and usage of the canonical mechanical probe (`projects/ctharvey/cth.auditprobe`) and its synthetic test suite. |
| `PROBE-PROTOCOL.md` | The rule binding report sections to probe checks. |
| `MODULE-MAP.md` | The 11-module partition, exhaustive and disjoint. |
| `taxonomy.json`, `units/`, `baseline.json`, `history.json` | Permanent section-audit registry (S-units): audit codes, owned/watched paths, the unassigned baseline and retired IDs. See "Permanent section audits" below. |
| `AUDIT-FIT.md` | Which workspace audit types fit Menhir, and where they do not. |
| `TEST-INSTRUMENT-TRAPS.md` | Tests that passed while asserting nothing (T-series), working-tree hazards, and standing method rules. Read before writing a guard test. |
| `prompts/compound-audit.md` | All eight audit types in one pass. |
| `prompts/single-type-audit.md` | One audit type, maximum depth. |
| `prompts/verify-and-plan.md` | Confirm or refute a reported finding, then plan the fix. |

## Which prompt to use

**`compound-audit.md`** — a module with little or no coverage. Eight audit types
in one run. Validated on M2: it independently rediscovered all three security
findings that had been deliberately withheld from the brief, with coverage
reconciled exactly. Breadth without measurable dilution.

**`single-type-audit.md`** — one audit type where a compound pass returned empty
or thin, or where a module is high-stakes enough to want depth. Spot-checking a
compound pass's empty lane is cheap and has surfaced real findings.

**`verify-and-plan.md`** — a finding already exists and needs independent
confirmation plus a remediation plan. This is where severity gets corrected in
both directions; two findings in this project were re-graded by such a pass.

## Non-negotiables, learned the hard way

These are in every prompt because omitting each one produced a real failure:

1. **Run the probe; quote its output verbatim.** Do not summarise its numbers.
   A lane whose narrative said 5,566 lines while its own probe printed 5,565 had
   "reconciled" against itself.

2. **Label anything the probe did not measure `NOT MECHANICALLY VERIFIED`.** A
   lane declared "clean layering" in the one section its probe never checked.
   There were 11 violations.

3. **A comment is not evidence of the invariant it asserts.** Nine confirmed
   findings in this codebase are comments describing controls the code does not
   implement, including a docstring claiming "fail-closed" over a function that
   fails open on contradiction.

4. **A disproof needs the same evidence as a finding.** Two "disproofs" were
   later shown wrong by execution. If you disprove a candidate, paste the run
   that disproved it.

5. **Read every file in scope.** Scope is already narrowed by module; there is
   no depth-versus-breadth tradeoff to make. An unread file is marked NOT READ
   and caps confidence. A lane once claimed 73 files while skipping a 2,579-line
   subdirectory that later yielded 31 findings.

6. **Execute rather than reason wherever it is cheap.** Every Critical found in
   this project came with an executed reproduction. Every incorrect claim came
   from reasoning about behavior instead of running it.

## Confidence rubric

Scores were meaningless until anchored. One pass self-reported 100/100 while its
report contradicted its own probe. Anchor to what was verifiable:

Start at 50.

| Adjustment | Condition |
|---|---|
| +15 | every file in scope read, count reconciled against probe output |
| +15 | every load-bearing finding backed by executed output |
| +10 | dynamic behavior observed (tests run, service exercised) |
| +5 | findings cross-checked against existing tests for coverage gaps |
| -20 | any scope unread (never score above 70 with an unread file) |
| -15 | no runtime verification possible in this environment |
| -10 | any number in the report not traceable to probe output |
| -10 | any load-bearing claim resting on a comment rather than code |

**Ceiling 90.** A static read of a live system cannot exceed it. Above 90 is
reserved for a pass that ran the service and reproduced findings against it.

## Running an audit

```
# 0. install cth.auditprobe once in your environment (see PROBE.md)
pip install -e ../../ctharvey/cth.auditprobe

# 1. mechanical pass from the Menhir checkout (--type accepts correctness, security, or architecture)
auditprobe src/menhir/<module> --type correctness

# 2. give a lane the prompt, with probe output attached
```

Reports land in the workspace `.agent/reviews/` as
`menhir-<module>-<audit-type>-results.md`.

## Verification pass

Lane output is candidate, not fact. Independently re-derive every load-bearing
finding against current source before it lands anywhere durable. In this
project's audit that pass corrected something in nearly every lane — including
four of the orchestrator's own errors, twice in the direction of *lowering* a
severity it had over-graded.

## After remediation

Re-run the probe and diff. A duplicate-definition group that disappears is a fix
landing; one that appears is a fix introducing another. Note that a clean re-run
proves absence of regression, not correctness of the fix: a substring-matching
fix in this project passed 10 of 10 test rows while still admitting
`"Alice claimed the deploy failed"` as a user assertion.

## Permanent section audits (Sx.y.z units)

The Audit Kit above is the reusable *method* (prompts and probes). The registry
below is the permanent *map*: which responsibility is accountable for which
files, what was last reviewed, and what has changed since. The unit of review
is a responsibility that survives file moves, addressed by stable IDs such as
`S1.9.5` under the parent subsections owned by
[`../work-sections.md`](../work-sections.md). Execution authority, phases and
the review protocol are in
[`../plans/menhir-section-audits-2026-12-11.md`](../plans/menhir-section-audits-2026-12-11.md);
this section is the operating contract for the registry that P0/P1 built.

| Path | Responsibility |
|---|---|
| `taxonomy.json` | A01–A15 and X01–X03 audit codes, reachability values, and E01–E10 end-to-end paths (participating units are mapped incrementally; empty means pending, never covered) |
| `units/Sx.y.z.json` | One review unit: responsibility, risk, parent, `owns`/`watches`/`entry_points`, tests, invariants, assigned audits and exclusions |
| `baseline.json` | Temporary sorted list of tracked source paths not yet assigned to a unit, each with a reason. Seeded once from the audited base in `base_ref`; never rewritten by `validate` |
| `history.json` | Retired unit IDs with last parent, reason and successors. IDs are never reused |
| `records/<review-uuid>.json` | Immutable evidence record for one review (P2): verdicts, evidence blob IDs, digests and findings. Records are appended, never edited; re-reviews supersede them explicitly |
| `../reviews/` | Human review over the existing artifact workflow, linked by UUID from the record's `linked_review_path` |
| `scripts/section_audit/` | Offline tooling: Git inventory, registry validation, scope lookup and baseline proposals |
| `tests/section_audit/` | Synthetic-Git-repository contract tests plus current-registry checks |

### Commands

Run from the repository root with the project environment. Stage new registry
or source files explicitly first: a local run reads the Git index/working
files, and untracked candidates are reported separately, never counted.

```text
python -m scripts.section_audit inventory --format json
python -m scripts.section_audit validate
python -m scripts.section_audit scope S1.9.5
python -m scripts.section_audit --ref <commit> validate
python -m scripts.section_audit baseline-proposal --format json
python -m scripts.section_audit unwired S1.9.5
python -m scripts.section_audit snapshot S1.9.5 --audit A05 --format json
python -m scripts.section_audit report --format markdown
python -m scripts.section_audit report --section S3 --unit S1.9.5 --format json
python -m scripts.section_audit impact --base <sha> --head <sha>
python -m scripts.section_audit --ref HEAD blast-radius src/menhir/infrastructure/telemetry/async_writer.py
python -m scripts.section_audit ci-report --event-name pull_request --event-path <event.json> [--summary <file>]
python -m pytest -q tests/section_audit/
python -m pytest -q -m section_audit_live tests/section_audit/  # live-tree checks; deselected in CI until P4
```

With this checkout installed, use `blast-radius` before editing one tracked file.
Pin the revision with `--ref`. The JSON lists distinct units and combines their
ownership, watch, test and unsuperseded evidence links. The traversal returns up
to 100 examples and reports omissions. A complete result covers declared links
only. Run `report` to check freshness and `impact` to compare two commits.
No review state changes. A missing path is unavailable and exits with code 2.

Other registries can implement `menhir.domain.impact.ImpactAdapter` or build a
`SnapshotAdapter` from stable keys and `Reference(caller, dependency, relation)`
records. Supply the revision, isolated keys and evidence gaps. Complete coverage
requires explicit opt-in. Include intermediary nodes even if they have no source
anchor (`mapped=False`). A changing provider must reject a changed revision in
`unchanged()`. The caller supplies the adapter directly. No repository plugins
are loaded by the server.

`report` takes `--section Sx` and `--unit Sx.y.z`, both repeatable and combined as a
union (`--section S1` matches S1.x.y, not S10). An id that matches no registered unit
exits 2. A targeted report evaluates only the selected units: their cells, findings,
records and unwired code. Registry and record validation and the caller scan still
cover everything, so a malformed record of another unit still blocks it and a new
caller outside the selection still makes a selected unit stale. End-to-end paths are
not evaluated, and the JSON carries a top-level `scope` list. Use it for working
checks; the full report is still run before merging.

`ci-report` is the report-only CI entry point (P4 step 1). It reads the event
payload (pull_request base/head SHAs, never the merge commit; merge_group
`base_sha`/`head_sha`; push `before`/`after`), runs `validate` and the coverage
counts at the head ref and `impact` base..head when the base commit exists,
and prints one markdown section (also appended to `--summary`). It always
exits 0; errors become notices. The `section-audit` job in
`.github/workflows/tests.yml` (and its Forgejo copy) runs it with
`fetch-depth: 0` and no secrets, and no job may `needs` it.

`--ref` and `--root` are global options and precede the subcommand. Exit
codes: `0` valid, `1` registry contract violations, `2` invalid command or
unavailable Git evidence. Diagnostics are sorted and carry filename, ID,
offending value and suggested action. JSON output is deterministic (sorted
keys and lists, no host paths). `baseline-proposal` only prints
add/remove/stale changes to stdout; applying it to `baseline.json` is a
separate reviewed edit. No command in P1/P2 enables a blocking CI workflow (P4
decides gates later; reports are advisory and issue state is last observed).
When only registry diagnostics exist (e.g. a new source file not yet in the
baseline), `report` still renders coverage, lists them under
`Registry diagnostics`, and exits 1; record-validation diagnostics block
the report instead.

### Registry semantics

- One file has one accountable unit (`owns`). Other units may `watch` a file
  or name a symbol they consume via `entry_points` (`path#function` or
  `path#Class.method`, resolved by `ast` without importing Menhir). A watch is
  a navigation/invalidation hint, not ownership, and never makes every change
  to a shared file invalidate every review.
- Paths are exact, case-sensitive, forward-slash repository paths: no
  absolute paths, traversal, symlinks, globs or directory catchalls. Parents
  must exist in `work-sections.md`; unit IDs, filenames and parents must agree.
- Every taxonomy audit is either assigned (`audits`) or excluded with a
  reason (`exclusions`) — no silent N/A. An exclusion is a mapping/scheduling
  decision for the current assignment, not a permanent claim that an audit can
  never apply; revisit it when expanding the unit.
- `X` codes (X01 erasure fence, X02 namespace isolation, X03 effective time) are
  cross-cutting invariants that every unit must assign or exclude with a reason.
  They work exactly like `A` codes (same validation, snapshot rows, coverage
  cells and report columns); a code is `A` or `X` plus two digits.
- An empty `tests` list requires `tests_reason` and keeps `A11` assigned, so
  the coverage gap stays an active audit instead of a footnote.
- Invariants are statements to test during a review, seeded from traced code
  contracts. They are not certified verdicts: a record may certify a review,
  a registry entry may not.
- **Lineage:** ancestry is deliberately not required for a review to stay
  current. Squash merges make PR-branch commits non-ancestors of `main`, so a
  strict ancestry rule would mark every merged review `unknown` forever.
  Blob equality between the reviewed commit and the evaluated tree is the
  proof; `unknown` is used only when the reviewed commit is unreachable in
  the local object store or the repository is shallow.
- **Partial** is a unit-level rollup only (some cells current, others not);
  individual cells carry the authoritative state. A cell may be `current`
  only when a human recorded a completed verdict (`pass`/`fail`) for that
  audit and every owned/watched/test file is byte-identical by Git blob;
  anything unproven is `unknown` or `stale`, never `current`.
- `scope` shows static `ast` importers as "callers to inspect". That list is a
  starting point for tracing, not a reachability proof — dynamic dispatch,
  decorators, registration tables and string references still need a human
  trace (see the plan's review protocol).

### Picking and running a review

1. Pick the unit, pin the commit, and run `scope <Sx.y.z>` to get owns,
   watches, entry points, tests, invariants and callers to inspect.
2. Follow the plan's review protocol from that scope: trace each invariant to
   an observable consumer, reproduce with the smallest offline fixture, and
   classify observations as confirmed, suspected, rejected, intentional or
   unresolved. Queue discoveries owned elsewhere instead of expanding scope.
3. File confirmed defects under the issue-priority rules in
   [`../README.md`](../README.md#issue-priority), one finding per issue, only
   when authorized; otherwise keep the draft with the review. Fixes land
   separately from the review that found them.
4. Record the review: run `snapshot` **before** assigning finding IDs and use
   its `review_uuid` as the `<review-uuid>/Fnn` prefix. Pass every extra file
   the review actually read with `--evidence` (not files only grepped), so the
   fingerprint covers what was reviewed. Use `--evidence-for` when a file supports
   only some of the checks (see the next section). A record names a `unit` or an
   `end_to_end_path`, never both; each `test_results` item is
   `{command, result}` with `pass`, `fail` or `not_run` and an optional `verification` field.

### Pull requests during an active audit

Owner rule, 2026-12-31: while a section audit is under way, a pull request that
changes audited code also rechecks that code, so reviewed sections stay current.
An audit is under way until every section has been brought current for the release.

1. When the code is final, commit it and run `report --format json`. The units to
   recheck are those that were current on `main` and are stale on the branch.
   `sme_impact` lists the same units once the head commit is on GitHub.
2. For each unit, read the diff against its invariants and open findings, and rerun
   its registered tests. Trace further wherever the diff changes behaviour the unit
   relies on. Update the unit file if an owned file, a test or an invariant changed.
3. File a new record per unit in the same pull request, as its last commit. It
   supersedes the old one, carries its open findings word for word, and marks a
   finding `resolved` only if this change fixes it. `scope_notes` says it is a recheck
   of a named diff, not a second full review.
4. Run `validate` and `report` again. No unit that was current on `main` may be stale.

Units never reviewed, or already stale on `main`, are left to their section's own
audit. Say in the pull request which units were rechecked. If another pull request
merges first and changes the same evidence files, merge `main` and recheck those
units again. A pull request that changes no evidence file needs no record.

Two open pull requests can recheck the same unit from the same older record, even
when they change different files. Once both merge, the report cannot tell which
record counts, and a later record can replace only one of them. So before merging,
merge `main` and check whether it holds a newer record for a unit you rechecked. If
it does, delete your unmerged record and recheck the unit on top of that one.
`tests/section_audit/test_competing_records.py` enforces this: it runs in the
required `offline-tests` job, so the merge queue drops the second pull request.
Stale reviews stay advisory.

### Limit extra evidence to the checks it supports

A file passed with `--evidence` supports every check in the record. When an
extra file supports only specific checks, list them once for that file.
For example, to use an apply test for cancellation and retry while also
reviewing registration, run

```sh
python -m scripts.section_audit --ref HEAD snapshot S1.5.4 --audit A01,A04,A05 --evidence-for A04,A05=tests/mcp/test_observation_apply_tool.py
```

Review the entire file for overlap before choosing codes. The generated
`evidence.files` entry includes `audits`. If that file changes or disappears,
only the listed checks and their finding origins become stale. This operates
at file granularity. A file containing several tests can support many checks.
When unsure, keep the file shared. If a review is split across several
records, leave the file out of any record whose checks did not rely on it.

Do not file a record with `audits` on an evidence file until the
`archolith-sme-mcp` server accepts that field. Older versions reject the
record and report every check in that unit as `unknown`.

The unit's owned files, watches, registered tests and the automatic test
dependency set remain shared. Caller changes, taxonomy and unit definition
checks still apply across the review. Historical evidence must be authentic
even for files scoped to other checks. Existing records retain their original
scope. File a superseding review after inspecting the changes and rerunning
the relevant tests. Never edit a prior record to narrow its scope.

### Recording unwired code

During an A01 review, list candidates to look at with

```sh
python -m scripts.section_audit --ref HEAD unwired S1.5.4
```

The list is made of leads, not findings: decorators, framework callbacks and
dynamic calls can hide real use, and same-named functions or re-exports can
hide unused code. It never fails a check and CI does not run it. Never remove
code based on it alone.

Record what you confirm in the optional `unwired_code` field of a unit's A01
record (not an end-to-end record).
Every entry has all five fields:

```json
"unwired_code": [
  {
    "symbol": "src/menhir/services/example.py#Worker.retry",
    "reachability": "UNWIRED",
    "evidence": "Searched src/ and tests/ for retry; only the definition and one test call it.",
    "disposition": "undecided",
    "reason": "Needs the owner to say whether the retry feature is still planned."
  }
]
```

- `symbol` is `<path>#<name>` or `<path>#<Class>.<method>`. The path must be a
  `src/**/*.py` file listed in the record's `evidence.files`, and the symbol
  must exist in that file as reviewed.
- `reachability` is a taxonomy value other than `LIVE`, `OPT_IN` or
  `CONDITIONAL`. `disposition` is `wire_in`, `remove`, `keep` or `undecided`.
  `remove` with `UNKNOWN` is rejected: a failed search alone never justifies
  removal.
- Absent field means the unit was not looked at. `[]` means it was looked at
  and nothing was found.
- When a record supersedes one that has the field, carry the entries forward
  (or give `[]` if nothing is left). Otherwise the entries drop out of the
  report. Validation rejects a superseding A01 record that omits the field.
- The report lists all entries under `Unwired code`, with the A01 state, so a
  stale review is visible.
- When the entries make up a feature rather than a stray helper, also add it to
  "Unwired features" in [`default-off-features.md`](../default-off-features.md).
  Unwired features are always documented, whether or not they are kept.
- An entry is not a finding. If the unwired code is a problem, file a normal
  finding as well. Nothing is removed based on this field alone.

Do not merge a record with `unwired_code` to `main` until the
`archolith-sme-mcp` server accepts that field. Older versions reject the
record and report every check in that unit as `unknown`.

### Before filing a blocked test

Run the exact pytest node locally on a clean checkout of the reviewed commit.
Pass the observed outcome to snapshot. Use `--local-result pass` for a local
pass (`verified-local`) or `--local-result fail` for a real failure. Neither
looks up CI. The command records the attempt you report. It does not run pytest.

When the environment prevents execution, use `blocked` with the required job
name prefix. For example, after Windows denies junction creation, run

```sh
python -m scripts.section_audit --ref HEAD snapshot S1.5.1 --audit A07 --test tests/test_observation_scan.py::test_junction_directory_is_omitted_and_not_counted_as_a_file --local-result blocked --ci-job "offline-shard (windows-latest, py3.12,"
```

The authenticated GitHub CLI searches the ten most recent completed tests
runs. A successful same-repository job must show the exact passed node and
a single checkout SHA. For a different SHA the Git blobs must match for
every snapshot file, including the test, static imports, package initializers,
shared conftests and their direct imports, tracked pytest settings, lockfile
and workflow. Add `--evidence PATH` for dynamic dependencies, fixture internals,
service configuration and test data. Check the actual backend and version
before giving credit for a live test.

Review the returned test result. `verified-ci` includes the job URL and tested
commit. A matching failed assertion remains a failure. If evidence is missing
or ambiguous, check `unknowns` and keep the test blocked until verified.
The reviewer still decides the audit verdict. A passing node only covers
its own assertions. Preserve the evidence files when filing so later changes
make the review stale.

### Filing a finding

No `section/*` or `audit/*` labels exist (decided 2026-12-14): an issue gets
`bug`, one existing priority (`P1`-`P3`) and the existing `area:*` label, and
the section and audit go in the body, so issue search on `Unit: S3.6.1` or
`Audit: A06` finds them. An observation that is not yet confirmed (noticed
while mapping or outside a review's scope) is filed with `possible-issue` and
an `area:*` label, no priority, a title starting `Possible:` and a first line
saying it is unconfirmed; it gets a priority once someone confirms it. One
finding per issue:

```markdown
**Trigger.** <input or state that reaches the defect>

**Observed.** <file:line evidence and the smallest repro>

**Expected.** <the contract that should hold>

**Impact.** <who sees what; say what reach is unconfirmed>

**Acceptance check.** <the test that fails now and passes after the fix>

Unit: <Sx.y.z> (parent <Sx.y>). Related units: <ids or none>.
Audit: <Axx or Xxx> <name>. Finding: `<review-uuid>/Fnn`.
Review: `.agent/reviews/<file>.md`. Reviewed at `<sha>`.
Evidence level: <confirmed from code / offline repro / live engine>.
```

### Writing a unit (lessons from the P3 pilots)

All three pilot scopes found the core but missed the code that decides the
outcome. When defining or widening a unit, watch:

- the **dispatch site** that actually runs the entry point (scheduler run loop,
  recall step, CLI), not only the module that registers it;
- the **consumer chain** to an observable effect (recall, MCP, REST, context);
  a producer with no consumer, or the reverse, is the most likely A01 finding;
- the **query or read that feeds a decision** (a pure decider is only as
  correct as its inputs), on both backends;
- every **test that pins an invariant**, found by searching for the invariant's
  symbols, including live tests the CI lane skips. Drop listed tests that do
  not touch the unit.

Write invariants for the negative cases a reviewer would otherwise skip:
namespace fencing, time bounds ("in effect now"), intent misclassification and
erasure windows. Thin watches on large shared files are acceptable; they are
navigation hints, not ownership.

### Updating ownership after a split

- Compare the integrating base and tip with rename-aware diffs *and* by
  reading definitions, re-exports and registrations: rename detection alone
  misses one-to-many splits and facade-preserving moves. Never add a path
  from an unmerged branch just to satisfy a check, and never edit another
  branch's tree to preserve an audit path.
- A moved responsibility keeps its unit ID: update `owns`/`watches` in the
  mapping change that follows the merge, and keep the facade owned for its
  composition contract while watching the concrete method owner.
- A genuine unit split retires the old ID in `history.json` (last parent,
  reason, all successor IDs) and creates the new units in the same change.
  Merges list every predecessor as a successor. Reject cycles and reuse.
  Historical records and finding IDs survive; no successor inherits a passing
  verdict from its predecessor.

### Status

P0 (survey/inventory) and P1 (registry, validation, three seeded pilot units
`S1.3.5`, `S8.1.1`, `S3.5.1`, baseline seeded from the audited base) are
implemented. After the godfile decomposition merged, the branch was rebased,
the baseline regenerated at the new base, and watches refreshed to the
concrete split modules (`memory_queries_rederive.py`,
`recall_pipeline_run.py`, `runtime_scheduler.py`, and peers). The
live-tree registry checks are marker-gated (`section_audit_live`) and
deselected in CI until a P4 gate decision, so P1 still enables no blocking
workflow. P2 is implemented: `snapshot` prints a record template for human
completion (it never certifies a review), filed records under `records/`
derive per-unit/per-audit coverage (`current` / `stale` / `unknown` /
`never_reviewed` / `justified_na`, with competing records requiring an
explicit superseding link), `report` renders that coverage and findings
(byte-identical, no timestamp), and `impact` compares two pinned trees for
changed paths, affected units and new callers to inspect. P3 is done:
the three pilots are reviewed under `../reviews/menhir-section-audit-<unit>-pilot-2026-12-14.md`
with records `093f1326-…` (S8.1.1), `4b7fd77e-…` (S1.3.5) and
`b0014f80-…` (S3.5.1); confirmed findings became issues #1251-#1254, with
S1.3.5/F01 a duplicate of #1165. The units were then widened per the
pilots' registry feedback, so those records now read `stale` until a
re-review against the wider scope. The section-map revision (2026-12-14)
then moved S8.1.1 to `S2.3.1` (S8.1 dissolved) and S3.5.1 to `S3.6.1` (new
S3.6 Scalar Authority & Suppression); both old IDs are retired in
`history.json` with their successors, their records and findings stay as
history, and the successors start `never_reviewed`. P4 step 1 (the report-only
`ci-report` CI job) is implemented and verified on a real PR (#1258). Decided
2026-12-14: gating (step 2) waits until P5 has mapped the existing files, so the
job stays report-only until then; labels (step 4) are not created, and findings
use the template under "Filing a finding". P5 (complete ownership) is not implemented yet; do not claim review coverage from this
registry alone.
