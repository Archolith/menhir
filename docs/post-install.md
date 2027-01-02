# Post-install setup

`pip install` makes the Menhir CLI available. A usable installation also needs configuration,
runtime dependencies, an MCP client connection, and whichever optional agent integrations the operator
has explicitly chosen.

If upgrading from Menhir v0.2.3, install into a fresh virtual environment. That version may have
installed upstream `graphiti-core`; current Menhir uses `archolith-graphiti-core==1.0.1.post1`.
Both distributions write the `graphiti_core` package, so an in-place upgrade or later upstream
reinstall can leave mixed files even when `pip check` reports no conflict. From the repository
checkout, a fresh installation is:

```bash
python -m venv .venv
.venv/bin/python -m pip install .
```

On Windows, use `.\.venv\Scripts\python.exe -m pip install .` for the second command. To repair an
existing virtual environment instead, remove both distributions before reinstalling Menhir:

```bash
python -m pip uninstall -y graphiti-core archolith-graphiti-core
python -m pip install .
```

Use that environment's Python for the repair commands. If import fails because
`GraphitiRequestTooLargeError` is missing, the installed `graphiti_core` files do not match the
required fork.

## 1. Finish the safe checkout setup

Run this from the cloned repository:

```bash
menhir setup
menhir setup --check
```

The command is idempotent. It:

- creates `.env` from `.env.example` only when `.env` is absent;
- with `--provider local|openai`, writes a consistent provider block (chat, Graphiti LLM, Graphiti
  embed) and makes sure the provider's URL/model/key lines are present without ever overwriting a
  filled-in secret or custom model. Missing or blank OpenAI models use `gpt-6-luna` and
  `text-embedding-3-small`; local URL/chat defaults match the settings model, while the local
  embedding model still requires operator configuration. Explicit feature opt-outs are preserved.
  With `--compose-neo4j`, points `NEO4J_*` at the root `docker-compose.yml`
  instance (`neo4j/password`).
- with `--backend falkor|neo4j` (and `--falkor-path`), selects the graph backend. Configuration
  follows runtime precedence (`process env > ENV_FILE > <home>/.env`), and `menhir setup` reads,
  writes, and inspects the same active configuration file. On a fresh interactive install (no
  existing active `.env` file and without `--compose-neo4j`), `menhir setup` asks which backend to
  use and suggests `neo4j` as the default on every platform: `neo4j` for Bolt/Docker, or the
  experimental `falkor` for embedded FalkorDBLite with no Docker or Neo4j container. Neo4j is the
  supported default; use Neo4j for data you depend on. FalkorDB ships experimental, and some
  features differ between backends. A backend that is already configured is kept. Any pre-existing
  `.env` file is conservatively preserved as Neo4j unless `MENHIR_GRAPH_BACKEND` is already set;
  switching an existing backend warns that existing memories
  are not migrated and requires interactive confirmation. Conflicting shell overrides
  (`MENHIR_GRAPH_BACKEND` or `MENHIR_FALKOR_PATH` disagreeing with CLI flags) and `--compose-neo4j`
  against an effective Falkor backend are rejected before any file mutation. Choosing `falkor`
  writes `MENHIR_GRAPH_BACKEND=falkor` and an absolute `MENHIR_FALKOR_PATH` (defaulting under
  `MENHIR_STATE_DIR` / `WORKSPACE_ROOT/.agent` / `~/.menhir`, outside the Git checkout), validates
  platform support (`Linux glibc >= 2.34` and WSL2; macOS is offered with a warning as not tested
  or supported, and falkordblite 1.0.0 has macOS wheels for Apple silicon only; native Windows,
  Intel Macs and older Linux must use Neo4j), and offers to install and verify
  `falkordblite==1.0.0` when missing or mismatched
  (non-interactive mode instead prints `pip install "archolith-menhir[falkor]"`).
- configures `core.hooksPath=.githooks` so the repository's pre-push protection is active;
- preserves an existing `.env` and refuses to replace a different Git hooks path without
  `--force-git-hooks`;
- reports the remaining runtime, MCP, and optional capture steps.

Use `--repo PATH` to select a source checkout explicitly. A plain wheel install uses
`MENHIR_STATE_DIR` (default `~/.menhir`) for generated configuration and bundled Neo4j compose.
Git hooks and repository-managed producer scripts require a checkout.

For FalkorDBLite, use an absolute state directory or workspace root. If you previously
used a relative directory, set `MENHIR_FALKOR_PATH` to the absolute path of your
existing `menhir.rdb` before starting. Check the path with `menhir up --check`.
Menhir does not move the database. Shell values, including empty values, mask the
corresponding entries in the selected dotenv file. Unset empty `MENHIR_GRAPH_BACKEND`
and `MENHIR_FALKOR_PATH` variables before Falkor setup. A shell-only database path
applies to that process. To save it for future sessions, pass the same path with
`--falkor-path`. Otherwise setup keeps an existing file setting or writes the default.

The embedded store keeps a write log in the folder `<file>.aof` beside the `.rdb`. A clean stop
folds the log into the `.rdb` and removes the folder, so it normally exists only while Menhir runs
or after a crash. After a crash the folder belongs to the store: keep both together.

Back up the store with Menhir stopped, and copy the folder, if there is one, along with the
`.rdb`. To restore an older `.rdb` after a crash, start Menhir and stop it once, so that no database
server is left running, then remove that folder if it is still there, because the log wins over
the `.rdb`. Also start and stop this version once after a crash before you go back to an older
Menhir, which does not read the log.

After a process crash about the last second of writes can be lost, or more if the disk is slow; a
power cut was not tested. Opening the store needs free disk space for a second copy of the data.
FalkorDB stays experimental.

### Optional FalkorDBLite extra and third-party licenses

`archolith-menhir` is Apache-2.0 and does not bundle or redistribute FalkorDB/Valkey native binaries.
Installing the optional `archolith-menhir[falkor]` extra pulls upstream `falkordblite` (BSD-3-Clause
wrapper) from PyPI, which includes upstream Valkey (BSD-3-Clause) and FalkorDB
(`SSPL-1.0` / `AGPL-3.0-only`) binaries. The wheel's `NOTICE` lists them and the libraries they bundle.

## Configuration across upgrades and opt-outs

Setup copies `.env.example` only when `.env` is absent. A package upgrade or setup rerun does
not merge a newer template into an existing file. `--provider` explicitly selects the provider;
missing or blank model/URL defaults are filled, while custom values and secrets are retained.

For normal startup, process/service environment wins over the selected `.env`, then unset
settings use the installed version's code defaults. `ENV_FILE` selects the file; otherwise
`./.env`, then the state directory's `.env` (`MENHIR_STATE_DIR`, default `~/.menhir`) is read.
`menhir up` otherwise selects its checkout/state `.env`. Removing a setting restores the current code
default, not the previous release's behavior. Fresh and existing installs get the same defaults,
because Menhir has [no separate upgrade policy](https://github.com/Archolith/menhir/issues/168#issuecomment-6509528230),
so an upgrade can turn a feature on. To keep one off, set it to `false` explicitly.
[Turning off a default](default-features.md) lists each switch, what happens to the data the feature
already wrote, and its known gaps.

An empty value counts as unset, so use `false` to turn a feature off; the OAuth scope lists, allowed
algorithms and trusted proxy peers are the exception, where empty means none. A blank auto
merge/delete mode, `MENHIR_STARTUP_SCOPE` or `MENHIR_RUNTIME_MODE` is rejected. An API key of only
spaces counts as unset.

To opt out, set explicit `false` in the selected configuration and remove any conflicting
process/service override, then restart the backend and workers that captured the settings.
For example, the scalar lane (counting reads its state, so turn counting off with it) uses:

```dotenv
MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED=false
```

This stops the lane's model calls and its recall authority. It does not delete stored Views or
undo earlier writes. Retired settings (`feature_flags.RETIRED`, for example
`MENHIR_FRONTIER_SOURCE_MEMORIES`) are ignored: the startup log warns when one is set to false,
and the feature it named stays on or stays removed. Boolean switches accept `true`, `1`, or
`yes` (case-insensitive); `false`, `0`, `no` and unrecognized strings all load as false. A blank
value takes the default, so use explicit `false`, not a blank, to opt out. Commented template lines do not
set values.

Scalar state, scalar history and counting ship on, and they run model calls over captured user
turns from the maintenance scheduler; opt out with `MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED`,
`MENHIR_PERSONAL_MEMORY_SCALAR_HISTORY_ENABLED` and `MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED`
(see [readiness](personal-memory-readiness.md)). Scalar authority follows the scalar lane. Disabling scalar state also hides any existing scalar
history Views in recall; you can still disable history independently. The warden gate is always on. Verifier sync remains opt-in. Before leaving the scalar lane on, read the
known limitations below.
The event-history lane was archived (2026-10-28) and its variables are retired.
The scalar-view echo drop, diversity gate, fact relevance, fusion admission policy and verb facets settings were removed (2026-10-28) and their variables are retired. Disabling a feature stops its gated paths and leaves persisted data in
place; this is not a database rollback. Scalar processing can revisit historical evidence
when enabled or when perceiver versions change. Review namespace/version and historical-data
obligations before activation; do not run a backfill or ingest simply to upgrade the package.
Keep configuration and verified data backups for a separately approved deployment rollback.

**Known limitations in 0.3.22.** The source checks on five scalar kinds (duration, frequency,
weekday, status, boolean) are English patterns, and values stored before 0.3.1 are not rechecked
(#411; see
[source grounding by scalar kind](personal-memory-readiness.md#known-limitation-source-grounding-by-scalar-kind)).
Erasing a memory deletes the entities and fact edges only it supports and blanks shared ones for
re-derivation; data with no recorded provenance is left and the reply says `erased_incomplete`
(#423). Other gaps remain: merged text that was rewritten can stay in another memory (#902), some
older processed copies can stay (#883), claims erased before the fix can be read again (#903), and a
namespace erase leaves history that cannot be matched to a namespace (#895). See
[what deletion does not remove yet](your-data.md#what-deletion-does-not-remove-yet).

### Moving from Neo4j 5

Menhir needs Neo4j 2026.11 or newer. Its first start converts a data volume made by Neo4j 5, and Neo4j cannot
convert it back, so make a backup first.

For the compose container, `menhir up --compose-neo4j` does steps 2-4 below for you: it stops, backs up and
upgrades. Stop Menhir and anything that restarts it first. It must run in a terminal; there is no yes-flag, and it
asks first with the default answer No. It needs free disk space for the data plus the state directory. The backup
goes to a new folder `menhir-backup-<UTC time>` next to the state directory (for example beside `~/.menhir`),
holding `neo4j-data.tar.gz`, `state/`, the compose file and `.env`. The backup holds all your memories and keys,
so keep it private (mode 0700). The command never deletes or restores anything, and running the same command
again after a stop is safe. Keep the backup until you have checked that your memories are there.

The manual steps below remain for every other setup: your own Neo4j, a bind mount with another container, or an
enterprise or variable image. They are for a Linux, macOS or WSL shell and use the container from the compose
file; use your own container's name if it is different.

1. Stop Menhir, and anything that restarts it (a service or watchdog). Do not start the new Menhir version until
   step 5: it refuses to start on a Neo4j older than 2026.11.
2. Back up the database. Use a new folder; it will hold all your memories, so it is readable only by you:

   ```bash
   mkdir -m 700 menhir-backup
   docker stop -t 120 menhir-neo4j
   docker run --rm --volumes-from menhir-neo4j -v "$PWD/menhir-backup:/backup" --entrypoint tar \
     neo4j:5-community czf /backup/neo4j-data.tar.gz -C /data .
   ```

3. Back up Menhir's state directory, because the new version also clears some old records there. It is
   `MENHIR_STATE_DIR`, default `~/.menhir`; [your data](your-data.md) lists files that settings can place
   elsewhere. In a source checkout, copy the checkout's `.env` as well:

   ```bash
   cp -a ~/.menhir menhir-backup/state
   ```

4. Upgrade Menhir, but do not start it. A source checkout's `docker-compose.yml` now names Neo4j 2026.11.0. For
   a package install, set `image: neo4j:2026.11.0-community` in `docker-compose.yml` in the state directory.
   Then run `docker compose up -d` in the folder with that file.
5. Start Menhir. Keep the backup until you have checked that your memories are there.

If Menhir runs in a container and you recreate it, its host name changes and `query_structure` lists your
projects as `OTHER HOST`. Run `ingest_project` on the project's path: the reply lists the project ids it could
be. Run it again with `identity_action="adopt"` and `adopt_project_id` set to the right one. This needs the
operator key.

#### Going back to the old version

This returns to the moment of the backup; anything saved since then is lost. Stop Menhir, then replace the
database with the backup. When the backup came from `menhir up --compose-neo4j`, use its
`menhir-backup-<UTC time>` folder in place of `menhir-backup`: the folder is beside the state directory, so use
`-v "$HOME/menhir-backup-<UTC time>:/backup:ro"` in the first command and
`cp -a "$HOME/menhir-backup-<UTC time>/state" ~/.menhir` in the second. The second command reads the whole backup
first, then **deletes the current database**:

```bash
docker stop -t 120 menhir-neo4j
docker run --rm --volumes-from menhir-neo4j -v "$PWD/menhir-backup:/backup:ro" --entrypoint sh \
  neo4j:5-community -c 'tar tzf /backup/neo4j-data.tar.gz >/dev/null && find /data -mindepth 1 -delete &&
  tar xzf /backup/neo4j-data.tar.gz -C /data'
```

Put the saved state directory back:

```bash
mv ~/.menhir menhir-state-newer
cp -a menhir-backup/state ~/.menhir
```

Then install the Menhir version you had before (`pip install archolith-menhir==0.3.22`, or check out its tag),
set the compose file back to its old image (`neo4j:5-community` in 0.3.22), run `docker compose up -d` and start
Menhir. Do not run the new version's `menhir up --compose-neo4j` before that `docker compose up -d`: the
2026.11 container still exists until then, so the restored data would be converted again without a question. If you changed a client policy for the new version, put the old policy file and
`MENHIR_CLIENT_POLICY_DIGEST` back too.

## 1b. Or do it in one step

`menhir up [--compose-neo4j] [--provider local|openai]` runs the env step above, starts the root
compose Neo4j when asked, waits for Bolt, prints a tier report (each missing capability with the
`.env` key that fixes it), and hands off to `menhir serve`. `menhir up --check` prints the same
report, including the `.env` changes it would make; it writes nothing and leaves nothing running. The steps below
are the same path taken manually.

## 2. Configure and verify the runtime

Edit `.env` for one Neo4j 2026.11 + APOC instance and one supported LLM/embedding configuration. Never put
real credentials in `.env.example` or an agent instruction file.

Then run:

```bash
menhir diagnostics
menhir check
menhir serve
```

`diagnostics` is an offline, redacted configuration snapshot. `check` verifies live dependencies.
Both read `ENV_FILE`, else `.env` in the current directory, else `.env` in the state directory
(`MENHIR_STATE_DIR`, default `~/.menhir`), the same file `serve` uses.
After startup, `/api/health` confirms the process is alive and `/api/ready` confirms its dependencies:

```bash
curl -fsS http://127.0.0.1:8100/api/health
curl -fsS http://127.0.0.1:8100/api/ready
```

The public default port is `8100`. Set `MENHIR_TURNS_URL` and `MENHIR_TOOL_EVENTS_URL` explicitly if
the agent hooks must target another port.

## 3. Register the MCP client

For the supported local MVP path, keep `menhir serve` running and configure the client to launch
`python -m menhir.mcp.server` with `MENHIR_BACKEND_URL=http://127.0.0.1:8100` in the client's
environment. Use the Python installation that contains Menhir. If the backend has tier keys,
pass its `MENHIR_AGENT_KEY` to the client too. The [stdio client example](../README.md#connect-an-mcp-client)
shows both settings. The stdio bridge connects to the running backend; it does not start one.

HTTP-capable clients can also connect to `http://127.0.0.1:8100/mcp-http`. When authentication is
enabled, use a credential with the smallest tier the client needs.

Client schemas and credential stores differ, so `menhir setup` does not rewrite MCP client config.
Validate the connection by listing tools, calling `query_structure` with `query_type="projects"`, and
using a read-only health or recall operation before enabling writes.

## 4. Install agent lifecycle hooks deliberately

Menhir has two separate hook families.

### Recall and checkpoint hooks

These package-native hooks inject bootstrap recall, post-compaction recall, and end-of-turn save nudges
into a Claude-compatible hook host:

```bash
menhir setup --install-claude-hooks --hook-location project --workspace <registered-workspace-key>
```

For a user-wide install, omit the workspace because user hooks are intentionally general-only:

```bash
menhir setup --install-claude-hooks --hook-location user
```

The standalone equivalent is `menhir hook install`. Re-running either command replaces only Menhir's
own entries and preserves unrelated hooks. Malformed JSON is rejected rather than overwritten.

`menhir setup --install-claude-hooks` also asks whether to install the packaged turn-capture hook
(`menhir hook run --event capture` on `UserPromptSubmit`). It records what you type, keeping only
prompts that match a keyword filter (numbers, dates, "I have", "we decided", "again", "failed" and
similar), scrubs secrets, and writes them to your own Menhir as user statements, in the same
workspace the recall hook reads (`MENHIR_TURN_NAMESPACE` when the hook has none). The capture
hook gives up after 5 seconds if the graph does not answer, so a down database never holds up a
prompt. Counting and current-value answers are built only from user statements, so without this hook (or agents passing
`user_statement` to `add_memory`) they stay empty. Pass `--capture-turns` or `--no-capture-turns` to
skip the question; non-interactive runs keep the current choice (off on a first install). `menhir hook install --capture-turns` does the
same, and `menhir hook uninstall` removes it with the other Menhir hooks.

If `MENHIR_CLIENT_NAMESPACES` pins this client, the recall, post-compact and capture hooks read and
write only the pinned namespace, as a pinned client's MCP calls do; `--workspace` still picks which
flagged pins load at startup. The hooks look the pin up by `MENHIR_CLIENT_NAME` (default
`claude-code`), so it must match the client name the server pins, and both variables must be in
the hooks' environment.

Hooks that go through a running server (FalkorDB with `MENHIR_BACKEND_URL` set, or Neo4j when recall
falls back to the server) also send that name, which must be plain ASCII. On a server with a static
API key, once any client has a pin or a tool list, the server refuses hooks whose name is not listed
in `MENHIR_CLIENT_NAMESPACES`, `MENHIR_CLIENT_TOOLS` or `MENHIR_KNOWN_CLIENTS`.

The server also refuses hooks whose name is in `MENHIR_CLIENT_TOOLS`, with or without an API key.
Give those hooks their own `MENHIR_CLIENT_NAME`, add it to the server's `MENHIR_KNOWN_CLIENTS`, and
pin it like the agent if the agent is pinned. Set the name only in the hooks' environment: in a
`.env` the agent also reads, it can rename the agent and drop its tool list.

Hooks honor an explicit `ENV_FILE`, otherwise they look for
the Menhir source checkout's `.env` and then the state directory's `.env`. They skip
unrelated working-directory dotenv files. Hooks require an absolute `ENV_FILE`
after expanding `~`. Use the same absolute path for the server and hooks.

### Evidence and file-event producers

The packaged turn-capture hook described above is the one capture hook setup offers, and it asks first.
The producers in this section are separate scripts.

TurnEvidence, memory-admission, file-event, and policy-guard producers are privacy- or policy-relevant
and are not silently enabled by setup. Review and install only the integrations you want:

- Claude Code and Codex: [`scripts/hooks/README.md`](../scripts/hooks/README.md)
- OpenCode: [`scripts/opencode-plugin/README.md`](../scripts/opencode-plugin/README.md)
- event and privacy contracts: [`turn-evidence-producers.md`](turn-evidence-producers.md) and
  [`hook-center-tool-events.md`](hook-center-tool-events.md)

Run each producer's `--health` and `--dry-run` checks before live use. The producers fail open, do not
call an LLM, and must never block the host agent.

### Hermes Agent memory provider (optional)

To use Menhir for automatic context recall and explicit agent-requested memories in Hermes Agent,
install the standalone directory provider in
[`integrations/hermes/menhir`](../integrations/hermes/menhir/README.md). It uses the existing REST
API, supports profile-scoped credentials and namespaces, and does **not** upload full Hermes
transcripts. Writes are disabled until deliberately enabled, and then require a separate
user-authored approval message for each episode. The provider is separate from the
Claude/Codex/OpenCode evidence producers above.

## 5. Optional Windows service persistence

To start and monitor Menhir after login:

```powershell
menhir setup --install-watchdog
```

This installs the `menhir-watchdog` scheduled task through `scripts/start-server.ps1`. It is opt-in
because it changes login-time behavior. Inspect it with:

```powershell
.\scripts\start-server.ps1 status
```

Remove it with `.\scripts\start-server.ps1 uninstall-task`.

## 5b. Remote structure sync (code the server cannot see)

When the server can read your checkout, use `ingest_project` directly. The server scans
in process and writes the local structure graph without uploading anything.

### Send structural metadata only

For a remote server, preview the JSON locally before you send it. You can also use the
[standalone scanner](../scanner/README.md) without installing the server.

```powershell
menhir sync . --check --observation
```

Review the paths, symbol names, routes and dependencies for sensitive information.
The preview carries the scan as the server would build it, including signatures, the first
line of docstrings, file descriptions and the project description taken from your README.
A signature ends where the declaration's body begins; a bodyless declaration keeps its first
source line. No file contents, source bodies or absolute checkout paths are sent.
Inside a Git work tree (a linked worktree included) the scan covers tracked files with local
edits plus untracked files Git does not ignore. Outside Git, or in a directory the enclosing
work tree ignores, the scanner walks the directory using the root's own `.gitignore`. Secret-named
files (`.env`, private keys), symlinks and junctions, unrepresentable or case-colliding names and
files over 2 MB are omitted and counted, never sent, and the same rules apply to
`ingest_project` on the server. Keep redirected output outside the project.

To send metadata to a server with `MENHIR_SNAPSHOT_RECEIVE_MODE=receive`, configure
`MENHIR_BACKEND_URL` and a key of at least agent tier locally (the observation tools are
agent tier). Choose a project key with
1 to 128 ASCII letters, digits, underscores or hyphens.

```powershell
menhir sync . --send-observation my_project
```

This scans again, so changes since preview are included. The send carries an
envelope — the host label, the scan root path and the scan start time in Unix
nanoseconds — and accepts `--name` to set the project name (default: the
directory name) and `--host-label` to set the host label (default: your
sanitized hostname). The server checks the format and digest, and then applies
the observation to the structure graph: a validated send publishes the project
and makes it searchable, rather than only staging a temporary receipt. If the
server lacks observation support, the command stops. It never retries with a
source archive.

Once applied, the project identity is bound to the remote host
(`remote:<host-label>`). The server's structure watcher, background symbol
rescan and Beacon evidence capture skip such a remote project, and local
ingest refuses it; it is updated only by sending a newer observation. Ordering
is never-backwards: an observation whose scan start is not after the last
applied one is refused as stale, so re-send a fresh scan rather than an older
preview.

### Send a source archive

**Plain `menhir sync` sends source files for temporary storage.**

To preview a source archive locally, run

```powershell
menhir sync . --check
```

It reports what a sync would upload -- file count, content bytes, an archive size bound, the tree
digest, deletions, what is deliberately omitted, and anything refused -- and it makes no network
call and writes no archive. Only files git tracks are considered, taken from your working tree, so
uncommitted edits show up and ignored files never do.

By default a sync sends only what the structure scanner reads: code (but not shell scripts),
dependency and build manifests (`pyproject.toml`, `package.json`, `requirements*.txt`, lock files
and the like), READMEs, `CLAUDE.md` and `.gitignore`. Other tracked files -- config, data, other
docs, a tracked `.env` -- stay on your machine and are listed in the preview as kept. Only files
git tracks are ever sent; listing a tracked file in `.gitignore` does not keep it local, so to
keep one of the default files out, stop tracking it with `git rm --cached`. To send more, list them in a
`.menhir-sync` file at the repository root, one pattern per line in `.gitignore` syntax. Git
itself matches them, so they mean exactly what they would in a `.gitignore`: `*.yaml` matches
that name in any directory, `deploy/*.json` matches from the root without crossing into
subdirectories, `deploy/**` takes everything under `deploy/`, `docs/` takes everything under any
`docs/` directory, and `/config.yaml` (or `./config.yaml`) only the root file. A `!` line is
refused, because the list only adds files, a pattern may hold at most eight `**`, and one file may
have only one approval line.

Every file that would be sent is still checked. A private key, a cloud or Git credential file,
Terraform state, anything under `.ssh/`, `.aws/`, `.azure/`, `.gnupg/`, `.secrets/`,
`.config/gcloud/` or `.config/gh/`, and any file that contains a private key, an AWS access key
id or a common access token (GitHub, GitLab, Slack, Stripe, Anthropic, OpenAI, Google) blocks the
sync rather than being sent.

If a matched file is genuinely safe to send, such as a test fixture, approve it:
`menhir sync --approve <file>` prints a line `approve sha256:<digest> <path>` for you to add to
`.menhir-sync`; Menhir does not edit that file itself. The approval covers those exact contents.
Any edit to the file voids it, and the next sync refuses the file again until you look at it and
approve it once more. An approval only lets a file past the secret checks: the file must also be
one a sync sends, by default or through a pattern. Commit `.menhir-sync` so reviewers see every
approval. To send a matched file once without recording anything, add
`--allow-path <path>` to that run instead. Either way the server is told which paths you approved.
A fixture that builds its fake token at runtime (`"ghp_" + "..."`) needs no approval.

The content check is a backstop, not a guarantee: it recognises the common ways a key or token is
written, but not every encoding. What you add to `.menhir-sync` is the real decision, so list
config or data only when you know what is in it.

Plain `menhir sync` uploads the archive to `MENHIR_BACKEND_URL` using `MENHIR_OPERATOR_KEY`
if the plan passes the checks. The server keeps the archive tools disabled by default.
For source archives, `MENHIR_SNAPSHOT_RECEIVE_MODE` enables staging when set to
`receive`, `staging`, `shadow` or `write`. A `SEALED` receipt confirms transfer.
The server leaves the ZIP unopened and never updates the graph from it.

`menhir sync --send-observation` (and the standalone `menhir-scanner --send-observation`) targets the
agent-tier observation tools, so an agent key is enough: it uses `MENHIR_AGENT_KEY`, then (CLI only)
`MENHIR_API_KEY`, then `MENHIR_OPERATOR_KEY`. Only the source-archive upload above needs the operator key.

## 5c. Which tools are actually used (`menhir tool-usage`)

`menhir tool-usage` reports per-tool and per-client MCP call counts from the local telemetry
sidecar, including registered tools with zero calls, to inform tool-surface pruning. It is read-only
and needs no running server. Options: `--since-hours N` (default 720, at most 87600 = 10 years),
`--by tool|client`, `--json`, `--all-operations`. Only `kind = tool` events count towards a
registered tool; `--all-operations` lists everything else that was recorded, with its kind. For a
hosted deployment run it inside the app container, e.g. `docker exec <app container> menhir tool-usage`.

"No calls" only means "no calls recorded". The sidecar prunes `mcp_events` after
`MENHIR_TELEMETRY_OBSERVABILITY_RETENTION_DAYS` (default 30 days), and a new or recently reset
database has little history. When the requested window starts before the oldest recorded event, the
text summary says where the history actually begins. Read the report only as far back as that.
Failures (missing, locked, unreadable or not-yet-migrated database) print one line to stderr and
exit 1, so `--json` output on stdout is always either the report or empty.

### Optional audit links in file blast radius

By default, `query_structure(query_type="blast_radius")` returns the ordinary graph
answer. File queries can also show which audit units own, watch, test or cite a
changed path. The theorem selector stays separate.

On the MCP host, use an operator-controlled Menhir state directory outside the
checkout. Set `MENHIR_STATE_DIR` explicitly if the default points into a workspace.
Create `impact-providers.json` there with the exact indexed project name.

```json
{
  "projects": {
    "menhir": [
      {"type": "menhir_audit", "enabled": true, "snapshot": "audit-links.json"}
    ]
  }
}
```

From a trusted Menhir checkout with the audit registry, run the following command
at the clean commit used for ingestion. Capture stdout as UTF-8 in a temporary
file and replace `audit-links.json` in the state directory only on success.

```sh
python -m scripts.section_audit --ref HEAD export-impact > audit-links.tmp
```

Restart the MCP host after configuration changes. Refresh the snapshot after
each new indexed commit. Publish by atomic replacement. Each enabled file query
reads the current bytes and rechecks the indexed revision. The host reuses up
to two decoded snapshots of at most 1 MiB each when the bytes match exactly.
Larger snapshots up to 16 MiB are decoded per request. A missing or malformed
file makes the provider unavailable even if a previous copy was cached. Use a
simple JSON filename with letters, digits, underscores or hyphens. Keep exports
private because they list all tracked paths. The server reads data only.
Additional systems can implement `ImpactProvider` and register their factory in
the host's `PROVIDERS` mapping. Configuration cannot load executable plugins.

A complete empty result covers only declared links at the indexed revision.
Citations include unsuperseded reviews and say nothing about whether those
reviews are current. Use `section_audit report` to check review freshness.
Dirty, incomplete or unknown indexes, revision mismatches and missing paths
cannot establish absence. Provider failures leave the graph answer intact.
Limits are 64 KiB of configuration, eight enabled providers per project, a
two-second response budget per provider, 16 MiB per audit export and 25 displayed
links per page. Each page shows displayed and total links plus the number of
requested paths present in the export. Repeat the same file blast radius query
with the returned `audit_cursor` until no cursor is returned. The graph answer
repeats. Links follow request path order and then unit ID. Restart without the
cursor after a project, path order, revision or snapshot change. Paginated
results remain partial and omit ranked suggestions on every page.

A timeout stops waiting for the worker. It cannot interrupt a blocked
filesystem read, so keep snapshots on local storage.

#### Optional ranked test suggestions

To add up to three review suggestions to file blast radius, generate a snapshot
with history from the trusted checkout and publish it as described above.

```sh
python -m scripts.section_audit --ref HEAD export-impact --test-history > audit-links.tmp
```

Set `"suggest_tests": true` alongside `"enabled": true` in the
`menhir_audit` entry and restart the MCP host. Omit the new option to keep
the original audit response. Automatic test selection and `affected_tests`
are unchanged. The server reads the snapshot without executing Git.

The export includes relative commit positions for owned and test paths in
the latest 5,000 non-merge commits reachable from the pinned revision. It
uses locally available history without following renames. Keep the file
private, since it can reveal which files changed together.

For a complete audit match, the provider considers Python `tests/**/test_*.py`
files declared by owning units. It excludes input files and tests already
named in the graph answer. A candidate must have changed alongside an input
in the latest 80 commits touching those inputs. Recent matches weigh more.
Filename similarity and then path break ties. Each suggestion includes its
unit and shared commit count. Missing history is reported separately. No
suggestions appear for stale or partial audit results. An empty list cannot
rule out other relevant tests.

## 6. Give agents the operating contract

Use [`agent-usage.md`](agent-usage.md) as the explanation and copy
[`templates/AGENTS.menhir.md`](templates/AGENTS.menhir.md) into a consumer repository's agent
instructions. Replace the placeholder workspace and project keys instead of asking agents to infer them.

Finally, ingest each code repository before trusting empty structural results:

```text
ingest_project(path="<absolute-repository-path>", name="<project-key>")
query_structure(query_type="projects")
```

Local scans keep up to 150,000 eligible files. Set `MENHIR_STRUCTURE_MAX_FILES` to a smaller
positive number to lower this limit. Remote observation uploads keep up to 5,000 files.
When the file limit binds, check `partial_index` before treating a missing path as evidence.

For Lean 4, scan the Lake project root. A header such as `public import Algebra.Basic` links
the importing file to `Algebra/Basic.lean` when both are indexed in the same package.
Menhir records explicit `theorem` and `lemma` declarations as symbols, including their source
line and lexical namespace. A file links to each of these symbols through `DEFINES`.
This source index assumes the default layout. It skips external packages, custom Lake
source mappings and implicit imports. It does not compile proofs, expand macros or trace
which declarations each proof uses.

Lean scans use four concurrent file readers. Set `MENHIR_LEAN_READERS=1` for serial
reads or choose up to eight. Graph transactions remain ordered. On large local projects,
`function_folders=["."]` requests all declarations under the root in one scan and may use
substantial memory. The normal symbol budget still applies without that option.

A very large repository has more functions than one scan keeps by default (100,000). The server then
fills in the rest by itself, some folders at a time: first those with recent commits or uncommitted
edits, then those that other code uses most. To have the folders you work in right away, name them:

```text
ingest_project(path="<absolute-repository-path>", function_folders=["kernel", "mm"])
```

Within the file budget, supported imports and test links are indexed from the start.
A query for functions that are not indexed yet says so, instead of answering that there are none, and has them filled in next: ask again a few minutes
later. `query_structure` also names the folders that still miss functions, because it cannot list a call
from there. The fill goes on after a restart, makes way for
other scans of the project, and pauses while the computer is short of memory; `query_structure` says so.
It reads and stores the whole repository in the end, so it needs time, memory and disk space.
Python extraction stops after the top-level declaration that reaches 256 symbols.
A class keeps all its direct methods, so the total may exceed 256. When the limit
leaves definitions out, the scanner logs the indexed, total and omitted counts.
The Tree-sitter limit remains 200 functions per file.

To keep only the functions of the folders you name, set `MENHIR_STRUCTURE_FILL_ENABLED=false` for the server
and run `ingest_project` with them. Each such call replaces the earlier choice. `["."]` keeps every folder at
once, and `[]` goes back to the default. The fill also needs `MENHIR_STRUCTURE_WATCHER_ENABLED`, which is on
by default.
