## 2026-12-18 - ADRs 0022-0025 and amendments to 0004 and 0007

- ADR 0022 records the storage split: Neo4j for meaning and the extraction queue, SQLite for operational history, the scheduler lease and the saga journal.
- ADR 0023 records built-in OAuth with exact rights per client for one owner and their agents; the decided keyless-restriction startup refusal is not built yet and is tracked in #1446.
- ADR 0024 records the Oracle, Warden and Mutator roles in recall: the strictest Warden verdict wins and only the write path changes memory.
- ADR 0025 records the six gates a typed View must pass to override a graph fact, and the foundation rule for leading; the tier-list mismatch is left open for the owner.
- ADR 0004 gains a dated amendment on the scheduler lease, revocable Neo4j work and background passes; ADR 0007 gains one on retiring benched experiments to archive branches and `feature_flags.RETIRED`.
