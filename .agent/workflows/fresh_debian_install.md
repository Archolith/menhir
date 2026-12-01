# Fresh Debian install check

Verifies the README's "Install and start" block on a bare Debian container, using the published
PyPI package: `python -m pip install archolith-menhir`, then `menhir up --compose-neo4j`, then the
README smoke test. No agent, no checkout, no hand-set `NEO4J_URI`.

Use it before or after a release, after changing `menhir up`/`menhir setup`, the generated compose
file, or the README install section. It complements E2E-19 (`tests/e2e/test_e2e_19_fresh_install.py`),
which tests the built wheel inside CI, not a PyPI install on a bare OS with Docker-managed Neo4j.

## Harness

`scripts/dev/fresh_debian_install.sh` runs on a Linux Docker host (ubuntu-server):

- a privileged `docker:29-dind` daemon listening only on a unix socket in a per-run volume;
- a `debian:trixie` container sharing the daemon's network namespace and socket, so
  `menhir up --compose-neo4j` drives the inner daemon and Neo4j's published 7687 appears on the
  Debian container's `localhost`, as on a real host. Nothing binds on ubuntu-server itself, so
  it cannot collide with the shared test containers in `.agent/workflows/remote-testing.md`
  (workspace root).

Machine prep (not measured): `python3`, `python3-venv`, `curl`, `openssl`, and Docker's CLI and
compose plugin from Docker's apt repository. No `python-is-python3`.

## Run

Pipe the script over SSH (it guards its own stdin, so `bash -s` is safe):

```bash
# Default: python3 -m venv, then the README lines inside it
ssh ubuntu-server 'bash -s' < scripts/dev/fresh_debian_install.sh

# Full smoke with a real model: put LOCAL_LLM_BASE_URL, LOCAL_LLM_API_KEY,
# LOCAL_LLM_CHAT_MODEL, LOCAL_LLM_EMBED_MODEL in a 0600 file on ubuntu-server first
ssh ubuntu-server 'LLM_ENV_FILE=~/menhir-fi-llm.env bash -s' < scripts/dev/fresh_debian_install.sh

# The README line verbatim against the system Python (fails on Debian 12+, see below)
ssh ubuntu-server 'INSTALL_MODE=readme bash -s' < scripts/dev/fresh_debian_install.sh
```

The default is a venv because Debian 12+ has no `python` command and refuses system-wide pip
installs (PEP 668), as do Ubuntu 23.04+ and other distros. Installing into a venv is the normal
way to install Python apps there, so the check covers that path.

Other knobs: `DEBIAN_IMAGE` (e.g. `debian:bookworm`, which has only Python 3.11, so the install is
expected to fail; not yet run), `MENHIR_SPEC` (`archolith-menhir==0.3.21` or a wheel URL to test an unreleased
build), `READY_TIMEOUT` (default 900 s), `KEEP=1` to leave the containers for inspection.

A full-smoke run against a paid gateway costs a few cents (one extraction plus one recall); keep
it under the workspace's pre-approved spend ceiling and use a gpt-4o-mini-class model (the README
says why).

## What it checks

| Step | Pass means |
|---|---|
| harness, prep | inner daemon answered; Debian has Python, Docker CLI and compose |
| install | the README install line exits 0 (time recorded) |
| menhir up | `/api/ready` reports `neo4j_ready` and `queue_writes_ready` |
| neo4j | `menhir-neo4j` runs in the inner daemon, started by `--compose-neo4j` |
| restart | after adding `MENHIR_OPERATOR_KEY`/`MENHIR_AGENT_KEY` as the README says, a second `menhir up` serves again |
| write | with a model: `status=ready` and entities linked; without: the write is accepted (queued) |
| recall | with a model: the smoke sentence comes back; without: SKIP |
| namespace | dry-run `node_count` > 0 and equals the delete's `deleted` |

Without `LLM_ENV_FILE` the run uses `--allow-degraded`, so it proves install, Neo4j, serve, auth
and erasure, but not enrichment or recall. Say so when reporting.

The script exits non-zero on any FAIL, and also when it ends before the last step. Evidence
(every log, both `/api/ready` payloads, `pip freeze`, `summary.txt`) stays in
`~/menhir-fresh-install/<run_id>/` on ubuntu-server. Containers and the socket volume are
removed on exit unless `KEEP=1`.

## Results so far

2026-11-30, archolith-menhir 0.3.21, `debian:trixie` (Python 3.13.5), no model:

- `venv` (default): all steps PASS (install 36 s, `menhir up` ready in 38 s including the Neo4j
  pull, namespace dry-run 1 / deleted 1); recall SKIPPED (no model).
- `readme`: fails at install with `python: command not found`, and `python3 -m pip install`
  is refused by PEP 668. This is a docs nit, not an install defect: users on these distros
  install into a venv.
