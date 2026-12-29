# Section audit blockers

Reviewed through S1.2.2 on 2026-12-28. Each row tracks one open blocked verdict. The registry reports these as unknown. Stale reviews and confirmed defects are tracked separately.

## Open checks

| Unit | Check | What remains unverified | Evidence needed to clear the blocker |
| --- | --- | --- | --- |
| S1.1.6 | A01 | Production reachability, tracked under [#1283](https://github.com/Archolith/menhir/issues/1283) | Trace a supported entry point through extraction to promotion and demonstrate the resulting canonical view, or record an approved scope exclusion. |
| S1.1.6 | A08 | Live promotion and rollback behavior | Run the promotion, canonical view, root, structure and sweep suites on disposable graph fixtures. Verify conflicting publications, restoration and degraded state on failed rollback. |
| S1.1.6 | A09 | Receive mode controls after staging | Exercise the production path in off, receive, shadow and write modes. Verify that only shadow and write extract archives and only write can publish. |
| S1.1.6 | X02 | Caller and project binding across staging and publication | Trace the principal and namespace into the selected project. Use separate projects and scopes to verify that neither can publish into or retrieve the other's view. |

## Resolved checks

| Unit | Check | Date | Verdict | Evidence |
| --- | --- | --- | --- | --- |
| S1.1.4 | A07 | 2026-12-28 | Pass | [Review](records/6f7c1a1d-9696-481b-9594-7532a89707a5.json) and [Windows CI](https://github.com/Archolith/menhir/actions/runs/52146025803/job/161245994583) confirm that only real/a.py appeared and the junction added zero omitted files. |

## Evidence and follow-up

The [S1.1.4 review](records/9877f7b8-47af-4d0a-bbc5-0d5619c15872.json) predates the [Windows lease fix](records/0903b85f-6086-458f-a942-6b646f3f8543.json). All eight previously blocked hard-link cases passed on retry.

The [S1.1.6 review](records/d28f9397-2c5d-4467-9eab-807ab80df5aa.json) distinguishes source inspection from live execution. The 25 lease races verified local file ownership only.

### S1.1.6 A01 recheck at `afbf53f6f` (2026-12-28)

The registered archive tools call `StagingReceiver.put_chunk`, which sets `SEALED` on the final chunk
(`src/menhir/snapshot/receive.py:565`). The upload client reads status and returns an upload receipt
(`upload_client.py:332-349`). No production caller was found for `run_extraction`, `shadow_scan` or
`promote_snapshot`. Only `promote_snapshot` calls `publish_root` in production source.

Four offline tests passed in `tests/mcp/test_snapshot_staging_tools.py` and
`tests/snapshot/test_snapshot_receive.py` covering registration, the staging import and call boundary,
the MCP upload round trip and the receiver's terminal state.

The [December decision](../plans/menhir-mcp-snapshot-ingest-2026-09-16.md) supersedes the archive
milestones. The [proposed observation path](../plans/menhir-snapshot-wiring-to-working-sync-2026-09-20.md)
skips archive extraction. Keep A01 blocked pending an approved scope decision for the archive path
or evidence that a supported archive upload reaches the canonical view.

### S1.1.6 A09 recheck at `bacf94a60` (2026-12-28)

The archive tools enforce `accepts_uploads` at registration and on every endpoint call.
With `off`, none registered and all four refused calls with `disabled`. In each of
`receive`, `shadow` and `write`, a one-file ZIP from the Menhir bundler reached `SEALED`.
Switching to `off` then blocked begin, chunk, status and abort on retained tool instances.
Restoring the original mode showed the upload was still sealed.

The 20 tests in `tests/mcp/test_snapshot_staging_tools.py` and four standalone offline
mode cases passed. The cases used temporary Git and staging directories and a synthetic
operator session. No live backend was used.

A09 remains blocked. Only `src/menhir/config/snapshot_mode.py` defines `extracts_archives`
and `writes_graph`, and no production archive handler consumes them. The observed state
cannot establish that extraction is restricted to shadow and write or publication to
write. The separate observation apply endpoint does not process these ZIP uploads.

## Maintenance

Before adding an environment blocker, [check the exact test in CI](README.md#before-filing-a-blocked-test) with the pinned snapshot. Record the result or the lookup limitation.

At each chunk, check the governing verdict for each unit and audit code, including earlier checks affected by shared changes. Add new blockers, update partial progress, and advance the reviewed scope. When evidence settles a check, file a superseding review and move the row to a resolved section with the date, verdict and record link. A failed check still needs a finding even when the blocker is cleared.
