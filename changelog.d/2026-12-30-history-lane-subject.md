## 2026-12-30 - Recall no longer gives one person's value history for a question about another

- A question about yourself ("how many postcards do I have") could be answered with somebody else's stated
  history, and `build_context` printed it without a name. History now follows the same subject check as current
  values: when the question says who it is about, only that person's history is given.
