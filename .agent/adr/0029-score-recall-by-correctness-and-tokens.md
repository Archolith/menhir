# ADR 0029 — Score Recall by Correct Answers and the Tokens They Cost

- **Status:** ACCEPTED (2026-12-21); bench reporting open. The owner approved the token price and the
  accuracy margin below.
- **Date:** 2026-12-21
- **Deciders:** ctharvey
- **Related:** [ADR 0007](0007-evidence-gated-default-off-feature-activation.md) (this supplies the
  success rule its evidence gate asks for in recall changes); `archolith-bench` `METHODOLOGY.md`

## Context

Menhir recall is judged by percent correct on LongMemEval. That number does not show what an answer
cost. Recall fills part of the caller's context window, so a setting that returns twice the text for
the same accuracy is worse, and percent correct alone calls it a tie.

One saved run shows it. All arms answered the same 423 LongMemEval-S questions with `gpt-6-luna`,
one pass each. Memory tokens are defined under Decision.

| Arm | Correct | Memory tokens per question | Correct per 1k memory tokens |
|---|---:|---:|---:|
| No memory | 29 (6.9%) | 0 | undefined |
| Baseline recall | 369 (87.2%) | 2,789 | 0.31 |
| Source-memory limit 25 | 363 (85.8%) | 5,537 | 0.16 |

The larger limit doubled the memory text and gained 11 questions while losing 17.

Answers per token is not safe alone either:

- **It rewards returning too little.** A recall that returned 500 tokens and got 50% right would
  score 1.0, three times the baseline.
- **It can prefer the arm with fewer correct answers.** On 157 October questions, a 2,000-token
  budget scored 134 correct and a 2,500-token budget 137. Correct answers per 1k prompt tokens
  ranks them the other way, 0.32 against 0.30.
- **Extra answers per extra token breaks down when token counts are close.** Two more arms on the
  423 questions used within 2 tokens of the baseline and scored 370 and 368. The ratio reads -1.4
  and +2.3, which is noise divided by almost nothing.

## Decision drivers

- A wrong answer costs a user more than a longer context, so correctness comes first.
- Extra context must earn its place.
- One number should rank arms, and it must behave at zero tokens and at equal tokens.
- Run-to-run noise must not decide. The two near-equal arms above each flipped 19 to 23 answers.

## Decision

**1. Report three numbers together for every scored recall arm.** None is quoted without the others.

- **Percent correct**, with the count.
- **Memory tokens per question**, mean and 90th percentile: the prompt tokens of the answer request
  minus those of the no-memory request for the same question. If the reader makes further recall
  calls, their results count too. Without a no-memory arm, report full prompt tokens and say so.
- **Correct answers per 1k memory tokens**: total correct divided by total memory tokens, not an
  average of per-question ratios. It describes an arm and does not choose between arms.

**2. Rank arms by a token-adjusted score.**

```text
quality = percent correct - price x (memory tokens per question / 1000)
```

The price is **1 point of accuracy per 1,000 memory tokens**: a setting that adds 1,000
tokens to every question must answer at least 1 more question in 100. The price is a value
judgement, not a measurement. Fix it before a run, and also report the result at half and double the
price. If the winner changes, say so.

**3. Compare arms on the same questions, with the burden on whoever adds tokens.** Report questions
gained and lost, extra tokens per question, and a 95% paired bootstrap interval for the change in
percent correct and in quality.

| The candidate uses | It passes when |
|---|---|
| More memory tokens, or the same within 2% | The whole interval for the quality change is above 0 |
| At least 2% fewer memory tokens | The accuracy interval stays above -3 points, and the best estimate of the quality change is above 0 (its interval may include 0) |

Anything else is "not shown", which is not the same as "no difference". Passing makes a feature
eligible; activation stays an owner decision under ADR 0007.

**4. Use evidence coverage only to choose what to score.** Counting how many answer-bearing messages
fit in how many tokens is free and repeatable, but it does not show that the reader answers better.
It can select or drop a candidate; it cannot pass one.

**5. Keep the conditions fixed.** Arms share the reader model, prompt template, judge, question set
and graph snapshot. Token scores from different readers, tokenizers or datasets are not comparable.

## What the rule says about existing runs

Changes are against the baseline in each set, at the accepted price.

| Candidate | Accuracy change | Extra tokens | Quality change (95%) | Verdict |
|---|---:|---:|---:|---|
| Source-memory limit 25 (423) | -1.4 | +2,749 | -4.2 (-6.6 to -1.8) | Worse |
| October 2,500-token budget (157) | +1.9 | +208 | +1.7 (-2.8 to +6.2) | Not shown |
| October split layout (157) | +1.9 | +88 | +1.8 (-2.0 to +6.3) | Not shown |

No verdict changes at half or double the price.

## Considered alternatives

- **Percent correct only.** Rejected: it calls doubled context a tie.
- **Correct answers per token as the ranking.** Rejected for the three failures above. It is kept as
  a reported number because it is easy to read.
- **Extra correct answers per extra token as the ranking.** Rejected: undefined at equal tokens. The
  score asks the same question without the division.
- **Dollars instead of tokens.** Rejected as the main score: prices and caching change, and context
  space matters even when tokens are cheap. Report dollars beside it when cost is the claim.

## Consequences

- At this sample size only large gains can pass: with 423 questions the interval is about 2 points
  either way, and with 157 about 4. Smaller effects need more questions or repeated runs.
- A 3-point margin can let small losses add up over several token-saving changes. Compare against
  the original baseline as well as the previous one.
- The score covers recall text only. Ingest cost, reader output tokens and latency are reported
  separately.
- It needs judged answers, so it is a benchmark measure and not a production metric.
- The bench does not compute the score yet. Reporting it, and linking this ADR from
  `METHODOLOGY.md`, is follow-up work in `archolith-bench`.

## Evidence

- `archolith-bench/results/lmes-s500-ember-20261209/`: `scoring`, `scoring-srclimit25`,
  `scoring-sesswin2`, `scoring-drilldown` (local run output, not in git).
- October 157-question runs: `~/.lme-bench/runs/derived-section/o500/runs/` (`t2000`, `t2500`,
  `split10`; local).
- Each arm was scored once, so differences between runs of the same arm are not measured directly.
