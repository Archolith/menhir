## 2026-12-26 - Negated yes/no facts are read more accurately (#1505, #1506)

- "I have no passport", "I have not finished the course" and "she has never smoked" no longer count as
  a yes, so the correct "no" is kept. This applies when the negation is directly about the fact: a "no"
  is still dropped, as before, when the sentence has another "have" or an unlisted word in between
  ("I have definitely not finished").
- A yes/no fact named by several words is no longer stored as yes when "no", "not" or "maybe" stands
  right before one of the later words: "I have cats but no allergy" is not a cat allergy.
- A memory is no longer taken to state such a yes when its text denies it the same way.
