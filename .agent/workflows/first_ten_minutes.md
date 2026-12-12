# First ten minutes

Measures what a new user gets between opening the README and the moment Menhir pays off: a fact
stored in one agent session comes back in a new session without being asked for. The install
check ([`fresh_debian_install.md`](fresh_debian_install.md)) stops at "the server is up and a curl
write and recall work"; this workflow starts from the same clean machine and keeps going.

It is the acceptance test for MVP V2 P2 (`projects/archolith/.agent/plans/menhir-mvp-v2-polish-and-showcase-plan-2026-11-30.md`):
3 commands, under 15 minutes, no manual config edit. It also supplies the "Time to first value"
row of the position assessment with a measured number.

Run it on both platforms:

- **Linux:** the Debian harness, kept running after the install check (below).
- **Windows:** the Hyper-V VM in [`windows_test_vm.md`](windows_test_vm.md), by hand from a
  freshly reverted checkpoint.

macOS is not covered yet (no clean machine); say so when reporting P2.

## Rules

- **Follow the README only.** Do not use knowledge of the code, `.agent/` docs or earlier runs to
  get past a step. If the README does not say how, that step fails, even if you know the fix.
  Note the fix you would have used, then apply it so later steps can still be measured.
- **The clock starts at the README** and stops at the payoff (step 6). Machine prep is not timed.
- **Count everything:** commands typed, files edited by hand, values copied between places,
  windows or terminals opened, docs pages followed beyond the README.
- Use a model. Without one, steps 5-7 cannot pass; a run without one reports "not measured".

## Steps

| # | Step | Pass means |
|---|---|---|
| 1 | Install | The README install line works as written (Windows: system Python or a venv, record which; Debian: the venv path, since the bare line fails there under PEP 668) |
| 2 | Choose a provider | The README alone tells you which `--provider` to pick and which `.env` lines to fill in for your model |
| 3 | Start | `menhir up --compose-neo4j --provider ...` reaches ready; note how long the first start took, including the Neo4j pull and the 92 MB rerank download |
| 4 | Connect a client | One client connected by following the README: the stdio bridge entry, plus `menhir setup --install-claude-hooks` where the client is Claude-compatible. Record every manual config edit (today `menhir setup` does not write MCP client config, per `docs/post-install.md`, so expect at least one) |
| 5 | First real use | In session A, state a preference and a decision in plain words ("we use Postgres 16 for this project; I prefer tabs"). Pass: a memory is written without the user naming a tool |
| 6 | The payoff | Close session A. In a **new** session B, ask something that needs it ("what database are we on?"). Pass: the answer uses the stored fact. **Stop the clock here.** |
| 7 | One count | In session B, say "the deploy failed again" three times across turns, then ask "how many times has the deploy failed?". Pass: the answer is 3, from the counting lane |
| 8 | Surface | Record the tool count the client sees and, where the client shows it, the context the tool schemas cost. P2 targets 12 or fewer |
| 9 | Clean up | Erase the test memories the way the README describes, and confirm the recall now comes back empty |

### Linux: in the Debian harness

The container has no signed-in agent client, so steps 5-7 use the stdio bridge from two separate
processes in place of two agent sessions. That shows the bridge, the default tool tier and
cross-process recall work. It does not show that an agent decides to store and recall by itself;
only the Windows run covers that.

```bash
# Install check with a model, containers kept for this workflow
ssh ubuntu-server 'KEEP=1 LLM_ENV_FILE=~/menhir-fi-llm.env bash -s' < scripts/dev/fresh_debian_install.sh
# Steps 1-3 come from that run's summary.txt. Then, on ubuntu-server:
docker exec -it menhir-fi-<run_id>-os bash
. /opt/menhir-venv/bin/activate
```

Inside the container, for step 4 run `menhir setup --install-claude-hooks --hook-location user`
and check that the hooks file was written. For steps 5-8, run `fastmcp` (a Menhir dependency)
`Client` scripts against `python -m menhir.mcp.server` with `MENHIR_BACKEND_URL` set as the
README shows:

- A first process lists the tools (step 8), then calls `add_memory`.
- A second, new process calls `recall_memories` and checks that the fact comes back (step 6).

The harness has already added tier keys at its restart step, so pass `MENHIR_AGENT_KEY` in the
client env as the README describes. Remove the containers with the command the harness printed.

### Windows: in the VM

Revert, start and open the VM as in `windows_test_vm.md`, then do every step by hand at the VM
console, timing each one in the run log. For steps 4-7 use a real agent client the owner signs in
to inside the VM; Claude Code first, then Codex if time allows. Signing in is the owner's step and
is not timed. Keep `menhir up` running in its own terminal.

## Report

Add a dated line per platform to the results below:

- minutes to the payoff, commands, manual edits and docs pages beyond the README;
- PASS, FAIL or not measured per step;
- every README gap, with the fix you used.

Compare against the P2 target. Map each failure to an open issue (`tea issues --login agent-<client> --state open`;
Menhir's issues are on Forgejo, git.archolith.dev)
and propose new ones for the rest; file them only with the owner's yes.

## Results so far

**2026-12-01, Debian harness** (archolith-menhir 0.3.21, `debian:trixie`, Python 3.13.5,
gpt-6-luna on Flex, text-embedding-3-small; run `20261201T033048Z-2035757`). The stand-in clients
were [`scripts/dev/ftm_client.py`](../../scripts/dev/ftm_client.py) fastmcp scripts, one process per session. The payoff was not timed by
a person.

| # | Result |
|---|---|
| 1 | PASS, 24 s, in a venv |
| 2 | PASS from the README, after this run's fix: it recommended gpt-4o-mini until 2026-12-01, so gpt-6-luna and Flex are now named |
| 3 | PASS, ready in 43 s. **Model calls then FAIL**: a fresh install resolves `openai 3.61.0`. openai 3.x uses `httpx2`, and Menhir passes its old-`httpx` `CachingDNSTransport` into `openai.DefaultAsyncHttpxClient` (`infrastructure/observability.py:753`). Every chat and embedding call raises `AssertionError` (`isinstance(request.stream, AsyncByteStream)`) before reaching the network. The lock and dev environments have openai 2.45.0, so CI never sees it. Same result with gpt-4o-mini. With `pip install "openai>=2.45,<3"`, the README write was `ready`, `entities_linked=2`, in 8.4 s. Fixed in 0.3.22 by bounding openai below 3 (#1108); httpx2 support is #1114 |
| 4 | PARTLY: `menhir setup --install-claude-hooks --hook-location user` wrote the SessionStart, UserPromptSubmit and Stop hooks in 1.3 s. The MCP client entry is still a manual JSON edit |
| 5 | PASS: 5 `add_memory` calls queued in 0.1-0.4 s. Enrichment took 8-14 s each on Flex, in sequence |
| 6 | PASS, via the source-memory lane only: a new process recalled "We use Postgres 16..." at rank 1 in 1.4 s. The knowledge lane returned `candidates_evaluated: 0` although extraction made 4 entities (cause not traced; revisit in #1109) |
| 7 | FAIL: no count. The typed-scalar job logs that it finds no `role='user'` TurnEvidence and does nothing until `add_memory(user_statement=...)` or an evidence hook supplies it. The default install has neither (#1110) |
| 8 | PASS: 11 tools (pinned tools plus `search_tools`/`call_tool`), about 3.3k tokens of schema. Noise: the FastMCP banner on stderr advertises an update to 4.2.6 (Menhir pins `<4`) and a hosted deploy service |
| 9 | PASS: namespace dry-run 14 nodes (10 episodic, 4 entity), deleted 14, recall then empty |

Against the P2 target: install, start and connect took 3 commands (plus the venv on Debian) and
2 manual edits (the model lines in `.env` and the client JSON). The openai failure is fixed in 0.3.22 (#1108). The payoff works only through raw source memories, and counting does not work out
of the box.

**Windows VM:** not run. The VM does not exist yet (`Get-VM` is not available on this desktop, so
Hyper-V is not enabled); the one-time setup in `windows_test_vm.md` is the owner's step.
