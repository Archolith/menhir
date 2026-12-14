# Section audit S3.5.1 (Scalar view authority) - pilot review

Lane: review-lane (Sonnet first pass, unverified)

Finding-ID prefix assigned for this review: `b0014f80-9876-4995-a765-aafd59e43c1f`.
Note: `section_audit snapshot` generated its own `review_uuid` (`63ab9749-632d-4391-866a-f85b4d8b6941`) in
`record-template.json`; a human must reconcile which UUID the record keeps.

## 1. Scope & pin

- Unit S3.5.1, risk high. Audits A02 Correctness, A03 Invariants, A11 Tests, A14 Memory quality.
  Reviewed SHA `e4dceacb` (`e4dceacb0733e5a0b29356c777d6714f2ad12fd6`; `src/` identical to main `9972c918`).
- Worktree `.agent/worktrees/menhir-section-audits-p3`, branch `feat/section-audits-p3-pilots`. No file under `src/`, `tests/` or the registry was edited
  (`git status --short src tests` empty at the end). Mutants ran on a copy of `src/` plus a copy of `tests/` under the scratchpad, never on disk in the worktree.
- Registry scope (`python -m scripts.section_audit scope S3.5.1`): owns `domain/scalar_view_authority.py`; watches `domain/scalar_view_suppression.py`,
  `services/recall_pipeline_run.py`, `services/recall_support_frontier.py`; tests `tests/test_scalar_history_service.py`, `tests/test_scalar_view_authority.py`,
  `tests/test_scalar_view_authority_phase_d.py`; invariants I1-I4; entry point `scalar_view_authority.py#decide_view_authority`;
  callers_to_inspect = the 3 watched files.
- Registry invariants (verbatim):
  - I1 Only a current-state query can suppress a fact; historical, previous-value, comparison and ambiguous intents stay advisory.
  - I2 Suppression requires the same resolved subject, an exact slot match, a grounded evidence tier, exactly one view_current View, and a strictly older fact with a different value.
  - I3 Any unproven gate yields an advisory outcome and recall behaviour is unchanged.
  - I4 The authority decision is pure and side-effect-free: it computes a decision from materialised inputs and does not touch recall or storage.
- Scope enumeration: 4 source files (owns+watches) = 2722 lines (184+131+1997+410), 3 test files = 1048 lines (791+156+101), total 7 files / 3770 lines.
- Scratchpad directory (all offline fixtures): `C:/Users/thron/AppData/Local/Temp/claude/s/869715782693/scratchpad/s351/`
  Files, each under that directory: `test_s351_chain.py`, `test_s351_pure.py`, `test_s351_cypher_capture.py`, `run_mutants.py`, `baseline.py`, `mutants_log.txt`,
  `cypher_capture.txt`, `record-template.json`.

## 2. Method reached (what was actually read)

Coverage table (row count 7 = enumerated 7):

| File | Lines | Depth |
|---|---|---|
| src/menhir/domain/scalar_view_authority.py (owned) | 184 | read-deep, whole file |
| src/menhir/domain/scalar_view_suppression.py | 131 | read-deep, whole file |
| src/menhir/services/recall_pipeline_run.py | 1997 | read-light: 478-840 (injection path, G17 query-subject resolution), 1140-1230, 1320-1430 (suppression call site 1343-1357); remainder NOT READ |
| src/menhir/services/recall_support_frontier.py | 410 | read 250-410 (`_plan_view_authority_suppression` 348-410); 1-249 NOT READ |
| tests/test_scalar_history_service.py | 791 | read-light: function list only. It rebuilds ScalarStateService history and imports neither authority nor suppression: irrelevant to this unit |
| tests/test_scalar_view_authority.py | 156 | read-deep |
| tests/test_scalar_view_authority_phase_d.py | 101 | read-deep |

Files read that are neither owned nor watched (see Registry feedback):
- Source: `infrastructure/typed_assertion_write_repository.py` (33-60, 360-453; the `suppressible_provenance` Cypher; essential), `domain/temporal_intent.py` (whole, classifier),
  `domain/temporal_lexicon.py` (21-22), `domain/temporal.py` (`parse_iso8601`), `domain/typed_assertion.py` (`EVIDENCE_TIERS`, `normalize_scalar`, 88-90),
  `domain/assertion_operations.py`, `domain/scalar_state_fold.py` (220-365), `services/scalar_state_service.py` (100-151), `infrastructure/typed_assertion_models.py` (125-150),
  `infrastructure/scalar_view_repository.py` (465-520), `services/retire_judge.py` (80-175), `config/authority_gates.py`, `config/settings_model.py` (286-306),
  `config/feature_flags.py` (54-68, 250-256), `core/bootstrap.py` (290-300), `cli/bootstrap.py` (118), `services/recall_service.py` (85-92), `domain/namespace.py` (`stamped_namespace`),
  `services/recall_policies.py` (`_query_wants_history`), plus grep hits in `infrastructure/memory_graph_adapter.py:157,185`, `infrastructure/graph_backend.py:178`,
  `infrastructure/falkor_backend/reads_provenance.py:333`, `infrastructure/neo4j_backend/timeline_replay.py:273`.
- Tests: `tests/test_scalar_view_suppression.py` (planner and intent), `tests/test_scalar_view_suppression_provenance_live.py` (4 online tests; read, not run),
  `tests/test_counting_recall_authority_only.py` (476-490), `tests/test_authority_requires_lane.py`, `tests/infrastructure/test_falkor_operation_matrix_parity.py` (1353),
  `tests/conftest.py` (stub adapter), `tests/test_scalar_history_recall.py` (stub setup helpers), `tests/test_scalar_view_collapse_drilldown.py`,
  `tests/test_history_intent_current_advisory.py` (run only).
- Docs: `.agent/plans/menhir-section-audits-2026-12-11.md`, `.agent/audit/README.md`, `.agent/audit/units/S3.5.1.json`, `.agent/reviews/menhir-section-audit-S1.3.5-pilot-2026-12-14.md` (format).
  Not read: the design docs the code comments cite (`menhir-scalar-view-enablement-sequence.md`, `.agent/plans/menhir-168-phase0-baseline-contract.md`).

Offline tests run (all `-p no:cacheprovider`, PYTHONPATH worktree `src` and root):
- `tests/test_scalar_view_authority.py tests/test_scalar_view_authority_phase_d.py tests/test_scalar_history_service.py tests/test_scalar_view_suppression.py tests/test_authority_requires_lane.py
  tests/test_history_intent_current_advisory.py tests/test_scalar_view_suppression_provenance_live.py`: 89 passed, 4 skipped (the 4 live online tests are NOT RUN).
- The LISTED trio alone: 62 passed. WIDER set (19 related files including `tests/test_recall_service.py`): 389 passed, 2 skipped.
- My own fixtures: `test_s351_chain.py` 30 passed, `test_s351_pure.py` 24 passed, `test_s351_cypher_capture.py` 2 passed (56 total; the OWN set).

## 3. Evidence chains per counterexample

Honesty labels: REAL = real code ran offline end to end (real `RecallService.recall`, real planner and decider) with a stub graph adapter whose `.backend` is a `FakeBackend`
returning fixed provenance rows (so the rows themselves are MOCKED: the Cypher did not run); QUERY-TEXT = the real `TypedAssertionRepository.suppressible_provenance` ran against a
recording stub and I asserted on the Cypher text; READ-ONLY = proven only by reading; NOT RUN = needs live Neo4j or Falkor or a model provider.
No step in this review executed a Cypher statement on a real engine. A control test proves the fixture's baseline returns both candidates, so every "absent" assertion is not vacuous.

Entry chain used by every counterexample:
`RecallService.recall` -> `recall_pipeline_run.py:1343` (`if service.scalar_view_authority_enabled and candidate_inputs`) -> `service._plan_view_authority_suppression(query, stamped_namespace(namespace), candidate_inputs)`
(`recall_support_frontier.py:348-410`: audit intent, skip a non-current intent, `getattr(self.graph_adapter,"backend",None)`, `backend.suppressible_provenance(namespace, uuids)`)
-> `TypedAssertionRepository.suppressible_provenance` (`typed_assertion_write_repository.py:383-452`) -> `plan_view_suppression` (`scalar_view_suppression.py:96`) -> `decide_view_authority`
(`scalar_view_authority.py:146-184`) -> `candidate_inputs` filtered (`recall_pipeline_run.py:1349-1352`) -> observable recall result. Any exception is caught and logged; recall is left unchanged.

### (a) Current / historical / ambiguous / future-dated questions

Same provenance row (strictly older Wednesday vs View Friday, sole current, tier `user`), different questions (`test_s351_chain.py::test_a_same_rows_different_questions`, REAL):
- "What is my day off now?" and "What is my current day off?": candidate `entity-1` (stale) suppressed, `entity-2` kept.
- "What was my day off previously?", "What did my day off used to be?" (PREVIOUS_VALUE), "... as of 2026-07-05?" (COMPARISON), "What is my day off?" (AMBIGUOUS, no cue),
  "What will my day off be next month?" (AMBIGUOUS, future, no cue): nothing suppressed, and the backend is never called (`recall_support_frontier.py` skips non-current intents before the read).
- Classifier path: `scalar_view_suppression.py:35-48` `authority_query_intent`: AS_KNOWN_AT -> PREVIOUS_VALUE, AS_OF_WORLD -> COMPARISON, CURRENT_BELIEF with a cue -> CURRENT_STATE, else AMBIGUOUS.
  `temporal_intent.py:99-118`: as-of regex first (107), history cues (111), then current cues (115). There is no comparison or future detector.
- COUNTEREXAMPLE FOUND (F02): questions that carry a current cue and also ask for comparison or future value classify CURRENT_STATE and suppress
  (`test_a_future_or_comparison_with_current_cue_still_suppresses`, REAL): "Do I have a different day off now than I did last year?" and "Is my day off now the same as it was in March?" are the clean I1 violations (comparison against an earlier value, yet the earlier value is dropped).
  Recorded observations only: "What will my day off be from now on?" and the mixed "What is my current day off, and what will it be next month?" (the latter does ask for the current value, so suppression there is defensible). "now versus before" correctly yields PREVIOUS_VALUE (history cue first).
- Future-dated EVIDENCE (not wording) is a separate counterexample (F01), see (b).
- Decision-level (pure): intents CURRENT_STATE only suppress; `tests/test_scalar_view_authority.py:56` parametrises every non-current intent and `scalar_view_authority_phase_d.py:59` pins the history question.

### (b) Stale suppression: strictly older with a different value vs same value or newer

REAL chain (`test_b_stale_vs_same_or_newer`): strictly older and different -> suppressed. Same value ("Wednesday" and "wednesday") -> kept. Fact newer than the View -> kept.
Fact equal in time to the View -> kept. Fact `valid_at` missing -> kept. View `valid_at` missing -> kept. The decider matches (`scalar_view_authority.py:175-183`, pinned by `tests/test_scalar_view_authority.py:118-143`).
- COUNTEREXAMPLE FOUND (F01): the View's value, time and tier come from the `latest` subquery (`typed_assertion_write_repository.py:431-442`): `ORDER BY a.valid_at DESC LIMIT 1` over the slot's SETS_VALUE
  assertions with no `valid_at <= now` bound, no superseded filter and no tie-break. The subquery filters `binding_pending` but NOT `activation_pending`, the very field that marks future-dated rows (`typed_assertion_models.py:136`, `activation_pending = valid_at > now`; the recompute at `typed_assertion_write_repository.py:283-302` treats the same flag), so a future-dated row is exactly what it can select. The fold ignores future assertions (`scalar_state_fold.py:228-245`, G19; `scalar_state_service.py:117,130`), and future-dated
  assertions are persisted with `activation_pending = valid_at > now` (`typed_assertion_models.py:136`). The decider has no "now" input. So a row whose `view_valid_at` is in the future and whose value
  differs from the currently-true candidate yields SUPPRESS: pure call with `view_valid_at` 2099 returns SUPPRESS (`test_s351_pure.py:34`), and through the chain the currently-true Wednesday candidate is dropped for
  "What is my day off now?" (`test_s351_pure.py:39`). The Cypher text properties (no `valid_at <=`, no `superseded`, no `activation_pending` filter) are captured in `cypher_capture.txt` and asserted in `test_s351_cypher_capture.py:31` (QUERY-TEXT; the activation_pending absence is read from the captured text, not separately asserted). Whether a live graph returns
  such a row in this shape is NOT RUN (the row is MOCKED), though the Cypher text makes it the expected behaviour.
- Boundary note: `'37.0'` vs `'37'` are treated as different values (`scalar_view_authority.py:177`, `_norm` string compare) while the fold's `normalize_scalar` equates them (S3 below).

### (c) Conflicting anchors: more than one `view_current` View, or none

- More than one: the Cypher counts Views by the slot 5-tuple (`view_count`, filtered with `coalesce(v.view_current, true)`) and emits `is_sole_current = (view_count = 1)`; the decider gates on it
  (`scalar_view_authority.py:171-173`). REAL chain: `is_sole_current=False` -> kept; `view_current=False` -> kept. Pinned by `tests/test_scalar_view_authority.py:107-117`.
- None: the Cypher keeps the row only when `view_count >= 1` (`WHERE view_count >= 1`), so zero Views yields no row and no suppression (`test_c_zero_views_means_no_rows`, REAL for the planner; Cypher QUERY-TEXT only).
- `view_current` is emitted as a literal `true AS view_current` (`typed_assertion_write_repository.py:447`) because the count already filtered non-current Views, so the decider's `view_current` half is vacuous on this path
  (not a defect by itself; noted). Mutant M17 shows the same.
- Gap: with exactly one View, the authority value is NOT read from that View but from the latest assertion (F01 mechanism), so "the View is authoritative" is approximated by "the latest assertion by `valid_at`".

### (d) Wrong subject or wrong namespace

- Subject: `plan_view_suppression` takes no query subject and stamps each row's `subject_uuid` onto the query, the View and the fact (`scalar_view_suppression.py:117-120`), so gate 2 compares a value with itself and can only
  fail on a blank (`test_d_blank_row_subject_is_advisory`) or a hand-built mismatched triple. `_plan_view_authority_suppression` passes no subject either. A query about the user's own slot suppresses a candidate whose
  slot row belongs to another subject (`test_d_query_about_other_subject_still_suppresses`, REAL; `dad-uuid` row). The candidate is tied to the slot only by `(epi:Episodic)-[:MENTIONS]->(n)` and
  `c.episode_uuid = epi.uuid` (`typed_assertion_write_repository.py:414-418`): two candidates of different subject and slot in one episode are both suppressed (`test_s351_pure.py:139`).
  The G17 fix (resolve the query subject; comment "Gate 2 was tautological because query/View/fact subjects all came from one row") exists only on the additive injection path
  (`recall_pipeline_run.py:708-737`). Confirmed offline. Whether real episodes MENTION unrelated entities is NOT RUN (Graphiti extraction semantics), so the real-data reach is SUSPECTED.
- Namespace: the pure decision has no namespace input. Isolation is in the Cypher: `c.namespace = $ns`, `a.namespace = $ns` and `v.group_id = $ns` are present; `n` and `epi` have no namespace predicate
  (QUERY-TEXT, `test_s351_cypher_capture.py:31`). The call site passes `stamped_namespace(namespace)` (REAL: `test_d_namespace_passed_to_backend_is_stamped`; "default" vs "proj"). Mutant M4 (raw namespace) survives
  the LISTED trio and is killed only by the WIDER set. Only the 4 online tests could pin the Cypher namespace predicates: NOT RUN.

Observation (consumption, not graded): the authority decision is LIVE and default-on. `RecallService.scalar_view_authority_enabled` defaults False (`recall_service.py:89`) but `core/bootstrap.py:297` and
`cli/bootstrap.py:118` pass `scalar_view_authority_effective(settings)` (`config/authority_gates.py:13`) which returns `settings.personal_memory_scalar_state_enabled`, default True (`settings_model.py:290`,
`feature_flags.py:57`); the flag itself is retired as "always on (#168 freeze)" (`feature_flags.py:254`). `MemoryGraphAdapter.backend` exists (`memory_graph_adapter.py:185`), so the `no_neo4j` skip is not
the normal path. Backends: Neo4j `timeline_replay.py:273`, Falkor `reads_provenance.py:333` (only the empty case tested, `test_falkor_operation_matrix_parity.py:1353`); the base class raises
`GraphOperationNotImplemented` (`graph_backend.py:178`), caught by the pipeline. OBSERVATION-lane candidates (assertion-id uuids) are never matched by the `n:Entity` join, so only Entity candidates can be suppressed.

## 4. Invariants I1-I4

| Inv | Chain (`path#symbol`) | Holds? | Test that would fail if it broke | Notes |
|---|---|---|---|---|
| I1 | `scalar_view_authority.py#decide_view_authority` gate 1 (152) <- `scalar_view_suppression.py#authority_query_intent` (35-48) <- `temporal_intent.py#classify_temporal_intent` (99-118) | Decision: yes. End to end: NO (F02) | `tests/test_scalar_view_authority.py:56` (decision), `tests/test_scalar_view_suppression.py` intent cases, my `test_a_same_rows_different_questions`; mutant M5 | Gate holds for the five intents it is given; the classifier assigns CURRENT_STATE to comparison/future questions with a current cue. No test pins a comparison+cue question |
| I2 | `decide_view_authority` gates 2-6; `typed_assertion_write_repository.py#suppressible_provenance` supplies the inputs | Decision: yes for gates 3-6. Gate 2 tautological on this path (F03). Authority value not now-bounded (F01) | `tests/test_scalar_view_authority.py:62-143`, `phase_d:52-76`; mutants M6-M13 | "grounded tier" is vacuous: DB admits only the four tiers and `GROUNDED_TIERS` is all four (S2) |
| I3 | `recall_support_frontier.py#_plan_view_authority_suppression` (try/except), `recall_pipeline_run.py:1343-1357`, `decide_view_authority` first-failing-gate | Holds on every failure path (backend raises, no backend, flag off, zero rows, malformed dates all leave recall unchanged: REAL). Suspected boundary exception only: a gate satisfied by a missing value (S4 blank View value) | `test_flag_off_never_calls_backend`, `test_no_backend_leaves_recall_unchanged`, `test_backend_raises_leaves_recall_unchanged` (mine); NO repo test covers the pipeline application (F04) | The failure path is fail-safe; the application path itself is untested in the repo |
| I4 | `scalar_view_authority.py` imports and calls; `scalar_view_suppression.py` imports | Yes | None in repo. My AST test `test_s351_pure.py:80` (imports exactly `__future__, dataclasses, datetime, enum, menhir.domain.temporal, menhir.domain.typed_assertion, typing`; calls only `AuthorityDecision, _advisory, _norm, _parse_dt, dataclass, datetime, frozenset, str` and string methods) and `:103` (deterministic, no input mutation) | The decider never touches storage or recall. Side effects (audit trail, logger) live in `_plan_view_authority_suppression`, outside the decider. `_EPOCH` (`scalar_view_authority.py:130`) is an unused constant |

## 5. A01-style consumption / classification table

| Item | Defined | Consumed | Status |
|---|---|---|---|
| `decide_view_authority` | `scalar_view_authority.py:146` | `scalar_view_suppression.py:121` -> `recall_support_frontier.py:348-410` -> `recall_pipeline_run.py:1343-1357` | LIVE, default-on (flag chain above) |
| `plan_view_suppression` | `scalar_view_suppression.py:96` | `recall_support_frontier.py` | LIVE |
| `suppressible_provenance` | `typed_assertion_write_repository.py:383` (Neo4j `timeline_replay.py:273`, Falkor `reads_provenance.py:333`) | `recall_support_frontier.py`; also `services/retire_judge.py:139` (CLI only, LLM judge, raw `stale_value == view_value` compare, operator-gated) | LIVE (recall); `retire_judge` queued for its owner |
| `FOUNDATION_TIERS` | `scalar_view_authority.py` | used for the "lead" path, not suppression | NOT a suppression input (documented comment contradicts gate 4: S2) |
| `_EPOCH` | `scalar_view_authority.py:130` | none | DEAD constant (cosmetic; REJECTED as a defect) |
| `scalar_view_authority_enabled` | `recall_service.py:89` | set by `core/bootstrap.py:297`, `cli/bootstrap.py:118` | LIVE |
| `tests/test_scalar_history_service.py` | n/a | does not import authority or suppression | IRRELEVANT to this unit |

## 6. Wiring

Flag: `personal_memory_scalar_state_enabled` (default True) -> `scalar_view_authority_effective` -> `RecallService.scalar_view_authority_enabled`; `tests/test_authority_requires_lane.py` binds the flag to the lane.
Call site `recall_pipeline_run.py:1343-1357` filters `candidate_inputs` after the plan; any exception is caught, logged, recall unchanged. Backend resolved through `graph_adapter.backend` (`memory_graph_adapter.py:185`).
Namespace stamped with `stamped_namespace` (`domain/namespace.py` 288-297). The injection path (`recall_pipeline_run.py:708-737`) resolves the query subject; the suppression path does not.

## 7. Tests/mutants table

Mutants ran on a scratchpad copy of `src/` (and a copy of `tests/` + `pytest.ini`, so `pythonpath = src` resolves to the mutant tree; a baseline run M0 confirmed `menhir.__file__` is the mutant tree).
Sets: LISTED = the 3 registry tests (62 passed baseline), WIDER = 19 related offline files (389 passed, 2 skipped baseline), OWN = my 56 fixtures. SURVIVED = all tests green. WIDER is run only when LISTED survives.

| Mutant | Change | LISTED | WIDER | OWN |
|---|---|---|---|---|
| M1 | delete candidate_inputs filter (pipeline) | SURVIVED | SURVIVED | KILLED |
| M2 | _plan_view_authority_suppression returns frozenset() | SURVIVED | SURVIVED | KILLED |
| M3 | ignore flag (run suppression always) | SURVIVED | SURVIVED | KILLED |
| M4 | pass raw namespace instead of stamped | SURVIVED | KILLED | KILLED |
| M5 | gate 1 removed | KILLED | not run | SURVIVED |
| M6 | gate 2 mismatch removed | KILLED | not run | SURVIVED |
| M7 | gate 3 scope compare dropped | KILLED | not run | SURVIVED |
| M8 | gate 4 always passes | KILLED | not run | SURVIVED |
| M9 | gate 4 uses FOUNDATION_TIERS | KILLED | not run | KILLED |
| M10 | gate 5 or->and | KILLED | not run | KILLED |
| M11 | gate 6 same-value check removed | KILLED | not run | KILLED |
| M12 | gate 6 < becomes <= | KILLED | not run | KILLED |
| M13 | gate 6 missing-time check removed (treat as epoch) | KILLED | not run | KILLED |
| M14 | planner: candidate-presence check removed | SURVIVED | KILLED | SURVIVED |
| M15 | intent: bare default suppresses | SURVIVED | KILLED | KILLED |
| M16 | planner: is_sole_current forced True | SURVIVED | KILLED | KILLED |
| M17 | planner: view_current forced True | SURVIVED | SURVIVED | KILLED |
| M18 | intent: AS_OF_WORLD no longer COMPARISON | SURVIVED | KILLED | KILLED |
| M19 | Cypher: drop c.namespace = $ns | SURVIVED | SURVIVED | KILLED |
| M20 | Cypher: is_sole_current always true | SURVIVED | SURVIVED | KILLED |
| M21 | Cypher: latest ordered ASC | SURVIVED | SURVIVED | KILLED |
| M22 | Cypher: drop View ss_kind match | SURVIVED | SURVIVED | SURVIVED |
| M23 | Cypher: count non-current views too | SURVIVED | SURVIVED | KILLED |
| M24 | Cypher: drop group_id on View | SURVIVED | SURVIVED | KILLED |

A11 reading: M1-M4, M14-M18 and M17 show the planner, the pipeline application and the flag are pinned only by the WIDER set or not at all (M1, M2, M3, M17 survive WIDER too; M4, M14, M15, M16, M18 survive the 3 listed tests and are killed only by WIDER). M14 (planner candidate-presence check removed) survived LISTED and OWN and was killed only by WIDER. M5-M13 (decider gates) are killed by the listed tests, so the decider itself is well pinned. M19-M24 (Cypher) survive LISTED and WIDER in every case (nothing in the repo offline pins them); my text-capture test kills M19, M20, M21, M23 and M24, and M22 (dropping the View `ss_kind` slot match) survives every set including OWN, so no test of any kind asserts it. `not run` means WIDER was skipped because LISTED already killed the mutant.

Reading the table: an invariant or gate test that exists in `tests/test_scalar_view_authority.py` kills the decider mutants (gates 1-6, `<=`, tier set). Everything outside the pure decider (the pipeline filter, the flag,
the planner, the Cypher) is either unpinned offline or pinned only by the 4 live tests (NOT RUN).

## 8. Findings classified

### CONFIRMED (read plus offline repro; Cypher row shape MOCKED, live NOT RUN)

- **F01 Future-dated evidence suppresses the currently-true fact** (A02, A14, A03/I2). `typed_assertion_write_repository.py:431-442` selects the authority value with `ORDER BY a.valid_at DESC LIMIT 1` with no
  `valid_at <= now` bound and no `activation_pending` filter (only `binding_pending`); the decider has no "now" (`scalar_view_authority.py:146-184`); the fold ignores such assertions (`scalar_state_fold.py:228-245`). Repro: `test_s351_pure.py:34` (pure decider call) and `:39` (real `RecallService.recall` via `run()` imported from `test_s351_chain.py`, FakeBackend row MOCKED).
- **F02 I1 violated by the intent classifier: comparison or future questions with a current cue are CURRENT_STATE and suppress** (A02, A03/I1, A14). `scalar_view_suppression.py:46` plus the current-cue
  rule in `temporal_intent.py:115`. Repro: `test_s351_chain.py::test_a_future_or_comparison_with_current_cue_still_suppresses` (the two comparison questions are the evidence; the two others are observations).
- **F03 Gate 2 (subject) is tautological on the production suppression path** (A03/I2, A14, A11). `scalar_view_suppression.py:117-120` and `recall_support_frontier.py:348-410` pass no query subject; the G17 fix exists
  only at `recall_pipeline_run.py:708-737`. Repro: `test_d_query_about_other_subject_still_suppresses`, `test_s351_pure.py:128,139`. The real-data trigger (an unrelated entity co-mentioned in the slot's episode) is SUSPECTED.
- **F04 No offline test pins how recall applies the plan** (A11). Mutants M1 (delete the `candidate_inputs` filter, `recall_pipeline_run.py:1349-1352`), M2 (`_plan_view_authority_suppression` returns `frozenset()`) and M3 (ignore the
  `scalar_view_authority_enabled` flag) survive the LISTED trio and the WIDER set. The only offline pipeline reference, `tests/test_counting_recall_authority_only.py:476-490`, monkeypatches the planner to `frozenset()`. M4
  (raw instead of stamped namespace) survives the LISTED trio; so do the planner mutants M14 (candidate-presence check), M15 (bare query suppresses), M16 (`is_sole_current` forced True) and M18 (as-of no longer COMPARISON), and M17 (`view_current` forced True) survives WIDER as well. M14 survives LISTED and OWN and only WIDER kills it.
- **F05 The Cypher gates are unpinned offline** (A11). The slot-match, namespace, `view_count`, `latest` ordering and tier predicates are asserted only by the 4 live tests
  (`tests/test_scalar_view_suppression_provenance_live.py`, NOT RUN) whose seed uses `operation:'absolute'`, tier `user` and a 1:1 episode-to-memory shape. All of M19-M24 survive LISTED and WIDER; M22 (`ss_kind` match dropped) survives even OWN. See section 7.
  No test pins a future-dated, multi-source, tied or cross-subject shape.

### SUSPECTED (needs live engine, Graphiti semantics or a policy owner)

- S1 Multi-source candidate: one entity with a second episode carrying the current value is dropped, because any single SUPPRESS row wins (`scalar_view_suppression.py:126-127`; offline repro `test_s351_chain.py::test_d_multi_source_candidate_any_suppress_wins`). Reachability depends on entity dedup.
- S2 Agent-tier suppression versus governance: `typed_assertion.py:88-90` says only user, manual and trusted_tool may ground an authoritative View, and the module comment treats `agent` as non-foundation, yet `GROUNDED_TIERS`
  includes `agent`, perception forces the `agent` tier, and `test_all_grounded_tiers_suppress` pins it. Gate 4 is effectively vacuous (the DB constraint admits only the four tiers). Policy question for the owner.
- S3 Gate 6 compares normalised strings: `'37.0'` vs `'37'` is "different" (`test_s351_pure.py:54`) while the fold's `normalize_scalar` equates them. Low.
- S4 A blank/None `view.value` with a non-blank fact yields SUPPRESS (`test_s351_pure.py:49`); an unproven gate should be advisory. Low.
- S5 Ties on `valid_at` in `LIMIT 1` are arbitrary, where the fold abstains with an ambiguous-anchor outcome. Unresolved.
- S6 A lingering View on an expired slot while the retire projection is delayed (`phase_d:67` pins only the same-value case). ESCALATE below.
- S7 Falkor execution of the CALL-subquery Cypher is untested (empty case only); on error the pipeline catches it, so the fail-safe is recall unchanged.
- S8 `n` and `epi` carry no namespace predicate. Low (uuids global) but namespace isolation lives only in Cypher.
- S9 Whether a View Entity can itself be a MENTIONS target and so be suppressible. Unresolved.
- S10 `services/retire_judge.py:139` consumes the same rows with an LLM judge and a raw string equality. F01 and F03 do not reach a durable retire without an operator. Queue for its owner.

### INTENTIONAL LIMITATION

- A bare query ("What is my day off?") is AMBIGUOUS and is never suppressed; the classifier is deliberately conservative (`scalar_view_suppression.py:36-40`).
- Future questions without a current cue ("next month") are AMBIGUOUS and safe.
- Non-current intents never reach the backend; the audit trail records them as skipped.
- Only Entity candidates can be suppressed; OBSERVATION-lane candidates (assertion ids) are never matched.
- Backend errors leave recall unchanged (fail-safe).

### REJECTED

- Case-insensitive subject compare (`_norm` lowercases uuids): uuids are lower-hex; no counterexample.
- Null `valid_at` ordering first under `ORDER BY ... DESC` in Neo4j: the row then fails gate 6 (missing time) and stays advisory.
- Unused `_EPOCH` constant: dead code only; not a defect.
- `view_current` literal `true`: the count already filters non-current Views; the vacuous half of gate 5 is harmless.
- `tests/test_scalar_history_service.py` being "the starting test": a registry feedback item, not a code defect.

### Open Questions

- ESCALATE: interaction between asynchronous View retirement or projection repair and the suppression read (stale lingering View, or a View mid-supersession counted by `view_count`). I did not trace the repair
  path; this is lease/persistence-ordering territory. Tag: ESCALATE.
- ESCALATE: namespace isolation of the suppression read is a security boundary pinned only by 4 NOT RUN live tests and by Cypher predicates on three of five bound nodes. I read the text, not the engine behaviour.
- Does the live Neo4j `suppressible_provenance` return exactly the row shapes my FakeBackend uses (F01, F03)? NOT RUN.

## 9. Issue drafts (do not file)

### F01 `b0014f80-9876-4995-a765-aafd59e43c1f/F01` Future-dated evidence suppresses the currently-true fact
- Units: S3.5.1. Audits: A02, A14, A03. SHA `e4dceacb`.
- Trigger: a scalar slot has a currently-true value (Wednesday) and a later-dated assertion (Friday, `valid_at` in the future, `activation_pending`). A current-state question ("What is my day off now?").
- Observed: `suppressible_provenance` picks the future-dated assertion as the authority (`typed_assertion_write_repository.py:431-442`, no `valid_at <= now`), the decider has no "now", and the currently-true Wednesday candidate is dropped from recall.
- Expected: authority value is the fold's now-bounded value (`scalar_state_fold.py:228-245`); a future-dated assertion must not suppress a present fact.
- Impact: recall drops a true fact in favour of a not-yet-true one; the user gets no answer or a wrong one.
- Evidence: `typed_assertion_write_repository.py:431-442`; `scalar_state_fold.py:228-245`; `typed_assertion_models.py:136`; offline repro `test_s351_pure.py:34,39` (scratchpad `s351/`).
- Acceptance check: a test where the latest slot assertion has `valid_at` greater than now and a different value, asserting the older candidate is still returned for a current-state question (offline decision test with a `now` input, plus the live provenance test).

### F02 `b0014f80-9876-4995-a765-aafd59e43c1f/F02` Comparison or future questions with a current cue classify CURRENT_STATE and suppress
- Units: S3.5.1. Audits: A02, A03 (I1), A14. SHA `e4dceacb`.
- Trigger: the two comparison questions "Do I have a different day off now than I did last year?" and "Is my day off now the same as it was in March?" (clean I1 violations). Recorded observations, not evidence: "What will my day off be from now on?" (future-looking) and "What is my current day off, and what will it be next month?" (mixed; suppressing the stale fact is defensible because it asks for the current value).
- Observed: `authority_query_intent` returns CURRENT_STATE (`scalar_view_suppression.py:46`) because `temporal_intent.py:115` matches `now`/`current` and no history cue matches; the stale candidate is removed.
- Expected: I1: comparison and future intents stay advisory; recall keeps the older fact the question asks about.
- Impact: comparison questions lose the very fact they compare against.
- Evidence: `scalar_view_suppression.py:35-48`; `temporal_intent.py:99-118`; repro `test_s351_chain.py::test_a_future_or_comparison_with_current_cue_still_suppresses`.
- Acceptance check: the two comparison queries classify non-CURRENT_STATE (or stay advisory) and the older candidate survives the pipeline.

### F03 `b0014f80-9876-4995-a765-aafd59e43c1f/F03` Subject gate is tautological on the suppression path
- Units: S3.5.1. Audits: A03 (I2), A14, A11. SHA `e4dceacb`.
- Trigger: a candidate entity co-mentioned in an episode with an assertion about another subject's slot.
- Observed: `plan_view_suppression` stamps the row subject onto query, View and fact (`scalar_view_suppression.py:117-120`); no query subject is resolved on this path; the other-subject row suppresses the candidate.
- Expected: I2 same resolved subject; the query subject resolved as on the injection path (`recall_pipeline_run.py:708-737`) and passed into the planner.
- Impact: unrelated subjects' history can be suppressed for a current-state question about someone else.
- Evidence: `scalar_view_suppression.py:96-127`; `recall_support_frontier.py:348-410`; `recall_pipeline_run.py:708-737`; repro `test_d_query_about_other_subject_still_suppresses`.
- Acceptance check: a planner test with query subject A and row subject B asserting an advisory `subject` gate decision and the candidate retained.

### F04 `b0014f80-9876-4995-a765-aafd59e43c1f/F04` The pipeline application of the suppression plan is unpinned offline
- Units: S3.5.1. Audits: A11. SHA `e4dceacb`.
- Trigger: remove the `candidate_inputs` filter, return an empty plan, or ignore the flag.
- Observed: LISTED and WIDER suites stay green (M1-M3); M4 (raw namespace) survives the LISTED trio.
- Expected: an offline test asserts that a SUPPRESS plan removes the candidate from the recall result, that flag-off never calls the backend and that the backend receives the stamped namespace.
- Impact: the whole user-visible effect of the feature can regress silently.
- Evidence: `recall_pipeline_run.py:1343-1357`; `tests/test_counting_recall_authority_only.py:476-490`; scratchpad `test_s351_chain.py` kills M1-M3.
- Acceptance check: adopt `test_s351_chain.py` cases (control, current vs historical, flag off, stamped namespace) and confirm M1-M3 are killed.

### F05 `b0014f80-9876-4995-a765-aafd59e43c1f/F05` The suppressible_provenance Cypher is pinned only by NOT RUN live tests
- Units: S3.5.1. Audits: A11. SHA `e4dceacb`.
- Trigger: change any predicate in `typed_assertion_write_repository.py:383-452` (namespace, `view_count`, `latest` order, `ss_kind`).
- Observed: all six Cypher-text mutants M19-M24 survive the LISTED trio and the WIDER set (nothing in the repo offline pins them). My text-capture test kills M19, M20, M21, M23 and M24; M22 (drop the View `ss_kind` slot match) survives every set including my own, so no test of any kind asserts it.
- Expected: an offline Cypher-text or stub-executor test for each gate, plus fixtures for future-dated, tied and cross-subject rows.
- Impact: gate regressions reach live recall unnoticed unless the online tests run.
- Evidence: `typed_assertion_write_repository.py:383-452`; `tests/test_scalar_view_suppression_provenance_live.py`; scratchpad `test_s351_cypher_capture.py`.
- Acceptance check: the text-capture test lands with an added `ss_kind` assertion (M22 killed), and a shape fixture for F01 and F03 fails before the fix and passes after.

## 10. Registry feedback

- `scope S3.5.1` pointed at the right pure decider and its watchers, but not at the code that decides the outcome. Missing from owns/watches: `infrastructure/typed_assertion_write_repository.py`
  (the Cypher and the `latest` selection; the single most important missing file), `domain/temporal_intent.py` and `domain/temporal_lexicon.py` (the classifier, I1), `domain/scalar_state_fold.py` and
  `services/scalar_state_service.py` (the semantics the Cypher is supposed to mirror), `config/authority_gates.py`, `config/settings_model.py`, `config/feature_flags.py`, `core/bootstrap.py` and `cli/bootstrap.py`
  (flag wiring), `services/recall_service.py`.
- Tests missing from the unit: `tests/test_scalar_view_suppression.py`, `tests/test_scalar_view_suppression_provenance_live.py`, `tests/test_counting_recall_authority_only.py` (the only pipeline-level reference),
  `tests/test_authority_requires_lane.py`. `tests/test_scalar_history_service.py` is irrelevant (no authority or suppression import) yet the plan names it as the starting test.
- Thin or irrelevant watched files: `services/recall_pipeline_run.py` (1997 lines, about 15 relevant) and `services/recall_support_frontier.py` (one method of 410). Consider listing symbols or line ranges.
- `callers_to_inspect` listed the three static importers but gave no consumption proof; the real consumption is `recall_pipeline_run.py:1343` calling `_plan_view_authority_suppression`.
- Invariant gaps: I2 says "same resolved subject" and "grounded tier" but nothing states that the authority value must be the now-bounded fold value, that the intent classifier must refuse comparison/future
  questions, or that namespace must be isolated. Suggest adding invariants for those.
- Design docs cited by the code comments were not in the registry.

## 11. Tests run / NOT RUN

Run (offline): section 2 lists the sets; plus 56 scratchpad fixtures and the mutants of section 7.
NOT RUN: the 4 online tests in `tests/test_scalar_view_suppression_provenance_live.py`; any live Neo4j or Falkor execution of `suppressible_provenance`; Falkor operation matrix beyond the empty case;
Graphiti entity extraction (co-mention shape for F03, S1); `retire_judge` durable effect; the two unread design docs.

## 12. Proposed verdicts

- A02 Correctness: fail. F01 (future-dated authority) and F02 (comparison/future question suppresses) are offline-proven wrong outcomes through the real recall pipeline.
- A03 Invariants: fail. I1 is broken end to end by F02, I2 gate 2 is tautological (F03) and the authority value is not now-bounded (F01); I4 holds; I3 holds on every failure path (S4, the blank View value, is a suspected boundary exception).
- A11 Tests: fail. The decider is well pinned (gate mutants killed), but M1-M3 survive every offline suite (F04) and the Cypher is pinned only by NOT RUN tests (F05).
- A14 Memory quality: fail. Suppression is not supported by subject (F03), time (F01) or intent (F02); evidence-tier policy is also contested (S2). Confidence limited: row shapes are MOCKED, live NOT RUN.

Review confidence: 62/100. Strong on code reading and offline repros through the real recall pipeline and the real Cypher text; weak where the Cypher, Falkor and Graphiti entity semantics were NOT RUN.

## 13. Record template note

`record-template.json` (saved unmodified from `python -m scripts.section_audit snapshot S3.5.1 --audit A02,A03,A11,A14 --format json`) lists in `evidence.files` the 3 owned/watched source files and the 3 tests only.
The extra evidence paths actually read are listed in section 2 and should be supplied with `snapshot --evidence`. A human must complete verdicts, findings and unknowns and reconcile the `review_uuid`.
