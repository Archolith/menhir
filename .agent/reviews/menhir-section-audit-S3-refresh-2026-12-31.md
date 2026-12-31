# Section audit: section 3 refresh after the pull requests merged up to #1948

Reviewed at `17b5bc7de761897fcdea25ca6f70b2d44238c4b3` on 2026-12-31. 27 units, all 18 audit codes.

Result: no open P1 or P2, 181 open P3 findings in these units. S3.6.2 F14 (P2, #1945) is fixed.

This is a refresh, not a second full review. The source changes since each unit's last review were read against its invariants and open findings, and each unit's tests were rerun. Verdicts on unchanged code come from the earlier reviews, which also hold the detail of the findings carried forward. Live-database tests were skipped in these runs.

## What changed

- #1906: `build_context` keeps both memories when they state different values.
- #1909: value history follows the subject check, so a question about one person no longer gets another's history.
- #1912: `list_entities` finds entities when filtered by kind.
- #1913: recall keeps a confirmed and an inferred fact about the user when their values differ.
- #1915: the entity profile lists facts that have not started yet as upcoming.
- #1917, #1918: a fact with a known future replacement stays current until the replacement starts.
- #1948: today's value no longer leads the answer to a question about a named past period.
- Four invariants were updated (S3.2.3 I2, S3.3.3 I6, S3.3.6 I6, S3.6.2 I3) and one was added to S3.3.3.

## Accepted limits of the fixes

- #1948: some past wording is not recognised, such as "last Christmas", "the other day" and "in '23".
- #1948: the value is still offered as advisory, so with reranking on it can be cut if it ranks low. An expiry verdict can still lead a past-period question.
- #1917, #1918: where the reason a fact ended is not recorded (`MENHIR_FACT_ENDED_BY`, off by default), a fact that ends by itself on a later date also stays current until that date.

## S3.1.1 Entity hybrid search (BM25 + cosine)

Record `4c9ff79b-ccd9-457b-baf0-6cb1a91e5903`, replaces `fe3dbe39-c597-496c-b35f-9cea67078fe5` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal.py`, `recall_pipeline_run.py`. Tests: 67 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.1.2 Facet candidate lane and rank fusion (opt-in shadow slice)

Record `88170d8b-4ba7-49ba-b1a0-6136d7b4cec6`, replaces `9f7b81ee-dced-4c9d-b5be-4a3ce4c07087` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 59 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.1.4 Source-memory episode lane and recall_memories compact bounding

Record `80769bf6-1757-4fd4-8d1b-57388977a838`, replaces `bbc115e1-b3e4-44a9-8733-74514e0864ab` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `routes_support_recall.py`, `recall.py`, `temporal.py`, `cypher.py`, `formatters_memory.py`, `context_builder.py`, `recall_pipeline_run.py`. Tests: 137 passed, 28 skipped.

Open: F05, F01, F02, F03, F04.

## S3.1.5 Still-processing note, observation dedup and node admission

Record `8ca809a1-abb8-4e86-bdf5-5715f3b78b15`, replaces `ec931858-ab38-45d7-888e-f694e91e0ba9` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal.py`, `cypher.py`, `formatters_memory.py`, `recall_pipeline_run.py`. Tests: 135 passed, 32 skipped.

Open: none.

## S3.1.6 Keyword search and ranking

Record `81a6ea45-750a-4de4-94c5-ac74050e76ba`, replaces `83f39408-9acb-4395-b047-d0d228aad01d` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 190 passed, 13 skipped.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13, F14.

## S3.2.1 Relevance scoring and retrieval trace record

Record `11fb5cf3-4f9e-448e-8c3e-4648892aad28`, replaces `8c34d5a5-bab4-46ed-9414-85ad76cd3925` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_frontier.py`. Tests: 112 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08.

## S3.2.2 Pinned cross-encoder rerank

Record `71d3c4c0-9411-40b6-8ee5-bf0d37b24c11`, replaces `1b341a5e-b924-49ec-ad3f-69e09a5c7609` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 197 passed, 2 skipped.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.2.3 Graph adjacency signal and recall reinforcement

Record `f1d0deee-b725-4275-8ff9-f1909777346c`, replaces `c0764d62-eefe-4232-992a-bd2c272f650b` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall.py`, `temporal.py`, `memory_queries_provenance.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_adjacency.py`. Tests: 145 passed, 63 skipped.

Open: F01, F02, F03, F04, F05, F06.

## S3.2.4 Stale count-lead attribute relation

Record `254b4a54-3ff0-4ab2-bea4-ca74050c70aa`, replaces `ec645325-11bb-4d3f-99ff-4dea028b1c75` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall.py`, `recall_pipeline_run.py`. Tests: 75 passed.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.3.1 Oracle contract and bounded executor

Record `a3b666ce-bc80-4cec-b13e-a36d82c4fefd`, replaces `2c5fd38c-2fb2-41e3-8992-d9849912613d` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 42 passed.

Open: F01, F02, F03, F04, F05, F06, F07, F08, F09.

## S3.3.2 Per-candidate oracle set

Record `81f26d14-8115-4164-a49d-3df240a0841a`, replaces `62360978-cdd0-4420-a36c-440e1fa87cd7` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal.py`, `candidate_provenance.py`, `cypher.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 153 passed.

Open: F01, F02, F03, F04, F05, F06.

## S3.3.3 Bitemporal fact producer

Record `f82403fb-5eb6-44d9-b5de-5100c444c262`, replaces `38790489-18c6-47cb-bc7e-b666a1794ad7` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal.py`, `temporal_intent.py`, `cypher.py`, `reads_provenance.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_frontier.py`. Tests: 103 passed, 12 skipped.

Open: F02, F03, F04, F05, F06, F07, F08, F10.

## S3.3.4 Task intent, content role and affinity

Record `bd415169-b26a-4317-8331-efa8c8fa773d`, replaces `a31a7115-572b-4f62-8311-0e6165bb83e8` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal_intent.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 111 passed.

Open: F02, F03, F04, F05, F06.

## S3.3.5 Log-space oracle combiner

Record `11c0adf8-d9c5-4211-aa18-e097a17ec7f7`, replaces `266795f1-92cb-4068-bd71-20b15cceebbb` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 69 passed.

Open: F01, F02, F03, F04, F05, F06, F07.

## S3.3.6 Recall oracle frontier

Record `e111e4bc-f2c0-4443-847a-f118b8e5aa24`, replaces `820dae58-25ab-4267-afd8-ff6ccd645334` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `temporal.py`, `temporal_intent.py`, `candidate_provenance.py`, `reads_provenance.py`, `pending_reads.py`, `recall_pipeline_run.py`, `recall_policies.py`, `recall_support_frontier.py`. Tests: 237 passed, 8 skipped.

Open: F01, F02, F03, F04, F05.

## S3.3.7 Evidence-kind mapping

Record `82223318-42bc-4509-abd6-0d97ec93b807`, replaces `c9d46dd6-5a6d-4df6-824c-dd394aac91e2` ([detail](menhir-section-audit-S3-refresh-2026-12-30.md)).

Changed files read: `candidate_provenance.py`, `recall_pipeline_run.py`, `recall_support_frontier.py`. Tests: 95 passed.

Open: F01, F02, F03, F04.

## S3.4.1 Warden verdict model and chain

Record `8a73e670-fe65-4bab-9e49-95dbee5fd7f8`, replaces `82d0bb12-79fd-48fc-852d-7ce5ad82274f` ([detail](menhir-section-audit-S3.4-2026-12-30.md)).

Changed files read: `temporal.py`, `recall_pipeline_run.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 110 passed.

Open: F02, F04, F11, F12, F13, F14, F15.

## S3.4.2 Memory scope identity and conflict check

Record `3331b124-5ec8-4f0c-af86-e56cdde2494a`, replaces `5cc0f228-dd0f-4cd8-b584-8c250dd7d66e` ([detail](menhir-section-audit-S3.4-2026-12-30.md)).

Changed files read: `cypher.py`, `recall_pipeline_run.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 107 passed.

Open: F07, F08.

## S3.4.3 Assertion pipeline

Record `e5cef5d5-2638-468d-80b7-79c89f3009df`, replaces `22730adb-43da-4c2e-bd06-0f4681e2af6d` ([detail](menhir-section-audit-S3.4-2026-12-30.md)).

Changed files read: `temporal.py`, `cypher.py`, `formatters_memory.py`, `recall_pipeline_run.py`, `recall_support_adjacency.py`, `recall_support_frontier.py`. Tests: 132 passed.

Open: F11, F12, F13, F14, F15, F16, F17.

## S3.5.2 Startup bootstrap handshake

Record `ea67878d-74cc-45dd-b16a-feeef1aa638e`, replaces `f9f0b981-cee0-47ed-88d8-3293cf44800c` ([detail](menhir-section-audit-S3.5-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 39 passed.

Open: F07, F12, F13, F14, F15, F16, F17, F18, F19, F20.

## S3.5.5 RecallService facade

Record `81e9327a-2456-4602-895a-34e332511ed6`, replaces `741880fb-0186-4296-89d1-aeee2e23c27e` ([detail](menhir-section-audit-S3.5-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 140 passed, 2 skipped.

Open: F03, F09, F10, F11, F12, F13, F14, F15.

## S3.5.10 Token-budgeted context packing

Record `2c25b280-8940-4cf7-aa24-2813b9271eb1`, replaces `d7d8bc95-1033-41ca-a7b4-326bad856530` ([detail](menhir-section-audit-S3.5-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 115 passed.

Open: F01, F14, F15, F16, F17, F18, F19, F20.

## S3.5.11 Ranked-recall coordinator and policies

Record `c3918c6d-ed23-4e7f-ad55-c6c0814f145b`, replaces `79ca6298-9440-4ad1-b06b-17bc1a04cdda` ([detail](menhir-section-audit-S3.5-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 96 passed, 8 skipped.

Open: F02, F04, F05, F06, F07, F08, F09, F10.

## S3.5.12 Entity profiles

Record `07f2f6b4-5b73-4f38-9f1f-11bda80f02f6`, replaces `4a6f5d3b-44d8-4eed-b9e5-f1d118dd4e7c` ([detail](menhir-section-audit-S3.5-2026-12-30.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 520 passed, 46 skipped.

Open: F03, F04, F05, F06, F07, F08, F09, F10.

## S3.6.1 Current scalar authority

Record `4f9e18c2-8c36-4d44-a6ba-4e1d46c95fac`, replaces `fb022c2a-59db-4bb1-bb2d-9aae2d1ba25a` ([detail](menhir-section-audit-S3.6-2026-12-31.md)).

Changed files read: `temporal_intent.py`, `recall_pipeline_run.py`. Tests: 229 passed, 89 skipped.

Open: F09, F14, F15, F16, F17, F18, F19.

## S3.6.2 Authority lane gating and freshness demotion

Record `53280cdc-f295-4b88-be57-baddf4e891fd`, replaces `3445c4e2-9d4c-464f-8ec0-47a89aabb551` ([detail](menhir-section-audit-S3.6-2026-12-31.md)).

Changed files read: `temporal_intent.py`, `recall_pipeline_run.py`. Tests: 260 passed, 1 skipped.

Closed: F14 (#1948).

Open: F15, F16, F17.

## S3.6.4 Replaced-value matching and change labels

Record `f5d7154c-253d-4678-a8bd-a6cbfe13ca33`, replaces `fd1d67b4-ed97-4947-9f8c-74a14af23271` ([detail](menhir-section-audit-S3.6-2026-12-31.md)).

Changed files read: `recall_pipeline_run.py`. Tests: 228 passed, 80 skipped.

Open: F01, F02, F03, F04.
