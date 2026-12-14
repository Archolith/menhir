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

`host_repository` and `unhost_repository` refuse a remote URL that produces
an empty remote key (empty URL, or an invalid port).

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
