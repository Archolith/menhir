# Section audit: S3.6 (current values, authority lane, drill-down and change labels)

Reviewed at `f1155bb99f7b590daaaf897b7fb937d754f38ed0` on 2026-12-31. Four units, all 18 audit codes.

Result: no P1, 1 P2 and 20 open P3 findings.

P2 open: S3.6.2 F14 (#1945).

An old finding that is still wholly open keeps its ID. Every other old finding is closed; where part of one is left, the remainder has a new ID. Two remainders are tracked elsewhere: S3.6.1 F03 (comparison questions) in #1945, and S3.6.2 F07 (the cut without rerank) in S3.5.5 F03.

One reviewer read the units in turn. The orchestrator then checked the findings against the code and ran the ones marked 'reproduced offline'. Nothing in this section was run on a live database.

## S3.6.1 Current scalar authority

Record `fb022c2a-59db-4bb1-bb2d-9aae2d1ba25a`, replaces `b448d1c0-d832-4a84-ac24-97e2d9cfec08`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F10, F11, F12, F13. Still open: F09.

Audit codes with open findings: A02, A11, A12, A14.

- **F09** (A14) The switched-off hiding step accepts model-extracted claims as proof. Gate 4 of decide_view_authority accepts every evidence tier, including agent, while the live authority lane requires a user foundation. A test pins the agent tier. No effect while the step is off. *Fix:* Use the live lane's foundation rule if the step is ever turned on. (confirmed from code)
- **F14** (A02) A history word anywhere in a question overrides an explicit current one. 'What is my current rare coin count? I counted earlier' and 'how many do I own now, before I buy more' are read as questions about a previous value, so the current value is shown as advisory and an ended value gets no 'ended, current unknown' line. *Fix:* Treat a question with both kinds of word as ambiguous, or let an explicit current word win. (reproduced offline)
- **F15** (A02) An impossible date in a question removes the authority answer. 'How many do I have on 2026-02-30' matches the date pattern and is read as a comparison, but the date does not parse, so the lane has no cutoff and skips the slot without a note. A real date mentioned only in an aside also takes over the question. *Fix:* Validate the date before accepting it as one. (reproduced offline)
- **F16** (A02) The switched-off decision function compares numbers as text and fails on missing input. decide_view_authority treats 5.0 and 5 as different values and raises on a missing value or fact, although its docstring says it never raises. No effect while the step is off. *Fix:* Fix with, or remove with, the hiding step. (reproduced offline)
- **F17** (A12) The switched-off hiding step is kept with known faults. Its own comment lists them: it compares with the last stated value and not the current one, ignores the question's topic, and joins each memory's name and text. The step, its planner and its tests stay in the code with no setting that runs them. *Fix:* Decide whether to delete the step or finish it. (confirmed from code)
- **F18** (A12) Leftover constants. _EPOCH in scalar_view_authority.py is never read; _HISTORY_CUES and _CURRENT_CUES in temporal_intent.py are read only by a test. *Fix:* Remove them and point the test at the functions. (confirmed from code)
- **F19** (A11) Test gaps around dates. No live test gives suppressible_provenance a newest value that starts in the future or is waiting for activation, and no test covers an impossible date or a question with both a history and a current word. *Fix:* Add the cases. (confirmed from code)
- Accepted (A03): The subject gate accepts the row's own subject when the question names none. Documented in I7; the step is off.

Unwired code:

- INERT, undecided: `domain/scalar_view_authority.py#decide_view_authority`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_authority.py#AuthorityOutcome`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_authority.py#AuthorityQuery`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_authority.py#ViewCandidate`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_authority.py#OverlappingFact`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_authority.py#AuthorityDecision`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_suppression.py#plan_view_suppression`. Its only src caller is RecallFrontierMixin._plan_view_authority_suppression, which recall runs only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_suppression.py#SuppressionPlan`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_suppression.py#SuppressionDecision`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_suppression.py#_view_from_row`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.
- INERT, undecided: `domain/scalar_view_suppression.py#_fact_from_row`. Reached only through plan_view_suppression, which recall calls only when the constant HIDE_REPLACED_MEMORIES is True; it is False and has no setting. Kept unused by the comment above HIDE_REPLACED_MEMORIES (#1672) until a reader test of the change labels decides whether the hiding step can be deleted.

Not established:

- Neo4j and FalkorDB returning the same rows from suppressible_provenance was not observed; the live tests need a database.

## S3.6.2 Authority lane gating and freshness demotion

Record `3445c4e2-9d4c-464f-8ec0-47a89aabb551`, replaces `8ca43201-8968-4bd0-ab23-c20a6909b047`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11, F12, F13. Still open: none.

Audit codes with open findings: A10, A13, A14, A15.

- **F14** (P2, A14) Today's value is marked as the answer to a question about a past period. 'How many rare coins did I have last year', 'two years ago', 'in March' and 'in 2024' return the current value with status leads. The lead decision excludes only previous-value questions and the classifier has no cue for a past period. 'More now than last year' and 'how has it changed over time' do the same. *Fix:* Show the current value as advisory for these questions. (open: #1945)
- **F15** (A15) A failed read inside the authority lane is not reported to the caller. When the ended-value, as-of, evidence-tier or foundation read fails, the lane logs the error and continues with no note in the answer. A failed ended-value read drops the 'ended, current unknown' line. When a later slot fails and the lane rolls back, audit events already written for earlier slots stay. *Fix:* Add a recall note for failed sub-reads; write audit events after the stage commits. (confirmed from code)
- **F16** (A10) The current value of a slot is read twice in one recall. The authority lane and the history lane each call fetch_current_scalar_view_for_slot for the same slot. *Fix:* Keep the first result for the recall. (confirmed from code)
- **F17** (A13) Small documentation drift. ScalarAuthorityVerdict.kind is documented without 'history', FOUNDATION_TIERS is missing from __all__, and QueryIntent.HISTORY is defined with an example but nothing in src produces or reads it. *Fix:* Correct the comment and the export; use or remove the enum member with #1945. (confirmed from code)

Unwired code: none found.

Not established:

- #1945 was reproduced through RecallService with stubbed stores, not on a live database.
- Whether audit-trail writes block the event loop when recall_audit_enabled is on was not checked.

## S3.6.3 Scalar View contributor drill-down

Record `16367e1a-9085-4720-8b3b-34f2f52f6ddd`, replaces `b444ad1b-22d3-4bd4-8d74-0f7975eb3e5c`.

Old findings closed: F01, F02, F03, F04, F05, F06, F07, F08, F09, F10, F11. Still open: none.

Audit codes with open findings: A04, A08, A11, X01, X02.

- **F12** (X01) The drill-down and foundation reads check fewer erase markers than the other reads. They check the View and the source, not markers keyed by the assertion or its subject. The erase deletes assertions by all of these keys in the same transaction as the memory, so nothing erased was found readable; this is a missing second guard. *Fix:* Use scalar_assertion_erasure_gate in _scalar_provenance_read and in both foundation reads. (confirmed from code)
- **F13** (A08) The page offset has no upper limit. An offset beyond a 64-bit integer passes the service, both routes and the tool unchanged and would reach the database. *Fix:* Limit the offset in the service and the routes. (reproduced offline)
- **F14** (X02) A blank namespace reads a different silo on one of the two routes. The contributors route keeps a namespace of spaces and finds nothing; the items route reads the default silo. *Fix:* Use the same resolver on both routes. (reproduced offline)
- **F15** (A08) The tool page and the REST page describe the same item differently. The tool leaves out event_basis and mentioned_at, the two routes use different field names and default limits, a value stored only as JSON is returned as its text, and the runtime method does not pass its result through the JSON conversion that recall_history uses. *Fix:* Share one item shape. (confirmed from code)
- **F16** (A04) The total and the page come from two reads. A write between them makes the reported total wrong by the difference. Paging itself still ends correctly. *Fix:* Read both in one statement. (confirmed from code)
- **F17** (A11) Test gaps on the drill-down. No test covers a namespace of spaces, a very large offset, or erase markers keyed by assertion or subject. *Fix:* Add the cases. (confirmed from code)
- Accepted (A01): The lean tool profile leaves the tool out. Lean is opt-in and the context text says 'if available'.

Unwired code: none found.

Not established:

- Paging, history fallback and the counting switch were not run on a live database.

## S3.6.4 Replaced-value matching and change labels

Record `fd1d67b4-ed97-4947-9f8c-74a14af23271`, the first for this unit.

Audit codes with open findings: A02, A10, A11, A15.

- **F01** (A02) The latest of two equal statements is picked by comparing dates as text. _Labeller.match compares stale_valid_at as strings, which orders '...00Z' after '...00.500Z'. The shown day can differ only when the two are under a second apart across midnight. *Fix:* Compare the parsed instants, as _changed does. (text order reproduced offline; that Neo4j returns both forms is not checked)
- **F02** (A10) The 25-mention limit counts retired and erased mentions. The read takes 26 mentions before it checks which episodes are readable, so a memory with many retired mentions gets no label. *Fix:* Filter before counting. (confirmed from code)
- **F03** (A15) Label reads have no time limit of their own. Up to six statements run in turn in a worker thread, and a slow one delays the whole answer. A failure returns the answer unlabelled with a note; a slow read does not. *Fix:* Bound the call and treat a timeout as a failure. (confirmed from code)
- **F04** (A11) No test covers a long message or one that also states the new value. A source message that holds the user's quote is labelled in both cases, which the tests do not pin. *Fix:* Add the two cases. (reproduced offline)

Unwired code: none found.

Not established:

- Neo4j and FalkorDB returning the same labels was not observed; the live tests need a database.
- Whether the database client's own statement timeout bounds the label reads was not traced.
