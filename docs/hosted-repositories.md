# Hosted repositories

A repository can be marked *hosted* by an operator before any checkout of it
is scanned. Hosted state is stored on its own nodes
(`:Repository <-[:ALIAS_OF]- :RepositoryAlias`), keyed by the normalized
remote (`remote_key`: host + non-default port + path, no scheme, no `.git`,
lowercase), so different spellings of one remote are the same repository.
Unhosting touches only the hosted flag; existing projects and their
`:ProjectIdentity` bindings are untouched.

## MCP tools

| Tool | Tier | OAuth scope | Purpose |
| --- | --- | --- | --- |
| `host_repository(remote_url)` | operator | `menhir:admin` | Mark a remote repository hosted. Idempotent: the same remote in any spelling returns the same `repository_id` and never creates a second repository. |
| `unhost_repository(remote_url)` | operator | `menhir:admin` | Mark a hosted repository unhosted (`hosted=false`, `unhosted_at` stamped). Unknown remotes are refused. |
| `list_hosted_repositories(include_unhosted=false)` | readonly | `menhir:read` | List hosted repositories (remote key, repository id, hosted_by/at). Readonly tier follows the existing read/list convention (`list_todos`, `list_artifacts`). |
| `apply_project_observation` | agent | `menhir:write` | Apply a validated client observation, taking `upload_id`. Idempotent per upload: repeating the call returns the stored outcome without applying again. See below. |
| `begin_project_observation`, `put_project_observation_chunk`, `get_project_observation_status`, `abort_project_observation` | agent | `menhir:write` | Stage an observation upload. Require `MENHIR_SNAPSHOT_RECEIVE_MODE=receive`. Each principal may hold at most 512 MiB of staged bytes (reservations plus sealed blobs not yet applied or aborted), and the instance budget is 4 GiB. |

The source-archive snapshot staging tools stay operator tier. The observation tools are agent tier, so
`menhir sync --send-observation` works with `MENHIR_AGENT_KEY` (an operator key also works).

### Who published a project

Every committed structure publication records, on the project's identity and in the same
statement as the publication guard, `last_write_by`, `last_write_source`
(`observation:<upload_id>` for remote applies, the session id for local writes,
`system:watcher` / `system:rescan` for background writes), `last_write_auth` and
`last_write_at` (server time). A refused write leaves the previous attribution untouched.
`query_structure(query_type="projects")` returns these as a `last_write` object (`null`
for a project never attributed). `last_write_auth` is `verified` for a client token or
OAuth identity, `self_declared` under the shared static key (the user id is then a header
the caller chose, so the per-user staged-bytes cap is a fairness limit, not isolation), and
`system` for background writes.

`host_repository` and `unhost_repository` refuse a remote URL that produces
an empty remote key (empty URL, or an invalid port).

## Applying a client observation

A client that cannot be read by the server sends structural metadata instead:
`menhir sync --send-observation PROJECT_KEY` (see
[post-install](post-install.md#send-structural-metadata-only)). The upload now
carries an envelope. `begin_project_observation` requires `host_label`,
`root_path` and `scan_started_at` (a positive integer, Unix nanoseconds) and
takes optional `name`, defaulting to the last component of `root_path`; the
envelope is validated before anything is reserved. After the sealed payload
validates, `apply_project_observation` settles the remote identity from the
envelope and the observation's repository and writes the supplied scan. The
server does not read the client checkout again — the client owns the
filesystem facts.

Apply is refused, with a stable code, when the repository is not hosted
(`observation.unhosted`), when the structure name is owned by another identity
(`observation.name_owned`), when the scan or identity claim has gone stale
(`observation.stale_scan`), when structure writes are frozen
(`observation.frozen`), when the payload is invalid (`observation.invalid`),
when the upload has not been validated (`observation.not_validated`), or when
an apply for the same upload is already running
(`observation.apply_in_progress`).

Ordering is never-backwards. An applied observation records its
`scan_started_at` as the identity's `last_observation_at`; a later apply whose
start is not after the stored value is refused as stale
(`observation.stale_order`, from `StaleObservation`). Local ingest passes no
observation time and is unaffected.

A project applied this way has identity host `remote:<host_label>`. Such a
remote project is skipped by the structure watcher (reported with status
`remote`), by the background symbol rescan and by Beacon evidence capture, and
local ingest refuses it. It is updated only by a newer observation upload.
## Registry API

`menhir.infrastructure.hosted_repository_registry` provides
`host_repository(store, remote_url, *, hosted_by)`,
`unhost_repository(store, remote_url)`,
`list_hosted_repositories(store, include_unhosted=False)`,
the `is_hosted` check and the `ensure_hosted_repository_schema` helper, over any
graph store with `execute(query, params)`, on both Neo4j and FalkorDB.
Uniqueness is enforced by constraints on `Repository.repository_id` and on
`(RepositoryAlias.kind, RepositoryAlias.key)`, registered in the phase-one
schema for both backends.
