# Section audit: S3.4 (wardens and the assertion pipeline)

Reviewed at `ffdaae05ac971c7ac5065fd8c370bdd1be33e51a` on 2026-12-30. Three units, all 18 audit codes.

Result: no P1 or P2, 16 open P3 findings. Nothing was removed.

An old finding that is still wholly open keeps its ID. Every other old finding is closed; where part of one is left, the remainder has a new ID.

One reviewer read the three units. The orchestrator then checked the findings against the code and ran the ones marked 'reproduced offline'. Nothing was run on a live database.

Four findings need the owner's decision: S3.4.1 F02 and F09, S3.4.3 F02, and the unlabelled replaced memories in S3.4.3.

## S3.4.1 Warden verdict model and chain

Record `b1f30101-5f4f-4a49-aa05-64d5e8cd2595`, replaces `6042bba2-fa7b-47d6-9e68-accd8c6085eb`.

Old findings closed: F01, F03, F05, F06, F07, F08, F10. Still open: F02, F04, F09.

Audit codes with findings: A01, A02, A03, A08, A12, A13.

- **F02** (A02) A memory that is both replaced and in an open or aged-out conflict shows only the 'historical' label. WardenChain keeps the first of equal flags, and OracleAdmissionWarden runs before ContradictionWarden, so the possible_conflict or unsettled_conflict label is lost. First-label-wins is documented and tested, so showing both is an owner decision. *Fix:* Carry every flag label on the verdict, or document that a conflict label can be hidden. (reproduced offline)
- **F04** (A08) A scope conflict is refused twice, by ScopeWarden and by OracleAdmissionWarden. Only a SCOPE contradiction raises the combiner's blocked logit, so 'blocked logit > 0' is the scope check again. The outcome does not change; the reason string names two guards for one cause. *Fix:* Say in both docstrings that the second refusal is a deliberate backstop, or drop it. (confirmed from code)
- **F09** (A01) The retrieval-loop guard is not connected to anything. Nothing in src builds ExhaustionWarden or sets WardenContext.retrieval_stats, and the per-session retrieval counters it needs do not exist. The attenuation paths in the chain and the pipeline have no other producer (#1289). *Fix:* Owner decision: build the counters and wire it in behind a setting, or remove the guard and its paths. (confirmed from code)
- **F11** (A12) exhaustion_factor repeats the decision-to-factor mapping ExhaustionWarden already has. The function has test callers only. It clamps its factor and the warden does not, so the two copies already differ. *Fix:* Decide with F09: have the warden call it, or delete it. (confirmed from code)
- **F12** (A03) An attenuation factor above 1, negative or NaN reaches the final score. Neither WardenVerdict, WardenChain nor AssertionPipeline bounds the factor. 1.5 raises scores, -1.0 reverses their order and NaN gives NaN scores. No warden in production sets a factor, so this needs a custom warden. *Fix:* Validate the factor as a finite number in [0, 1] in WardenVerdict. (reproduced offline)
- **F13** (A13) OracleAdmissionWarden's docstring lists its rules in the wrong order. It puts the blocked check last although it runs before the oracle checks, leaves out the temporal checks that run first, and says the warden does not judge scope although the blocked logit is the scope check. *Fix:* Rewrite it in code order (unit invariant I4). (confirmed from code)
- **F14** (A01) No production code ever sets QueryIntent.CONFLICT. AssertionPipeline maps every lens to CURRENT or HISTORICAL, so the wardens' behaviour under a conflict intent runs only in tests. *Fix:* Remove the member with the belief.py branch that reads it, or map a lens to it. (confirmed from code)
- Accepted (A15): The chain's reason lists each warden's decision but not its reason text. The individual reasons are built and then dropped; the decisions are enough to see which guard acted.
- Accepted (A15): ScopeWarden says 'same scope' when every dimension is unknown. The decision is right, only the wording is loose.
- Accepted (A02): The superseded check returns before the oracle conflict check. No default oracle emits a conflict result, and the recorded-conflict flag is checked by ContradictionWarden on its own.

Unwired code:

- UNWIRED, undecided: `domain/warden.py#ExhaustionWarden`. Searched src: no code builds ExhaustionWarden or passes wardens= to AssertionPipeline, and nothing sets retrieval_stats. Only tests use it. ADR 0024 and docs/research/retrieval/retrieval-control-rails.md (Guard 6) plan it as an off-by-default guard. It needs per-session retrieval counters that do not exist (#1289).
- UNWIRED, undecided: `domain/exhaustion.py#exhaustion_decision`. Searched src: no code builds ExhaustionWarden or passes wardens= to AssertionPipeline, and nothing sets retrieval_stats. Only tests use it. ADR 0024 and docs/research/retrieval/retrieval-control-rails.md (Guard 6) plan it as an off-by-default guard. It needs per-session retrieval counters that do not exist (#1289).
- UNWIRED, undecided: `domain/exhaustion.py#RetrievalStats`. Searched src: no code builds ExhaustionWarden or passes wardens= to AssertionPipeline, and nothing sets retrieval_stats. Only tests use it. ADR 0024 and docs/research/retrieval/retrieval-control-rails.md (Guard 6) plan it as an off-by-default guard. It needs per-session retrieval counters that do not exist (#1289).
- UNWIRED, undecided: `domain/exhaustion.py#ExemptReason`. Searched src: no code builds ExhaustionWarden or passes wardens= to AssertionPipeline, and nothing sets retrieval_stats. Only tests use it. ADR 0024 and docs/research/retrieval/retrieval-control-rails.md (Guard 6) plan it as an off-by-default guard. It needs per-session retrieval counters that do not exist (#1289).
- UNWIRED, undecided: `domain/exhaustion.py#ExhaustionDecision`. Searched src: no code builds ExhaustionWarden or passes wardens= to AssertionPipeline, and nothing sets retrieval_stats. Only tests use it. ADR 0024 and docs/research/retrieval/retrieval-control-rails.md (Guard 6) plan it as an off-by-default guard. It needs per-session retrieval counters that do not exist (#1289).
- TEST_ONLY, undecided: `domain/exhaustion.py#exhaustion_factor`. Searched src: no caller, not even ExhaustionWarden. tests/domain/test_warden.py and tests/domain/test_exhaustion.py call it. It repeats the warden's own mapping. Decide it together with the guard.

Not established:

- Nothing was run on a live Neo4j or FalkorDB for this review.

## S3.4.2 Memory scope identity and conflict check

Record `ce1779c2-bcf9-413b-bc14-64593f470153`, replaces `9fba52ab-f722-45ad-98ef-a69483a65872`.

Old findings closed: F01, F02, F03, F04, F05, F06. Still open: none.

Audit codes with findings: A02, A13.

- **F07** (A13) The comment above SCOPE_DIMENSIONS is wrong for namespace. It says a dimension conflicts only when set on both sides. A set query namespace also conflicts with a candidate that has none, which is what keeps unverified memories out. *Fix:* Say that namespace is directional, as the function docstring does. (confirmed from code)
- **F08** (A02) scope_conflict raises TypeError when the query namespace is not a string. Recall normalizes the namespace first, so only a direct caller can reach it, and the module does not say so. *Fix:* Document the error in the docstring; do not treat the value as unscoped. (reproduced offline)

Unwired code: none found.

Not established:

- Nothing was run on a live Neo4j or FalkorDB for this review.
- Whether every seeded candidate path (scalar history, facet lane) supplies a namespace was not traced; a missing one is refused, not leaked.

## S3.4.3 Assertion pipeline

Record `bc336bfd-5003-4924-b3fc-2b8c51c49cb0`, replaces `b3f3d704-632b-4b8e-b84a-4ca403f74769`.

Old findings closed: F01, F03, F04, F05, F06, F07, F08, F09, F10. Still open: F02.

Audit codes with findings: A02, A06, A08, A11, A14.

- **F02** (A02) 'Is this still true?' questions hide a memory with an open conflict. The 'any' lens maps to CURRENT for the wardens, so ContradictionWarden refuses a row whose conflict is unresolved, although the lens is meant to show old and new side by side. Replaced rows are shown and labelled; only open conflicts are hidden. *Fix:* Owner decision: flag instead of refuse under 'any', or document it. (reproduced offline)
- **F11** (A14) A question about the past without a date returns replaced memories with no label. For 'have we already tried X' or 'what did I used to drive', rows that are superseded, have only expired facts or are historical artifacts are admitted unlabelled, mixed with current ones. The same rows are labelled 'historical' for a plain question. Rows whose own end date has passed are labelled later in recall_pipeline_run.py. *Fix:* Owner decision (changes output): label them 'historical' under every intent. (reproduced offline)
- **F12** (A14) The unsettled_conflict label can never be reviewed or cleared. Aging a confirmed conflict sets 'auto-resolved' and clears the group id, and every listing, requeue and resolve query needs a group id. The label goes only if the memory enters a new conflict. Already tracked as #757. *Fix:* See #757. (confirmed from code)
- **F13** (A08) A custom wardens list ignores contradiction_interrupt=True. The flag only affects the default chain, and nothing warns the caller. No src caller passes wardens (#1289). *Fix:* Reject the combination, or document it on the constructor. (confirmed from code)
- **F14** (A06) A candidate the executor leaves out disappears, and recall then keeps it unchecked. run() skips ids missing from the executor's result, and the frontier removes only ids it finds in outcome.refused. The production executor returns every id, so this needs a custom executor. *Fix:* Append a REFUSE row for every dispatched id with no result. (reproduced offline)
- **F15** (A06) OracleExecutor's prefetch changes what the oracles see but not what the wardens see. The wardens read the candidates passed to run(), so scope and conflict checks could use older metadata than the oracles. Nothing in src sets prefetch. *Fix:* Return the prefetched candidates to the pipeline, or remove prefetch. (confirmed from code)
- **F16** (A11) No test covers a 'still true?' question against a memory with an open conflict. tests/test_s3_c9_oracle_intent.py covers replaced, ended, future and historical rows under that lens, but no conflict row. *Fix:* Add the case once F02 is decided. (confirmed from code)
- Accepted (A05): If the whole check fails, recall returns the unchecked order. The frontier does this on purpose so that recall never breaks, and reports the state as failed.
- Accepted (A05): A caller cannot pin the 'current' lens against the classifier. This is documented; auto_intent=False is the way to do it.
- Accepted (A12): _apply_temporal_verdict changes nothing with the default chain. It is a safety net for a custom chain without OracleAdmissionWarden.
- Accepted (X01): The erase check here does not fire in recall. Recall does not select erased_at, and erased rows are filtered by the read query. This is an extra layer.
- Accepted (A08): An empty wardens list gives the default chain. This fails closed on purpose and is tested.

Unwired code: none found.

Not established:

- Nothing was run on a live Neo4j or FalkorDB for this review; the conflict aging writers were compared by reading.
- The lock order of the conflict aging writers was not traced.
