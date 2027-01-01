## 2027-01-01 - Section audit report can be limited to some units

- `python -m scripts.section_audit report` accepts `--section Sx` and `--unit Sx.y.z`, both repeatable and combined as a union. `--section S1` matches S1.x.y units and not S10. An id that matches no registered unit exits 2.
- A targeted report lists only the selected units, their findings and records. Registry and record validation still cover everything, a caller outside the selection still makes a selected unit stale, and end-to-end paths are not evaluated. The JSON gains a `scope` key and the markdown says it is targeted. The full report is unchanged.
- Reading a pinned commit's files now uses one batched git call instead of one process per file. On Windows the full report went from about 7 minutes to about 13 seconds.
