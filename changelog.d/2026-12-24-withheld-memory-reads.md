## 2026-12-24 - memories withhold their text while an erase is unfinished (#884)

- While an erase is running or stuck in a namespace, `memory://node/...` returns that namespace's memories with no text and says why (`withheld`).
- The `memory://scope/...` and `memory://type/...` lists leave such memories out, and `recall_context_memories` no longer shows a search hit for them.
