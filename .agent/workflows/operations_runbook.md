# Local operations runbook

This runbook covers a self-hosted development instance of Menhir. Start with
the [installation guide](../../README.md) and use a disposable local Neo4j
database when testing memory features. Production host setup, release
promotion, recovery, and private client policy are maintained in the private
`Archolith/menhir-deploy` repository.

## Start and check

From the Menhir repository, install dependencies as described in the root
README, then:

```bash
menhir up --compose-neo4j
menhir check
menhir diagnostics
menhir serve
```

Backend preflight and startup expand `MENHIR_GRAPH_BACKEND` references from the
selected `.env` file. Values already set in the shell take precedence.

For FalkorDBLite, check the database path printed by `menhir up --check`. If a
relative state directory is rejected, point `MENHIR_FALKOR_PATH` at the absolute
path of the existing database. No data migration is required.

`menhir diagnostics --json` reports a redacted local security posture without
printing secrets or connecting to the network or graph. Once the server has
started, check its process and dependencies:

```bash
curl -fsS http://127.0.0.1:8100/api/health
curl -fsS http://127.0.0.1:8100/api/ready
```

Use `menhir console` to inspect a running local instance, and `menhir
serve-watch` if a local restart watchdog is desired. If readiness fails, run
`menhir diagnostics` and inspect the configured Neo4j URI, provider settings,
and server logs before retrying. The local Docker test-stack guidance is in
[deploy/README.md](../../deploy/README.md).

## Default-silo recovery rehearsal (disposable FalkorDBLite)

Run the graph-only Stage 0 rehearsal in an isolated Linux test environment with the pinned
`falkordblite` extra installed. Use no production configuration, mounts, backups, credentials,
or network routes to live services. If using a container, run it with an init process that reaps
FalkorDBLite child processes.

```bash
python -m pytest --run-online -q tests/infrastructure/test_default_silo_falkor_restore.py
```

The test creates all three roles under pytest's temporary directory: a synthetic source, a
frozen backup, and fresh restore targets. It never starts Menhir, schema repair, scheduled work
or delivery. Check these results before accepting this rehearsal:

- The closed source and offline backup have the same SHA-256 before restore and after rollback.
- A fresh restore on the same engine preserves its store identity and exact node properties,
  default spellings, named/structure records, a provenance edge, and ingest retry keys and digests.
- A restore without offline attestation is refused without creating a destination.
- An injected interruption after saving changes affects only the first restore. After a graceful
  close and reopen, only the fixture's claimed ingest row differs, including its lease.
  Restoring onto that existing path is refused without changing it. A second fresh restore
  matches the frozen baseline.

Record the reviewed commit, engine version, UTC rehearsal time, fixture scope, and result. A skipped
test is not evidence. This is **not** an operational restore receipt or authorization to migrate. It
does not cover Neo4j, SQLite sidecars, other durable queues or outboxes, deployment configuration,
external checkpoints, whole-service restart, or power-loss recovery. A separately authorized
release rehearsal must verify the real frozen generation and its manifest, exact deployed
versions, every dependent store and the pre-cutover baselines on a fenced clone. A refreshed,
verified restore point remains required immediately before any cutover.

## Stranded saga rows

A merge, unmerge, delete, erasure or metric write that failed ambiguously (the connection dropped
mid-statement) stays `PREPARED` with its participants fenced, and in `live` startup mode it blocks
boot. A failure the server itself rolled back closes `FAILED` on its own (#427). To inspect and
close what is left:

```bash
menhir saga list                       # PREPARED and NEEDS_REVIEW rows, with ownership
menhir saga show OP_ID                 # row, claim history, ownership, graph classification
menhir saga attest OP_ID --owner-token TOKEN --by NAME
menhir saga resolve OP_ID --by NAME            # dry run: prints the planned close
menhir saga resolve OP_ID --by NAME --apply    # COMMITTED / FAILED / NEEDS_REVIEW from the graph
menhir saga clear-review OP_ID --to FAILED|COMMITTED|REVERSED --by NAME
menhir saga complete-erasure OP_ID --by NAME [--apply] [--include-newer]   # finish a quarantined erasure
menhir saga complete-erasure OP_ID --by NAME --memory UUID --apply   # stored request damaged or recorded subjects missing
menhir saga complete-erasure OP_ID --by NAME --namespace NAME --apply   # stored request damaged or recorded subjects missing
```

`attest` states that the writer process named by `TOKEN` has stopped, so it is true only once that
process is gone: a container restarted after the row's `created_at`, or the host rebooted. If the
row was written by the server that is still running, restart the server first, then attest the old
token, then `resolve`. On a single-PID-namespace host, `MENHIR_HOST_PID_NAMESPACE_VERIFIABLE` lets
a dead PID prove this without an attestation. `resolve` takes the reconciliation gate (briefly
pausing new saga writes), refuses a row that is not abandoned, and never closes an erasure: a
quarantined erasure is finished with `complete-erasure` (below), and a `PREPARED` erasure is
finished by the scheduled retry or live replay (see "An erase that did not finish"). Rows with no
owner token need direct repair.

### An erase that did not finish

The caller sees `Erase OP_ID did not finish.`, with `Writes in that namespace stay blocked until it
does.` when the write fence still lists the op. `OP_ID` is the row for `menhir saga show`. The row
stays `PREPARED`, and its `last_error` and the server log name the failure by exception type only.
The exception is a first attempt that the write fence refused for tenancy before it closed: its
row is `FAILED`, with no `last_error`, and the same request can be sent again. The subjects it
recorded stay suppressed.
An operator can read an erase's recorded progress and outcome at any time with `erase_status`
(operator tier), giving it the `op_id`; it changes nothing.
A failure while the graph is deleted leaves writes blocked. A failure in the sidecar purge happens
after the fence has opened, and a fence that was never sealed blocks nothing.

Menhir retries an unfinished erase automatically. The scheduler job `erasure_retry` looks every
minute, in every `MENHIR_SAGA_RECONCILE_STARTUP_MODE`, on the one server that holds the scheduler
lease. It runs only on a server that has started. With
`MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`, a `PREPARED` erase whose old server cannot be proven
gone (for example after its container was replaced) stops the start, even if its attempt said it
ended: attest its claim token first (above).
The first retry comes after about 1 minute, then the delay doubles up to 1 hour. After 8
failures (about two hours of steady failure, for example a long graph outage) the job moves the row
to `NEEDS_REVIEW`, logs one warning, and an operator finishes it with `complete-erasure` (below).
Writes stay blocked until then if the fence still lists the op. The job retries only an attempt that
said it ended, or whose owner is proven gone: after a crash with an owner that cannot be proven dead,
attest its claim token and the job picks the row up. It does nothing while recovery holds the write
gate. Its last result lists the erases it completed under `finished`, and those that ended with
a recorded reason for being incomplete under `finished_incomplete`; `erase_status` names the reasons.
A namespace erase can also be sent again (below), and live replay at start
(`MENHIR_SAGA_RECONCILE_STARTUP_MODE=live`) still replays abandoned erasures. A memory erase has no
re-send.

Sending the same namespace erase again (`delete_namespace` with the same namespace) continues the
unfinished one at once, without waiting for a retry time. It never starts a second erase beside an
unfinished one. A failed re-send does not add to the retry count. If the first erase had already
finished its graph delete, the re-send finishes it and then erases the namespace again, so that
memories stored since are removed too, and the reply describes that second erase. If nothing was
stored since, it can read `nothing_to_erase` with `deleted: 0` and `complete: false`. Otherwise the
call returns an error naming the unfinished erase, with one of the reasons below (REST: 409 with
`code: "erase_refused"`, `reason` and `op_id`; MCP: error code `erase_refused`). A refusal made
before the re-send claims the row deletes nothing. Once the replay has started it may already have
deleted listed members, even when the request is then refused (another attempt took over, or the
replay moved the row to `NEEDS_REVIEW`).

| `reason` | Meaning and what to do |
|---|---|
| `erase_in_progress` | An attempt may still be running (it has not said it ended and its process is not proven gone), another request claimed the row first, or recovery holds the write gate. Send it again later. If the owner is dead but cannot be proven so, attest its token. |
| `other_erase_unfinished` | The unfinished erase of this group has a different scope, or only one of the two is a reset. `menhir saga show OP_ID` shows its stored `scoped_namespace` and `mode`. Wait for the retry job to finish it, or continue it at once by sending its own request again: that erase with its own scope, or, for a reset, `reset_namespace` or the phase-3 reset. Then send this request. If it is `NEEDS_REVIEW`, finish it with `complete-erasure` as in the next row. |
| `erase_needs_operator` | The row is `NEEDS_REVIEW`, the re-send drifted into it, or its stored request or `mode` cannot be read. Run `menhir saga complete-erasure OP_ID --by NAME` (dry run), then add `--apply` (and `--include-newer` for newer memories). That command refuses a row that is still `PREPARED`. A row whose stored request does not parse or does not match its recorded subjects never replays on its own; it means the telemetry database is damaged. A row with no recorded subject, or a namespace erase with no recorded namespace and unpurged node UUIDs, never finishes on its own either. In both cases `complete-erasure` finishes the row only when it is given the name: `--namespace NAME` for a namespace erase, `--memory UUID` for a memory erase (see "Finish a quarantined erasure"). The retry job moves a claimable row that keeps failing to `NEEDS_REVIEW` after 8 attempts, except a row it cannot read at all: that one stays `PREPARED`, and each run logs its op id with `retry could not claim`. |

An erase that cannot start, for example while recovery holds the write gate, returns the same error
with `reason` `prepare_failed` and no `op_id`. Send it again later. A `reset_namespace` or phase-3
reset refused with any of these reasons purges no turn evidence.

While a namespace erase is unfinished (its graph delete not yet recorded), deleting one memory of
that namespace is refused with `namespace_erase_unfinished` and the namespace erase's id: finish
that erase, then delete the memory. A memory erase that was already unfinished waits the same way,
without a failure count. The retry job runs namespace erasures first, so it finishes the memory
erase in the same pass as its namespace's erase, or in the next one. While the namespace erase is
`NEEDS_REVIEW`, the memory erase keeps waiting. Live replay at start reports it as `WAITING`,
without refusing to start. If that memory erase had already sealed the write fence, writes in the
namespace stay blocked until it is replayed.

A retry of an erase whose graph delete was not recorded deletes only the members the erase listed
when it started. If the namespace holds anything else (for example a memory written while a fence
that was never sealed left it open), the row moves to `NEEDS_REVIEW` with writes blocked and nothing
further is deleted.

This also applies to rows from before the upgrade, which have no member list. The first replay of a
namespace erase left unfinished by an older version, with its graph delete not recorded and memories
still in the namespace, moves it to `NEEDS_REVIEW` and blocks that namespace's derived writes until an
operator finishes it with `--include-newer`.

### Finish a quarantined erasure

A quarantined erasure stays `NEEDS_REVIEW` until an operator finishes it, and keeps its write
fence if it had not released it yet:

```bash
menhir saga list --state NEEDS_REVIEW
menhir saga show OP_ID
menhir saga complete-erasure OP_ID --by NAME            # dry run: prints the planned outcome
menhir saga complete-erasure OP_ID --by NAME --apply    # finish the erase and close the row
menhir saga complete-erasure OP_ID --by NAME --apply --include-newer   # also delete memories stored since
```

Fix the cause named by `show` first. If the fence is still held, writes that derive from stored
memories in that namespace are blocked until the erase finishes. If the command reports residue in
a `graph_operations` column, resolve that other `NEEDS_REVIEW` row first.

What the command deletes depends on what the original erase recorded. A memory erase deletes its
recorded memories by id again, except when it recorded that its graph delete finished and its fence
is already open: then neither this command nor live replay deletes from the graph or closes the
fence again. When a namespace erase recorded that its
graph delete finished, `complete-erasure` does not delete from the graph again: it removes
sidecar text for the recorded subjects only, and sidecar rows written for the namespace after the
erase's recorded boundary are left alone. The exception: after a graph reset, replay-capture
observations stored later can fall under the old boundary and be removed. When the graph delete of
a namespace erase was not recorded (an erase made by an older version, or one that stopped before
its delete was recorded), finishing it deletes everything now in the namespace, including memories
stored since. That needs `--include-newer`; the dry run prints how many such memories there are
(`unrecorded_members`) and `graph_step_finished`. `newer_members` counts the current memories that
an earlier `--include-newer` run added to the erase: they were stored after the erase, are not in
`unrecorded_members`, and will be deleted too. It is `null` when this cannot be read.
The command also refuses when namespace membership cannot be read, and `--include-newer` does not
override that refusal.

If a memory changed namespace during an erase that was limited to its old namespace, every retry is
refused (`PermissionError`), the row ends in `NEEDS_REVIEW` and the old namespace's writes stay
blocked. Finish it with `--memory UUID`, the memory the erase was for: naming it lets the erase follow
its own parts (the memory, its twin and its source messages) and delete each in the namespace it is in
now. Everything else stays limited to the old namespace. A dry run with the name lists what moved where.

If the row's stored request cannot be read, replay deletes nothing and leaves it `NEEDS_REVIEW`.
Finish it by naming what it must remove: `--memory UUID` for a memory erase, `--namespace NAME` for a
namespace erase. The name is checked against the row's own columns and recorded subjects; a name that
does not match changes nothing. A dry run without a name shows a warning, and `--apply` without one is
refused. A memory erase finished by name reports `stored_request_damaged`. All other checks, including
`--include-newer`, still apply.

A row with no recorded subject at all is never closed as done: replay moves it to `NEEDS_REVIEW`
with `subject inventory is missing`. A namespace erase with no recorded namespace but with
unpurged node UUIDs goes to `NEEDS_REVIEW` with `stored erase request is damaged`; an operator
finishes either by name. Limit: a namespace erase with no recorded namespace whose recorded node
UUIDs are all already purged is still committed as skipped. For a memory erase with no recorded
subject, use `--memory UUID`, where the UUID must equal the row's own `target_uuid`. For a
namespace erase with no recorded namespace, use `--namespace NAME`, where `NAME` must equal the namespace in the
row's own `target_key`. The name restores the subject from the row's own column only: the stored
request is never used to pick what is restored. A dry run says which name is needed, and `--apply`
without it is refused. `--include-newer` still applies, and a blank `--memory` or `--namespace` is
refused. The finished erase reports `stored_request_damaged`, with `ok` false, `row_closed` true
and `complete` false. Limit: a row whose target key and recorded namespaces disagree cannot be
finished by name.

If the stored graph-step record is damaged, nobody can tell whether the graph delete finished, so
live replay quarantines the row and deletes nothing. The dry run then prints a warning and
`graph_step_finished` false. Finishing the erase repeats the graph delete and stores a new record, and
for a namespace erase it needs `--include-newer`. If the purge had already finished, `--apply` deletes
nothing more and needs no flag. Either way the result is reported as incomplete.

If an erase was interrupted after its purge, the next replay or `--apply` runs the final checks again
(WAL checkpoint and the search for text no erase can reach) before it closes the row.

If the replay closes the row but the coordinator reports an incomplete erase, the command prints
`ok` false with `row_closed` true, `complete` false and the reasons, and exits 1: the row is closed
but some text may remain.

A failed or interrupted `--apply` moves the row back to `NEEDS_REVIEW`. If the graph step did not
finish, a fence that was closed stays closed until the erase is finished. If only the sidecar purge
failed, writes are open again. If the process was killed hard, run `menhir saga show OP_ID`: if the
row is `PREPARED`, wait for its lease to expire and attest the claim token once the process has
exited. The retry job then picks the row up.

An erase that fails between its graph delete and the record of it stays `PREPARED` with writes
blocked, and `complete-erasure` refuses it. The retry job replays it (after a killed process, attest
its token first, as above). That replay has no record, so it repeats the graph delete, held to the
stored member list: a memory the erase never listed moves the row to `NEEDS_REVIEW` instead of
being deleted.

`clear-review` accepts only `COMMITTED` for an erasure: `FAILED` and `REVERSED` are refused, and
`COMMITTED` is refused unless the row has a valid graph-step record. The refusal points to
`complete-erasure`. `clear-review --to COMMITTED` does **not** finish the purge and opens the fence
(within a few minutes, while the server is running); `erase_status` then reports
`closed_unfinished`. The command's reply carries a `warning` that some text
may remain. A later erase may not reach the leftover text, so use it only when the operator accepts
that text. `complete-erasure` refuses `PREPARED` rows, which the retry job or live replay finishes. It
also refuses a row whose own columns cannot restore its missing subjects, a given name that does
not match the row, a blank name, a missing name, unreadable membership, and a missing
`--include-newer` where the checks above require it. The operator name is recorded in the claim.
Errors are reported by exception type name only.

Before going back to an older version, finish every `PREPARED` and `NEEDS_REVIEW` erase, because
older versions ignore the graph-step record and can delete the namespace again. Stop servers
running older versions first: they ignore the record and open fences that are still held.

With embedded FalkorDB, stop the server first: embedded FalkorDBLite takes an exclusive file lock
(`src/menhir/infrastructure/falkor.py:431-449`, `FalkorStoreBusy`) at its first graph call. `saga`
commands use `_wiring()` (`src/menhir/cli/saga_ops.py:19-33`), which does not eagerly acquire it,
so with a running server the apply fails at its first graph call with a store-busy error type, the
row is moved back to `NEEDS_REVIEW`, and you can re-run it after stopping the server.

## Views left by an erase before this version

An erase done before this version retired dependent Views but left their text. To blank it:

```bash
menhir erasure-blank-views             # preview: counts only, writes nothing
menhir erasure-blank-views --json      # the same counts, plus the View uuids
menhir erasure-blank-views --apply     # blank the Views and clear the repair receipts
```

The command covers the Views retired with reason `contributing_evidence_erased` or
`contributing_namespace_erased`, every older version reachable from them by `SUPERSEDES` links
that is not current, and View repair receipts that still hold subject names (`view_key`,
`predicate`, `domain` and their `claimed_` copies; not on `scalar_state` or `scalar_history`) or
error text (not on claimed ones, nor on a terminal one that holds no name: its error is a fixed
text). The server clears the same receipts at every normal start, not in
candidate-readonly mode or on a schema-only start; if that fails it logs a warning and
starts anyway. The command prints counts per `view_kind`, the older-version count and the receipt
count, never a subject, name, key or text. Run the preview first and check the counts.
`--apply` is permanent and cannot be undone. An older version not linked to an erased View cannot be
found; that includes a version already replaced before the erase by a View that is still current.

With embedded FalkorDB, stop the server first: otherwise the command exits 3 with `FalkorStoreBusy`.
A repair that fails again records a new error type, so a later preview can count that receipt again.

Exit 0 means done. Exit 1 means something is still left: run the command again. Exit 3 is a
failure and prints only the exception type name. The command is safe to repeat, so an interrupted
run is finished by running it again.

## Default-silo recovery rehearsal (disposable Neo4j Community)

Run from the checkout on a dedicated disposable Linux fixture host, not a shared or
production Docker daemon. The command uses its local Unix socket and an empty Docker client
configuration, ignoring the selected Docker context. Do not substitute a remote context
if the local socket is unavailable. The exact Neo4j Community base image pinned in
[the Neo4j Dockerfile](../../deploy/neo4j-base.Dockerfile) must already be present on that
fixture host. The container uses no host data mounts, published ports, existing database,
credentials, or production configuration.

```bash
(
  set -eu
  docker_config=$(mktemp -d)
  trap 'rmdir -- "$docker_config"' EXIT
  image=neo4j@sha256:037cf5756f0135cbfd66b739b6df7c7c4bb100f9ce11602f6f9538e17e02c74d
  env -u DOCKER_HOST -u DOCKER_CONTEXT docker --config "$docker_config" \
    --host unix:///var/run/docker.sock run --rm --pull=never --init --network=none \
    --hostname localhost --user neo4j --cap-drop=ALL --security-opt=no-new-privileges \
    --tmpfs /data --tmpfs /logs --entrypoint bash \
    -i "$image" -s < tests/infrastructure/neo4j_stage0_restore_rehearsal.sh
)
```

This is a standalone test, not part of the pytest or shared Neo4j CI lanes. It creates,
stops, dumps and restores only its own synthetic user database. It verifies exact scopes,
constraints, provenance and retry state; reopens the first restore after saving a claimed row;
checks native no-overwrite refusal; and loads a second fresh target for rollback. A
receipt ending in `result=passed` records the fixture scope, engine version, UTC freeze time
and SHA-256 checksums for the dump, source store and manifest. Keep the reviewed commit with
the receipt. No fixture files need to leave the container.

[Offline dump](https://neo4j.com/docs/operations-manual/current/backup-restore/offline-backup/)
and [load](https://neo4j.com/docs/operations-manual/current/backup-restore/restore-dump/) test
Community's offline path only. This uses the upstream base image, not a verified deployed
image or Enterprise online backup, and does not cover system data, configuration, other
stores, Menhir services, or crash and power-loss recovery. A synthetic receipt does not
replace a separately authorized restore of the real frozen generation on a fenced clone.


## Projection work held after an upgrade

When a registered projection extension moves to a new definition version, pending work queued under
the older version is held for review instead of run or dropped (#725 D5). The extension's
`on_retained_work` policy decides it in a background job on the definition's lane, which starts
with the scheduler and does not delay it; whatever the policy leaves stays held until an
operator decides. The commands reach the graph from the Neo4j settings in the environment or
Menhir's `.env`, and need no extension code. They see every namespace: this is an operator tool
for whoever holds the database credentials, like `menhir saga`.

```bash
menhir projections list                       # definitions: current version, pending, held, quarantined,
                                              # and each host's last upgrade pass ("attention" flags problems)
menhir projections held --definition DEF_ID   # held work in work-key order (not by age); --after/--limit page
menhir projections quarantined --definition DEF_ID   # malformed work set aside, as stored
menhir projections migrate WORK_KEY --generation N --current-version V --by NAME          # requeue under V
menhir projections retire WORK_KEY --generation N --current-version V --by NAME [--apply] # queue removal
```

Pass the `generation` and `current_version` that `held` showed. Both are rechecked under the
definition and work locks: if the target was dirtied again, or a newer version was published
since, the command refuses and changes nothing, so inspect again. `retire` is a dry run that
only reports what it would do until you add `--apply`.

Migrate only when the current version's materializer can rebuild that target; retire when the
target should no longer have a View. The definition's regular worker finishes both. The operator
name (printable, at most 100 characters) is recorded as the work's reason
(`operator_migrate:NAME`) until the target is next dirtied.

While work is held, a new write that dirties the same target is refused, so resolve held work
promptly. `list` shows, per definition and host, what the last upgrade pass did (`state`
running, stopped or done; migrated, retired, held, failed) and lists under `attention` every pass
at the current version where the policy failed on some items or that ended with
`retained_read_failed` (retained work could not be read, five times in a row). Reports from hosts
at an older version (`older_than_shared`, `superseded_during_startup`) are shown but not flagged.
A host's `running` report never replaces its finished one at the same version, and reports not
updated for 30 days are removed.

A held row that cannot be parsed is quarantined when it is read, and the pass and `held` continue
past it. `quarantined` lists it as stored. Quarantined work is never materialized: the next write
to its target replaces it, so a quarantined held row no longer blocks writes. Output is
JSON; exit status 0 means done, 1 refused (nothing changed), 2 a usage error, 3 failed (for
example Neo4j unreachable).

For MCP connection details, see [backend-first-mcp.md](backend-first-mcp.md).
For log files, request IDs, and error envelopes, see
[logging-and-troubleshooting.md](logging-and-troubleshooting.md). For
enrichment-specific stall diagnosis, see
[troubleshoot_enrichment_stalls.md](troubleshoot_enrichment_stalls.md).
