# Tasks: Ingest

Use this file when the work is about how memories enter the system, move through enrichment, or are stamped into graph state.

## Common Tasks

### Plan a versioned ingest migration ([ADR 0011](https://github.com/Archolith/menhir/pull/1040))

Slice 1 of [#469](https://github.com/Archolith/menhir/issues/469) delivers a file-only operator
command. It reads a local snapshot manifest, reports the coverage the manifest can substantiate,
and optionally compares it with a target contract. The preserved LongMemEval-S pilot supplies
legacy aggregate evidence. Missing stage receipts stay unknown, including for READY episodes.

The planner uses source identity and namespace, a semantic version and input digest for each stage,
and upstream dependencies to classify potential work. A version change suggests a candidate action
for review. Reuse requires recorded complete coverage and compatible upstream inputs. Keep the
coupled Graphiti path as one unit until its replay seams are proven. This slice has no apply path,
graph schema change, automated manifest producer, or live ingest gate.

Verify with synthetic manifests covering compatible, changed, disabled, incomplete, and unknown
stages, then run the CLI against the preserved pilot without contacting Neo4j or a model.

```bash
menhir ingest-plan SOURCE.json
menhir ingest-plan SOURCE.json TARGET.json
```

Both forms emit JSON. A successful command exit means the report was generated. Check
`compatibility.stage_counts.blocked` and each stage's reason before acting on the report.
The command never opens inventory paths referenced by the manifest.

Native manifests use integer `manifest_schema_version: 1` and require `generation`,
`dataset_sha256`, `namespaces`, the producing `menhir_version` and `graphiti_version`,
`graph_schema_version`, and a `stages` object. See the schema in
[`ingest_manifest.py`](../src/menhir/domain/ingest_manifest.py).
Each stage declares `version` (the semantic contract) and `inputs_sha256` (the digest of applicable
external inputs, such as effective settings, prompt versions, ordering, evaluation time, and the
revision of any relevant candidate universe). An omitted stage or digest without supporting
evidence should never be inferred from a build ID. Omit the whole stage if the contract is unknown.
Record `enabled: false` separately from evaluated coverage.

Source coverage is scoped to that stage, generation, contract and input digest. A reportable
coverage object includes a work `unit`, the `expected` count and `outcomes` counts that sum to
`expected`. Count each unit once as `complete`, `no_output`, `unknown`, `stale`, `failed`, or
`blocked`. Target contracts can omit coverage because they describe the intended state.
The planner groups Graphiti extraction, resolution, and temporal writes as one stage. A blocked
or disabled dependency blocks its enabled downstream stages. Dataset, namespace, or graph schema
changes block reuse. Model-call estimates stay unknown whenever work is proposed or blocked.

The preserved pilot uses `1.0.0-adr0011-baseline`. Its aggregate counts and validation result
are reported as legacy observations. Use that file as the source. It contains no portable proof of
per-stage compatibility.

### Measure whether an ingest/extraction change actually worked
- read first: [workflows/scalar_state_measurement.md](workflows/scalar_state_measurement.md)
- the four-stage coverage matrix (`assertion_emitted` / `subject_bound` / `view_materialized` /
  `fold_correct`) and the live authority A/Bs already exist, in `archolith-bench`, not menhir
- do NOT hand-roll a probe script or scrape enrichment logs to answer this; the gap BETWEEN stages
  is the diagnosis, and an ad-hoc probe cannot produce it

### Understand the ingest path
- read first:
  - `memory.design.ingest`
  - `runtime.shape`
  - `model.episode`
- then open:
  - [memory-ingest-queries.md](memory-ingest-queries.md)
  - [architecture.md](architecture.md)
  - [data_models.md](data_models.md)

### Ingest a project the server cannot see (remote code)

`ingest_project` stats and scans its path **in the server process**, so a hosted Menhir cannot
reach code on a workstation. The replacement is a client-built, sanitized snapshot uploaded over
MCP; the design and phase gates are in
[`plans/menhir-mcp-snapshot-ingest-2026-09-16.md`](plans/menhir-mcp-snapshot-ingest-2026-09-16.md).

What exists today is the local half only:

- `menhir sync --check` reports what a sync would upload. No network call, no archive written.
- `menhir.snapshot.protocol` is the wire contract; treat it as API, not as a helper module.
- Uploading is phase P2 and is gated on measuring the real transport (plan open decision 1).

Two rules to keep in mind before touching this code: the client never states completeness
(`partial_index` is the server's finding, derived from the bytes it extracted), and an omission is
not a deletion -- anything deliberately left out is declared in the manifest, because structure
writes prune.

### Understand memory scope or stamping
- read first:
  - `memory.policy.scope`
  - `memory.policy.graph`
  - `model.entity`
  - `model.episode`
- then open:
  - [memory-policy.md](memory-policy.md)
  - [data_models.md](data_models.md)

### Understand queueing and enrichment tools
- read first:
  - `mcp.group.ingest`
  - `mcp.group.processing`
  - `mcp.tool.add_memory`
  - `mcp.tool.add_memory_and_track`
- then open:
  - [endpoints.md](endpoints.md)

### Understand oversize / invalid-output handling
- read first:
  - `runtime.ops`
  - `memory.design.ingest`
  - `model.episode`
- then open:
  - [retry-policy.yaml](retry-policy.yaml)
  - [architecture.md](architecture.md)
  - [endpoints.md](endpoints.md)

## Machine-Readable Helpers

- [processing-states.yaml](processing-states.yaml)
- [retry-policy.yaml](retry-policy.yaml)
