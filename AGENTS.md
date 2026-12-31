# Menhir agent instructions

These instructions apply to the entire repository.

## Start here

1. Read `.agent/README.md`. It is a router; do not preload all of `.agent/`.
2. Follow the task-specific route it names. Read large architecture, data-model, endpoint, or memory-design
   references only when the task requires them.
3. Before code exploration, confirm Menhir appears in `query_structure(query_type="projects")`. Use
   structural queries before filesystem search, and check `blast_radius` once per file before editing.
4. Verify the repository root, current branch, and worktree status. Preserve unrelated changes and stage
   files explicitly.
5. For planning, implementation, debugging, review, and delegation of Menhir changes, follow the
   [section SME consultation workflow](.agent/workflows/sme-consult.md): route each changed file, run
   `sme_impact` before review or commit, and record an `SME:` receipt, or say why it is unavailable or
   not applicable.
6. While a section audit is under way, a pull request that changes audited code also
   [rechecks the units it makes stale](.agent/audit/README.md#pull-requests-during-an-active-audit).

## Implementation rules

- Python 3.12+, builtin generics, explicit public return types, and small composable modules.
<!-- beacon:guardrail id=no-secrets severity=high -->
- Keep external LLM, embedding, Neo4j, and auth configuration in environment variables. Never commit or
  record secrets.
<!-- /beacon -->
<!-- beacon:guardrail id=canonical-contracts severity=medium -->
- Extend the canonical backend/runtime and MCP contracts instead of creating parallel paths.
<!-- /beacon -->
<!-- beacon:guardrail id=incomplete-index-inconclusive severity=high -->
- Treat stale structural anchors and incomplete indexes as inconclusive until current code is checked.
<!-- /beacon -->
- Use `.agent/workflows/feature_planning.md` before a semi-large or cross-cutting change.
- Before writing a migration or keeping support for an older library or database, follow
  `.agent/workflows/dependency_migrations.md`: check first whether a release ever shipped the old version.
- When a change adds, finds or leaves behind a feature that no supported setting turns on, list it under
  "Unwired features" in `.agent/default-off-features.md` in the same pull request.
- Use `.agent/workflows/code_conventions.md` for code style and `.agent/maintenance.md` for changelog and
  closeout requirements.
- Before changing an MCP tool, agent-facing text, setup or connection flow, a default, or user docs, read
  the matching guide in `docs/usability/` and follow its Must rules.

## Verification

- Follow `.agent/workflows/run_and_test.md`; it is the authoritative risk-based test and reporting policy.
- Run the smallest credible tests for the changed behavior on the maintainer machine. Use
  `query_structure(query_type="affected_tests")` as one selection input, then confirm it from callers,
  contracts, and existing tests because an empty or stale structural mapping is not evidence that no test
  is needed. `python scripts/select_tests.py --base origin/main` prints what CI will run for your change; it
  follows imports only, so it is a second input with the same limit. Add direct contract/regression tests for every changed deployment boundary and run matching
  lint/static checks on changed paths.
<!-- beacon:guardrail id=ci-before-publication severity=high -->
- Do not run the complete repository suite locally as a routine implementation or deployment step. Push the
  reviewed commit: CI runs only the affected tests on a pull request push (`scripts/select_tests.py`), and the
  merge queue runs the complete suite, Windows and Python 3.13 included, on the exact SHA that becomes `main`.
  A green pull request run is not evidence for the complete suite; its summary names the test files it left out.
  Production publication or promotion must remain blocked until a complete run for that SHA is green.
<!-- /beacon -->
- If CI fails, reproduce the failing test plus its affected neighbors locally, fix them, and push the new SHA;
  do not repeatedly rerun the complete suite on the maintainer machine. A broad local run is exceptional and
  requires an explicit reason such as changing test collection or shared test infrastructure.
<!-- beacon:guardrail id=live-tests-opt-in severity=medium -->
- Live Neo4j/LLM tests require explicit opt-in and the documented environment.
<!-- /beacon -->
- Report commands actually run and distinguish failures from tests that were not run.
<!-- beacon:guardrail id=explicit-staging severity=medium -->
- Stage files explicitly by path; never `git add .` or `git add -A`. Leave unrelated changes unstaged.
<!-- /beacon -->

For instructions that consumer agents can copy into repositories using Menhir, see
`docs/templates/AGENTS.menhir.md` and `docs/agent-usage.md`.
