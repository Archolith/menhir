## 2026-12-25 - queue counts, explorer lists and episode maintenance ignore Graphiti episodes (#219)

- The memory overview's `ready_count` and the explorer's queued, failed, recovered and successful episode lists now select only Menhir's own queue `:Episodic` (`valid_at IS NULL`), not Graphiti's stamped episodes that the node-defaults migration marks READY.
- Zero-extraction reset and SESSION orphan-episode cleanup apply the same discriminator on both the Neo4j and FalkorDBLite backends, so a bootstrap-stamped Graphiti episode is never requeued or deleted.
