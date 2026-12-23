## 2026-12-22 - One failed rebuild no longer stops a consolidation page (#1580)

- `src/menhir/services/counting_consolidation_rebuild.py`: an error while rebuilding one subject's Views is now logged and the page goes on, like a rebuild that reports itself incomplete. Before, the error stopped the page before its cursor advanced, so every later pass read the same turns and paid for the same model calls again (`S2.2.5 F09`). The subject's new rows keep `projection_pending` for the repair pass.
- `src/menhir/services/counting_consolidation_run.py`: each scheduled counting pass now first retries the rebuilds still owed on any namespace's counting watermark, without model calls. Before, a subject that only lost rows stayed owed until its namespace had new turns, so in a quiet namespace its View kept the old count.
- `list_counting_owed_namespaces` (Neo4j and FalkorDB): lists the namespaces with owed rebuilds, least recently claimed first.
