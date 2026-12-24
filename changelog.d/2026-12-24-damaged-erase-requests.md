## 2026-12-24 - damaged erase requests wait for review; erasing only derived data answers erased

- An erase replay never runs from a stored request it cannot read. The operation waits for review and its fence stays closed.
- `menhir saga complete-erasure OP_ID --by NAME` has new `--memory UUID` and `--namespace NAME` options. They are needed only when the stored request is damaged. A name that does not match the row changes nothing.
- A memory erase finished that way reports the incomplete reason `stored_request_damaged`.
- Missing-twin, unknown-provenance and unfenced-in-flight gaps are still reported when a crashed erase is finished later.
- An erase that only removed or hid derived data now answers `erased` instead of `nothing_to_erase`.
- Upgrade: finish unfinished namespace erases before upgrading. One left unfinished can need `menhir saga complete-erasure OP_ID --by NAME --apply --include-newer`, plus `--namespace NAME` only if its stored request is damaged.
