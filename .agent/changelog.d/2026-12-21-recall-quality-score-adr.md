## 2026-12-21 - ADR 0029: score recall by correctness and tokens (proposed)

- `adr/0029-score-recall-by-correctness-and-tokens.md` proposes reporting percent correct, memory tokens per question and correct answers per 1k memory tokens together, and ranking recall settings by percent correct minus a fixed price per 1,000 memory tokens. The price (1 point) and the accuracy margin (3 points) await owner approval; the bench does not compute the score yet.
