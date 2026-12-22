## 2026-12-21 - ADR 0029: score recall by correctness and tokens

- `adr/0029-score-recall-by-correctness-and-tokens.md` decides to report percent correct, memory tokens per question and correct answers per 1k memory tokens together, and to rank recall settings by percent correct minus a fixed price per 1,000 memory tokens. The owner approved a price of 1 point and an accuracy margin of 3 points; the bench does not compute the score yet.
