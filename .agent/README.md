# .agent/

Core bot-facing docs for `menhir`.

> **New chain / swapping in a fresh LLM?** Current work is in [`plans/README.md`](plans/README.md). The local MVP
> shipped as 0.3.0, so [`archive/plans/menhir-local-stdio-mvp-release-2026-09-16.md`](archive/plans/menhir-local-stdio-mvp-release-2026-09-16.md)
> and closed tracker #123 are history. The code-verified finding
> ledger is [`verified-current-findings-main-2026-07-10.md`](verified-current-findings-main-2026-07-10.md).
> Historical frontier/oracle context is archived at
> [`archive/plans/chain-handoff.md`](archive/plans/chain-handoff.md); it is not the current MVP roadmap.

## Quick Start

Do not preload the large reference docs.

For any substantive Menhir change, start with the
[section SME consultation workflow](workflows/sme-consult.md), then use the task router below.

Start with one file:

- install, post-install setup, Git/client hooks -> `../docs/post-install.md`
- writing default instructions for agents that use Menhir -> `../docs/agent-usage.md`
- debugging, incidents, queue problems -> `tasks-debugging.md`
- choosing focused tests, escalating verification, or deciding whether a full run is warranted
  -> `workflows/run_and_test.md`
- memory-review program: open fixes, hotfix status, decisions -> `memory-review-tracker.md`
- ingest, enrichment, stamping -> `tasks-ingest.md`
- **about to write a script?** -> `scripts-index.md` — READ THIS FIRST. Every durable instrument in
  BOTH menhir and `archolith-bench`, indexed by the question it answers. Two sessions in a row
  re-derived results an existing instrument already produced.
- TurnEvidence discovery, cursor scope and counting lease boundaries -> `workflows/consolidation_discovery_checks.md`
- measuring whether the scalar/View path worked (4-stage coverage matrix, live authority A/Bs)
  -> `workflows/scalar_state_measurement.md` — the instruments live in `archolith-bench`
- **creating or moving a plan/review/handoff/reference?** -> `workflows/artifact_authoring.md`
  — required metadata, which directory owns which type, what a move keeps, and the validation
  command to run before committing
- MCP tool or resource selection -> `tasks-mcp.md`
- backend startup, queue ops, and operator checks -> `workflows/operations_runbook.md`
- does the README's PyPI install + `menhir up` work on a bare Debian box or clean Windows? -> `workflows/fresh_debian_install.md` (Windows VM: `workflows/windows_test_vm.md`)
- how long from README to first payoff for a new user (P2)? -> `workflows/first_ten_minutes.md`
- stdio/remote MCP connection setup -> `workflows/backend-first-mcp.md`
- logging, request ids, and API errors -> `workflows/logging-and-troubleshooting.md`
- who "the user" is, self-entity identity, or self forks -> `workflows/canonical-self-migration-runbook.md`
- purpose and principles -> `memory-foundations.md`
- the governance constitution (admission/assertion/authority/accountability/reversibility) -> `memory-governance.md`
- current STATE of artifacts, provenance, and governance (what's wired/dark/unwired, with live measurements) -> `artifacts-provenance-governance-status.md`
- accepted cross-cutting architecture decisions and their tradeoffs -> `adr/README.md`
- policy, scope, lifecycle, scoring -> `memory-policy.md`
- retrieval tuning profiles (code-workspace vs anecdotal) -> `retrieval-profiles.md`
- query and ingest design -> `memory-ingest-queries.md`
- long-term vision, CIP positioning -> `memory-futures.md`
- open design questions, weak spots, roadmap-ish ideas -> `memory-backlog.md`
- live TODO on the shipped system (bugs, ops, deferred features) -> `post-v1-todo.md`
- known edge cases and testing gaps, by severity -> `edge-case-testing.md`
- shipped-but-default-off features (what's built but not live) -> `default-off-features.md`
- turning off a default, and what its stored data does -> `../docs/default-features.md`
- what was run before the 0.3.0 release, and what was not -> `../docs/release-evidence.md`
- conflict-resolution history and suppression-recording semantics -> `conflict-resolution-history-proposal.md`
- exploring new View shapes (design exploration, not settled) -> `memory-view-kinds-frontier-transfer.md`
- local-MVP release history -> `archive/plans/menhir-local-stdio-mvp-release-2026-09-16.md` (closed tracker #123)
- current executable plans and dependency order -> `plans/README.md`
- project work sections & subsections (`S1`–`S8`, aligned with `archolith-atlas`) -> `work-sections.md`
- permanent section audits: review units, ownership baseline and inventory tooling -> `audit/README.md` (registry under `audit/units/`, tooling in `scripts/section_audit/`)
- what has been tried on recall, and what's still open -> `reference/menhir-recall-experiment-record.md`
- useful non-executable design, research, and negative evidence -> `reference/README.md`

Use `concept-ids.md` only when you need an exact concept id or owner doc.
Use `concept-ids.yaml` only when you need the full registry.
Use `concept-tree-design.md` only when editing the tree/document structure itself.
Use `maintenance.md` for maintenance, changelog, git policy, and closeout receipts. Use
`workflows/run_and_test.md` for test selection and CI/full-suite ownership.
Use `verified-current-findings-main-2026-07-10.md` (reconciled against `main`) for the current
verified bug and hardening list. The older `verified-current-findings.md` is superseded
(frontier-baselined) and carries a banner pointing to the reconciled ledger.
Use `file-index.md` if you need the full doc inventory.
Use `workflows/feature_planning.md` before any semi-large feature or architectural expansion.

## Entry Docs

Fast routing:

- Operator path -> `workflows/operations_runbook.md`, then `workflows/logging-and-troubleshooting.md`
- Feature path -> `workflows/feature_planning.md`, then `architecture.md`
- Debugging path -> `tasks-debugging.md`, then `workflows/troubleshoot_enrichment_stalls.md` if the problem is queue/LLM related

Read these before any large reference file:

- `tasks-debugging.md`
- `tasks-ingest.md`
- `tasks-mcp.md`
- `memory-foundations.md`
- `memory-policy.md`
- `memory-ingest-queries.md`
- `memory-futures.md`
- `glossary.md`

Only then open targeted sections from:

- `architecture.md`
- `data_models.md`
- `endpoints.md`
- `memory-design.md`

## Structural Code Graph

Before grepping or globbing to explore code, use `query_structure` — it queries the pre-indexed graph and is faster and cheaper than file searches.

```
query_structure("projects")                                          # list all ingested projects
query_structure("overview", project="menhir")                  # entity/edge counts, stack
query_structure("files", project="menhir", path="src/...")     # files in a directory (with module docstring summaries)
query_structure("imports", project="menhir", path="<file>")    # import graph for a file
query_structure("endpoints", project="menhir")                 # all MCP tools + HTTP routes
query_structure("tests", project="menhir")                     # test → source mappings
query_structure("blast_radius", project="menhir", path="...")  # downstream impact of a change
query_structure("affected_tests", project="menhir", path="...") # minimal test set for changed files
query_structure("symbols", project="menhir", path="<file>")    # classes/functions/methods in a file or dir
query_structure("context", project="menhir", path="<file>")    # summary + symbols + imports for a file
```

Required workflow:
- start with `query_structure("projects")` and confirm the repo is listed before trusting project-scoped structure queries
- if the repo is missing, run `ingest_project(path="<absolute repo path>", name="<project-name>")` first
- treat `No files found ...` or `No test mappings found ...` as potentially "not ingested yet" until you confirm the project appears in `projects`

Fall back to Grep/Read only when you need actual file content. Use `ingest_project(path)` to re-scan after significant structural changes (new files, renamed modules). The structure watcher re-scans automatically every 30 minutes for already-ingested projects; it does not auto-discover new repos.

## Issue Priority

For each confirmed finding, choose one severity and one disposition independently.
Severity describes the impact on a reachable path. Disposition records the action.
File one finding per issue with a trigger, evidence and an acceptance check.

| Severity | Impact |
|---|---|
| `P0` | Critical. Data loss, cross-tenant disclosure or unrecoverable corruption. |
| `P1` | High. Incorrect behavior during normal supported use. |
| `P2` | Moderate. Incorrect behavior under specific but realistic conditions. |
| `P3` | Low. Minor behavior, consistency or usability problem. |
| `P4` | Maintenance. Cleanup, documentation, dead code or test coverage. |

| Disposition | Action |
|---|---|
| `disposition:must-fix` | Block release until the fix is verified. |
| `disposition:should-fix` | Schedule dedicated remediation. |
| `disposition:opportunistic` | Fix when touching the affected code if the additional risk is small. |
| `disposition:accepted-risk` | Document why the risk is acceptable, record when to revisit it and close. |
| `disposition:investigate` | Gather the missing evidence before deciding what to do. |

Check whether supported use reaches the defect, how often it occurs, who is harmed,
whether the damage persists and how the cost and regression risk of a fix compare
with the harm. Record the reasoning. Default to `disposition:must-fix` for persistent
memory corruption, false attribution, failed erasure or broken namespace isolation.
Explain any exception. For example, a rare false attribution can be P2 and must-fix.
A recoverable P2 with a reliable workaround may warrant a scheduled fix instead.

Use `disposition:investigate` for unconfirmed observations and state what would
resolve the uncertainty. Leave severity unset until the impact is established.
Replace the disposition when the decision changes. Preserve unrelated labels.
Reassess legacy issues individually when triaged. A missing disposition means
the decision is pending, even if the issue already has a P label.

Finish an audit once every finding has a documented decision, investigations
are resolved and all must-fix items have verified fixes. Track outstanding
scheduled and opportunistic work separately. Close accepted risks with the
rationale and a concrete condition for reopening.

## Project-Level Constraints

- This project is a long-lived graph memory service and is expected to run with a Neo4j backend.
- The codebase is a **complete v1 service** (graph/MCP/REST/runtime, OAuth, Hook Center, Phase 3
  consolidation). The local MVP release is 0.3.0; see
  `archive/plans/menhir-local-stdio-mvp-release-2026-09-16.md` and tracker #123 for its gates.
- Keep external service usage (Graphiti + LLM endpoints) behind environment variables in `.env` only.
