## 2026-12-26 - An erase no longer reports success when its delete matched nothing

- If a memory disappears while it is being erased, the erase now also cleans up the copies and notes
  it left behind. Before, it reported success and left them.
- If a memory changes namespace while it is being erased, the erase now stops with an error and stays
  unfinished, so it is retried. Before, it reported success and the memory was still there. An erase
  limited to one namespace never follows a memory out of it: that erase needs an operator.
- `scripts/migrate_namespace_default.py` now gives a node without a namespace the one its group names.
  Before, it filed every such node under `default`.
