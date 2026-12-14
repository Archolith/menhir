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
| `apply_project_observation` | operator | `menhir:admin` | Apply a validated client observation, taking `upload_id`. Idempotent per upload: repeating the call returns the stored outcome without applying again. See below. |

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
