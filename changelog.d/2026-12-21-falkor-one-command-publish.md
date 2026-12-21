## 2026-12-21 - FalkorDBLite publishes as one atomic command (#1483, #1347)

- A fenced publish on FalkorDBLite now runs as one composed native command, which FalkorDB applies completely or not at all. Before, it was about ten separate statements, so a failure or veto after the first write left Graphiti's entities, merged summaries and expired facts behind. Neo4j keeps its own transaction.
- `falkor_atomic.FalkorCommandPlan` is the reusable part: guards that veto a command before any write, writes with required counts that roll the command back when they fail, summed result columns, and explicit step and byte limits. The publish is its only caller for now.
- The claim checks run inside the command, so a vetoed publish writes nothing and reports its reason. A missing twin at commit time rolls everything back as `link_target_missing`.
- Entity kinds are mirrored inside the command with the same rule as before: kind labels are matched in their stored case, and an entity with no kind label keeps the kind it already has.
- A publish over 256 entity nodes, 512 entity edges or 32 MiB of command text is refused before anything is sent, and parked for review rather than retried.
- When a dispatch is interrupted (a cancel or a lost connection), a write barrier settles whether it committed before the error is returned. A barrier that fails reports the outcome as unknown, which is parked for review rather than retried.
- The publish waits for the index build Graphiti starts when its driver is created: on falkordblite 0.11.0 a composed command that overlapped that build could crash the embedded server.
- Twins are no longer cleaned up after a failed Falkor publish, because a failed command leaves none. The startup sweep still removes twins that older versions left.
