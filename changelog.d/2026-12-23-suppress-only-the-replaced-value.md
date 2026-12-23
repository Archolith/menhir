## 2026-12-23 - Fix: a "now" question no longer hides unrelated memories (#568, #1253)

- `src/menhir/services/replaced_value_match.py`: new. On a current-state question, recall leaves out a memory of an outdated value when a current one exists. It chose those memories by source message alone, so an old weight in a message also hid the job and the sister named in that message. A memory is now left out only when its own text states the old value for that slot, does not also state the current one, and has nothing else the question asks about.
- `src/menhir/domain/scalar_view_suppression.py`: a memory without that check stays, and the question's subject is compared with the value's subject. The subject came from the value itself before, so the check always passed.
- `src/menhir/services/recall_support_frontier.py`, `recall_pipeline_run.py`: both the suppression and the View injection resolve the question's subject with the same function. Injection is unchanged.
- `src/menhir/infrastructure/typed_assertion_write_repository.py`: the provenance read also returns the subject's name and the quote behind the old value.
- Recall still leaves out outdated values by default. An old value can now appear beside the current one when the memory's text does not show that it is about that slot.
