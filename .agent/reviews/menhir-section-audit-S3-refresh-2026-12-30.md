# Section audit: S3.1 to S3.3 refresh after #1899 and #1900

Reviewed at `a92f94b2f59ebbb7b2fc14855b9c26bfba1ad71c` on 2026-12-30. 16 units, all 18 audit codes.

Result: no open P1 or P2, 109 open P3 findings. S3.3.3 F01 (P2) and S3.3.4 F01 are fixed.

This is a refresh, not a second full review. The source diff of the two pull requests was read against each unit's invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward.

## What changed

- #1899: for a past world-time date, recall now also reads the dates of replaced facts. In `recall_pipeline_run.py` this is one more argument to `_attach_frontier_metadata`, true only for a world-time cutoff before now. Every other recall takes the same path as before.
- #1900: "when I", "before I" and "after I" count as history only before a past-tense verb.
- Three invariants were updated: S3.3.3 I6, S3.3.4 I1 and S3.3.6 I6.

## Accepted limits of the fixes

- S3.3.3: if a replaced fact has no recorded start, or an entity has more than 64 facts, the memory is kept rather than judged. In the copy of production this was 7 and 0 entities.
- S3.3.3: the dates of all facts are read as one span, so a gap between two facts is not seen.
- S3.3.4: verbs spelled the same in both tenses ("set", "put", "read") count as present, "shouldn't" and "wouldn't" are not counted as past, and rarer irregular verbs are missed.

S3.3.6 F03 stays open: the new recall test runs a question that leaves the fact-edge projection out, but it was not shown to fail when the projection is kept.

## S3.1.1 Entity hybrid search (BM25 + cosine)

Record `fe3dbe39-c597-496c-b35f-9cea67078fe5`, replaces `6ef6224e-6902-4429-8504-1465492c7b65` ([detail](menhir-section-audit-S3.1-2026-12-30.md)).

Changed files read: `temporal.py`, `recall_pipeline_run.py`. Tests: 67 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.1.2 Facet candidate lane and rank fusion (opt-in shadow slice)

Record `9f7b81ee-dced-4c9d-b5be-4a3ce4c07087`, replaces `1a20f001-fe19-4dce-977e-0cf52b2ea4c7` ([detail](menhir-section-audit-S3.1-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 59 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.1.4 Source-memory episode lane and recall_memories compact bounding

Record `bbc115e1-b3e4-44a9-8733-74514e0864ab`, replaces `45aafe53-b110-4bc0-941d-d699cdc4e185` ([detail](menhir-section-audit-S3.1-2026-12-30.md)).

Changed files read: `temporal.py`, `recall_pipeline_run.py`. Tests: 137 passed, 28 skipped.

Open: F05, F01, F02, F03, F04.

## S3.1.5 Still-processing note, observation dedup and node admission

Record `ec931858-ab38-45d7-888e-f694e91e0ba9`, replaces `16c340e0-ab43-4bde-981f-e9eb4bab2c42` ([detail](menhir-section-audit-S3.1-2026-12-30.md)).

Changed files read: `temporal.py`, `recall_pipeline_run.py`. Tests: 135 passed, 32 skipped.

Open: none.

## S3.1.6 Keyword search and ranking

Record `83f39408-9acb-4395-b047-d0d228aad01d`, replaces `58a4f463-9b07-4c44-b00e-a9d4694ea702` ([detail](menhir-section-audit-S3.1-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 190 passed, 13 skipped.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14.

## S3.2.1 Relevance scoring and retrieval trace record

Record `8c34d5a5-bab4-46ed-9414-85ad76cd3925`, replaces `e8499fb1-97ae-4462-a0aa-75ee572a1a68` ([detail](menhir-section-audit-S3.2-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 112 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08.

## S3.2.2 Pinned cross-encoder rerank

Record `1b341a5e-b924-49ec-ad3f-69e09a5c7609`, replaces `1694cfd0-de71-4116-a11e-8274aafc1702` ([detail](menhir-section-audit-S3.2-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 197 passed, 2 skipped.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.2.3 Graph adjacency signal and recall reinforcement

Record `c0764d62-eefe-4232-992a-bd2c272f650b`, replaces `233ba172-7c76-47be-8006-ca300b72fbf0` ([detail](menhir-section-audit-S3.2-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 125 passed, 63 skipped.

Open: F01, F02, F03, F04, F05, F06.

## S3.2.4 Stale count-lead attribute relation

Record `ec645325-11bb-4d3f-99ff-4dea028b1c75`, replaces `cc57a1fa-c033-4554-9009-c54f735a90b7` ([detail](menhir-section-audit-S3.2-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 75 passed.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.3.1 Oracle contract and bounded executor

Record `2c5fd38c-2fb2-41e3-8992-d9849912613d`, replaces `70d872c9-4226-4e3c-aa08-8d703827c57e` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 42 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.3.2 Per-candidate oracle set

Record `62360978-cdd0-4420-a36c-440e1fa87cd7`, replaces `97edadaa-8806-4d5d-a872-c35de91f8dca` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `query_intent.py`, `temporal.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 153 passed.

Open: F01, F02, F03, F04, F05, F06.

## S3.3.3 Bitemporal fact producer

Record `38790489-18c6-47cb-bc7e-b666a1794ad7`, replaces `a1cbd214-70c4-4907-b063-60ebfe3ee3e9` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `temporal.py`, `reads_provenance.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 83 passed, 6 skipped.

Closed: F01 (#1899), F09 (#1899).

New: **F10** (A11) P3. Some time rules have no test. Missing: world_time_key across time zones, ties in the edge projection, and the 'superseded' marker in was_known_at. This is what is left of the old F09.

Open: F02, F03, F04, F05, F06, F07, F08, F10.

## S3.3.4 Task intent, content role and affinity

Record `a31a7115-572b-4f62-8311-0e6165bb83e8`, replaces `8ad89895-754d-4ddb-9159-bb33be07d3c2` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `query_intent.py`, `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 111 passed.

Closed: F01 (#1900).

Open: F02, F03, F04, F05, F06.

## S3.3.5 Log-space oracle combiner

Record `266795f1-92cb-4068-bd71-20b15cceebbb`, replaces `0d5e59a8-986d-4106-9f17-aed968b8c2a6` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 69 passed.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.3.6 Recall oracle frontier

Record `820dae58-25ab-4267-afd8-ff6ccd645334`, replaces `b1e9b1d8-56c4-4377-8d94-b1c13e2f962d` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `temporal.py`, `reads_provenance.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 217 passed, 2 skipped.

Open: F01, F02, F03, F04, F05.

## S3.3.7 Evidence-kind mapping

Record `c9d46dd6-5a6d-4df6-824c-dd394aac91e2`, replaces `8346ae7e-36b5-4709-8951-3b2a613cfac4` ([detail](menhir-section-audit-S3.3-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 95 passed.

Open: F01, F02, F03, F04.
