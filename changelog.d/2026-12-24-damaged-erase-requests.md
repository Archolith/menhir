## 2026-12-24 - damaged erase requests wait for review; erasing only derived data answers erased

- An erase replay never runs from a stored request it cannot read. The operation waits for review and its fence stays closed.
- `menhir saga complete-erasure OP_ID --by NAME` has new `--memory UUID` and `--namespace NAME` options. They are needed when the stored request is damaged or the row's recorded subjects are missing. A name that does not match the row changes nothing, and it restores only from the row's own column.
- A row with no recorded subject at all is never closed as done: replay moves it to `NEEDS_REVIEW` with `subject inventory is missing`. A namespace erase with no recorded namespace but with unpurged node UUIDs goes to `NEEDS_REVIEW` with `stored erase request is damaged`; an operator finishes either by name. Limit: a namespace erase with no recorded namespace whose recorded node UUIDs are all already purged is still committed as skipped.
- An erase finished over missing subjects reports the incomplete reason `stored_request_damaged`, with the row closed but the result incomplete.
- Missing-twin, unknown-provenance and unfenced-in-flight gaps are still reported when a crashed erase is finished later.
- An erase that only removed or hid derived data now answers `erased` instead of `nothing_to_erase`.
- Upgrade: finish unfinished namespace erases before upgrading. One left unfinished can need `menhir saga complete-erasure OP_ID --by NAME --apply --include-newer`, plus `--namespace NAME` if its stored request is damaged or its recorded subjects are missing, including when a namespace erase has no recorded namespace.
