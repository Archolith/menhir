---
description: Risk-based local verification, CI ownership, and test reporting
---

# Run and test

## Policy

Every contributor or agent finishing a change must run the smallest test set that credibly covers
the affected behavior, broaden it when risk or failures indicate wider impact, and report exactly
what ran. The complete repository suite is an integration/release control run by CI on the reviewed
commit, not a routine after-every-edit local command.

Local targeted testing and full CI are complementary:

- local tests provide fast, change-specific evidence and make failures diagnosable;
- the merge queue runs every offline test plus the supported graph-backed lane on one immutable SHA,
  the commit that becomes `main`; a push to a pull request runs only the affected tests;
- neither may be reported as evidence for the other.

## Default workflow

### 1. Identify the changed surfaces

- List changed and newly added files.
- For each changed source file, use
  `query_structure(query_type="affected_tests", project="menhir", path="...")` when the structural
  index is available.
- `python scripts/select_tests.py --base origin/main` prints the tests CI will run on the push. It
  follows imports in the current files, so it needs no index, but it does not see runtime links.
- Treat either result as a starting point, not an authority. The index can be stale, capped, or lack a
  test edge. Empty output never means "no tests needed."
- Confirm the selection from imports, callers, public contracts, existing test names, and the
  behavior changed. Include tests for every changed API/MCP/storage/deployment boundary.
- Add or modify a direct regression test when behavior changes or a bug is fixed.

### 2. Run the narrowest credible tests during implementation

Prefer explicit files and node ids:

```bash
python -m pytest tests/test_changed_behavior.py -q
python -m pytest tests/test_changed_behavior.py::TestCase::test_regression -q
```

Do not substitute `pytest -m unit` for selection. Many valid offline tests are intentionally
unmarked, so the unit marker is useful for a broad local lane but is not the complete offline suite.

### 3. Broaden once the narrow tests pass

At closeout, run the union of:

- direct tests for changed behavior;
- affected neighboring tests for callers and contracts;
- a subsystem-level selection when shared behavior changed; and
- matching static checks for changed Python files.

Example static checks, scoped to changed paths:

```bash
ruff check --select F811,F821,ASYNC src/menhir/changed.py tests/test_changed.py
```

The repository has deliberately scoped lint gates and historical baseline findings. Do not turn an
unrelated whole-repository cleanup into part of an ordinary change.

### Namespace binding check (E3 Phase 1)

Run `python -m pytest -q tests/test_namespace_assignment_discipline.py` when
changing Python namespace bindings in the episode-stamping or View-write
repository modules. The normal offline CI lane runs this test without an
opt-in. The census includes new files under those two module prefixes. It
checks literal property/parameter bindings and recognized local assignments,
and follows unchanged names from a single preceding canonical helper binding.
A conditional expression must have the verified role on both sides. Ambiguous
bindings and literal helper mutations do not prove provenance. The census
distinguishes logical namespace, stamped property, partition and group-list
roles. A new fence-key binding requires separate review; changing a lock
key is not part of this check.

The [Phase 1 baseline](../../tests/data/namespace_assignment_phase1_baseline.json)
records the reviewed expressions, syntactic origins, literal map fingerprints,
immediate assignment/call context and counts, with a removal gate for each
entry. Line numbers are not part of the identity. This is not an allowlist for a
file or a claim that old sites are safe to change. A new occurrence or stale
entry fails. The census does not check runtime query text, dynamically built
maps or splats, arbitrary DTOs, function parameter defaults as binding targets,
cross-function dataflow, all Python scopes or writers outside these module
families. This is not full E3 or an isolation proof. Expand the census
and verify actual Neo4j, FalkorDB and SQLite bindings before writer cutover.

### Namespace parameter contracts (E3 Phase 2)

Run `python -m pytest -q tests/test_namespace_parameter_contracts.py` for the
same two owner families. This adds role checks for the named View forwarding
keywords, recognized execute/plan parameter slots and the `dict` constructor.
Known maps must show literal keys or derive from the canonical
`tenant_scope_params` producer; a local map can be followed only while it has
a single preceding definition and no opaque use. Positional splats that could
supply the parameter map are not proved; keyword splats must show an explicit
envelope and its parameter map. The View calls keep their original namespace
parameter rather than passing a stamp or starting a new lock identity. This
check does not resolve call aliases, analyze calls in lambda/comprehension
bodies, infer roles for arbitrary DTO constructors, parse Cypher, evaluate
dynamic keys, or prove field values across functions.

The [Phase 2 baseline](../../tests/data/namespace_parameter_phase2_baseline.json)
caps current opaque maps and forwarding sites, identifies the surrounding
call and visible producer uses (including enclosing branch syntax), and gives
a removal gate for each. Run Phase 1 independently; a new diagnostic may not
be hidden by editing either baseline.

### Episode embedding namespace contracts (E3 owner expansion)

Run `python -m pytest -q tests/test_episode_embedding_namespace_contracts.py`.
The census covers `episode_lifecycle_embedding*.py`, including new files in
that family, with **zero exceptions**. It checks the Python parameter maps for
embedding backfill, re-embed listings and queue-status queries, plus the three
named Falkor forwarding calls in that owner. The backfill scope map must
come from `tenant_scope_params` with the original caller scope (including
`None`). The re-embed/queue `namespaces` list is a separate fence-key input:
pass the caller's list or a direct built-in `list(...)` copy, not the
alias-expanded tenant scope. Named Falkor handoffs must explicitly bind
their required scope. A rebound caller parameter does not establish
provenance, including bindings made by unpacking or a loop/with target.
These checks inspect the bindings, not whether every query needs one, list
contents or in-place mutation, Cypher, runtime dispatch, or an aliased
forwarding call.

The Falkor helper implementations in
`falkor_backend/_correlation_and_episodes_cypher.py` are not scanned by this
owner check. Neither are the other lifecycle owners (processing, pending,
ready, evidence, claim, self, twins and core), episode maintenance,
projection-queue reads or embedding workers. Existing stamping and View
checks keep their separate baselines. These are coverage boundaries, not
exemptions for future diagnostics; full E3 remains a separate rollout gate.

### 4. Push the reviewed commit and use CI for integration

`.github/workflows/tests.yml` owns the full integration check. A pull request push runs it on the
affected tests only (`.github/scripts/pr_scope.sh`, which falls back to everything when it cannot map
a change). The merge queue runs all of it:

- selective Ruff correctness gates;
- the complete offline suite with no marker filter; and
- graph-backed online tests against disposable Neo4j and embedded FalkorDBLite, excluding tests
  requiring an LLM. For local Falkor verification on Linux, install the `falkordblite` version
  pinned in the online job's dependency step.

A complete run (merge queue, push to `main`, or manual) must be green on the exact SHA being merged or
released; a pull request run does not count, because it can be partial, and neither does a nightly or
`e2e_only` run, which runs only `stdio-e2e`. A later local edit invalidates
an earlier CI result. PyPI publication already enforces this exact-SHA test gate. To get a complete
run on a branch, start the workflow by hand: `gh workflow run tests.yml --ref <branch>`.

For graph boundary changes, run `tests/infrastructure/test_graph_access_boundary.py` to check for
direct driver and query access from application code. Run
`tests/infrastructure/test_graph_backend_password_rotation.py` with `--run-online` and
`MENHIR_RUN_NEO4J_PASSWORD_ROTATION=1` against disposable Neo4j. The test creates and rotates a
temporary user, then checks that new application connections use the backend's credentials. Set
`MENHIR_TEST_NEO4J_URI`, `MENHIR_TEST_NEO4J_PASSWORD`, and optionally `MENHIR_TEST_NEO4J_USER`.
Use a test account that can create and drop users on the disposable database.

For Neo4j/FalkorDBLite parity, run the named interface check in
`tests/infrastructure/test_backend_isolation_lint.py` and the affected live tests with
`--run-online` against both disposable stores. The interface check covers named operations and
signatures. For a changed query, use `tests/infrastructure/test_falkor_named_operation_parity.py`
to compare results and refusal cases on both engines. For a replay change, include
`tests/infrastructure/test_worker_replay_backend_parity.py` and
`tests/infrastructure/test_replay_recovery_backend_parity.py` to check both transfer directions,
provider-free replay, and recovery after interruption. Add a paired live case when an operation's
behavior changes and record any cases the run could not exercise.

## Risk tiers

| Change | Minimum local verification | When to broaden |
|---|---|---|
| Documentation/comments only | Link/path/example validation relevant to the document; artifact validation when its workflow requires it | Run code tests only when the document drives generation, executable examples, packaging, or a runtime contract |
| Pure local logic | New/direct unit tests plus affected callers | Add the containing subsystem when a public helper, parser, normalization rule, or shared model changes |
| API, MCP, CLI, provider, or backend contract | Direct contract tests, auth/error cases, and at least one adjacent round-trip test | Add all implementations/consumers of the changed contract |
| Graph query, schema, identity, lifecycle, or destructive write | Focused unit tests plus disposable-Neo4j online tests for positive, refusal, absent/legacy, and rollback paths | Add neighboring writers/readers and fresh-schema/bootstrap coverage |
| Auth, tenancy, secrets, permissions, or release controls | Focused positive and negative security tests; exercise the final side-effect boundary | Add every alternate protocol/writer and exact deployment/build validation |
| Scheduler, concurrency, leases, retries, or timing | Direct deterministic tests and stale/interleaving cases; timing-marked tests serially | Add worker/recovery subsystem tests and relevant disposable-service tests |
| Shared fixtures, `conftest.py`, collection hooks, markers, `pytest.ini`, test dependencies, or test runner scripts | Collection check plus representative tests from every affected class | Full offline CI is mandatory; a justified local full run may also be useful |
| Packaging, migrations, broad refactor, or release candidate | Focused behavior tests plus build/install/migration smoke | Required full offline and graph-backed CI on the exact candidate SHA |

## Escalation rules

Broaden beyond the initially selected tests when any of these occurs:

- a public signature, serialized shape, schema, shared fixture, or environment default changes;
- a test fails outside the directly edited behavior;
- the change affects multiple writers/readers or has destructive, security, concurrency, or
  migration consequences;
- the affected-test mapping is empty, stale, or inconsistent with source inspection;
- a previously passing focused test becomes order-dependent or flaky; or
- the diff grows beyond the scope used to choose the original tests.

After fixing a failure, rerun the failure, the original focused set, and one reasonable neighboring
ring. Do not repeatedly launch the entire suite to discover the next failure.

## When a local full run is justified

A complete local offline run is exceptional, not forbidden. State the reason before starting it.
Reasonable cases include:

- changing test collection, markers, global fixtures, test isolation, or runner configuration;
- changing a foundational utility with no reliable impact boundary;
- reproducing a CI-only interaction after focused attempts failed; or
- preparing a release when required CI is unavailable and the release process explicitly accepts
  local evidence.

Run it serially and timeout-guarded:

```bash
python -m pytest -v
```

Do not use `-n auto`. A previous 20-worker run exhausted memory and crashed workers. Timing tests
must remain serial. If a long run is warranted, use a background/CI job so an interactive agent is
not blocked waiting on routine integration evidence.

## Benchmark runs: parallelism and paid-call approval

Standing owner rule (2026-10-29) for benchmark and live-LLM test runs (archolith-bench LongMemEval
builds, lanes, scoring and A/B arms against Menhir):

- **Run as parallel as possible.** Ingest as many namespaces at once as the system can handle within
  reason: for a staged fixture that is every namespace at once (`LME_INGEST_CONCURRENCY` = fixture
  size). Lanes, slices and scoring shards run in parallel too. Lower it only for a measured limit,
  such as a single-slot local model where parallel calls just queue, capacity 429s that keep recurring,
  or Neo4j/host memory, and record the reason with the run. The `-n auto` pytest limit above is such
  a measured limit and still applies.
- **Paid runs under $0.25 are pre-approved.** A paid LLM run (extraction, chat, answer or judge calls)
  that costs less than $0.25 needs no owner go-ahead, as long as it runs under a cost monitor
  with a manual ceiling. That means a guard watching the run's own telemetry that stops it at a USD
  ceiling set explicitly for that run, e.g. `stage.sh`'s cost-guard ceiling, `rs-score.sh`'s Menhir
  and harness ceilings, or `run_flex(max_usd=...)`. When a run has several ceilings, they must sum to
  less than $0.25. A run that needs more, or has no monitor, still needs explicit approval.
  Embedding calls never need approval. Flex capacity 429s are retried, not a stop; quota/billing/auth
  errors and guard breaches stop the run.

## Online and live-service tests

Online tests are opt-in and may run destructive, unscoped graph queries. Use only a disposable test
database—never an operator or production graph.

```bash
python -m pytest --run-online -m online -q
python -m pytest --run-online -m "online and not needs_llm" -q
```

Tests marked `timing` must run serially. Tests requiring an LLM need the documented test endpoint
and must not be inferred green from the Neo4j-only CI lane.

## Environment and temp handling

From the repository root, install development dependencies with:

```bash
python -m pip install -e . --group dev
```

The dependency-group form requires pip 25.1 or newer. This repository does not use a
`requirements.txt` file.

On Windows, prefer the project wrapper when it supports the task:

```powershell
.\scripts\menhir.ps1 <task>
```

It routes temporary files under `.agent/test_tmp`. `pytest.ini` also disables the cache provider and
sets a 60-second per-test timeout so one hang cannot stall a run indefinitely.

## Default-silo Recall Lab lineage fixtures

Run `python -m pytest -q tests/infrastructure/test_default_silo_recall_lab_lineage.py`
for offline Stage 2 preparation. The current SQLite INSERT trigger maps NULL
and exact empty namespace to `default`. It does not intercept UPDATE, but the
initializer repeats the mapping on reopen. These fixtures isolate both paths
and check row keys, case-sensitive named stamps, unchanged stored payload
bytes and repeat opens. The upgraded fixture starts with today's table shape
and no lineage trigger; it is not a restored database from an older release.

The request model collapses omitted, null, empty and whitespace-only scope.
The stored result field echoes the normalized request, not independently
verified ownership. A stored `default`, empty value, named value, request-field
presence or request/result JSON does not prove which scope supplied all the
persisted content. The separate query-only illustration receives its “checked”
status and scope entirely from the test fixture. It does not verify lineage,
define a production provenance field or backfill rows.

Decided (owner, 2026-12-18, #1422): when server-side evidence that every
persisted arm and derived payload belongs to one silo is missing, ambiguous or
spans several silos, Recall Lab keeps nothing. It shows live results but saves
no new run, not even a metadata row. The first start of 0.4 deletes the existing history (#895).
Still open before runtime D2 (#1448): which execution evidence provides that
proof. The current erasure inventory keys query, arms, request and result
content only by namespace. Once that provenance check exists, replace the
installed INSERT trigger and retire the startup UPDATE together.
`CREATE TRIGGER IF NOT EXISTS` cannot replace an installed trigger.
These fixtures change neither the runtime schema nor stored data.

## Failure and unavailable-environment handling

- Do not rerun a flaky or hanging test until it passes and call that proof. Isolate it, record the
  attempts, and report the instability.
- If an external dependency is unavailable, run the strongest offline substitute and say which
  online behavior remains unverified.
- A skipped test is not evidence that its dependency-backed behavior passed.
- Never claim "tests pass" without naming the command and outcome.

## Verification receipt

Every implementation closeout must report:

```text
Changed surfaces: <modules/contracts/data paths>
Selection basis: <direct tests + affected_tests + caller/contract inspection>
Commands run: <exact commands and pass/fail/skip totals>
Not run: <full offline / online / LLM / platform lanes and why>
CI status: <exact SHA and required checks, or pending/not pushed>
Residual risk: <untested boundary, flaky test, unavailable dependency, or none known>
```

For documentation-only work, explicitly say why pytest was unnecessary and report the document or
artifact checks that replaced it.

## Offline default-silo SQLite restore evidence

`python -m pytest -q tests/infrastructure/test_default_silo_sqlite_restore.py` is the Stage 0
fixture check for two **independent** SQLite files: the telemetry sidecar that also holds deferred
actions, and the per-run paid-answer/rebuild journal. It backs up each file through SQLite with
committed writes still in its WAL and an uncommitted transaction open. It checks each frozen
artifact before restoring it twice to fresh paths. Verification includes file SHA-256, SQLite/schema
version markers, exact schema/index/trigger SQL, integrity and foreign-key checks, and exact ordered
values for selected tables. The primary database and WAL are unchanged by capture. Restored files
are inspected with query-only SQLite connections; no application constructor can run schema
initialization or repair against them.

The fixtures preserve pending action retry status and lineage keys, session receipt metadata,
separate default-spelling and named namespace floors, denylist membership, and the paid journal's
answer bytes, spend and plan positions, hash and erase marker. They do not assign namespace
ownership to rows that do not carry it or normalize any stored spelling. The tests block Python
network calls and new threads and restrict SQLite connections to pytest's temporary directory.
They never start Menhir services or resume an action, erase, replay, paid call or outbound delivery.

Negative cases check only the fixture restore helper: it refuses an existing destination, a
missing artifact, an incomplete in-memory receipt, mismatched file bytes or logical state, and a
non-SQLite file. These refusals leave the fixture directory and its file contents unchanged. The
fixture receipt is not a durable recovery manifest.

This is not a production backup, a deployed backup-wrapper exercise, a schema-upgrade test, or a
cross-store restore proof. These files are captured independently with no common cutoff and no
graph, secondary sidecar, deployment configuration, or external checkpoint. The production gate
still requires a separately approved drained generation, an exhaustive deployment-specific store
inventory and manifest, and coordinated verification in an isolated matching environment before
any writer or migration is activated.

## Service checks

`python smoke_test.py` checks configured connectivity. `python -m menhir.main` performs dependency
checks for Neo4j plus the configured Graphiti extraction and embedding backends. These are operator
or integration checks, not substitutes for focused regression tests.

## Offline default-silo Stage 3 preimage fixture

`python -m pytest -q tests/infrastructure/test_default_silo_stage3_preimage.py` checks
the evidence needed to compare an ordinary graph row cohort to a frozen preimage.
The harness receives synthetic ownership decisions and stable keys. It checks each
present physical scope field independently against fixed fixture spellings,
without using the live read policy. It refuses unsupported ordinary fixture
owners or unresolved structure markers, missing or competing ownership,
ambiguous stored scope, and missing or duplicate keys. It records scanner and
structural rows as exclusions, not default candidates.

The source supplies consecutive ordinals in stable-ID order. Reordering rows
fails; reordering distinct unaffected fields within a row does not. Exact
counts, physical stamp/group pairs (including absence), ordinals, and
unaffected-field hashes per row are retained in the in-memory fixture receipt. Changing a named scope, swapping the two default spellings between
rows, or changing an excluded row can fail verification even if aggregate
logical counts still match. The test does not open a store, compute updates,
persist a manifest, execute a rollback, or authorize migrating any row.

To use this as a real preflight, first review the writer/label/subtype allowlist
and the independent evidence that proves each ambiguous row's ownership. An
unclassified row blocks the pass. A deployment-bound manifest and external
journal must separately bind the drained generation, rollback backup, real
stable keys, and checkpoint and reconciliation rules. This fixture does not
choose them. The older one-shot namespace script's broad NULL fill is not
evidence of ownership and is not part of this rehearsal.
