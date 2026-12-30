# Section audit blockers

Reviewed through S1.2.2 on 2026-12-28. Each row tracks one open blocked verdict. The registry reports these as unknown. Stale reviews and confirmed defects are tracked separately.

## Section 1 re-audit queue

Coverage checked on 2026-12-29 against `4893a8567`. The eight units in the
fresh pass have 129 stale checks, 14 current checks and one blocker. The
resolved entries below describe earlier results. Check the queue before
relying on them at this commit.

| Unit | Checks to revisit | Starting point |
| --- | --- | --- |
| S1.1.5 | All 18 | Only the cancellation timing test in `tests/mcp/test_observation_apply_tool.py` changed. |
| S1.1.4 | All 18 | CLI import change and scanner core. Recheck A07 against the changed scanner. |
| S1.1.6 | A01, A09, X02 | Recheck staging scope, project identity and graph cleanup. A08 remains blocked. |
| S1.1.1–S1.1.3 | All 54 | Intake, turn capture and secret scrubbing. |
| S1.2.1–S1.2.2 | All 36 | Queue and pipeline evidence, including shared intake dependencies. |

S1.1.7 needs its first review. Keep the remaining units outside the eight
above in the fresh audit queue regardless of earlier coverage. No verdicts
were renewed by this inventory check.

## Open checks

| Unit | Check | What remains unverified | Evidence needed to clear the blocker |
| --- | --- | --- | --- |
| S1.1.6 | A08 | Live promotion and rollback behavior | Run the promotion, canonical view, root, structure and sweep suites on disposable graph fixtures. Verify conflicting publications, restoration and degraded state on failed rollback. |

## Resolved checks

| Unit | Check | Date | Verdict | Evidence |
| --- | --- | --- | --- | --- |
| S1.1.4 | A07 | 2026-12-28 | Pass | [Review](records/6f7c1a1d-9696-481b-9594-7532a89707a5.json) and [Windows CI](https://github.com/Archolith/menhir/actions/runs/52146025803/job/161245994583) confirm that only real/a.py appeared and the junction added zero omitted files. |
| S1.1.6 | A01 | 2026-12-28 | Pass within approved scope | [Review](records/1e13079d-5d18-48df-94f8-42a77576dc8a.json) traces plain sync to the sealed receipt. The owner excluded server-side archive processing before release. |
| S1.1.6 | A09 | 2026-12-28 | Pass | [Review](records/bcf734a0-59bc-4e93-8223-5fb602298419.json) verifies the staging-only archive controls after the owner excluded server-side ZIP processing before release. |
| S1.1.6 | X02 | 2026-12-29 | Pass | [Review](records/735b5653-5737-4dcd-9cea-ae4505cb9622.json) verifies separate checkout identities, scoped updates, reads and cleanup for the supported observation path. |

## Evidence and follow-up

The [S1.1.4 review](records/9877f7b8-47af-4d0a-bbc5-0d5619c15872.json) predates the [Windows lease fix](records/0903b85f-6086-458f-a942-6b646f3f8543.json). All eight previously blocked hard-link cases passed on retry.

The [S1.1.6 review](records/d28f9397-2c5d-4467-9eab-807ab80df5aa.json) distinguishes source inspection from live execution. The 25 lease races verified local file ownership only.

### S1.1.6 A01 resolution at `92abcefd1` (2026-12-28)

The supported source archive path ends at temporary storage. The owner excluded ZIP
extraction, scanning and canonical publication before release. This settles the reachability
question for this review. [#1283](https://github.com/Archolith/menhir/issues/1283) also
covers separate concerns and stays open.

The in-process CLI test runs plain sync through the registered begin, chunk and status tools.
The receiver returns `SEALED` and the CLI reports temporary storage. Source inspection found
no supported caller for `run_extraction`, `shadow_scan` or `promote_snapshot`. No live
publication, rollback or cross-project verification is claimed.

### S1.1.6 A09 resolution at `3bb39ea2c` (2026-12-28)

The pre-release design excludes server-side extraction, scanning and publication of source archives.
The [supported archive workflow](../../docs/post-install.md#send-a-source-archive) ends at
temporary storage. Local scanning and observation application follow a separate contract.

The five cases in `tests/mcp/test_archive_receive_modes.py` check registration, calls on
retained tools after switching off, and sealed uploads in every enabled mode including
the `staging` spelling. The tests fail if staging opens the ZIP, calls the extraction
worker, requests a backend or invokes promotion. All 68 focused offline tests passed.
The A09 verdict covers only this boundary.

### S1.1.6 X02 resolution at `e11e07117` (2026-12-29)

Two checkouts can have the same folder name. Each needs a distinct structure name.
A second checkout claiming an occupied name was refused, and a different repository
could not take over an existing checkout. Tests verified the same root on different
hosts and preserved the second project's graph when a file disappeared from the first.
Unhosting stops new observations for that repository and retains the stored projects.

The [original finding](records/b48c05c5-bf0a-40f1-9eda-37a20d20d662.json) concerned a stale
`DEFINES` link to another project's symbol. The writer now checks the symbol's ownership
before counting or deleting it. [CI on the reviewed commit](https://github.com/Archolith/menhir/actions/runs/52464392940)
tested the graph behavior. Separate offline tests covered principal and namespace checks
at staging. The review covers project organization and makes no tenant isolation claim.

## Maintenance

Before adding an environment blocker, [check the exact test in CI](README.md#before-filing-a-blocked-test) with the pinned snapshot. Record the result or the lookup limitation.

At each chunk, check the governing verdict for each unit and audit code, including earlier checks affected by shared changes. Add new blockers, update partial progress, and advance the reviewed scope. When evidence settles a check, file a superseding review and move the row to a resolved section with the date, verdict and record link. A failed check still needs a finding even when the blocker is cleared.
