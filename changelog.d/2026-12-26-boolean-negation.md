## 2026-12-26 - Negated yes/no facts are read more accurately (#1505, #1506)

- "I have no passport.", "I have not finished the course." and "She has never smoked." no longer count
  as a yes, so the correct "no" is kept. The sentence, or the line it starts on, must say nothing
  else. With more in it ("I have no passport, so I stay home"), the "no" is still dropped, as before,
  because the rest can change what is denied ("I have no car insurance", "I have not been married
  long").
- A yes/no fact named by several words is no longer stored as yes when "no", "not" or "might" stands
  right before one of the later words: "I have cats but no allergy" is not a cat allergy. This can also
  drop a correct yes, such as "I work at a no frills gym" for working at a gym.
- A memory is no longer taken to state such a yes when its text denies it the same way.
