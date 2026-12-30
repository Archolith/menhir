# Menhir

[![Tests](https://github.com/Archolith/menhir/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Archolith/menhir/actions/workflows/tests.yml)
[![PyPI](https://img.shields.io/pypi/v/archolith-menhir?label=pypi)](https://pypi.org/project/archolith-menhir/)
[![Python](https://img.shields.io/badge/python-3.12%2B-3776ab)](https://pypi.org/project/archolith-menhir/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![beacon](https://img.shields.io/endpoint?url=https%3A%2F%2Fmenhir.archolith.dev%2Fv1%2Fbadge.json)](https://menhir.archolith.dev/.well-known/archolith-beacon)
[![Install in VS Code](https://img.shields.io/badge/VS_Code-Add_Menhir_beacon-0098FF?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=menhir-beacon&config=%7B%22type%22%3A%22http%22%2C%22url%22%3A%22https%3A%2F%2Fmenhir.archolith.dev%2Fmcp%22%7D)
[![Add to Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=menhir-beacon&config=eyJ1cmwiOiJodHRwczovL21lbmhpci5hcmNob2xpdGguZGV2L21jcCJ9)

> Git records what changed. Menhir records why an agent acted, where the evidence came
> from, whether it is still current, and which code and tests carry the impact.

Menhir is an evidence and code-intelligence service for coding agents. It joins source
episodes, governed knowledge, engineering artifacts, repository structure, callers, and
tests in one [Neo4j](https://neo4j.com/) graph. Paths and attached Git diffs connect
decisions, failed approaches, plans, and handoffs to the code they concern.

[Graphiti](https://github.com/getzep/graphiti) handles entity extraction and graph search.
Menhir adds repository indexing, coverage-aware impact analysis, provenance inspection,
current and historical lifecycle policy, typed state, artifact governance, and scoped
client authority. [Model Context Protocol](https://modelcontextprotocol.io/) is one access
surface alongside REST and a stdio bridge; it is not the product category.

The current package version is `0.3.22`. Menhir is built for a single operator, requires
Python 3.12 or newer, and is designed for local or operator-controlled deployment. Read the
[known limitations](#known-limitations) before relying on it for personal memory.

[Quick start](#quick-start) | [Agent workflow](#a-coding-loop) |
[Blast radius](#code-graph-and-blast-radius) |
[Governance](#governance-and-currentness) | [Evaluation](#evaluation-posture) |
[Security](#security-and-privacy) | [Project beacon](https://menhir.archolith.dev/.well-known/archolith-beacon)

Coding agents can read this project's documented knowledge, meaning its purpose, guardrails,
decisions and docs, from its public [Beacon](https://github.com/Archolith/beacon) at
`https://menhir.archolith.dev/mcp` (Streamable HTTP, read-only, no auth). It serves this
repository's published docs only. It is not a Menhir memory server and holds no one's memory.
Menhir acting as a memory provider for Beacon (`get_beacon_evidence`, `menhir beacon generate`)
is deferred until after the MVP (#120) and is not part of the supported MVP surface.

## Why Menhir is useful for agentic coding

Menhir makes agent context inspectable. A result can carry the source episode behind a
claim, the files it belongs to, its current or superseded state, the code and tests
affected by a change, and an advisory warning when a code anchor may be stale.

| Capability | What the coding agent gets | Availability |
|------------|----------------------------|--------------|
| Structural code graph | Files, symbols, imports, calls, tests, endpoints, dependencies, and cross-project references | Shipped |
| Coverage-aware change analysis | Direct and transitive dependents, function callers, affected tests, and related evidence; incomplete indexes produce caveats instead of a false "safe" result | Shipped |
| Code-linked evidence | Memories anchored to repository paths found in their narrative or attached Git diff, with source episodes retained for inspection | Shipped |
| Governed knowledge | Review-only candidates, persistent knowledge, operator-designated authority, conflicts, superseded history, and provenance expansion | Shipped |
| Engineering artifacts | Plans, reviews, investigations, implementation reports, and handoffs with typed status and relationships | Shipped |
| Typed temporal state | Immutable assertions with valid and learned time folded into rebuildable current-state and history Views | Shipped, on by default (see [known limitations](#known-limitations)) |
| Agent evidence producers | Prompt and file-event hooks that capture bounded durable evidence without storing full transcripts or file contents | Optional |
| Release provenance | Strict manifests bind reviewed source commits, build artifacts, installed destinations, policies, and security-review authority | Deployment tooling |

The result is a trace an operator can inspect rather than a context blob an agent must
trust:

```text
source episode or artifact
  -> governed memory or typed assertion
  -> provenance and lifecycle state
  -> repository path and Git evidence
  -> callers, dependents, and affected tests
```

### How the pieces connect

These diagrams follow one synthetic authentication change from agent evidence through
governed memory, code structure, and blast-radius context.

![Menhir preserves agent evidence while governing candidate, current, and historical memory](docs/assets/menhir-01-governed-memory.png)

![Menhir joins governed memories to changed files, imports, endpoints, and tests](docs/assets/menhir-02-code-graph.png)

![Menhir follows a changed file through bounded blast-radius analysis into agent-ready context](docs/assets/menhir-03-blast-radius.png)

The structural and semantic entities live in the same Neo4j graph and share project and
namespace boundaries. A client does not have to join independent responses from separate
context systems.

Current development is concentrated on ingest and projection correctness for typed
scalar state. The [typed scalar section](#typed-scalar-memory-and-current-priorities)
explains why that work comes before further retrieval tuning.

### A coding loop

A typical agent session can use Menhir at each stage:

1. Run `ingest_project` to build or refresh the repository graph.
2. Before editing, use `query_structure` for local context, blast radius, and affected
   tests. Pass `file_context` to `recall_memories` to pull in code-linked decisions,
   failures, and constraints. When a design choice or constraint could change the work and
   the repository does not record why, recall the recorded reason and read its source with
   `get_provenance`.
3. During the session, optional hooks can collect durable user-provided evidence and
   mark changed files dirty. Hook failures do not block the coding agent.
4. After the change, attach the Git diff to `add_memory` so new lessons can be anchored
   to touched files. Write each decision with its reason and the alternative rejected; use
   `add_memory_and_track` when the write must be recallable in the same session. Record remaining code work with repository-relative todo locations,
   and update any plan, review, report, or handoff artifacts.

```text
repository scan -> structural code graph
memory + Git diff -> semantic graph -> ANCHORED_TO file
changed file -> blast radius -> affected code + tests + related memories
file event -> stale anchor label -> agent checks the current file
```

Menhir does not infer the editor's active file. The client must pass `file_context`, and
the project must be indexed before structural queries or anchors can be trusted.

## Code graph and blast radius

`ingest_project` indexes repository files, symbols, imports, calls, tests, endpoints,
dependencies, and nested project relationships. A watcher checks indexed projects every
30 minutes using file fingerprints.

`query_structure` can answer local questions about a module, but its more useful coding
queries follow a proposed change through the graph:

- `blast_radius` walks reverse imports transitively, reports function-level callers (for Python,
  also where they are not certain) and cross-project references, maps affected tests, and
  returns memories anchored to the affected files
- `affected_tests` narrows the result to relevant test files and produces a minimal
  `pytest` command
- `context` gathers a file's symbols, imports, importers, tests, and linked memories
- `endpoints`, `dependencies`, `symbols`, and `cross_refs` expose narrower views when an
  agent needs evidence instead of a full impact report

```text
changed module
  -> direct importers and callers
  -> transitive dependents and cross-project references
  -> affected tests
  -> semantic memories attached to the impacted files
```

Negative answers are qualified by index coverage. If a requested path was not indexed,
Menhir refuses to present an empty blast radius as proof that nothing depends on it. It
also distinguishes a stale project root from a current scan. This matters for coding
agents, where an incomplete graph can otherwise turn "not found" into a risky claim of
"safe to change."

## Code-related memory

`add_memory` queues an episode for entity and relationship extraction. During
enrichment, Menhir finds repository paths in the narrative and any attached Git diff,
normalizes those paths, resolves them against the structure graph, and writes
`ANCHORED_TO` relationships. The original episode remains available as provenance.

Recall can then start from code instead of wording alone. Passing `file_context` adds
memories attached to the file, its imports, its importers, and its tests to the candidate
pool even when semantic or lexical search did not find them. Blast-radius results use
the same anchors to put earlier decisions and failures beside the affected code.

An optional file-event hook for Claude Code and Codex observes edit, write, create,
delete, and rename events. It sends the path and optional hash, modification time, Git,
and session metadata, but not file contents or transcripts. If the file changed after a
memory was anchored, recall labels that anchor stale and tells the agent to inspect the
current file. The label is advisory: it does not delete or downrank the memory, rebuild
the project index, or automatically rewrite the anchor. See the
[hook event contract](docs/hook-center-tool-events.md).

Optional TurnEvidence hooks for Claude Code, Codex, and OpenCode inspect user prompts
with deterministic triage. They retain only prompts that look durable enough for later
ingestion, not assistant messages, tool output, or a full transcript. See the
[TurnEvidence producer contract](docs/turn-evidence-producers.md).

## Governance and currentness

Stored text is not treated as equally authoritative. Menhir separates review state,
lifecycle state, and operator authority:

| State | Recall behavior |
|-------|-----------------|
| `CANDIDATE` | Low-trust staging area. Candidates are withheld from recall until a human approves them. |
| `PERSISTENT` | Normal durable memory that remains subject to conflict and lifecycle handling. |
| `PROMOTED` | Operator-designated authority. Only persistent memory can be promoted, and normal merge handling cannot absorb it. Promotion does not independently verify the evidence. |
| Superseded or historical | Kept for audit and historical queries, but omitted from current-belief recall by default. |

`get_provenance` expands a memory or derived View into its source episodes, any attached
first-class evidence, and structural anchor paths. Conflict tools can scan, review, and
explicitly resolve contradictory memories. Removing promoted content requires an
explicit operator override. Namespaces and credential tiers keep projects and client
roles separate within the single-operator trust model.

Menhir also treats engineering documents as `WorkArtifact` objects. Git still owns the
Markdown bytes; Menhir tracks stable identity, type, status, code locations, open
questions, and relationships such as `reviews`, `implements`, `informs`, and
`supersedes`. Supersession moves the old artifact's status and writes the relationship
together, so a later agent does not have to guess which plan or handoff is current.
Repository-relative todo locations use the same rule: paths and optional symbols or line
ranges are normalized, while unresolved references remain unresolved instead of being
guessed.

Some experiments remain opt-in. The
[activation ledger](.agent/default-off-features.md) lists them and the evidence required
before activation; `src/menhir/config/feature_flags.py` is the authority for current defaults.
To turn off something that is on, see [turning off a default](docs/default-features.md).

## Evaluation posture

Menhir uses benchmark evidence as an activation gate. A retained LongMemEval-derived
corpus includes temporal-reasoning and knowledge-update questions. The 0.3.0 release gate ran
on a fresh graph of the 500-question Oracle corpus at the frozen release candidate; retrieval and
LLM-judged answer-quality results are recorded separately in
[tracker #123](https://github.com/Archolith/menhir/issues/123) (Gate E). It did not run the
full-haystack LME-S protocol, so this README quotes no headline score.
[Release evidence](docs/release-evidence.md) lists what was run and what was not.

That evidence has still been operationally useful. Several retrieval experiments were removed
before release (the belief gate, the diversity gate, source-memory pools and the others listed in
`feature_flags.RETIRED`), and the Oracle ranking, intent lens and warden gate are now always on.
See the [evaluation posture](docs/evaluation.md) for publication rules, scope
limits, and the distinction between shipped behavior and research evidence.

## How memory moves through the system

### Ingestion

`add_memory` writes an episode to the queue and returns without waiting for extraction.
A background worker sends it to the configured LLM, merges extracted entities and
relationships into Neo4j, and records scope, provenance, and structural anchors.

```text
episode -> queue -> LLM extraction -> Neo4j merge -> metadata -> structural anchors
```

### Recall

Graphiti supplies candidates using hybrid BM25 and vector search. Menhir reranks them
with semantic similarity, graph adjacency, recency, prominence, and conflict signals.
File-linked candidates can enter through structural context even when they were absent
from the text search results. By default a local cross-encoder
(`cross-encoder/ms-marco-MiniLM-L6-v2`) then reorders the top 50 candidates, and recall
returns at most 7 results when it runs (`MENHIR_RECALL_RERANK_ENABLED`,
`MENHIR_RECALL_RERANK_MAX_RESULTS`).

The repository does not claim that this is universally better than vector-only search.
Retrieval quality still depends on the stored evidence, provider, index coverage, and
tuning.

### Lifecycle

Memories can be session-scoped, persistent, active, compressed, promoted, flagged, or
marked gone. Daily maintenance runs consolidation and decay checks. Eligible inactive
memories may be compressed, and compressed content can be rehydrated when new context
arrives. A direct entity flag protects that entity. Enrichment also links each eligible
extracted entity to its source episode, so flagging or unflagging that episode changes
the entity's automatic retention protection without copying the flag. Promoted
memories receive stronger protection through their separate authority policy.
Existing episodes are not backfilled with these links; their stored entity flags
remain protective.

Automatic transitions from `COMPRESSED` to `GONE` are disabled. The old deletion
threshold did not provide a safe basis for irreversible removal. An operator can still
delete memory manually, while automatic decay favors retention until a replacement
policy is validated.

## Typed scalar memory and current priorities

Recent work has focused on turning grounded statements into typed, auditable state. This
is different from storing another prose summary. The scalar path keeps the original
observation and derives a current value that can be rebuilt:

```text
TurnEvidence
  -> typed scalar perception and admission
  -> immutable TypedAssertion
  -> deterministic fold
  -> ScalarStateView and ScalarHistoryView
```

A typed assertion records the subject, attribute, value, unit, operation, source span,
namespace, and time. The fold can combine an absolute value with later deltas, handle
corrections and supersession, and retain the assertions that contributed to the current
View. `ScalarStateView` represents current state. `ScalarHistoryView` is an advisory
record of changes rather than a competing source of current truth.

The scalar lane, scalar history and counting ship on by default, and recall serves their
Views as authority while the lane is on. They run model calls from the maintenance scheduler,
so each lane keeps a switch for cost. Some scalar kinds are not checked against the source
text; see [known limitations](#known-limitations) and the
[readiness page](docs/personal-memory-readiness.md) for the delay, restart behavior and
opt-out.

These lanes learn only from what the user said, never from an agent's own notes. That evidence
comes from the turn-capture hook, which `menhir setup --install-claude-hooks` offers (or
`--capture-turns`), or from `add_memory` calls that pass the user's exact words as
`user_statement`. Codex and OpenCode have their own capture hook and plugin. Only captured turns, or a candidate an operator approves, can make a value lead recall; values from `user_statement` are
shown as advice. Without either, counts and current values stay empty. The lanes run every
5 minutes, so a count shows up a few minutes after the statements it counts; until then a count
question returns the individual mentions with a note that no total came back. Recall without a
namespace reads totals and current values from the default namespace, where writes without one
land; mentions still come from every namespace. Turns captured with the hook's `--workspace` are
counted in that namespace, so pass it as `namespace=` to get their totals.

### Why ingestion comes first

Menhir treats retrieval as the evidence selector, not the place where missing semantic
structure should be invented. Recall cannot repair a fact that was never extracted, was
bound to the wrong subject or namespace, lost its provenance, or folded into the wrong
current value.

That makes ingest and projection correctness the current priority. The work is ordered
around four questions:

1. Did perception extract the atomic claim from an exact source span?
2. Was the claim admitted, bound, and namespaced correctly?
3. Can the durable assertions deterministically rebuild the expected View?
4. Can replay, repair, and coverage checks account for every assertion and projection?

Retrieval and context presentation come after those checks. This is also why tentative
intent is planned as an ingest-owned assertion and View instead of a recall-time phrase
classifier. Until admitted Intent Views exist, ordinary prose remains general content.

The [typed recall packet decision](.agent/plans/typed-recall-packet-prototype.md) records
the ingest-owned boundary. The
[projection and realization coverage plan](.agent/plans/menhir-projection-realization-coverage-implementation.md)
describes the next reliability and observability work. The
[activation ledger](.agent/default-off-features.md) lists the paths that are shipped but
not enabled by default.

## Interfaces

`menhir serve` starts one long-lived FastAPI process. That process owns the Neo4j pool,
the enrichment queue, and the maintenance scheduler.

| Interface | Default location | Notes |
|-----------|------------------|-------|
| Remote MCP | `http://127.0.0.1:8100/mcp-http` | Streamable HTTP transport |
| REST API | `http://127.0.0.1:8100/api` | Health, readiness, memory, and operator routes |
| Stdio bridge | `python -m menhir.mcp.server` | Trusted local bridge to a running backend |
| Hermes Agent | [`integrations/hermes/menhir`](integrations/hermes/menhir/README.md) | Memory-provider plugin over the REST API; recall is automatic, writes need user approval |

The stdio bridge does not create a second runtime. Set `MENHIR_BACKEND_URL` to the
running HTTP backend before launching it.

Step-by-step setup for Claude Code, Codex, OpenCode and Hermes Agent is on
[archolith.dev](https://archolith.dev/mcp-memory-server.html).

## Quick start

Before you store anything, [`docs/your-data.md`](docs/your-data.md) lists what Menhir keeps, for how long, and how to remove it.

### Prerequisites

- Python 3.12 or newer. On a full OS install check with `python3 --version` (minimal container
  images such as `debian:bookworm` ship no Python at all). It is the default on Debian 13,
  Ubuntu 24.04, Fedora, RHEL/Alma 10, Arch, and Alpine 3.19+. **Debian 12 and Ubuntu 22.04 ship
  3.11 / 3.10 and have no 3.12 in their repositories**; RHEL/Rocky 9 (`dnf install python3.12`)
  and openSUSE Leap (`zypper install python312`) have it as an extra package. On any of these
  the simplest route is [uv](https://docs.astral.sh/uv/): `uv python install 3.12` then
  `uv venv --seed --python 3.12 && source .venv/bin/activate` (`--seed` gives the venv a `pip`;
  uv omits it by default).
- Python 3.15: PyYAML 6.0.3 has no 3.15 wheel yet, so pip builds it from source. That build is
  pure Python and needs no compiler, but it fails under `--only-binary=:all:`. Allow it with
  `--no-binary=pyyaml`, or use 3.12-3.14, where every dependency has a wheel.
- A graph store, one of:
  - **Embedded FalkorDBLite (experimental)**: no Docker and no database server. It comes with the
    `archolith-menhir[falkor]` extra and keeps the graph in one file in the state directory. It
    runs the FalkorDB 6 engine (`falkordblite==1.0.0`; Menhir refuses an older one) and needs
    Python 3.12-3.15 on Linux (x86_64 or aarch64, glibc 2.34 or newer), natively or under WSL2
    (Debian 12, Ubuntu 22.04 and newer). It also has wheels for macOS 12 or newer on Apple
    silicon, which is untested. There is no wheel for native Windows or Intel Macs, and older
    Linux has none either; use Neo4j there (`menhir setup` checks Windows and glibc). FalkorDB
    ships experimental. Neo4j is
    the supported default; use Neo4j for data you depend on. Some features differ between
    backends. The extra pulls upstream FalkorDB and Valkey
    binaries under their own licenses ([post-install](docs/post-install.md)).
  - **Neo4j** 2026.11 or newer with APOC. Neo4j 5 is no longer supported; an existing database
    [upgrades one way](docs/post-install.md#moving-from-neo4j-5).
    `menhir up --compose-neo4j` starts one for you; you need Docker on the machine running
    `menhir` for that, and nothing else.
- a local OpenAI-compatible server (llama.cpp, Ollama, LM Studio, vLLM) or OpenAI

### Install and start

Embedded, with no Docker:

```bash
python -m pip install "archolith-menhir[falkor]"
menhir setup --backend falkor --provider openai   # writes ~/.menhir/.env
# set OPENAI_API_KEY in ~/.menhir/.env, then:
menhir up
```

`menhir setup --backend falkor` writes `MENHIR_GRAPH_BACKEND=falkor` and the absolute path of the
graph file (`MENHIR_FALKOR_PATH`, default `~/.menhir/menhir.rdb`) into `.env` in the state
directory (`MENHIR_STATE_DIR`, default `~/.menhir`). `menhir up` then opens that file itself, so
there is no database to start or wait for. Until the key is set, `menhir up` prints the missing
lines and stops; `menhir up --check` shows the same report without starting anything.

Pick the backend before you store anything: switching later does not move existing memories. If
a `.env` already exists, for example from an earlier `menhir up`, setup treats it as Neo4j and
asks before switching; a script needs `--yes-switch-backend`.

Or with Neo4j:

```bash
python -m pip install archolith-menhir
menhir up --compose-neo4j --provider openai   # Docker on this machine: bundled Neo4j
```

Upgrading from 0.2.3 or earlier? Install into a fresh virtual environment instead of upgrading
in place: older releases may have installed upstream `graphiti-core`, which shares the
`graphiti_core` package with the fork Menhir now uses (see
[post-install](docs/post-install.md)).

No clone, no build tooling, no Git. Configuration lives in `MENHIR_STATE_DIR` (default
`~/.menhir`): `menhir up` creates `.env` there on first run, and `--compose-neo4j` writes the
bundled Neo4j compose file beside it.

`--compose-neo4j` shells out to `docker compose`, so it needs the Docker daemon on the machine
where `menhir` itself runs. Without Docker there, with a Neo4j you already run, or when Menhir
is itself inside a container (start Neo4j as a sibling container instead), skip the flag and
point `.env` at it:

```bash
menhir up --provider openai            # creates .env; edit NEO4J_URI / NEO4J_PASSWORD, re-run
```

For a hosted OpenAI-compatible gateway rather than OpenAI itself, start with `--provider local`
and point the `LOCAL_LLM_*` block at it -- the `LOCAL_` prefix is compatibility, not a
requirement that the URL be local. OpenRouter, for example:

```bash
menhir up --compose-neo4j --provider local     # writes the block, then edit .env:
#   LOCAL_LLM_BASE_URL=https://openrouter.ai/api/v1
#   LOCAL_LLM_API_KEY=sk-or-...
#   LOCAL_LLM_CHAT_MODEL=openai/gpt-6-luna
#   LOCAL_LLM_EMBED_MODEL=openai/text-embedding-3-small
```

`menhir up` creates `.env` (writing the provider block and, with `--compose-neo4j`, the Neo4j
credentials), starts Neo4j with `docker compose` when asked, waits for Bolt, prints a tier
report that names the `.env` key behind anything still missing, and then runs `menhir serve`.
Run from a source checkout it uses that checkout; otherwise `MENHIR_STATE_DIR`. If the
extraction or embedding row is a MISS, `menhir up` stops instead of serving a server that cannot
enrich anything: paste your `OPENAI_API_KEY` (or point `LOCAL_LLM_*` at your model server or a
hosted gateway such as OpenRouter) and run it again. `--allow-degraded` serves anyway, with new
memories queued until the model is reachable. `menhir up --check` prints the same report,
including the `.env` changes it would make; it writes nothing and leaves nothing running. `menhir up` ends in
`menhir serve`, which runs in the foreground until interrupted -- background it yourself when
scripting (`nohup menhir up --compose-neo4j > up.log 2>&1 &`).

Running `menhir` with no arguments prints the same report and the next command; `menhir setup`
ends with it too. Once the server is up, connect a client and run the smoke test below. The
individual steps `up` performs are listed at the end of this section for anyone who needs to
run them by hand.

### What runs by default

- **Rerank model download.** The first time the server starts it downloads the recall
  cross-encoder, about 92 MB, from Hugging Face, then reuses the cached copy. No memory or query
  is sent. Set `MENHIR_RECALL_RERANK_AUTO_DOWNLOAD=false` (or `MENHIR_RECALL_RERANK_ENABLED=false`)
  to skip it; [`docs/your-data.md`](docs/your-data.md#things-that-leave-your-machine) has the
  details.
- **Extra LLM work on enrichment.** Besides entity extraction, three lanes ship on and make their
  own model calls: anchored time (`MENHIR_ANCHORED_TIME_RESOLVER`), typed scalar state
  (`MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED`) and counting
  (`MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED`). With a paid provider these add to the cost of each
  memory. Set any of them to `false` to turn that lane off.
- **Turn capture is opt-in.** `menhir setup --install-claude-hooks` asks before installing the
  hook that records what you type; non-interactive runs leave it off unless `--capture-turns` is
  passed, and a rerun keeps whatever was chosen before. It writes to the hook's workspace, keeps only prompts that match a keyword filter (numbers, dates, "I have", "we
  decided", "again", "failed" and similar), scrubs secrets, and writes to your own Menhir.
  `menhir hook uninstall` removes it.
- **Conflict review.** An hourly scheduler job sends up to 20 newly detected contradictions to
  the LLM for confirmation. It has no separate switch.
- **Source-memory embeddings.** Each memory gets one extra embedding call at ingest, and each
  recall one query-embedding call, for the raw source-memory section. This lane is always on.
- **OpenAI key check.** With the `openai` provider, preflight calls the free `GET /v1/models` to
  verify the key.

### Connect an MCP client

Keep `menhir up` (or `menhir serve`) running, then configure a local MCP client to launch
the stdio bridge with the same Python installation as Menhir. The bridge connects to the
running backend; it does not start one. A fresh loopback install needs no key. With no key, an
agent gets the `core` and `curate` tools: recall, context, memories, todos, conflicts, artifacts
and ingest. It does not get `add_candidate`, `review_candidate`, `review_merge` or `review_split`, the scheduler, lease and enrichment controls, or
client and namespace administration. To give a keyless agent every tool, set
`MENHIR_LOOPBACK_PROFILE=operator` on the backend and in the stdio client's `env`. The CLI is
not affected by this setting. With an agent key, described below, the key's tier decides instead.

```json
{
  "mcpServers": {
    "memory": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "menhir.mcp.server"],
      "env": { "MENHIR_BACKEND_URL": "http://127.0.0.1:8100" }
    }
  }
}
```

Use the absolute path to the Menhir environment's Python if your MCP client launches with
a different one. Set `MENHIR_BACKEND_URL` in the client's environment even when the backend
has its own `.env` file.

Once any tier key is configured, unauthenticated MCP requests are refused. Configure a
distinct `MENHIR_AGENT_KEY` on the backend, restart it, and pass the same value in the stdio
client's `env` alongside `MENHIR_BACKEND_URL`. The agent key gives an automated client its
intended tool tier (the shell snippets in this README are bash; on Windows run them in Git Bash):

```bash
ENV_FILE=${MENHIR_STATE_DIR:-~/.menhir}/.env     # or ./.env in a source checkout
echo "MENHIR_AGENT_KEY=$(openssl rand -hex 24)" >> "$ENV_FILE"
```

```json
{
  "mcpServers": {
    "memory": {
      "type": "stdio",
      "command": "python",
      "args": ["-m", "menhir.mcp.server"],
      "env": {
        "MENHIR_BACKEND_URL": "http://127.0.0.1:8100",
        "MENHIR_AGENT_KEY": "<the MENHIR_AGENT_KEY value>"
      }
    }
  }
}
```

Each configured key must be a distinct value: `_resolve_tier` returns the first match and tries
operator first, so a shared value would silently promote every client holding it to the highest
tier it appears in. Startup refuses that rather than granting it.

The backend also exposes Streamable HTTP at `/mcp-http` for HTTP-capable clients. Local
stdio is the supported MVP client path.

**Check the HTTP endpoint without a client.** Its transport is stateless Streamable HTTP --
no session id is issued or needed -- so one request lists the tools:

```bash
curl -fsS -X POST http://127.0.0.1:8100/mcp-http \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | tail -c 400
```

Expect a JSON-RPC result listing the tools your key's tier can call (with no key configured,
the same `core` and `curate` set the keyless stdio client gets), including `add_memory`,
`recall_memories`, `query_structure`, and `build_context`. A `401` means a key is configured
and the request needs `-H "Authorization: Bearer <key>"`; anything else means the server is not
serving MCP yet -- check `/api/ready` first.

### Or use the REST API

The same write-then-read check over HTTP (`?wait=true` blocks until enrichment finishes;
the bearer is one of the keys above, or omitted on an open loopback bind):

```bash
curl -fsS -X POST "http://127.0.0.1:8100/api/memory?wait=true" \
  -H "Authorization: Bearer <your-key>" -H "Content-Type: application/json" \
  -d '{"episode": "Alice maintains the billing service and deploys it every Friday.", "source": "curl"}'

curl -fsS -X POST http://127.0.0.1:8100/api/recall \
  -H "Authorization: Bearer <your-key>" -H "Content-Type: application/json" \
  -d '{"query": "who maintains the billing service"}'
```

Recall includes memories that are still session-scoped (freshly written, not yet promoted),
once they are processed; recall does not wait, and its `note` says how many are still
waiting. Pass `"include_session": false` to see only promoted knowledge.

With `wait=true` the response reports the terminal state: `status` is `ready`, or `failed` with
`error` and `retry` (`retryable`, `manual_review`, or `terminal`). Write sentences that name two
things and how they relate: a fragment with a single entity and no relationship is refused as
`relationless_extraction` -- a deliberate, non-retryable failure that keeps the graph free of
unlinked nodes -- and small models refuse more readily than large ones.

### Smoke test, then clean up

To prove the whole path without leaving test data behind, write into a throwaway namespace,
recall from it, then delete that namespace. Deleting a single memory removes the episode and
its projections, and deletes or blanks the entities and fact edges extracted from it (see
[known limitations](#known-limitations)). The namespace teardown removes the
namespace's memories, derived graph data, TODOs and WorkArtifacts, but it refuses `default` and
does not remove the shared code-structure graph (see [`docs/your-data.md`](docs/your-data.md)).

Namespace deletion requires the operator tier, and `menhir setup` does not write an operator key
-- `.env` has no `MENHIR_OPERATOR_KEY` line at all, only a comment naming it. Add one, then restart
`menhir up` so the server picks it up. `.env` is in your checkout if you have one, otherwise in
`MENHIR_STATE_DIR` (default `~/.menhir`) -- the path `menhir setup` printed.

**Adding any key ends keyless access.** After the restart the server refuses unauthenticated MCP
requests, so a keyless stdio client you configured above starts getting `401`. Add a
`MENHIR_AGENT_KEY` in the same step (skip that line if you already have one) and put its value
in the client's `env` as shown in [Connect an MCP client](#connect-an-mcp-client), then restart
the client:

```bash
ENV_FILE=${MENHIR_STATE_DIR:-~/.menhir}/.env     # or ./.env in a source checkout
echo "MENHIR_OPERATOR_KEY=$(openssl rand -hex 24)" >> "$ENV_FILE"
grep -q '^MENHIR_AGENT_KEY=' "$ENV_FILE" || echo "MENHIR_AGENT_KEY=$(openssl rand -hex 24)" >> "$ENV_FILE"
grep '^MENHIR_AGENT_KEY=' "$ENV_FILE"            # copy this value into the MCP client's env
```

```bash
KEY=$(grep '^MENHIR_OPERATOR_KEY=' "$ENV_FILE" | cut -d= -f2)
EP=$(curl -fsS -X POST "http://127.0.0.1:8100/api/memory?wait=true"   -H "Authorization: Bearer $KEY" -H "Content-Type: application/json"   -d '{"episode": "Alice maintains the billing service and deploys it every Friday.", "source": "smoke", "namespace": "smoke"}'   | python -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], "entities_linked=%s" % d.get("entities_linked"), d.get("error") or "", file=sys.stderr); print(d["episode_id"])')

curl -fsS -X POST http://127.0.0.1:8100/api/recall   -H "Authorization: Bearer $KEY" -H "Content-Type: application/json"   -d '{"query": "who maintains the billing service", "namespace": "smoke"}'

curl -fsS -X DELETE "http://127.0.0.1:8100/api/namespace/smoke?dry_run=true" -H "Authorization: Bearer $KEY"
curl -fsS -X DELETE "http://127.0.0.1:8100/api/namespace/smoke" -H "Authorization: Bearer $KEY"
```

Expect `ready entities_linked=2` (or more) on stderr from the write, the sentence in the recall
results, a node count from the dry run, and the same count deleted.

`ready entities_linked=0` means enrichment succeeded but the model extracted nothing recallable.
**Use `gpt-6-luna` for extraction**, the `openai` provider's default (`openai/gpt-6-luna` on
OpenRouter). On OpenAI itself, set `MENHIR_OPENAI_SERVICE_TIER=flex` to run it on the Flex tier
at a lower price; Flex can queue, so Menhir gives those requests a longer timeout
(`MENHIR_OPENAI_FLEX_TIMEOUT_S`, default 900 s) and retries Flex capacity errors. Small models are
not a reliable floor: in a small manual check on OpenRouter, `openai/gpt-4.1-nano` often returned
no entities for the test sentences. The same check is available over MCP with `add_memory`,
`recall_memories`, and `delete_namespace`.

### Step by step, and working from a checkout

`menhir up` is the recommended path; these are the commands it runs, for operators who need to
do one of them differently -- an existing Neo4j, a locked-down environment, a debugging
session -- and for anyone working on Menhir itself rather than installing it.

#### Install from source

Only needed to change Menhir. To run it, `pip install archolith-menhir` above is the whole
install. A checkout additionally gives you the annotated `.env.example`, the repository
`docker-compose.yml`, and the managed Git hooks, and `menhir setup` will use them; Git is
required for the clone but not for the dependencies, which all come from PyPI.

```bash
git clone https://github.com/Archolith/menhir.git
cd menhir
python -m pip install .
menhir setup
```

For an editable development install with the PEP 735 development dependency group:

```bash
python -m pip install -e . --group dev
```

The dependency-group command requires pip 25.1 or newer.

Menhir depends on `archolith-graphiti-core`, a fork that installs into the same `graphiti_core`
import package as upstream `graphiti-core`. Installing upstream into the same environment
replaces the fork's files, and uninstalling it afterwards breaks the fork; `pip check` reports
neither. Menhir refuses to build its Graphiti client when the fork's hook parameters are absent
and names the fix: create a clean virtual environment (or uninstall both `graphiti-core` and
`archolith-graphiti-core`) and reinstall Menhir.

`menhir setup` is the idempotent post-install step. It creates `.env` only when missing and,
in a checkout, enables the repository-managed Git hooks without replacing a custom hooks path
(outside a checkout there is no working tree, so that step reports itself skipped).
On a fresh interactive run, setup suggests `neo4j` as the default backend and keeps a backend
that is already configured. Add `--backend falkor` for the experimental embedded store or
`--compose-neo4j` to target the root `docker-compose.yml` Neo4j, and `--provider local|openai`
to write a consistent LLM provider block; re-running never overwrites a filled-in API key or
password.
Run `menhir setup --check` to audit without changing anything. Runtime, MCP client, optional agent
hook, and Windows watchdog steps are listed in [`docs/post-install.md`](docs/post-install.md).

#### Configure

```bash
# Edit .env for your Neo4j and LLM provider.
# If you skipped `menhir setup`: cp .env.example .env
```

The default configuration expects Neo4j and a local OpenAI-compatible model server on
the same machine.

| Variable | Purpose | Default |
|----------|---------|---------|
| `MENHIR_GRAPH_BACKEND` | `neo4j` (supported default), or `falkor` (experimental; some features differ) | `neo4j` |
| `MENHIR_FALKOR_PATH` | Absolute path of the embedded graph file, with `falkor` | `menhir.rdb` in the state directory |
| `NEO4J_URI` | Neo4j connection | `bolt://localhost:7687` |
| `NEO4J_USER` | Neo4j user | `neo4j` |
| `NEO4J_PASSWORD` | Neo4j password | empty |
| `LLM_CHAT_PROVIDER` | `local` (any OpenAI-compatible endpoint, hosted gateways included) or `openai` | `local` |
| `GRAPHITI_LLM_PROVIDER` | Graphiti extraction provider | `local` |
| `GRAPHITI_EMBED_PROVIDER` | Optional separate embedding provider | inherits Graphiti provider |
| `LOCAL_LLM_BASE_URL` | OpenAI-compatible chat endpoint; may be remote despite the name | `http://127.0.0.1:8081/v1` |
| `OPENAI_API_KEY` | Credential used when the provider is `openai` | empty |

See [`.env.example`](.env.example) for model names, separate embedding endpoints, OAuth,
telemetry, and experimental flags.

#### Start Neo4j

With `MENHIR_GRAPH_BACKEND=falkor`, skip this step: Menhir opens the embedded graph file itself.

The root compose file starts a local Neo4j 2026.11.0 instance with APOC. If its data volume was
made by Neo4j 5, the first start upgrades it for good, so
[back it up first](docs/post-install.md#moving-from-neo4j-5):

```bash
docker compose up -d
```

The root compose file uses `neo4j/password`, so set `NEO4J_PASSWORD=password` in `.env`.
To use an existing database, configure it directly:

```dotenv
NEO4J_URI=bolt://neo4j-host:7687
NEO4J_USER=neo4j
NEO4J_PASSWORD=replace-me
```

#### Check and run Menhir

```bash
menhir check
menhir diagnostics
menhir serve
```

`menhir diagnostics --json` reports the redacted local security posture without printing
secrets or connecting to the network or database. Once the server starts, use these
endpoints for process and dependency checks:

```bash
curl -fsS http://127.0.0.1:8100/api/health
curl -fsS http://127.0.0.1:8100/api/ready
```

Other CLI commands include `menhir console` for an interactive shell and
`menhir serve-watch` for a local restart watchdog.

## Docker test stack

The public Compose files are disposable checks for an already built Menhir
image. The full stack uses an isolated Neo4j volume and a configured model
provider; its example uses paid OpenAI extraction and embeddings. For a local
installation from source, follow the setup above and use
`menhir up --compose-neo4j`.

**The image does not build from a plain clone.** `deploy/Dockerfile` installs
from a prepared, hash-verified wheelhouse on a digest-pinned base image. The
release pipeline builds and verifies that image before a Compose check.

```bash
# First load or tag a verified image as menhir:test.
cp deploy/.env.deploy.example deploy/.env.deploy
# Set OPENAI_API_KEY and MENHIR_OPERATOR_KEY in deploy/.env.deploy.
docker compose -f deploy/docker-compose.full.yml up -d
curl -fsS http://127.0.0.1:8099/api/health
```

The compose file publishes Menhir on loopback and enables client tokens. If you run the
image directly with a non-loopback bind, configure authentication or startup will fail.
Do not connect this stack or its tests to a graph that contains data you want to keep.

Two path and networking details matter in Docker:

- `ingest_project` records absolute paths. Mount source code at the same path seen by the
  MCP client if you want `file_context` and structural anchors to match.
- `127.0.0.1` inside a container is the container itself. To use a model server on the
  host, set `LOCAL_LLM_BASE_URL` to an address such as `host.docker.internal`.

See [`deploy/README.md`](deploy/README.md) for client-token bootstrap and image
verification details. Operator-specific production deployment is maintained in
the private `Archolith/menhir-deploy` repository.

## Known limitations

These are known gaps in 0.3.22, each with a planned fix. Smaller gaps in individual features are
listed in [turning off a default](docs/default-features.md):

- **Erasure can leave some derived text behind.** `delete_memory` removes the memory, its
  episode, evidence turns, projections and scalar assertions. Since 0.3.9, entities and facts
  extracted from it are handled by provenance (#423). One only that memory supports is deleted. One
  other memories also support is blanked and re-derived from them. The main gaps:
  - Older data with no recorded provenance is left in place, and the reply says
    `erased_incomplete` (as it does for other steps that could not finish, such as unaddressable
    sidecar rows).
  - Nothing yet verifies that a model-written paraphrase of the erased memory doesn't survive in
    re-derived text.
  - Text that reached another memory through an older chain of merges, or through a duplicate
    merge, can stay there if it was rewritten along the way (#902). Erases that ran before the fix
    are not repaired, so a compressed or woken-up memory saved earlier can still repeat the erased
    text.
  - Older processed copies of an erased memory can stay when their name was changed, when they
    are copies of captured messages, when a namespace erase left them, or when the erase kept no
    record (#883). The cleanup also waits about an hour, and keeps a copy whose name matches a
    live memory.
  - Claims erased before the fix can still be read again from their source turn (#903). Erasing
    a claim or an entity now marks that turn and stops the reread. The turn and its text stay stored.
  - Erasing a namespace now purges history text of items that already left it, but not history
    that cannot be matched to a namespace (#895). A snapshot of a merge or delete still
    unfinished during the erase is also left until a later erase of the same namespace.

  `delete_namespace` removes a namespace's memories, TODOs and WorkArtifacts, but refuses
  `default`. To remove data from `default`, page its ids with `list_namespace_memories` and erase
  them with `delete_memories` (#476). Its TODOs and WorkArtifacts stay. See
  [`docs/your-data.md`](docs/your-data.md).
- **Scalar source checks are pattern-based (#411).** Since 0.3.1, duration, frequency, weekday,
  status and boolean values must be stated in the source and not negated or hedged. The checks
  are English patterns: they drop what they cannot read, and they can miss a misattribution such
  as "my wife is retired" stored as the user's status. Values stored before 0.3.1 are not
  rechecked. See
  [source grounding by scalar kind](docs/personal-memory-readiness.md#known-limitation-source-grounding-by-scalar-kind).
- **Beacon memory provider deferred (#120).** `get_beacon_evidence` and `menhir beacon generate`
  ship but are not part of the supported MVP surface.

## Security and privacy

Menhir is a single-operator service, not a multi-tenant boundary. Run a separate instance
for each operator or trust domain. The full threat model and known limitations are in
[`docs/security-posture.md`](docs/security-posture.md). The full inventory of stored data and
its retention is in [`docs/your-data.md`](docs/your-data.md).

### Namespaces are not tenancy

A **namespace** organizes memory by project or purpose. Passing one scopes recall, context and
listings to that namespace; omitting it searches every namespace. A recall scoped to one
namespace should not surface another namespace's content, because that content is off-topic
for the caller, not because the caller is forbidden to see it. Namespaces are not a privacy
or access boundary.

**Tenancy** would be that boundary: who may read or write which memory, carried by a verified
identity. Menhir does not implement tenancy. It serves one owner and that owner's agents and
bots. Credential tiers limit which tools a client can call, and `MENHIR_CLIENT_NAMESPACES` pins
a named client to one namespace on the server. Neither makes a namespace safe to share with
someone you do not trust; use a separate instance for that.

Some code names say "tenant" (`tenant_scope_cypher`, `canonical_tenant_cypher`,
`core/tenancy.py`). They predate this distinction and mean namespace scope.

With no key configured, the server refuses non-loopback binds. Bypassing that guard with
`MENHIR_ALLOW_INSECURE_REMOTE_NO_AUTH=1` is unsafe and is intended only for an isolated
local lab network.

For OAuth resource-server deployments, follow the
[remote MCP checklist](docs/runbooks/oauth-remote-mcp-checklist.md). It covers metadata,
bearer challenges, query-string credential rejection, and token smoke tests without
claiming compatibility with a particular client.

Installing or starting Menhir does not silently install editor or agent capture hooks. If you enable the
included TurnEvidence hooks, accepted prompts may be stored with working-directory, Git,
and transcript-path metadata. The separate file-event hook stores path and change
metadata without file contents. Review the
[TurnEvidence producer documentation](docs/turn-evidence-producers.md) and
[file-event contract](docs/hook-center-tool-events.md) before using hooks for sensitive
work.

Report vulnerabilities privately as described in [`SECURITY.md`](SECURITY.md). Do not
open a public issue for a security report.

## Selected MCP tools

Menhir registers 77 tools. These are the main entry points; clients can discover the full
set through the MCP gateway.

### Store and retain memory

| Tool | Purpose |
|------|---------|
| `add_memory` | Queue a memory for enrichment |
| `add_memory_and_track` | Queue a memory and wait for processing, returning the observed state transitions |
| `ingest_document` | Ingest a document as memory episodes |
| `add_candidate` | Stage low-trust context for human review without making it recallable. Keyless agents don't get this tool by default |
| `list_candidates` | List staged candidates awaiting review (read-only) |
| `review_candidate` | Approve a candidate (it becomes an ordinary, contradiction-checked memory) or reject it (deleted). Operator tier |
| `review_merge` | Approve (merge) or keep separate a proposed identity pair, or clear a stored keep-separate decision. A merge is reversible with `scripts/unmerge.py`. Operator tier |
| `review_split` | Answer a split suggestion: record that the person is one, clear that record, split the entity into two people, or undo a split. Split and undo preview unless execute=true. Operator tier |
| `flag_memory` | Protect a memory from normal lifecycle decay |
| `promote_memory` | Mark persistent memory as operator-designated authority |
| `delete_memory` | Delete a memory under operator control (entities and facts only that memory supports are deleted, shared ones are blanked and re-derived; see [known limitations](#known-limitations)) |

### Recall and context

| Tool | Purpose |
|------|---------|
| `recall_memories` | Search and rerank memories, with optional file context |
| `recall_context_memories` | Retrieve recent and relevant startup context |
| `recall_history` | List saved memories on a subject in time order, for how something changed |
| `recall_timeline` | Page through a recorded-time thread of memories, with typed scalar histories |
| `read_flagged_memories` | Read memories selected for bootstrap |
| `build_context` | Assemble context within a token budget |
| `get_provenance` | Expand a result into source episodes, evidence, and code anchors |

### Inspect projects and operations

| Tool | Purpose |
|------|---------|
| `ingest_project` | Index a repository's structure |
| `query_structure` | Query code context, blast radius, affected tests, symbols, endpoints, dependencies, and cross-project references |
| `get_enrichment_status` | Inspect one episode's processing state |
| `watch_enrichment` | Monitor enrichment changes |
| `get_episode_trace` | Read queue and telemetry history for an episode |
| `get_memory_stats` | Summarize latency, failures, and queue depth |

### Resolve conflicts

| Tool | Purpose |
|------|---------|
| `list_conflicts` | List grouped contradictions |
| `resolve_conflict` | Keep both memories, replace one, or discard the new one |
| `scan_for_conflicts` | Scan for similarity-based conflict candidates |
| `run_llm_conflict_review` | Ask the configured LLM to review unresolved conflicts |

### Track engineering work

| Tool | Purpose |
|------|---------|
| `add_todo` | Create a todo with an optional normalized code location |
| `list_artifacts` | Find plans, reviews, investigations, reports, and handoffs by type or status |
| `get_artifact` | Read one artifact with its current metadata and Git-backed content |
| `link_artifacts` | Record a typed `reviews`, `implements`, or `informs` relationship |
| `transition_artifact` | Apply a legal status transition for that artifact type |
| `supersede_artifact` | Replace an artifact while updating status and relationship atomically |

The tool set also includes client-token administration, scheduler controls, todo
cleanup, artifact questions, and enrichment repair.

## Retrieval scoring

Menhir combines five signals after candidate retrieval:

```text
score = similarity + alpha*adjacency + beta*recency + gamma*prominence + delta*conflict
```

| Signal | Meaning |
|--------|---------|
| Similarity | Semantic and lexical relevance from Graphiti retrieval |
| Adjacency | Connections to other candidates in the graph |
| Recency | How recently the memory was accessed |
| Prominence | The memory's graph connectivity |
| Conflict | A boost for unresolved contradictions when requested |

Presets named `knowledge`, `recent`, `connected`, `emotional`, and `conflict` adjust the
weights for different recall tasks.

When the cross-encoder rerank is on (the default), it reorders the top 50 blended candidates
and the result is capped at 7 (see [Recall](#recall)).

## Tests

The default pytest run covers the offline suite. Tests marked `online` skip unless
`--run-online` is present. The Beacon tests (`tests/test_beacon_e2e6.py`,
`tests/test_beacon_generation.py`) fail rather than skip unless `MENHIR_TEST_BEACON_PYTHON`
names an absolute Python interpreter that has Beacon installed; CI installs one in a separate
virtualenv. Without it, pass `--deselect` for those two files.

For normal contributor work, do not run the complete suite after every change. Select direct and
affected tests, broaden according to risk, and let the merge queue run the full offline plus supported
graph-backed lanes on the exact commit that becomes `main`. The authoritative selection, escalation, and
reporting policy is [`.agent/workflows/run_and_test.md`](.agent/workflows/run_and_test.md).

```bash
pytest
pytest -m unit
```

The CI graph-backed job uses a disposable Neo4j instance and excludes the small subset
that requires a live LLM:

```bash
docker compose -f docker-compose.test.yml up -d
MENHIR_TEST_NEO4J_URI=bolt://localhost:7688 \
  pytest -m "online and not needs_llm" --run-online
docker compose -f docker-compose.test.yml down -v
```

Online tests run destructive, unscoped graph queries. Never point them at a database that
contains data you want to keep.

### CI and merging

CI tests a change twice: a quick run on every push, and the full suite once before it merges.

**On every push to a pull request:** lint, the quality checks, and only the tests the change can
affect, on Ubuntu with Python 3.12 and against the test databases. `scripts/select_tests.py` picks
them by following imports from each test file to the changed files. Tests that read the repository
itself (censuses, baselines, docs checks) always run. The run's summary names every test file it
left out. It runs everything, on every platform, when it cannot tell what a change affects: shared
test setup, dependencies, a removed file, or a file no test leads to. A docs-only pull request (every
changed file is under `docs/` or `.agent/`, or is a top-level `*.md`) skips the database tests.

**In the merge queue:** the whole suite, with Windows (Python 3.12) and Ubuntu (Python 3.13), on the
exact commit that becomes `main`. A Windows-only failure shows up here, not on the push.

To run everything on a branch before queueing it, start the workflow by hand:

```bash
gh workflow run tests.yml --ref <branch>
```

The stdio E2E campaign runs on `release/*` pull requests, nightly, and by hand. The rules live in
`.github/scripts/pr_scope.sh`. Forgejo has no merge queue, so it runs everything on every push.

Auto-merge is enabled. For a small change, queue the merge when you open the pull request instead
of waiting for CI; GitHub puts it in the merge queue once every required check passes, and a new push
cancels it:

```bash
gh pr merge <number> --auto --merge --match-head-commit "$(git rev-parse HEAD)"
```

## Project layout

```text
src/menhir/
|-- api/             FastAPI routes, authentication, OAuth, and remote MCP
|-- cli/             Command-line interface and hook commands
|-- config/          Environment-backed runtime settings
|-- core/            Runtime construction and service wiring
|-- domain/          Memory models, policies, recall types, and scoring
|-- explorer/        Extraction and shadow-judge lab code used by scripts/
|-- infrastructure/  Neo4j, Graphiti, telemetry, and structure queries
|-- mcp/             MCP tools, resources, contracts, and stdio bridge
`-- services/        Ingestion, recall, lifecycle, conflict, and scheduler logic
```

## License

Menhir is licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for
attribution and [THIRD-PARTY-LICENSES.txt](THIRD-PARTY-LICENSES.txt) for dependency
licenses.

## Contact

For general questions, contact [contact@archolith.dev](mailto:contact@archolith.dev).
Report vulnerabilities privately through the process in [`SECURITY.md`](SECURITY.md).
