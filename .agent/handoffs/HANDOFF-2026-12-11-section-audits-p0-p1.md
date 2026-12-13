---
artifact_schema: 1
artifact_uuid: a24886fd-ba57-4cbe-8dc3-228cf162eee2
artifact_type: handoff
artifact_status: OPEN
informs: 592f642b-c71d-417d-84c8-5538208bdf0b
---

# Handoff: permanent section audits P0/P1 — stop at the first implementation PR boundary

**Date:** 2026-12-11
**Repository:** `Archolith/menhir`
**Plan:** `.agent/plans/menhir-section-audits-2026-12-11.md` (`592f642b-c71d-417d-84c8-5538208bdf0b`, left `PROPOSED`; no graph transition was performed in this offline tooling change)
**Branch:** `feat/section-audits-p0-p1`
**Worktree:** dedicated worktree for this branch (absolute local path omitted; see the workspace wrapup)
**Base:** `e1c3cfeadf1213f978df6b40a93b1dd59354c79b` (= `origin/main` after `git fetch origin main`)
**Implementation head:** `2892810acae5510f835d97cd36e16a25e8f7a92d` (`feat(section-audits): add P0 inventory and P1 registry with three pilot units`)
**This handoff:** a docs-only commit on top of the implementation head; it changes no code or registry data.

Stop here. P0 and P1 are implemented and verified on this branch. Do not add
P2 evidence tooling, P3 pilot reviews, P4 CI gates or P5 ownership mapping to
this PR. No commit was pushed and no PR was opened (ask-first rule); the next
operator opens the first implementation PR from this branch after confirming
the title/body, then starts P2 from the merged SHA on a new dedicated branch.

## P0 survey (exit evidence)

Denominator at the audited base, from `git ls-files -z -- src/menhir`
(recalculated, not copied from the plan): **661 tracked Python files**,
including **23 package initializers** and 638 non-initializer files. Reported
separately and excluded from the v1 ownership denominator: 28 non-Python
runtime files under `src/menhir/` (Explorer templates/static), 140 Python
files under `scripts/`, 1,249 Python files under `tests/`, and 6 workflow
files (`.forgejo/workflows/tests.yml` plus five under `.github/workflows/`).
Only the source Python set gates ownership; this is not repository-wide
coverage. (After staging this change the live inventory reads 144 scripts
and 1,253 tests Python files because the new tool/tests are tracked;
`source_python` is unchanged at 661.)

Largest modules at the base include `infrastructure/memory_queries.py`
(4,074 lines), `services/typed_scalar_rules.py` (3,145),
`infrastructure/memory_graph_adapter.py` (2,803) and
`services/recall_pipeline.py` (2,549). Historical instruments checked and
reused as contracts, not duplicated: `scripts/quality_ratchet.py` (per-file
ratchet + pinned ruff in CI), `.forgejo/workflows/tests.yml` with
`tests/test_forgejo_workflows.py` (Forgejo/GitHub copy contract; untouched in
P1), `.agent/archive/reviews/menhir-frontier-dark-code-audit.md` (reachability
method: trace entry points, registration, dynamic dispatch and consumers; a
grep miss is `UNKNOWN`, never proof of death), and the existing Audit Kit in
`.agent/audit/` (extended, not overwritten). No newer section-registry
equivalent exists on `main`.

Work-section anchors expand (exact paths, globs and directory prefixes) to
258 of 638 non-initializer source files (264 including initializers matched
by directory/glob anchors). Unmatched anchors are outside the denominator:
`integrations/hermes/menhir/`, `.github/workflows/`, `deploy/`,
`pyproject.toml`, `docker-compose*.yml`, `scripts/`, `RETIRED`, and two
documentation files. Only two files are claimed by two subsections —
`src/menhir/config/feature_flags.py` (S7.3/S8.3) and
`src/menhir/domain/truth/assertion_spans.py` (S2.1/S4.1). Both stay in the
baseline as competing-owner candidates; no assignment was inferred from a
filename or an import.

Split status: `refactor/god-files` at `88900c1018832651ce3063d8d3ed5e53b3b5f0b6`
is based on `e1c3cfea` and is **not** merged into `origin/main`
(`merge-base --is-ancestor` fails). Its diff (26 files) splits
`memory_queries.py` into 13 `memory_queries_*` topic modules and updates
`services/erasure_fence_registry.py` plus tests. No path from that unmerged
branch is referenced by the registry; `S1.3.5` watches the current
`memory_queries.py` facade on `main`.

## P1 delivered

- `scripts/section_audit/__init__.py`, `__main__.py`, `inventory.py`,
  `registry.py` — stdlib-only, no imports of code under review.
  `python -m scripts.section_audit inventory|validate|scope|baseline-proposal`,
  global `--ref <commit>` (pinned Git tree/blob reads) and `--root`, exit
  `0` valid / `1` contract violations / `2` invalid command or unavailable
  Git evidence, sorted diagnostics (`file`, `id`, `value`, `action`) and
  deterministic JSON. Local validation reads tracked working files and
  reports untracked `src/menhir` Python candidates separately; it never
  rewrites the baseline. `baseline-proposal` is the explicit stdout-only
  command for reviewing baseline changes.
- `.agent/audit/taxonomy.json` — A01–A15, the 12 reachability values and
  E01–E10 with no participating units yet (pending, not covered).
  `.agent/audit/history.json` — empty retired list. Subsection parents are
  parsed from `.agent/work-sections.md` (duplicates/unparseable fail; the
  real-registry test pins the expected 27-parent set).
- Three seeded units traced at the base: `S1.3.5` owns
  `services/derived_rederive.py` (`run_derived_rederive`; watches erasure
  coordinator/veto, `memory_queries.py`, scheduler files); `S8.1.1` owns
  `services/verifier_sync.py` (`seed_default_verifiers`, `sync_verifiers`;
  watches settings/feature-flags/runtime/scheduler files);
  `S3.5.1` owns `domain/scalar_view_authority.py` (`decide_view_authority`;
  watches suppression/recall surfaces). `scope` for each shows static-`ast`
  callers to inspect, supporting tests and invariants (invariants are review
  prompts, not certified verdicts).
- `.agent/audit/baseline.json` — seeded once from the audited base minus
  owned files: **3 owned + 658 unassigned = 661, zero overlap**, sorted,
  40-hex `base_ref`, manually spot-checked (initializers present, owned
  paths absent). Registry decisions worth knowing: an explicit `parent`
  field is cross-checked against the ID prefix and `work-sections.md`;
  every taxonomy audit must be assigned or excluded with a reason (no silent
  N/A — exclusions are current-assignment decisions to revisit, not claims
  an audit can never apply); empty `tests` requires `tests_reason` and `A11`
  assigned. `.agent/audit/README.md` gained a "Permanent section audits"
  section; the pre-existing Audit Kit above it is unchanged in substance.
- `tests/section_audit/` — synthetic temporary-Git-repository tests
  (spaces, case mismatch, Windows separators, duplicate JSON keys/owners,
  missing tests, invalid symbols, symlinks, parent drift, new/deleted and
  staged-rename files, empty initializers, dirty-vs-pinned reads, stale
  baseline, empty-tests rule, history reuse/cycles, proposal-without-write,
  CLI exit codes) plus real-registry checks.
- Routing/docs: `.agent/audit/README.md`, `.agent/README.md`,
  `.agent/scripts-index.md`, `.agent/work-sections.md`,
  `.agent/plans/README.md`, `CHANGELOG.md`/`CHANGELOG-archive.md` (10-entry
  limit kept), and the plan file itself with its planner index/changelog
  additions.

## Verification receipt

Changed surfaces: `scripts/section_audit/`, `tests/section_audit/`,
`.agent/audit/` registry, plan and routing docs, changelogs. No production
code under `src/menhir/` was changed. Selection basis: plan P1 test list over
synthetic repos, `query_structure` blast-radius for the pilot files
(verifier-sync and scalar-authority usable; the `menhir` index is stale —
root path missing and `derived_rederive.py` absent — so pilot tracing was
verified against Git/`rg`/`ast` on the base tree), plus the tests listed in
each seeded unit.

- `python -m scripts.section_audit inventory --format json` — exit 0;
  base denominator `source_python=661`, initializers `23`, non-Python `28`,
  workflows `6`; untracked candidates `[]` on the staged tree.
- `python -m scripts.section_audit validate` — exit 0 (`valid:
  source_python=661`); `baseline-proposal --format json` — exit 0 with
  `add=[]`, `remove_stale=[]`, `remove_now_owned=[]` (counts 3/658/661).
- `scope S1.3.5|S8.1.1|S3.5.1` — exit 0 each; callers to inspect are
  non-empty (scheduler/runtime for verifier sync, recall surfaces for scalar
  authority, `scheduler_tasks` for derived rederive), with tests/invariants.
- `python -m pytest -q tests/section_audit/ tests/test_forgejo_workflows.py`
  (canonical Menhir venv interpreter, worktree `src`+root on `PYTHONPATH`;
  a two-test spot check also passed with empty `PYTHONPATH`) —
  **43 passed, 2 skipped** (symlink recording on Windows; Linux CI runs them).
- Pilot units' listed supporting tests (`test_derived_rederive_unit`,
  `test_erasure_veto`, `test_cf121_verifier_flag_not_lost`,
  `test_verifier_sync`, `test_scalar_history_service`,
  `test_scalar_view_authority`, `test_scalar_view_authority_phase_d`) —
  **109 passed**. This proves the listed tests exist and pass at the base;
  it is not a P3 pilot review.
- `ruff check --select F811,F821,ASYNC scripts/section_audit/
  tests/section_audit/` (ruff 0.15.14) — clean. `git diff --cached --check`
  — clean.
- `menhir artifacts validate . --repository menhir` — **FAIL, pre-existing**:
  3 findings (`menhir-577-secret-scrub-plan` not listed in the corpus index;
  the evidence-admission PDF reference unlisted/undeclared-type). The base
  planner tree at `e1c3cfea` reports the identical 3 findings; this change
  adds none (the plan file is indexed). Not fixed here: out of P0/P1 scope.
- NOT RUN: full offline suite (required CI on the exact SHA owns it per
  `.agent/workflows/run_and_test.md`); online/LLM/graph lanes (no production
  code changed); `snapshot`/`report`/`impact` (P2, not implemented); P3 pilot
  reviews; P4 workflow changes (none made — no blocking gate in P1).

CI status: branch is local/unpushed, no PR opened, so no CI has run on
`2892810a...`. Required CI on the exact pushed SHA is the merge gate.

## Risks, unresolved ownership and overlapping work

- Only 3 of 661 source files are owned; 658 remain "unassigned pending
  subsection mapping (P5)". Ownership completion is P5 work starting from the
  pilot parents — do not hide residue under S7/S8.
- Competing anchors `feature_flags.py` and `assertion_spans.py` need an owner
  decision when their subsections are mapped. Watches on shared runtime,
  scheduler, recall and backend files are deliberate until P5 establishes
  accountable owners.
- Overlapping branches: (1) the planner worktree branch
  `docs/section-audit-plan` still holds the same plan as an untracked file
  plus its index/changelog edits on the same base — this branch carries
  identical plan content, so if that branch lands first, resolve the trivial
  plan/changelog overlap in favour of one copy and keep the plan UUID;
  (2) `refactor/god-files` (`88900c10`, unmerged) — after it merges, refresh
  from `main`, re-run inventory, compare old/new methods, assign each new
  `memory_queries_*` module by responsibility, keep the facade owned for its
  composition contract, and re-check the erasure registry/tombstone tests.
  A moved responsibility keeps its ID; a genuine split retires it in
  `history.json`. Never inherit a passing verdict.
- The canonical checkout `projects/archolith/menhir` was left untouched
  (pre-existing dirty `feat/725-menhir-client` tree); all work happened in
  the dedicated worktree above on a clean branch from `origin/main`.
- Static scope callers are import-scan suggestions only. Dynamic dispatch,
  registration tables and settings wiring must be traced by reviewers (P2
  impact work), and whole-file fingerprints in v1 will over-report staleness
  rather than under-report it.

## Next exact steps (P2)

1. Open the first implementation PR from `feat/section-audits-p0-p1` (confirm
   title/body with the owner first; the P0 denominator summary is in the
   implementation commit body). Merge only on green required CI for the
   exact SHA.
2. From merged `main`, create the next clean dedicated branch/worktree and
   verify the merged SHA, e.g.:

   ```text
   git fetch origin
   git log --oneline -1 2892810acae5510f835d97cd36e16a25e8f7a92d
   python -m scripts.section_audit validate
   ```

3. Implement P2 exactly as scoped in the plan: `evidence.py`, `report.py`,
   `test_evidence.py`, `test_report.py`; `snapshot`/`report`/`impact`
   commands with the synthetic three-commit staleness proofs. A tool must
   never certify a review because it discovered the files.
4. Then P3 runs the three pilots in plan order (`S8.1.1`, `S1.3.5`,
   `S3.5.1`) before any map expansion, and P4 adds reporting-only CI
   checks before any gate.

## Addendum 2026-12-13 (wrapup review remediation)

The wrapup for this work was reviewed with findings (implementation 86/B,
wrapup 90/A). The godfile decomposition has since merged and Archolith repos
moved back to GitHub, so the Forgejo instructions above are superseded: the
PR is GitHub `Archolith/menhir#1224`. The branch was rebased onto the
godfile-merged `main`, `baseline.json` regenerated at that base (884
unassigned + 3 owned = 887 tracked source files), unit watches refreshed to
the concrete split modules, and S1.3.5 invariants I3–I5 corrected against
`derived_rederive.py`. P2 steps above are unchanged.
