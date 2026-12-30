# Cutting a release

Releases are tagged from `main` with `scripts/release.py`, never with a bare `git tag`.
The script and `publish-pypi.yml` are the two halves of one gate: the script refuses to
create the tag unless every check is green on the exact commit, and the workflow refuses
to publish unless `tests.yml` is green on the exact commit the tag resolves to. Both use
`scripts/release_test_gate.py`: every run on the commit must be green, and one of them must have
run the whole suite. Partial pull request runs, nightly runs and manual `e2e_only` runs do not
count. If no complete run exists, for example after a docs-only push straight to `main`, start one:
`gh workflow run tests.yml --repo Archolith/menhir --ref main`.

## Why two halves

v0.2.1 and v0.2.2 were tagged from a workstation whose local suite was green while
`tests.yml` was red on the same SHA (`ruff --select F821` caught a `NameError` in the
lease-recovery sweep that the offline suite's fakes could not reach). The publish
workflow did not consult CI and shipped both. Both were yanked; v0.2.3 carried the fix.

## Steps

1. Land everything on `main` and push. Wait for `tests.yml` to go green on that commit.
   Every fix meant for the release must be on `main` before the release branch is cut. Run
   `stdio-e2e` on `main` first, so the release PR is not the first place it runs:

       gh workflow run tests.yml --repo Archolith/menhir --ref main

2. Fold pending changelog fragments, then open the version bump and get it merged. The gate
   requires HEAD == `origin/main`, and its `changelog` check refuses any fragment left in
   `changelog.d/`.

       python scripts/changelog_fold.py      # commit the folded CHANGELOG.md in its own PR first
       python scripts/bump.py version X.Y.Z --summary "what this release does" --pr

   This updates `pyproject.toml`, `uv.lock`, `sbom.json`, the docs that state the current
   version and `CHANGELOG.md`. It writes nothing if any expected line has moved. Check the
   CHANGELOG entry in the PR before merging. Without `--pr`, the edits stay in the working tree.
   The branch is `release/X.Y.Z`, so `stdio-e2e` runs on the PR (about 13 minutes); on any other
   branch name it is skipped and the required check still passes.
   If a fix lands after the branch is cut, update the release branch by merging `main` into it.
   Do not rebase or force-push. The fix brings its `changelog.d/` fragment with it: run
   `python scripts/changelog_fold.py` on the release branch, keep the version entry on top (move
   the folded entry below it), and add a one-line pointer to it in the version entry.
3. Start the release image dry run on that commit, unless last night's run already covers it:

       gh workflow run release-image-dryrun.yml --repo Archolith/menhir --ref main

   It builds, scans, seals and re-verifies the image on ubuntu-24.04 and ubuntu-26.04 the way a
   release does, and never logs in, pushes or attests. It also runs nightly and on PRs that touch
   `deploy/`, the release workflows, `pyproject.toml` or `uv.lock`; PR runs build the merge
   commit, so the gate only counts scheduled and dispatched runs. A tag whose image build fails
   has already published to PyPI and burned the version (#613, #614).
4. Make sure the throwaway test Neo4j is up (`docker compose -f docker-compose.test.yml up -d`:
   service `neo4j-test`, container `menhir-neo4j-test`, bolt://127.0.0.1:7688). The online lane is mandatory; an
   unreachable instance is a failure, not a skip. Also set `MENHIR_TEST_BEACON_PYTHON` to the absolute path of an
   interpreter with Beacon installed at the commit `tests.yml` pins, and install `ruff` into the
   interpreter that runs the gate. The gate's first check, `preflight`, refuses in seconds when
   any of these or `gh auth` is missing, and prints the command that fixes it.
5. Check:

       python scripts/release.py vX.Y.Z

   It prints a PASS/FAIL table and stops at the first failure. Fix, push, re-run.
   `--only lint,offline` reruns a subset while iterating; `--only` is never allowed
   with `--tag`. A full passing run writes a receipt to `.release-gate/vX.Y.Z.json`.
6. Release:

       python scripts/release.py vX.Y.Z --tag

   Within two hours of the start of a passing check run, on the same commit, interpreter,
   Beacon interpreter and test Neo4j URI, it reuses that receipt's offline and online results
   instead of running them again, and re-runs every other check. Any later run that executes
   either lane deletes the receipt first, pass or fail. Otherwise, or with `--fresh`, it re-runs everything. Then it creates an
   annotated tag whose message is the CHANGELOG heading, pushes it, watches `Publish to PyPI`
   until all its jobs finish, and confirms the version on PyPI. Going straight to `--tag`
   without a check run is fine too; it runs the full gate once.

Only repository admins can create `v*` tags (the `release-tags` ruleset), and that one tag
publishes everything. In order, `publish-pypi.yml` runs the test gate, verifies the artifacts,
publishes to PyPI, builds and publishes the release image, verifies its attestation, tags it
`X.Y.Z`, records what the image serves (`served-metadata.json`: version, commit and the MCP
metadata digest for each snapshot mode, computed by running the image with no network), and
creates the GitHub release with that record attached. The image version label (`X.Y.Z-1`) comes from the tag,
and the Python base comes from `deploy/release-python-base.txt` at the tagged commit. Change
that file in a normal PR to move the base.

Deploying stays a separate, manual step: `tools/menhirctl.ps1 upgrade X.Y.Z` from menhir-deploy.
The upgrade's smoke probe compares `/readyz`'s build block with the release's
`served-metadata.json` and rolls back on a mismatch (#498).

## Releasing the client (archolith-menhir-client)

The client in `client/` is its own PyPI project with its own version, released by its own tag:
`client-vX.Y.Z` runs `publish-client.yml`, and `v*` tags never do (#1156). Server and client
releases are independent; release the client when the client changed, not with every server
release.

One-time setup, before the first client tag:

- On PyPI, add a pending trusted publisher: project `archolith-menhir-client`, owner `Archolith`,
  repository `menhir`, workflow `publish-client.yml`, environment `pypi`.
- Add `refs/tags/client-v*` to the `release-tags` ruleset, so only admins can create client
  tags as they can `v*` tags. Until then, anyone with write access can start a client release.

Each release:

1. Bump the version in `client/pyproject.toml` and `__version__` in
   `client/src/menhir_client/__init__.py` (the workflow refuses a tag that differs from either),
   add a `changelog.d/` fragment, merge, and wait for `tests.yml` to go green on that `main` commit.
   That run includes `client/tests` and `tests/test_menhir_client_contract.py`, which checks the
   client against the server at that commit.
2. Tag that commit and push the tag:

       git tag -a client-vX.Y.Z -m "archolith-menhir-client X.Y.Z" <sha>
       git push origin client-vX.Y.Z

3. `publish-client.yml` waits for `tests.yml` on the tagged commit, checks the tag against
   both version fields, builds `client/`, installs the wheel on its own and refuses it if it
   pulls in the server, Graphiti or the web stack, publishes to PyPI, and creates a GitHub
   release `client-vX.Y.Z` that is not marked Latest (Latest stays the server's).

To finish a failed client release, re-run the failed jobs, or dispatch on the tag:

    gh workflow run publish-client.yml --repo Archolith/menhir --ref client-vX.Y.Z -f tag=client-vX.Y.Z

A version PyPI already has is not uploaded again, and the GitHub release carries the files PyPI serves.

## Moving the Graphiti fork pin

Publish the fork release first, then, from a clean `main`:

    python scripts/bump.py fork X.Y.Z.postN --commit <full fork commit> --summary "what changed" --pr

The script reads the file URLs, hashes and sizes from PyPI and updates the pin, `uv.lock`, and every
file that names the fork version. The `--commit` value isn't checked against the fork repository, so
copy it from the fork's release. If `uv lock --check` fails, every file is restored: the release
changed dependencies and needs a real re-lock with the pinned uv version, by hand.

## If a release stops partway

Re-run the failed jobs on the run page. If that is no longer possible, start a new run on the
tag; a run from a branch is refused:

    gh workflow run publish-pypi.yml --repo Archolith/menhir --ref vX.Y.Z -f tag=vX.Y.Z

A new run skips what is already finished. A version already on PyPI is not uploaded again, and
the GitHub release attaches the files PyPI serves. An image tag that already exists stops the
image build. An existing GitHub release is left alone. The run stops and asks for a look by hand
if PyPI holds a different set of files than the build produced, or if the image tag names another
digest.

## Ingestion stage compatibility

Before you cut a release that changes an ingestion stage contract (`QUEUE_SOURCE_CAPTURE_VERSION`,
`SOURCE_EMBEDDING_INPUT_VERSION`, or the scalar projection definition version), add a reviewed
`CompatibilityDecision` to `DECISIONS` in `src/menhir/services/ingest_stage_contracts.py`. Each
decision names the from and to versions, the decision, the evidence and, for a migrating
decision, the migration. `tests/test_ingest_stage_contracts.py` fails while a declared version
differs from the baseline in `tests/fixtures/ingest-stage-baseline.json` and has no decision.
After the release, move the baseline's `release` and versions forward in a commit of their own.
Never edit the baseline in the same change as a version bump: that silences the check. Fingerprint
tests pin the behaviour behind each declared version, so a behaviour change without a bump also
fails. `scripts/release.py` does not run this check. It is
enforced only by the offline test job, so a release cut without green CI can skip it.

## Replay proof (bench only)

1. Capture on the source (`MENHIR_GRAPHITI_REPLAY_CAPTURE=true`) and export the snapshot manifest.
2. Start an EMPTY target Neo4j. Dry run: `menhir ingest-replay SOURCE.json SOURCE_BOLT TARGET_BOLT
   --namespace NS`; it prints the approval SHA and refuses seq gaps and non-empty targets.
3. Apply: add `--apply --approval-sha SHA --offline-snapshot --sidecar SOURCE_SIDECAR`. APPLIED means
   every episode was `unchanged` with 0 misses and 0 network calls and the semantic digests match.
   The digest covers the Graphiti stage's output (entities, twins and the edges between them), not
   queue nodes, `TurnEvidence` or the bench's `scope` promotion.
   To resume after a crash, use the same approval, target, and run journal. If you used
   `--journal-db`, reuse that path. A populated target requires the matching journal entry.
   Replay resumes at the first episode with no committed target twin.


### Replay with FalkorDBLite

Use `falkor:<absolute .rdb path>` in either graph position. Keep the embedded
store offline while you take its snapshot and run replay. Install the embedded
driver with `python -m pip install falkordblite==1.0.0` on Linux. These commands
use the default embedded graph named `menhir`.

- Create an empty destination with `menhir ingest-replay-init /absolute/target.rdb`.
  The command refuses to overwrite an existing file.
- To export an older, unstamped embedded source, run
  `menhir ingest-replay-init /absolute/frozen.rdb --from-rdb /absolute/source.rdb --offline-snapshot`.
  Then run `menhir ingest-export CONTRACT.json falkor:/absolute/frozen.rdb --offline-snapshot`.
  The original source file stays intact.
- Add `--offline-snapshot` to the dry run when you use any embedded endpoint.
  Export and dry run read temporary copies. Replay holds the local source lock
  and saves the destination RDB before marking the journal complete. Use the
  same exported manifest, endpoints, and journal when resuming.
- A FalkorDBLite target supports instants through microsecond precision. If any
  captured queue input or admitted turn exceeds it, replay refuses the plan.
- Paid `ingest-migrate` accepts the same `falkor:<absolute .rdb path>` endpoints
  and the same `--offline-snapshot` attestation. It preflights every captured
  timestamp before the embedded target is opened for writes or any request is
  paid for, then migrates under `--max-spend` exactly as on Bolt. Keep
  `--run-db`, `--journal-db`, the sidecar, and the manifest off the RDB paths;
  the command refuses an endpoint that aliases any of them.
- Back up the embedded store with Menhir stopped. The store keeps a write log in the
  folder `<file>.aof` beside the `.rdb`. A clean stop folds the log into the `.rdb` and
  removes the folder, so it normally exists only while Menhir runs or after a crash.
  After a crash that folder belongs to the store, so copy it along with the `.rdb`. To
  restore an older `.rdb` after a crash, start Menhir and stop it once, so that no
  database server is left running, then remove that folder if it is still there,
  because the log wins over the `.rdb`. Also start and stop this version once after a
  crash before going back to an older Menhir, which does not read the log. After a
  process crash about the last second of writes can be lost, or more if the disk is
  slow; a power cut was not tested. Opening the store needs free disk space for a
  second copy of the data. FalkorDB stays experimental.

## What the gate checks

| check     | mirrors                                   |
|-----------|-------------------------------------------|
| tree      | clean working tree                        |
| branch    | on `main`, HEAD == `origin/main`          |
| version   | pyproject == tag, tag unused, tag newest  |
| changelog | heading names the version                 |
| deps      | `publish-pypi.yml` no-VCS-dependency step |
| lint      | the two `ruff` commands in `tests.yml`    |
| offline   | `tests.yml` offline job                   |
| online    | `tests.yml` online job                    |
| ci        | `tests.yml` green on HEAD's SHA           |
| image     | newest scheduled or dispatched `release-image-dryrun.yml` run on HEAD's SHA green, build and verify passed on both runners |

Keep the `lint` command lines in `scripts/release.py` identical to `tests.yml`; that is the
one place the two definitions can drift.

## If a release is bad anyway

Yank it on PyPI (project → Manage → release → Options → Yank, with a reason); do not
delete. Fix on `main`, then cut the next patch through the same gate.
