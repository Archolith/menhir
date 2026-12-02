# ADR 0011 — Deterministic, Versioned, and Replayable Ingestion

- **Status:** ACCEPTED as target architecture (2026-11-26). Implementation and rollout remain open.
- **Date:** 2026-11-26
- **Deciders:** ctharvey
- **Related:** [ADR 0003](0003-event-fold-view-projection-boundary.md),
  [ADR 0004](0004-single-runtime-owner-and-backend-first-access.md),
  [ADR 0005](0005-core-enforced-namespace-isolation.md),
  [ADR 0006](0006-recoverable-sagas-for-cross-store-mutations.md),
  [ADR 0007](0007-evidence-gated-default-off-feature-activation.md),
  [ADR 0009](0009-source-bound-admission-authority.md),
  [ADR 0010](0010-deterministic-canonical-self-identity.md),
  [#469](https://github.com/Archolith/menhir/issues/469).

## Context

Menhir's application and graph have evolved at different rates. New writers, perception rules,
temporal semantics, typed assertions and Views can be introduced without proving that previously
ingested evidence received the same capabilities. A successful application upgrade or a READY
episode is not proof of semantic migration completeness.

Concrete examples include pre-P3 temporal edges without world-end stamps (#268), missing View
embeddings observed in production (#468), and scalar coverage/repair gaps identified by code review
(#929). The extent of historical capability debt is not yet measured. #376 proposes a complementary
fold-parity audit. The existence of these issues does not establish that every old episode needs a
repair.

A full LongMemEval-S ingestion is also expensive: the owner reported approximately USD 6 for 30
cases, or USD 100 for 500 by linear extrapolation. Repeating all model work on each release is
unsustainable for iterative development and undesirable for users with long-lived graphs.
Issue #469 tracks the implementation of selective re-extraction and migration.

## Decision drivers

- Stable, reproducible semantic state from the same evidence and accepted observations.
- Model uncertainty must be contained at explicit interpretation boundaries, not spread into
  deterministic state transitions.
- Preserve correct work across releases; avoid paying again for unchanged stages.
- An upgrade must account for historical evidence, not just new writes.
- Missing coverage must be visible, and absence of a derived artifact must not imply absence of a fact.
- Correction, erasure, isolation, authority and recovery guarantees must survive replay.

## Decision

Menhir adopts versioned, dependency-aware ingestion and treats graph migration readiness as part
of release readiness. **Memory evolves because evidence, accepted observations, or rules change,
not because the same model call happens to be sampled again.**

### 1. Determinism is a semantic contract

For identical retained evidence, accepted observations, effective rules/configuration, relevant
dependency state, ordering and explicit evaluation time, deterministic processing must produce
equivalent semantic results. Equivalence covers facts, identities, provenance, authority,
temporal validity and derived state, not incidental database IDs or operational telemetry.
Stable identities required by existing contracts remain stable.

LLMs and embedding providers can be nondeterministic even with identical requests. Their
outputs are observations or proposals, not authority. An **accepted observation** in this ADR
means a validated, source-grounded perception artifact eligible for downstream evaluation;
acceptance at this boundary is not semantic admission under ADR 0009, certification of truth,
or a grant of authority. Grounding and validation are themselves versioned. Other model-dependent
outputs, such as candidate-resolution proposals or vectors, have their own stage contracts;
they are not all perception artifacts or evidence.

Record the permitted reusable artifact and its provenance, and replay it rather than resampling
it unless explicitly invalidated. Preserve the distinction between perception artifacts, admission
receipts, and admitted assertions. A changed admission policy must re-evaluate affected admission
decisions under current source grants; it need not repeat compatible perception. A cached artifact
or historical receipt cannot bypass current admission, source revocation, or erasure. Stable
reproduction is not evidence of factual correctness. Correction remains possible through explicit
supersession, evidence changes or reviewed migration. ADR 0003's deterministic fold boundary
is retained, not relaxed. Existing model-dependent resolution and consolidation decisions are
explicit interpretation seams to inventory and constrain, not newly authorized authority.

### 2. Ingestion is a graph of independently versioned stages

A stage declares its semantic input/output contract, dependencies, compatibility identifier,
and replay or repair behavior. Prefer deterministic transformations and small independently
replayable units. Illustrative boundaries (not a required physical implementation or strict sequence):

- Source capture and provenance.
- Perception: extraction of candidate entities, relationships and typed observations.
- Identity and relationship resolution, admission and temporal interpretation.
- Embedding/index generation.
- Consolidation and reconciliation.
- Deterministic folds, counts and materialized Views.

Split further where meaningful cost, change frequency or ownership boundaries warrant it.
Model-dependent substeps should have separately reusable outputs when safe.

**Graphiti boundary.** The current Archolith fork, distributed as `archolith-graphiti-core`
and imported as `graphiti_core`, performs coupled extraction, resolution, graph writes,
temporal invalidation and embedding work through the Graphiti ingestion path. Menhir owns the
semantic compatibility, policy, and replay contract. Prefer the fork's existing typed extension
points and Menhir extraction/resolution/LLM adapters over a parallel ingestion engine or runtime
monkey-patching. Inventory which seams expose sufficiently complete inputs and outputs for safe
replay. Until a finer boundary is proven, treat coupled operations as one coarse invalidation
and replay unit; never assume an extraction receipt or task trace captures everything necessary
to replay a model decision. Include the exact fork version and relevant hook/policy versions
in the manifest and review their compatibility on upgrades. A fork bump is not automatically
a full re-ingest, nor automatically compatible.

Dependencies may span episodes, entities, namespaces (only where already explicitly permitted),
graph snapshots and time. Cross-episode stateful work needs a defined causal order and conservative
invalidation; do not assume all steps are pure functions of one episode or that a cyclic dependency
can be replayed in arbitrary order. Feedback requires an explicit bounded reconciliation contract.

**Negative and set-valued dependencies matter.** A candidate search, uniqueness decision,
absence check, ranking cutoff or empty result depends on the relevant candidate universe and query
semantics, not only the records returned or chosen. Adding a previously missing candidate or
changing an index can invalidate prior decisions. Declare the scope and revision of those
dependencies, including empty results; when precise dependency tracking is unavailable, invalidate
a conservative partition or replay range. A list of existing graph edges alone is not a complete
dependency proof.

Persist sufficient compatible intermediates, stage receipts and provenance to resume or migrate
without repeating successful work. Record model/provider identity, prompt and contract versions,
effective settings, input/dependency fingerprints, and outcome. Reuse only when the actual
input and dependency contract matches. Model aliases alone are insufficient proof of equivalence.
A transport or refactor change need not invalidate semantic outputs.

Retention is subordinate to privacy and erasure. Do not require indefinite storage of every raw
prompt, response, secret or rejected claim; retain the minimum permitted replay material and record
when it is unavailable. Cached observations and backups must remain namespace-fenced and subject
to deletion and restore safeguards. They are not independent semantic evidence.

### 3. Release transitions preserve valid work

Each affected capability has a compatibility decision and supported migration path. Prefer, in
order:

1. Reuse compatible output unchanged.
2. Apply deterministic schema/data transformations.
3. Rebuild affected downstream projections or indexes; re-embed only where needed.
4. Re-evaluate only affected observations or source episodes at the earliest invalid stage.
5. Propagate invalidation through all dependent work and verify the resulting state.

New capabilities may require scanning retained source evidence even where no prior extraction
exists. A selector based solely on old entities cannot prove coverage of previously missed facts.
If a safe bounded selector or compatibility proof is unavailable, expand the affected scope or
mark it unknown; a full ingest is an explicitly approved last resort, never the default.

Maintain a versioned manifest recording producing release, dependency versions, stage versions,
relevant configuration and migration lineage. The application owns schema definitions; the
manifest records compatibility, not a second hand-maintained schema. Track application version
separately from graph schema and per-capability realization versions. A mixed-version graph must
not claim a single fully current semantic version.

### Repair versus historical replay

These are distinct operations with different guarantees:

- **In-place targeted repair** reconciles affected support against the current, explicitly pinned
  graph state and rules, preserving independent support and current lifecycle decisions. It must
  be idempotent and agree with a clean recomputation of the affected derivation under those same
  inputs and dependency boundaries. It does not inherently reproduce the graph a historical
  ingestion would have produced.
- **Causal-order replay** reconstructs the relevant historical processing prefix or a verified
  compatible checkpoint, then applies affected operations in their declared dependency/arrival
  order with the target rules and compatible observations. Expand the replay scope where an
  earlier change alters later candidate sets, identity resolution or edge invalidation. Compare
  against a clean run with the same initial state, inputs, observations, ordering and rules.

Event time still governs temporal truth and folds under ADR 0003; arrival/processing order
reconstructs the context for stateful interpretation and is not a substitute for event time.
Historical replay must also respect current erasure, source permissions and lifecycle constraints.
If a valid historical context cannot be reconstructed, report the limitation and do not claim
historical equivalence from present-state repair. The migration planner must declare which
guarantee applies, including for mixed-mode migrations.

### 4. Coverage is a first-class graph property

For each enabled capability, track coverage of the relevant source/work units with explicit
outcomes: not evaluated/unknown, evaluated with no applicable output, complete, pending/stale,
failed or blocked. Disabled capabilities are distinct from completed capabilities. A successful
evaluation producing zero outputs is a valid recorded outcome, not a missing receipt.

Coverage must be tied to the relevant source/dependency revision and capability version.
A cursor or READY status alone is not proof of complete processing. The coverage audit should
report per-capability denominators, missing work, failed work, and deterministic versus paid
repair paths. The first adoption step is a read-only historical coverage census; legacy records
without adequate evidence are unknown, not presumed complete or retrospectively declared failed.

Read-side defaults depend on the capability's contract and the affected scope. Invariant-critical
or authoritative paths must fail closed when their required coverage, dependencies or admission
proof is unknown, stale, failed or blocked. Do not assert a complete count, definitive absence,
latest/current value, or authoritative conclusion from an incomplete relevant input set.
Unaffected paths may continue. Advisory recall may return independently valid evidence through an
existing authorized fallback, with explicit partial-coverage metadata and no authority promotion.
Do not present stale projections as current; an explicitly labeled historical read is permitted
only where its existing contract and erasure restrictions allow it. Capabilities may impose
stricter rules, and no fallback may circumvent namespace, admission, privacy or lifecycle gates.

### 5. Migration readiness is a mandatory release gate

Before cutting each release, classify changes against supported predecessor graphs:
compatible/no migration, deterministic migration, re-embedding, targeted model replay, or
explicitly unsupported. A no-change classification needs evidence, not an empty changelog.

Semantic compatibility and operational deployment are separate dimensions. Map the semantic
classification onto the existing app-only versus maintenance deployment contract: compatible
changes may qualify for app-only deployment if the existing mechanical classifier permits it.
A deterministic migration, re-embedding or targeted replay that requires graph writes must
have a reviewed, separately coordinated maintenance path, or a tested deferred path with
safe reads/writes and explicit capability activation gating. Do not assume a container-only
swap authorizes graph mutation; the semantic manifest cannot override the deployment
classifier, production lock or acceptance/rollback contract. Unsupported required upgrades
must be blocked with a documented supported route or explicit incompatibility.

A release that changes stored semantics must include tested migration code and/or an explicit,
safe compatibility path, including any new capability backfill or a supported deferred mode.
The release must establish:

- Upgrade tests against a populated previous supported graph (and supported skipped-version
  paths or a documented sequential upgrade route), not only empty installs.
- A dry-run plan, affected coverage and estimated resource/model cost before execution.
- Idempotent replay and interruption/restart tests, provenance/identity preservation, and
  equivalence checks against clean derivation on representative controls, using the declared
  in-place or causal-order contract. Include new candidates, empty results and cross-episode
  dependencies in invalidation tests.
- A documented compatibility/read policy, rollout order, migration recovery and rollback
  constraints, and operator-visible progress and outstanding work.
- No unsafe automatic paid work: respect explicit cost budgets and approved scope.

Mandatory readiness does not mean every user must finish all optional backfills before using
unaffected capabilities. Required incompatible state must be gated until repaired; deferred
work is marked pending and cannot masquerade as current or complete. Existing authority and
erasure invariants cannot be waived by deferral. Feature activation remains governed by ADR
0007. A release with no safe path for required data is blocked, rather than silently stranding it.

Adoption of the automated release gate is tracked in #469; until implemented, the repository
must not claim it already enforces this contract. The migration implementation and any transition
plan for legacy releases require review. Establish an explicit owner-reviewed transition policy
for existing releases; the target gate is not a claim of retrospective enforcement.

### 6. Repair is governed, recoverable and inspectable

Preserve original episode identity, source time and provenance. Remove or supersede only the
affected support, never unrelated support for shared entities. Rebuild the dependency closure and
publish current results only after validation. A failed or interrupted migration must be distinguishable
from a complete one; coordinate with runtime writers and use recoverable mutation protocols
(ADRs 0004 and 0006). A restore or replay cannot resurrect erased evidence or bypass admission,
namespace or lifecycle restrictions. Rollback is conditional on those constraints, not guaranteed
for irreversible operations.

### 7. Benchmarking uses the same compatibility contract

Keep immutable permitted benchmark snapshots and stage manifests. Retrieval-only experiments
reuse compatible ingestion. Evaluate three independent guarantees:

1. **Deterministic replay:** pin the observations, source/dependency state, order, time and rules;
   require semantic equivalence with no unexplained changes. This is not a statistical model
   quality test. Declare any permitted numeric representation tolerances.
2. **Migration fidelity:** compare migrated state against a clean derivation under the declared
   repair or historical replay contract, including a controlled replay with fixed observations.
   Separately compare against representative fresh-ingest controls to detect model/pipeline drift;
   fresh observations can differ, so predeclare semantic and quality tolerances. Do not use model
   variance to excuse deterministic invariant failures.
3. **Knowledge and retrieval quality:** score against independently grounded expected outcomes
   or held-out benchmark answers. Reproducibility and migration fidelity do not establish truth,
   completeness or recall accuracy.

Periodically check migration drift against clean ingestion and retain a held-out final evaluation.
Report actual calls, costs, coverage, replay mode and unresolved differences. A migrated run is
not silently reported as a fresh end-to-end benchmark.

## Considered alternatives

### Re-ingest all evidence on every release

Rejected as the default. It discards compatible work, increases cost and can change correct
observations solely through model variance. Retained as an explicit fallback where safe selective
replay is impossible.

### Only migrate the database schema

Rejected. Valid labels, indexes and constraints do not establish that old evidence has passed
new semantic processing or that Views are current.

### Cache the finished graph alone

Rejected. Final state omits the boundaries necessary to repair one stage economically and
identify the dependencies of a changed interpretation.

### Keep sampling models until results agree

Rejected as the general replay contract. Agreement can be a perception policy, but it is
neither evidence authority nor a substitute for preserving an accepted result.

## Amendment 2026-12-01: version-to-version migration of captured snapshots

**Context.** The #469 replay foundation proves a captured Graphiti-stage snapshot replays at $0
under the *same* build. Its receipt contract pins the exact fork build and one byte digest over
every fork prompt file, so any fork release, prompt edit, or even a CRLF checkout of the same
release refuses the whole snapshot. That contradicts section 2 ("a fork bump is not
automatically a full re-ingest") and section 3 (reuse compatible output). Owner decision
2026-12-01: the ingest hold stays until a snapshot survives from one version to the next,
paying again only for work whose result-affecting inputs changed.

**Decision.**

1. **Model answers are reused by request.**
   - A recorded answer is reused when the new build sends a request with the same match key.
   - The match key is the request as sent, minus answer-neutral transport fields. Those fields
     are named explicitly and tested: today `service_tier` and the transport `timeout`.
   - The model, messages, response schema, sampling and reasoning parameters, and the endpoint
     stay in the key.
   - Request text carries the upstream state it was built from. A changed answer upstream
     therefore changes the dependent requests downstream, and they are paid. That is the
     dependency propagation of section 3, item 5, for chat stages.
2. **Code runs, it is not compared.**
   - A migration runs the new build's real code on the reused answers.
   - A logic change costs nothing unless it changes a request.
   - Its effect on the graph is accepted as the new version's behaviour, not treated as a
     divergence.
3. **Inputs that do not appear in a request are served only while the namespace is
   source-identical.**
   - This covers search rankings and candidate pools.
   - Source-identical means no call in the namespace has been paid and every verification
     digest has matched. The state is persisted in the run journal.
   - After that point these inputs run live and are recorded.
   - While the namespace is source-identical and the code fingerprint is unchanged, a digest
     mismatch is non-determinism, and the namespace stops (fail closed).
4. **Fingerprints describe rendered prompts, not files.**
   - Each prompt function is fingerprinted by its rendered text over a fixed input. This covers
     Graphiti and Menhir prompts, model-profile instructions and retry text.
   - A dry run uses them to estimate direct and cascade cost before any money is spent.
   - The estimates are not bounds: code effects and retries are counted as they happen.
5. **What still refuses**, and what pays instead:
   - These refuse: source identity, revision and erasure; observation integrity and schema;
     digest-scheme versions; embedding model or dimensions; an incompatible stage contract.
   - Build, prompt, chat-model and settings differences pay for what no longer matches.
   - Model identity is taken from each response, not copied from the old receipt.
6. **A migration's output is a full snapshot.** It writes full observations and receipts under
   the new contract, records `migrated_from` lineage, and is accepted as a migration source.
   Erasure purges every sidecar the run wrote.
7. **Spend is bounded.**
   - Cost is reserved before each paid call against a hard cap, using a versioned price table.
   - Paid answers are kept durably the moment they arrive, so a resume never pays twice.

**Consequences.**
- Same-build replay remains the determinism proof.
- Migration is a separate mode. It does not claim equivalence with the previous version. It
  claims "the new version's result, paying only for changed requests".
- A fresh-ingest control under the new build is compared statistically, because model output
  is not deterministic.
- Snapshots captured before the per-prompt fingerprints exist replay only under their own build.

**Status.** Tracked in #469. Bench-only first. Production execution remains governed by open decision 6.

## Consequences

- Changes to ingestion contracts carry a compatibility, coverage and migration obligation.
- Deterministic replay becomes an independently testable property, reducing recurring model
  spend and isolating stage-level quality regressions.
- Storage, dependency accounting, privacy-safe caching and recovery impose additional engineering
  cost. Prefer existing graph, journal, projection and repair infrastructure.
- Some historical coverage may be unrecoverable because evidence was not captured or was erased;
  this must be reported honestly, not reconstructed from speculation.

## Evidence and implementation tracking

- [#469 — Version-aware ingestion migration](https://github.com/Archolith/menhir/issues/469)
- [#423 — Supported-only cleanup/re-derivation](https://github.com/Archolith/menhir/issues/423) (closed; prior foundation, not an open blocker)
- [#376 — Scalar projection audit](https://github.com/Archolith/menhir/issues/376)
- [#268 — Legacy temporal stamps](https://github.com/Archolith/menhir/issues/268)
- [#468 — View embedding gaps](https://github.com/Archolith/menhir/issues/468)
- [#929 — Incomplete scalar work](https://github.com/Archolith/menhir/issues/929)

## Open owner decisions

1. **Stage boundaries and compatibility:** exact stage granularity, Graphiti seam capability
   inventory, dependency representation and version/fingerprint mechanism.
2. **Replay material and retention:** durable artifact/receipt formats, privacy-safe retention and
   storage budgets.
3. **Historical coverage and repair:** read-only census, legacy backfill scope, and supported
   checkpoint/replay contracts for stateful interpretation.
4. **Release support and adoption:** supported predecessor window, sequential upgrade route,
   transitional gate enforcement and integration with operational deployment classification.
5. **Evaluation and cost:** migration cost limits, control-sample policy, semantic equivalence
   checks and independent quality gates.
6. **Production execution:** rollout sequence, deferred capability read/write policies where
   stricter than the defaults, and recovery operating envelope.

These decisions govern implementation and rollout; accepting this ADR's target invariants does
not itself authorize production backfills, paid replay, or activation of default-off features.

## Non-goals

This ADR does not prescribe a new graph database, one storage format for every stage, byte-identical
fresh LLM outputs, unlimited retention, automatic feature activation, paid benchmark execution,
or an immediate production migration. It does not authorize erasure reversal or weaken existing
source-bound authority. Implementation is owned by #469 and reviewed follow-up work.
