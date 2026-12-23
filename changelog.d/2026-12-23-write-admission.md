## 2026-12-23 - A conflict cannot be resolved into text that is still waiting to be rebuilt (ADR 0028 decision 1)

- `src/menhir/infrastructure/publish_fence.py`: After an erase, a shared memory keeps a flag until its text has been rebuilt. Until then Menhir now refuses a write that reads or writes that text. Resolving a conflict with `replace` or `discard_new` is refused (`erasure_fence`) while the kept or a removed memory is waiting; `keep_both` still works. The wait can be long, because it ends only when the rebuild has run. If the rebuild has used up its attempts, it does not end, and `keep_both` is the way to resolve the conflict.
- Approving a candidate whose subject is waiting is still refused, as before, because the subject cannot be read until the rebuild has run.
