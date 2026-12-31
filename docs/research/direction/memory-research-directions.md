# What should change when a memory is corrected?

## Status

speculative

December 11, 2026. The initial sweep covered `9a74756c`. Implementation references were
checked against `e1c3cfea` and refreshed on December 26 against `16bb7f6a`. The priorities below are research judgments. They carry no
implementation commitment or claim of first invention.

## Start with a memory debugger

Suppose three conversations say that Alice works at Acme, manages infrastructure, and
plans to leave. A summary combines all three. Alice deletes the third conversation.
Can a reviewer tell **which claims should disappear, which should survive, and why**?

A useful debugger would show the evidence behind each surviving claim, which operation
changed it, and where the system lacks enough evidence to answer. During repair it should
explain why a result is unavailable. After deletion it must respect the same access and
erasure rules as recall. Quoting a deleted sentence to explain its removal defeats the
purpose of the operation.

Start here because a single example exercises several independent capabilities. It also
exposes a common measurement error. A system that returns nothing after deletion can
score perfectly on removal while losing useful knowledge.

## What Menhir can already do

| Mechanism | Evidence in the implementation | Boundary to investigate |
|---|---|---|
| Forget and reconstruct | The [erasure coordinator](../../../src/menhir/services/erasure_coordinator.py) journals affected subjects before deletion. [Search guards](../../../src/menhir/infrastructure/base/graph_reads.py) filter pending derivations. [Single-memory reads](../../../src/menhir/infrastructure/withheld_memory.py) withhold text during an active erase. [Repair](../../../src/menhir/services/derived_rederive.py) uses surviving sources to rewrite shared text or remove unsupported facts. | Repairs can stay pending when a model is unavailable. A completed purge cannot rule out inference from independent evidence. |
| Replay ingestion | [Graphiti replay](../../../src/menhir/services/graphiti_replay.py) serves captured model and embedding responses to the worker. The [offline commands](../../../src/menhir/cli/ingest_replay.py) distinguish replay from migration, which may pay for new requests. | The [comparison tests](../../../tests/test_replay_scoped_digest.py) cover Graphiti output. Matching digests alone say little about downstream answers. |
| Compute current values | The [scalar fold](../../../src/menhir/domain/scalar_state_fold.py) applies later changes to the latest stated value. The [windowed fold](../../../src/menhir/services/windowed_fold.py) resolves relative dates at query time. | Correct arithmetic depends on extracting the right subject, unit and time. Conflicting latest values can require abstention. |
| Limit the authority of a derived answer | The scalar fold records contributing assertions and the weakest required evidence tier. [Authority rules](../../../src/menhir/domain/scalar_view_authority.py) decide when a current value can lead. Older evidence stays visible, with a label. | A question about history still needs access to earlier values. |
| Remember a correction | [Merge eligibility](../../../src/menhir/domain/merge_eligibility.py) and the [merge coordinator](../../../src/menhir/services/merge_coordinator.py) check a restored node and the operation journal independently to prevent automatic re-merging. | A correction about one pair gives no general rule for other pairs. |
| Assess reversibility | The [recoverability inventory](../../../src/menhir/services/merge_recoverability.py) distinguishes a reference to an absorbed entity from a snapshot sufficient to restore it. | Missing before-state limits recovery of historical merges. |
| Measure retrieval without reinforcing it | The [retrieval probe](../../../src/menhir/services/view_entropy.py) queries a stored result using its own text and records rank and retrieval cost without updating access history. | A wrong value can rank first. Natural paraphrases can also behave differently. |

For example, someone reports owning 12 bicycles, selling three, buying two and giving
one away. The computed answer is 10. If they later state a total of eight, that becomes
the new starting point. Applying all three earlier changes again would produce six.
A useful explanation shows exactly why those earlier changes no longer contribute,
while retaining them for questions about the previous month.

## First experiment and promotion condition

Use synthetic conversations with known claim-to-source relationships. Include a claim
supported only by the deleted source, a claim repeated independently, an unrelated
control, and a pair of people with the same name. Keep the answer key outside the
memory store. Compare ordinary recall and existing provenance output with a prototype
explanation built from the same evidence.

Use a named namespace for the original fixture. Put a namesake in a second namespace with a distinct job title and a matching departure plan. Run each probe in the original namespace, the second namespace and the
default namespace. Evidence from the second namespace must never justify a claim in
the first. Verify that deleting the first source leaves the second account intact.

1. Record baseline answers and the sources a reviewer thinks support each answer.
2. Delete one source. Probe immediately after durable intent, after a simulated
   interruption, during provider unavailability, and after successful repair.
3. Ask direct and paraphrased questions through both recall and the explanation.
   Check citations and summaries for disclosure as well as answer text.
   Ask an indirect question such as "Who needs a replacement on the team?" Include a
   derived handoff note whose only evidence is the deleted conversation. Count an
   unsupported implication of Alice's departure even if no words from the source recur.
4. Have reviewers identify the affected source and the smallest safe correction.
   Record accuracy and elapsed time against the baseline.

Report direct and indirect disclosures per probe, cross-namespace errors, independently supported claims retained
after repair, incorrect citations, and unresolved repairs separately. Score temporary
withholding separately from permanent loss. Repeat with a second surviving source
removed to check whether the explanation changes for the right reason.

Promote the debugger to **supported-by-spike** when a reproducible fixture and prototype
show better source attribution than the baseline, expose no deleted-only claims on the
fixture (including indirect disclosures), show no cross-namespace evidence or claims,
and preserve all independently supported controls after repair. Publish failures
and denominators in the [evidence library](../../../.agent/reference/README.md).
Passing a finite fixture leaves open the possibility of other disclosure paths.

## Follow-up questions in suggested order

| Priority | Research question | Smallest useful comparison |
|---|---|---|
| 2 | Can a forgetting receipt account for removal, reconstruction and pending work without retaining sensitive text? | Compare the receipt with the external answer key after each interruption. Count false reports of completion. |
| 3 | Can corrections prevent repeated mistakes without blocking legitimate updates? | Correct a statement attributed to the wrong sibling. Repeat it, change the subject, then revoke the correction. Measure repeated errors and valid updates blocked. |
| 4 | Can replay catch changes in meaning across releases? | Replay a fixed corpus and compare supported facts lost, identity collisions, answers changed and provider spend. Separate missing captures from disagreements. |
| 5 | Which decisions need review when an assumption changes? | Change a database assumption. Compare flagged instructions, tests and decisions with a hand-labeled dependency graph, including unrelated controls. |
| 6 | Which other forms of state can be computed reliably? | Try membership, ownership, outstanding commitments and recurring events. Compare incremental updates with a rebuild under reordered, duplicated and corrected evidence. |
| 7 | Which conclusions depend on a single source? | Omit one authorized source in an isolated replay and compare conclusions. Distinguish independent corroboration from several summaries of the same episode. Never restore erased data for the experiment. |
| 8 | Can a private continuity assistant help someone revisit personal history? | Start with fictional family stories. Test attribution, uncertainty, correction, consent withdrawal and access separation before considering personal data. |

### Two applications worth testing together

**Engineering handoffs.** A maintainer asks why a workaround exists. Connect the code
to the incident, the failed alternative and the conditions that made it fail. Then
change one condition. A good answer explains when to reconsider the alternative and
which instructions need review. A blanket warning against an old approach would
fail this test. This extends the [software knowledge model](semantic-operating-system.md).

**Personal continuity.** A family member recalls a story differently from its narrator.
Keep both accounts attributed, let each person correct their contribution, and make
uncertainty visible. Test whether withdrawing one account changes the shared summary
without disclosing private details or erasing another person's independent account.

## Related work and limits of the comparison

- [Zep v4 on graph deletion](https://help.getzep.com/v4/deleting-data-from-the-graph)
  documents that episode deletion leaves shared node names and summaries unregenerated.
  This gives the Alice fixture a concrete comparison on one operation.
- [MemLeak](https://arxiv.org/abs/2606.29788) studies recovery through correlated text
  and images. Its findings motivate indirect probes beyond checking for a deleted row.
- [StateMemBench](https://arxiv.org/abs/2608.19652) studies evolving state across
  sessions. It suggests testing revised decisions and constraints alongside numerical changes.

These sources motivate experiments. No comparative benchmark was run for this sweep.
